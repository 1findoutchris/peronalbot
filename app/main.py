import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.middleware.sessions import SessionMiddleware

from .config import MIN_PASSWORD, Config
from .db import Database
from .reader import ChannelError, Reader
from .sharing import Sharer, ShareError

HERE = Path(__file__).parent
PAGE = 50
MAX_FAILURES, FAILURE_WINDOW = 10, 900
URL = re.compile(r"https?://[^\s<>\"']+")


def linkify(text: str) -> Markup:
    out, end = [], 0
    for match in URL.finditer(text):
        url = match.group().rstrip(".,;:!?)")
        out.append(escape(text[end:match.start()]))
        out.append(Markup('<a href="{0}" target="_blank" rel="noopener noreferrer">{0}</a>').format(url))
        end = match.start() + len(url)
    out.append(escape(text[end:]))
    return Markup("").join(out)


def post_link(post) -> str:
    return f"https://t.me/{post['username']}/{post['message_id']}"


def go(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def create_app(config: Config | None = None, transport=None) -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    config = config or Config.from_env()
    os.umask(0o077)  # passwords are stored here: owner-only files
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.load()
    db = Database(config.data_dir / "bot.db")
    sharer = Sharer(config, db, transport)
    reader = Reader(config, db, sharer, transport)
    failures: list[float] = []

    @asynccontextmanager
    async def lifespan(_):
        task = asyncio.create_task(reader.run())
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await reader.close()
        await sharer.close()
        db.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.reader, app.state.db = reader, db
    templates = Jinja2Templates(HERE / "templates")
    templates.env.filters["linkify"] = linkify
    templates.env.globals.update(post_link=post_link, reader=reader, sharer=sharer, config=config)

    def page(request, name, status_code=200, **context):
        return templates.TemplateResponse(request, name, context, status_code=status_code)

    @app.middleware("http")
    async def require_password(request: Request, call_next):
        path = request.url.path
        if path not in ("/login", "/health") and not path.startswith("/static/"):
            if request.session.get("ok") != config.session_tag():
                request.session.clear()
                return go("/login")
            if config.must_change_password and path not in ("/settings", "/settings/password", "/logout"):
                return go("/settings")
        response = await call_next(request)
        if not path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    # Added last so it runs first. SameSite=Lax stops other sites submitting our forms.
    app.add_middleware(
        SessionMiddleware, secret_key=config.cookie_secret(), same_site="lax",
        https_only=config.secure_cookies, max_age=30 * 24 * 3600,
    )
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def password_problem(password: str) -> tuple[int, str] | None:
        now = time.monotonic()
        failures[:] = [t for t in failures if now - t < FAILURE_WINDOW]
        if len(failures) >= MAX_FAILURES:
            return 429, "Too many tries. Wait 15 minutes."
        if not config.check_password(password):
            failures.append(now)
            return 401, "Wrong password."
        return None

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/login")
    async def login_page(request: Request):
        return page(request, "login.html")

    @app.post("/login")
    async def login(request: Request, password: str = Form("")):
        if problem := password_problem(password):
            return page(request, "login.html", problem[0], error=problem[1])
        request.session["ok"] = config.session_tag()
        return go("/")

    @app.get("/settings")
    async def settings(request: Request):
        return page(request, "settings.html")

    @app.post("/settings/password")
    async def change_password(request: Request, current: str = Form(""),
                              new: str = Form(""), repeat: str = Form("")):
        if problem := password_problem(current):
            return page(request, "settings.html", problem[0], error=problem[1])
        if len(new) < MIN_PASSWORD:
            return page(request, "settings.html", 400, error=f"Use at least {MIN_PASSWORD} characters.")
        if new != repeat:
            return page(request, "settings.html", 400, error="The new passwords do not match.")
        if new == current:
            return page(request, "settings.html", 400, error="Choose a different password.")
        config.save_password(new)
        request.session["ok"] = config.session_tag()
        return page(request, "settings.html", saved="Password changed.")

    @app.post("/logout")
    async def logout(request: Request):
        request.session.clear()
        return go("/login")

    @app.get("/")
    async def posts(request: Request, q: str = "", channel: str = "", p: int = 1):
        p = min(max(p, 1), 100_000)
        channel_id = int(channel) if channel.isascii() and channel.isdigit() and len(channel) < 19 else None
        rows = db.posts(q.strip(), channel_id, PAGE + 1, (p - 1) * PAGE)
        return page(request, "posts.html", posts=rows[:PAGE], more=len(rows) > PAGE,
                    channels=db.channels(active_only=True), q=q, channel_id=channel_id, p=p)

    def channels_page(request, status_code=200, **context):
        return page(request, "channels.html", status_code, channels=db.channels(active_only=True), **context)

    @app.get("/channels")
    async def channels(request: Request):
        return channels_page(request)

    @app.post("/channels")
    async def add_channel(request: Request, channel: str = Form("")):
        try:
            await reader.add(channel)
        except ChannelError as exc:
            return channels_page(request, 400, error=str(exc), value=channel)
        return go("/channels")

    @app.post("/channels/{channel_id}/remove")
    async def remove_channel(channel_id: int):
        db.remove_channel(channel_id)
        return go("/channels")

    def group_page(request, status_code=200, **context):
        return page(request, "group.html", status_code, channels=db.channels(active_only=True), **context)

    @app.get("/group")
    async def group(request: Request):
        return group_page(request)

    @app.post("/group/connect")
    async def connect_bot(request: Request, token: str = Form("")):
        try:
            await sharer.connect(token)
        except ShareError as exc:
            return group_page(request, 400, error=str(exc))
        return go("/group")

    @app.post("/group/disconnect")
    async def disconnect_bot():
        for c in db.channels():
            db.set_shared(c["id"], False)
        config.save_bot({})
        sharer.error = ""
        return go("/group")

    @app.post("/group/{action}")
    async def group_action(request: Request, action: str):
        form = await request.form()
        if not config.bot or (action in ("test", "channels") and not config.bot.get("group")):
            return go("/group")
        try:
            if action == "find":
                return group_page(request, chats=await sharer.find_chats())
            if action == "change":
                config.save_bot({k: config.bot[k] for k in ("token", "username")})
                sharer.error = ""
            if action == "choose":
                chat_id = str(form.get("chat_id", ""))
                if not re.fullmatch(r"-?[0-9]{1,18}", chat_id):
                    raise ShareError("Choose a group or channel from the list.")
                await sharer.choose_chat(int(chat_id))
            elif action == "test":
                await sharer.send_test()
                return group_page(request, notice="Test message sent. Check your group or channel.")
            elif action == "channels":
                chosen = set(form.getlist("channel"))
                for c in db.channels(active_only=True):
                    on = str(c["id"]) in chosen
                    if on and sharer.is_target(c):
                        raise ShareError(f"{c['title']} is where the bot posts, so it cannot be copied there.")
                    if on and not c["shared"] and await sharer.refuses_copies(c["username"]):
                        raise ShareError(f"{c['title']} does not allow its posts to be copied.")
                    if on != bool(c["shared"]):
                        db.set_shared(c["id"], on)
                return group_page(request, notice="Saved.")
        except ShareError as exc:
            return group_page(request, 400, error=str(exc))
        return go("/group")

    return app
