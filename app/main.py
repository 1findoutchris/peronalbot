import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import segno
from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.middleware.sessions import SessionMiddleware

from .config import MIN_PASSWORD, Config
from .db import Database
from .reader import LoginError, Reader, make_client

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
    where = post["username"] or f"c/{post['channel_id']}"
    return f"https://t.me/{where}/{post['message_id']}"


def go(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def create_app(config: Config | None = None, client_factory=make_client) -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    config = config or Config.from_env()
    os.umask(0o077)  # the Telegram login is stored here: owner-only files
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.load()
    db = Database(config.data_dir / "bot.db")
    reader = Reader(config, db, client_factory)
    failures: list[float] = []

    @asynccontextmanager
    async def lifespan(_):
        task = asyncio.create_task(reader.run())
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        reader.stop_qr()
        await reader.close()
        db.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.reader, app.state.db = reader, db
    templates = Jinja2Templates(HERE / "templates")
    templates.env.filters["linkify"] = linkify
    templates.env.globals.update(post_link=post_link, reader=reader, config=config)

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

    @app.post("/settings/keys")
    async def save_keys(request: Request, api_id: str = Form(""), api_hash: str = Form("")):
        api_id, api_hash = api_id.strip(), api_hash.strip().lower()
        if not re.fullmatch(r"[1-9][0-9]{0,9}", api_id) or not re.fullmatch(r"[0-9a-f]{32}", api_hash):
            return page(request, "settings.html", 400,
                        error="Check the keys: api_id is a number and api_hash is 32 letters and numbers.")
        try:
            await reader.change_keys(int(api_id), api_hash)
        except LoginError as exc:
            return page(request, "settings.html", 400, error=str(exc))
        return go("/telegram")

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

    @app.get("/channels")
    async def channels(request: Request):
        if reader.step != "done":
            return go("/telegram")
        try:
            available = await reader.available_channels()
        except Exception as exc:
            if reader.step != "done":
                return go("/telegram")
            return page(request, "channels.html", 502, available=[], active={},
                        error=f"Could not load your channels ({type(exc).__name__}). Try again soon.")
        active = {c["id"]: c for c in db.channels(active_only=True)}
        return page(request, "channels.html", available=available, active=active)

    @app.post("/channels")
    async def save_channels(request: Request):
        if reader.step != "done":
            return go("/telegram")
        chosen = set((await request.form()).getlist("channel"))
        try:
            available = await reader.available_channels()
        except Exception as exc:
            if reader.step != "done":
                return go("/telegram")
            return page(request, "channels.html", 502, available=[], active={},
                        error=f"Nothing was saved ({type(exc).__name__}). Try again soon.")
        db.select_channels([c for c in available if str(c["id"]) in chosen])
        reader.wake.set()
        return go("/")

    @app.get("/telegram")
    async def telegram(request: Request):
        return page(request, "telegram.html")

    @app.get("/telegram/qr")
    async def telegram_qr():
        """Polled by the QR page. The code is drawn here: it grants access to the account."""
        svg = segno.make(reader.qr_url).svg_inline(scale=6, border=4, light="white") if reader.qr_url else ""
        return {"step": reader.step, "svg": svg}

    @app.post("/telegram/{action}")
    async def telegram_action(request: Request, action: str, value: str = Form("")):
        if not config.telegram_ready:
            return go("/telegram")
        try:
            if action == "phone":
                await reader.send_code(re.sub(r"[^\d+]", "", value))
            elif action == "qr":
                await reader.start_qr()
            elif action == "code":
                await reader.enter_code(re.sub(r"\D", "", value))
            elif action == "password":
                await reader.enter_password(value)
            elif action == "restart":
                reader.restart_login()
            elif action == "disconnect":
                await reader.log_out()
        except LoginError as exc:
            return page(request, "telegram.html", 400, error=str(exc))
        except Exception as exc:
            return page(request, "telegram.html", 502, error=f"Telegram problem: {type(exc).__name__}")
        return go("/channels" if reader.step == "done" else "/telegram")

    return app
