"""Reads Telegram channels through the owner's account. It never sends messages."""
import asyncio
import logging
from datetime import datetime, timezone

from telethon import TelegramClient, errors
from telethon.tl.types import InputPeerChannel, auth

from .config import Config
from .db import Database

log = logging.getLogger("reader")
FIRST_FETCH = 50
BATCH = 200
QR_ROUNDS = 20  # each QR code lasts about 30 seconds


CODE_SENT = {
    auth.SentCodeTypeApp: "Telegram sent the code inside the Telegram app, not by SMS. "
                          "Open the chat named “Telegram” on a device where you are logged in.",
    auth.SentCodeTypeSms: "Telegram sent the code by SMS.",
    auth.SentCodeTypeCall: "Telegram will call you and read out the code.",
    auth.SentCodeTypeEmailCode: "Telegram sent the code to your login email address.",
}
CODE_SENT_OTHER = "Telegram sent a code. Check the chat named “Telegram” in the app, then your SMS."
NO_NEW_CODE = ("Telegram will not send another code yet. Enter the latest one you received: "
               "check the chat named “Telegram” in the app, then your SMS.")

LOGIN_ENDED = ("Telegram ended this login, so the bot was disconnected. This happens when it is removed "
               "under Settings → Devices in Telegram, or a login alert is answered with “No, it’s not me”. "
               "Connect again below, and keep the new login.")


class LoginError(Exception):
    """A login problem that is safe to show to the user."""


def make_client(config: Config, receive_updates: bool = False) -> TelegramClient:
    return TelegramClient(
        str(config.data_dir / "telegram"),
        config.api_id,
        config.api_hash,
        receive_updates=receive_updates,
        flood_sleep_threshold=0,
    )


def media_label(message) -> str | None:
    for kind in ("photo", "video", "voice", "audio", "sticker", "poll", "document"):
        if getattr(message, kind, None):
            return kind.capitalize()
    return None


def login_error(exc: Exception) -> LoginError:
    if isinstance(exc, errors.FloodWaitError):
        return LoginError(f"Telegram asks you to wait {exc.seconds} seconds and try again.")
    messages = {
        errors.PhoneNumberInvalidError: "That phone number is not valid. Include the country code.",
        errors.PhoneCodeInvalidError: "That code is not correct.",
        errors.PhoneCodeExpiredError: "That code has expired. Start again to get a new one.",
        errors.PasswordHashInvalidError: "That two-step password is not correct.",
        errors.ApiIdInvalidError: "TELEGRAM_API_ID or TELEGRAM_API_HASH is wrong.",
    }
    for kind, text in messages.items():
        if isinstance(exc, kind):
            return LoginError(text)
    log.warning("Telegram login failed: %s", type(exc).__name__)
    return LoginError(f"Telegram could not complete that ({type(exc).__name__}). Try again.")


class Reader:
    def __init__(self, config: Config, db: Database, client_factory=make_client):
        self.config, self.db = config, db
        self.client_factory = client_factory
        self.client = None
        self.step = "phone"  # phone -> code or qr -> password -> done
        self.phone = self.code_hash = None
        self.code_hint = self.login_note = ""
        self.qr_url = None
        self.qr_task: asyncio.Task | None = None
        self.last_check: str | None = None
        self.status = ""
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()

    async def connect(self):
        if self.client is None:
            self.client = self.client_factory(self.config)
        if not self.client.is_connected():
            await self.client.connect()

    async def forget_login(self, note: str = ""):
        """Drop the saved login. An ended one cannot be reused, even to log in again."""
        await self.close()
        self.client = self.phone = self.code_hash = None
        for file in self.config.data_dir.glob("telegram.session*"):
            file.unlink()
        self.step, self.login_note = "phone", note

    # --- login ---

    async def start_qr(self):
        """Show a QR code that a phone already logged in to Telegram can scan."""
        self.stop_qr()
        async with self.lock:
            if self.step == "done":
                raise LoginError("Telegram is already connected.")
            self.login_note = ""
            try:
                # Telegram announces the scan as an update, which the normal client ignores.
                await self.forget_login()
                self.client = self.client_factory(self.config, receive_updates=True)
                await self.client.connect()
                qr = await self.client.qr_login()
                self.qr_url, _ = qr.url, qr.expires
            except Exception as exc:
                self.client = None
                raise login_error(exc) from exc
            self.step = "qr"
            self.qr_task = asyncio.create_task(self._watch_qr(qr))

    async def _watch_qr(self, qr):
        try:
            for _ in range(QR_ROUNDS):
                left = (qr.expires - datetime.now(timezone.utc)).total_seconds()
                try:
                    await qr.wait(timeout=max(5, left))
                    async with self.lock:
                        await self._logged_in()
                    return
                except TimeoutError:
                    await qr.recreate()
                    self.qr_url, _ = qr.url, qr.expires
            self.step, self.login_note = "phone", "The QR code was not scanned in time. Try again."
        except errors.SessionPasswordNeededError:
            self.step = "password"
        except Exception as exc:
            self.step, self.login_note = "phone", str(login_error(exc))
        finally:
            self.qr_url = None

    def stop_qr(self):
        if self.qr_task and not self.qr_task.done():
            self.qr_task.cancel()
        self.qr_task = None

    async def send_code(self, phone: str):
        self.stop_qr()
        async with self.lock:
            self.login_note = ""
            try:
                if not self.code_hash:  # no code pending
                    await self.forget_login()
                await self.connect()
                sent = await self.client.send_code_request(phone)
            except errors.SendCodeUnavailableError as exc:
                if phone != self.phone or not self.code_hash:
                    raise LoginError("Telegram will not send a code right now. Try again later.") from exc
                # The code sent earlier still counts, so let it be entered.
                self.code_hint, self.step = NO_NEW_CODE, "code"
                return
            except Exception as exc:
                raise login_error(exc) from exc
            kind = getattr(sent, "type", None)
            if isinstance(kind, auth.SentCodeTypeSetUpEmailRequired):
                raise LoginError("Telegram wants a login email first. Add one in the Telegram app, then try again.")
            self.phone, self.code_hash = phone, sent.phone_code_hash
            self.code_hint = CODE_SENT.get(type(kind), CODE_SENT_OTHER)
            self.step = "code"

    async def enter_code(self, code: str):
        async with self.lock:
            if self.step != "code":
                raise LoginError("Start again with your phone number.")
            try:
                await self.connect()
                await self.client.sign_in(self.phone, code, phone_code_hash=self.code_hash)
            except errors.SessionPasswordNeededError:
                self.step = "password"
                return
            except Exception as exc:
                if isinstance(exc, errors.PhoneCodeExpiredError):
                    # A new client forgets the dead code, so the next request is a new one.
                    await self.close()
                    self.client = self.phone = self.code_hash = None
                    self.step = "phone"
                raise login_error(exc) from exc
            await self._logged_in()

    async def enter_password(self, password: str):
        async with self.lock:
            if self.step != "password":
                raise LoginError("Start again with your phone number.")
            try:
                await self.connect()
                await self.client.sign_in(password=password)
            except Exception as exc:
                raise login_error(exc) from exc
            await self._logged_in()

    async def _logged_in(self):
        await self.close()  # the next client reuses the saved login
        self.client = None
        self.step, self.status = "done", ""
        self.phone = self.code_hash = None
        self.wake.set()

    def restart_login(self):
        if self.step != "done":
            self.stop_qr()
            self.step, self.login_note = "phone", ""

    async def log_out(self):
        async with self.lock:
            await self.connect()
            await self.client.log_out()
            await self.forget_login()

    async def change_keys(self, api_id: int, api_hash: str):
        if self.step != "done":
            self.stop_qr()
        async with self.lock:
            if self.step == "done":
                raise LoginError("Disconnect the Telegram account first.")
            await self.close()
            self.client = None
            self.step, self.status = "phone", ""
            self.config.save_keys(api_id, api_hash)

    # --- reading ---

    async def available_channels(self) -> list[dict]:
        async with self.lock:
            await self.connect()
            found = []
            try:
                dialogs = [d async for d in self.client.iter_dialogs()]
            except errors.UnauthorizedError:
                await self.forget_login(LOGIN_ENDED)
                raise
            for dialog in dialogs:
                if dialog.is_channel:
                    entity = dialog.entity
                    found.append({
                        "id": entity.id,
                        "access_hash": entity.access_hash,
                        "title": dialog.name or "(no name)",
                        "username": getattr(entity, "username", None),
                        "is_group": dialog.is_group,
                    })
            return sorted(found, key=lambda c: c["title"].casefold())

    async def check_channel(self, channel):
        peer = InputPeerChannel(channel["id"], channel["access_hash"])
        last = channel["last_message_id"]
        # New channel: its latest posts. Known channel: oldest unseen first, so a
        # long backlog is caught up over several checks without gaps.
        options = {"min_id": last, "reverse": True, "limit": BATCH} if last else {"limit": FIRST_FETCH}
        posts, newest = [], last
        async for m in self.client.iter_messages(peer, **options):
            newest = max(newest, m.id)
            text, media = m.message or "", media_label(m)
            if text or media:
                posts.append({
                    "message_id": m.id,
                    "posted_at": m.date.astimezone(timezone.utc).isoformat(),
                    "text": text,
                    "media": media,
                })
        self.db.save_posts(channel["id"], posts, newest)

    async def check_all(self) -> int:
        """Check every channel once. Returns seconds Telegram asked us to wait."""
        async with self.lock:
            if self.step == "qr":
                return 0
            await self.connect()
            # Not is_user_authorized(): it remembers its first answer.
            if await self.client.get_me() is None:
                if self.step == "done":
                    await self.forget_login(LOGIN_ENDED)
                return 0
            self.step = "done"
        for channel in self.db.channels(active_only=True):
            # Locked per channel, so the dashboard is not held up by a long check.
            async with self.lock:
                if self.step != "done":  # disconnected meanwhile
                    return 0
                try:
                    await self.check_channel(channel)
                except errors.FloodWaitError as exc:
                    self.status = f"Telegram asked for a pause of {exc.seconds} seconds."
                    return exc.seconds
                except errors.UnauthorizedError:
                    await self.forget_login(LOGIN_ENDED)
                    return 0
                except ConnectionError:
                    raise
                except Exception as exc:
                    log.warning("Channel %s failed: %s", channel["id"], type(exc).__name__)
                    self.db.set_error(channel["id"], type(exc).__name__)
            await asyncio.sleep(1)
        self.status = ""
        self.last_check = datetime.now(timezone.utc).isoformat()
        return 0

    async def run(self):
        while True:
            pause = 0
            self.wake.clear()
            try:
                if self.config.telegram_ready:
                    pause = await self.check_all()
            except Exception as exc:
                log.warning("Check failed: %s", type(exc).__name__)
                self.status = f"Could not reach Telegram ({type(exc).__name__}). Retrying."
            if pause:
                await asyncio.sleep(pause + 5)
                continue
            try:
                await asyncio.wait_for(self.wake.wait(), self.config.poll_seconds)
            except TimeoutError:
                pass

    async def close(self):
        if self.client:
            await self.client.disconnect()
