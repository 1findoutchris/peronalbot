import asyncio
import hmac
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

from .config import Config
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
    db = Database(config.data_dir / "bot.db")
    reader = Reader(config, db, client_factory)
    failures: list[float] = []

    @asynccontextmanager
    async def lifespan(_):
        task = asyncio.create_task(reader.run()) if config.telegram_ready else None
        yield
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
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
        public = request.url.path in ("/login", "/health") or request.url.path.startswith("/static/")
        if not public and not request.session.get("ok"):
            return go("/login")
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    # Added last so it runs first. SameSite=Lax stops other sites submitting our forms.
    app.add_middleware(
        SessionMiddleware, secret_key=config.cookie_secret(), same_site="lax",
        https_only=config.secure_cookies, max_age=30 * 24 * 3600,
    )
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/login")
    async def login_page(request: Request):
        return page(request, "login.html")

    @app.post("/login")
    async def login(request: Request, password: str = Form("")):
        now = time.monotonic()
        failures[:] = [t for t in failures if now - t < FAILURE_WINDOW]
        if len(failures) >= MAX_FAILURES:
            return page(request, "login.html", 429, error="Too many tries. Wait 15 minutes.")
        if not hmac.compare_digest(password.encode(), config.password.encode()):
            failures.append(now)
            return page(request, "login.html", 401, error="Wrong password.")
        request.session["ok"] = True
        return go("/")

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
            return page(request, "channels.html", 502, available=[], active={},
                        error=f"Nothing was saved ({type(exc).__name__}). Try again soon.")
        db.select_channels([c for c in available if str(c["id"]) in chosen])
        reader.wake.set()
        return go("/")

    @app.get("/telegram")
    async def telegram(request: Request):
        return page(request, "telegram.html")

    @app.post("/telegram/{action}")
    async def telegram_action(request: Request, action: str, value: str = Form("")):
        if not config.telegram_ready:
            return go("/telegram")
        try:
            if action == "phone":
                await reader.send_code(re.sub(r"[^\d+]", "", value))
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
