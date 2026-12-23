import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient
from telethon import errors
from telethon.tl.types import auth

from app.config import Config
from app.main import create_app, linkify

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class FakeClient:
    """Stands in for Telegram: two channels, a login code and a two-step password."""

    def __init__(self):
        self.connected = self.authorized = False
        self.flood = self.no_more_codes = self.expired = False
        self.code_type = None
        self.scan, self.needs_password, self.updates = None, False, None
        self.messages = {
            1: [self.msg(i, f"news {i}") for i in range(1, 61)],
            2: [self.msg(1, "<script>alert(1)</script> 100% https://example.com/a.")],
        }

    @staticmethod
    def msg(i, text):
        return NS(id=i, message=text, date=START + timedelta(minutes=i))

    def is_connected(self): return self.connected
    async def connect(self): self.connected = True
    async def disconnect(self): self.connected = False
    async def get_me(self): return NS(id=7) if self.authorized else None

    async def send_code_request(self, phone):
        if self.no_more_codes:
            raise errors.SendCodeUnavailableError(None)
        return NS(phone_code_hash="h", type=self.code_type)

    async def sign_in(self, phone=None, code=None, *, password=None, phone_code_hash=None):
        if password is None:
            assert phone_code_hash == "h"
            if self.expired:
                raise errors.PhoneCodeExpiredError(None)
            if code != "12345":
                raise errors.PhoneCodeInvalidError(None)
            raise errors.SessionPasswordNeededError(None)
        if password != "two step":
            raise errors.PasswordHashInvalidError(None)
        self.authorized = True

    async def qr_login(self):
        assert self.updates  # Telegram reports the scan as an update
        self.scan = asyncio.Event()
        return FakeQR(self)

    async def log_out(self): self.authorized = False

    async def iter_dialogs(self):
        if not self.authorized:
            raise errors.SessionRevokedError(None)
        for i, name in ((1, "News"), (2, "Tips")):
            yield NS(is_channel=True, is_group=False, name=name,
                     entity=NS(id=i, access_hash=9, username="news" if i == 1 else None))
        yield NS(is_channel=False, is_group=False, name="Private friend", entity=None)

    async def iter_messages(self, peer, min_id=0, reverse=False, limit=None):
        if self.flood:
            raise errors.FloodWaitError(None, 30)
        found = [m for m in self.messages[peer.channel_id] if m.id > min_id]
        for m in (found if reverse else found[::-1])[:limit]:
            yield m


class FakeQR:
    def __init__(self, client):
        self.client, self.count = client, 1

    @property
    def url(self): return f"tg://login?token={self.count}"

    @property
    def expires(self): return datetime.now(timezone.utc)

    async def recreate(self): self.count += 1

    async def wait(self, timeout):
        await asyncio.wait_for(self.client.scan.wait(), 0.3)
        if self.client.needs_password:
            raise errors.SessionPasswordNeededError(None)
        self.client.authorized = True


def factory_for(fake):
    def make(_config, receive_updates=False):
        fake.updates = receive_updates
        return fake
    return make


@pytest.fixture
def web(tmp_path):
    fake = FakeClient()
    app = create_app(Config(1, "hash", "correct horse", tmp_path), factory_for(fake))
    with TestClient(app) as client:
        client.fake, client.reader, client.db = fake, app.state.reader, app.state.db
        yield client


def connect(web):
    web.post("/login", data={"password": "correct horse"})
    web.post("/telegram/phone", data={"value": "+1 555"})
    web.post("/telegram/code", data={"value": "12345"})
    return web.post("/telegram/password", data={"value": "two step"})


def wait_for(check):
    for _ in range(60):
        if check():
            return
        time.sleep(0.1)
    raise AssertionError("timed out")


@pytest.mark.parametrize("path", ["/", "/channels", "/telegram"])
def test_pages_need_password(web, path):
    r = web.get(path, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_actions_need_password(web):
    r = web.post("/telegram/phone", data={"value": "+1555"}, follow_redirects=False)
    assert r.headers["location"] == "/login" and web.reader.step == "phone"


def test_wrong_passwords_are_limited(web):
    for _ in range(10):
        assert web.post("/login", data={"password": "no"}).status_code == 401
    assert web.post("/login", data={"password": "correct horse"}).status_code == 429


def test_telegram_login_errors_and_success(web):
    web.post("/login", data={"password": "correct horse"})
    web.post("/telegram/phone", data={"value": "+1 555"})
    assert "code is not correct" in web.post("/telegram/code", data={"value": "1"}).text
    web.post("/telegram/code", data={"value": "12345"})
    assert "password is not correct" in web.post("/telegram/password", data={"value": "x"}).text
    r = web.post("/telegram/password", data={"value": "two step"})
    assert r.url.path == "/channels" and "News" in r.text and "Private friend" not in r.text


def test_first_code_still_works_when_no_new_one_is_sent(web):
    web.post("/login", data={"password": "correct horse"})
    web.fake.code_type = auth.SentCodeTypeApp(5)
    assert "not by SMS" in web.post("/telegram/phone", data={"value": "+1 555"}).text
    web.post("/telegram/restart")
    web.fake.no_more_codes = True
    assert "Try again later" in web.post("/telegram/phone", data={"value": "+1 999"}).text
    r = web.post("/telegram/phone", data={"value": "+1 555"})
    assert "will not send another code" in r.text and "Login code" in r.text
    assert "two-step" in web.post("/telegram/code", data={"value": "12345"}).text


@pytest.mark.parametrize("two_step", [False, True])
def test_qr_login(web, two_step):
    assert web.get("/telegram/qr").url.path == "/login"
    web.post("/login", data={"password": "correct horse"})
    web.fake.needs_password = two_step
    assert "Link Desktop Device" in web.post("/telegram/qr").text
    first = web.get("/telegram/qr").json()
    assert first["step"] == "qr" and first["svg"].startswith("<svg")
    wait_for(lambda: web.get("/telegram/qr").json()["svg"] not in ("", first["svg"]))  # renewed
    web.portal.call(web.fake.scan.set)
    if two_step:
        wait_for(lambda: web.get("/telegram/qr").json() == {"step": "password", "svg": ""})
        web.post("/telegram/password", data={"value": "two step"})
    wait_for(lambda: web.get("/telegram/qr").json()["step"] == "done")
    assert "News" in web.get("/channels").text
    assert web.fake.updates is False  # back to the quiet client


def test_qr_can_be_cancelled_or_run_out(web, monkeypatch):
    web.post("/login", data={"password": "correct horse"})
    web.post("/telegram/qr")
    task = web.reader.qr_task
    assert "Phone number" in web.post("/telegram/restart").text
    wait_for(task.done)
    monkeypatch.setattr("app.reader.QR_ROUNDS", 1)
    web.post("/telegram/qr")
    wait_for(lambda: "not scanned in time" in web.get("/telegram").text)


def test_expired_code_goes_back_to_phone(web):
    web.post("/login", data={"password": "correct horse"})
    web.post("/telegram/phone", data={"value": "+1 555"})
    web.fake.expired = True
    r = web.post("/telegram/code", data={"value": "12345"})
    assert "expired" in r.text and "Phone number" in r.text and web.reader.client is None


def test_choose_read_search_and_catch_up(web):
    connect(web)
    web.post("/channels", data={"channel": ["1", "2"]})
    wait_for(lambda: len(web.db.posts(limit=999)) == 51)  # latest 50 of News + 1

    tips = web.get("/?channel=2").text
    assert "<script>alert" not in tips and "&lt;script&gt;" in tips
    assert "https://t.me/c/2/1" in tips
    assert "news 60" in web.get("/?q=news+60").text
    assert "news 59" not in web.get("/?q=news+60").text
    assert [p["channel_id"] for p in web.db.posts("%")] == [2]
    assert "Older" in web.get("/").text and web.get("/?p=2").status_code == 200

    web.fake.messages[1] += [web.fake.msg(i, f"late {i}") for i in range(61, 311)]
    web.portal.call(web.reader.wake.set)
    wait_for(lambda: len(web.db.posts("late", limit=999)) == 200)
    time.sleep(2.5)  # let that check finish
    web.portal.call(web.reader.wake.set)
    wait_for(lambda: len(web.db.posts("late", limit=999)) == 250)

    web.post("/channels", data={"channel": ["2"]})
    assert {p["channel_id"] for p in web.db.posts(limit=999)} == {2}


@pytest.mark.parametrize("noticed_by", ["page", "save", "check"])
def test_ended_login_is_explained_and_forgotten(web, tmp_path, noticed_by):
    connect(web)
    session = tmp_path / "telegram.session"
    session.write_text("old login")
    web.fake.authorized = False  # removed under Settings, Devices
    if noticed_by == "page":
        assert web.get("/channels").url.path == "/telegram"
    elif noticed_by == "save":
        assert web.post("/channels", data={"channel": ["1"]}).url.path == "/telegram"
    else:
        web.portal.call(web.reader.wake.set)
        wait_for(lambda: web.reader.step == "phone")
    page = web.get("/telegram").text
    assert "Telegram ended this login" in page and "Show QR code" in page
    assert not session.exists()
    web.post("/telegram/qr")
    web.portal.call(web.fake.scan.set)
    wait_for(lambda: web.reader.step == "done")
    assert "News" in web.get("/channels").text


def test_flood_wait_is_reported(web):
    web.fake.flood = True
    connect(web)
    web.post("/channels", data={"channel": ["1"]})
    wait_for(lambda: "30 seconds" in web.get("/").text)


def test_missing_keys_show_setup_help(tmp_path):
    with TestClient(create_app(Config(None, "", "correct horse", tmp_path))) as web:
        web.post("/login", data={"password": "correct horse"})
        assert "/settings" in web.get("/telegram").text


KEYS = {"api_id": "123", "api_hash": "A" * 32}


def test_temporary_password_then_keys(tmp_path):
    fake = FakeClient()

    def start(password="temporary password"):
        config = Config(None, "", password, tmp_path, temporary_password=True)
        return TestClient(create_app(config, factory_for(fake))), config

    web, config = start()
    with web:
        web.post("/login", data={"password": "temporary password"})
        old_cookies = dict(web.cookies)
        assert web.get("/telegram").url.path == "/settings"
        web.post("/settings/keys", data=KEYS)
        assert not config.telegram_ready  # nothing works before the change

        def change(current, new, repeat=None):
            return web.post("/settings/password", data={
                "current": current, "new": new, "repeat": repeat or new})
        assert change("wrong", "my own password").status_code == 401
        assert change("temporary password", "short").status_code == 400
        assert change("temporary password", "my own password", "other password").status_code == 400
        assert change("temporary password", "temporary password").status_code == 400
        assert "Password changed" in change("temporary password", "my own password").text
        assert web.get("/").url.path == "/"

        web.cookies.clear()
        web.cookies.update(old_cookies)
        assert web.get("/").url.path == "/login"  # other browsers are signed out
        web.cookies.clear()
        assert web.post("/login", data={"password": "temporary password"}).status_code == 401
        web.post("/login", data={"password": "my own password"})
        assert web.post("/settings/keys", data={**KEYS, "api_id": "x"}).status_code == 400
        assert web.post("/settings/keys", data=KEYS).url.path == "/telegram"
        assert (config.api_id, config.api_hash) == (123, "a" * 32)
        assert "a" * 32 not in web.get("/settings").text

    web, config = start()  # restart: both survive
    with web:
        assert config.telegram_ready
        assert web.post("/login", data={"password": "my own password"}).url.path == "/"
    assert "my own password" not in (tmp_path / "settings.json").read_text()

    web, _ = start("a new hosting password")  # forgotten password: reset from hosting
    with web:
        assert web.post("/login", data={"password": "my own password"}).status_code == 401
        assert web.post("/login", data={"password": "a new hosting password"}).status_code == 200


def test_keys_locked_while_connected(web):
    connect(web)
    assert "Disconnect" in web.post("/settings/keys", data=KEYS).text


def test_placeholders_count_as_missing(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long enough password")
    monkeypatch.setenv("TELEGRAM_API_ID", "0")
    monkeypatch.setenv("TELEGRAM_API_HASH", "CHANGE_ME")
    assert not Config.from_env().telegram_ready


def test_linkify():
    assert str(linkify('see https://a.b/?x=1&y=2, "ok"')) == (
        'see <a href="https://a.b/?x=1&amp;y=2" target="_blank" rel="noopener noreferrer">'
        "https://a.b/?x=1&amp;y=2</a>, &#34;ok&#34;")
