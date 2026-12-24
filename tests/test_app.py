import json
import sqlite3
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import reader as reader_module
from app import sharing
from app.config import Config
from app.db import Database
from app.main import create_app, linkify
from app.reader import ChannelError, channel_name, parse_page

PASSWORD = "correct horse"
TOKEN = "123456789:" + "A" * 35


def post_html(name, number, body, extra=""):
    return f"""<div class="tgme_widget_message_wrap js-widget_message_wrap">
      <div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="{name}/{number}">
      <a class="tgme_widget_message_reply"><div class="tgme_widget_message_text js-message_reply_text">quoted</div></a>
      {extra}<div class="tgme_widget_message_text js-message_text" dir="auto">{body}</div>
      <div class="tgme_widget_message_footer"><a class="tgme_widget_message_date" href="https://t.me/{name}/{number}">
      <time datetime="2026-01-01T{number // 60 % 24:02d}:{number % 60:02d}:00+00:00" class="time">x</time></a></div></div></div>"""


def page_html(title, posts):
    return (f'<div class="tgme_channel_info_header_title"><span dir="auto">{title}</span></div>'
            + "".join(posts))


class FakeTelegram:
    """Stands in for t.me, 20 posts a page."""

    def __init__(self):
        self.posts = {"News": {i: f"news {i}" for i in range(1, 101)},
                      "Tips": {1: "<b>100%</b> &lt;script&gt;<br/>see https://example.com/a."}}
        self.sent, self.updates, self.reply, self.protected = [], [], None, False
        self.html = {}
        self.fail_on, self.limited, self.requests = None, False, []

    def bot(self, request):
        _, token, method = request.url.path.split("/")
        params = json.loads(request.content)
        ok = lambda result: httpx.Response(200, json={"ok": True, "result": result})
        if token != "bot" + TOKEN:
            return httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})
        if method == "getMe":
            return ok({"username": "my_bot"})
        if method == "getUpdates":
            return ok(self.updates)
        if method == "getChat":
            if str(params["chat_id"]).startswith("@"):
                return ok({"type": "channel", "has_protected_content": self.protected})
            if params["chat_id"] == -200:
                return ok({"id": -200, "type": "channel", "title": "My channel", "username": "news"})
            return ok({"id": params["chat_id"], "type": "supergroup", "title": "My group"})
        if self.reply:
            reply, self.reply = self.reply, None
            return httpx.Response(reply["error_code"], json={"ok": False, **reply})
        self.sent.append((method, params))
        return ok({"message_id": 1})

    def __call__(self, request):
        if request.url.host == "api.telegram.org":
            return self.bot(request)
        assert request.url.host == "t.me"
        self.requests.append(str(request.url))
        if self.limited:
            return httpx.Response(429, headers={"Retry-After": "120"})
        if self.fail_on and self.fail_on in str(request.url):
            return httpx.Response(500)
        wanted = request.url.path.removeprefix("/s/")
        name = next((n for n in self.posts if n.lower() == wanted.lower()), None)
        if not name:
            return httpx.Response(302, headers={"Location": f"https://t.me/{wanted}"})
        before = int(request.url.params.get("before", 10**9))
        ids = sorted(i for i in self.posts[name] if i < before)[-20:]
        return httpx.Response(200, text=page_html(f"{name} channel", [
            post_html(name, i, self.posts[name][i], self.html.get(i, "")) for i in ids]))


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(reader_module, "PAUSE", 0)
    monkeypatch.setattr(sharing, "PAUSE", 0)


def start(tmp_path, fake=None, **options):
    config = Config(options.pop("password", PASSWORD), tmp_path, **options)
    app = create_app(config, httpx.MockTransport(fake or FakeTelegram()))
    client = TestClient(app)
    client.config, client.reader, client.db = config, app.state.reader, app.state.db
    return client


@pytest.fixture
def web(tmp_path):
    fake = FakeTelegram()
    with start(tmp_path, fake) as client:
        client.fake = fake
        yield client


def sign_in(web, password=PASSWORD):
    return web.post("/login", data={"password": password})


def add(web, name):
    return web.post("/channels", data={"channel": name})


def recheck(web):
    web.portal.call(web.reader.wake.set)


def wait_for(check):
    for _ in range(100):
        if check():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


@pytest.mark.parametrize("path", ["/", "/channels", "/settings"])
def test_pages_need_password(web, path):
    r = web.get(path, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_actions_need_password(web):
    assert add(web, "News").url.path == "/login"
    assert not web.db.channels() and not web.fake.requests


def test_wrong_passwords_are_limited(web):
    for _ in range(10):
        assert sign_in(web, "no").status_code == 401
    assert sign_in(web).status_code == 429


def test_add_read_search_remove(web):
    sign_in(web)
    assert "News channel" in add(web, "https://t.me/news").text
    add(web, "@tips")
    wait_for(lambda: len(web.db.posts(limit=999)) == 61)  # 3 pages of News + 1
    news, tips = (next(c["id"] for c in web.db.channels() if c["username"] == n) for n in ("News", "Tips"))

    page = web.get(f"/?channel={tips}").text
    assert "<script> " not in page and "&lt;script&gt;" in page and "quoted" not in page
    assert 'href="https://example.com/a"' in page and "https://t.me/Tips/1" in page
    page = web.get("/?q=news+100").text
    assert "news 100" in page and "news 99" not in page
    assert [p["channel_id"] for p in web.db.posts("%")] == [tips]
    assert "Older" in web.get("/").text and web.get("/?p=2").status_code == 200

    web.post(f"/channels/{news}/remove")
    assert {p["channel_id"] for p in web.db.posts(limit=999)} == {tips}
    add(web, "news")  # same channel again: no duplicate, posts still there
    assert len(web.db.channels()) == 2 and len(web.db.posts(limit=999)) == 61


def test_catches_up_without_gaps_after_a_failure(web):
    sign_in(web)
    add(web, "News")
    wait_for(lambda: len(web.db.posts(limit=999)) == 60)
    web.fake.posts["News"].update({i: f"late {i}" for i in range(101, 171)})
    web.fake.fail_on = "before=131"
    recheck(web)
    wait_for(lambda: "Trying again soon" in web.get("/channels").text)
    assert not web.db.posts("late")
    web.fake.fail_on = None
    recheck(web)
    wait_for(lambda: len(web.db.posts("late", limit=999)) == 70)
    wait_for(lambda: "Trying again soon" not in web.get("/channels").text)


def test_unreadable_channels_are_refused(web):
    sign_in(web)
    assert "no public web page" in add(web, "t.me/nothing_here").text
    assert "private channel" in add(web, "https://t.me/+AbC123").text
    assert "not a channel name" in add(web, "../evil?x").text
    assert not web.db.channels()


def test_pause_is_respected(web):
    sign_in(web)
    add(web, "News")
    wait_for(lambda: web.db.posts())
    web.fake.limited = True
    assert "3 minutes" in add(web, "Tips").text
    recheck(web)
    wait_for(lambda: "pause of 3 minutes" in web.get("/").text)
    count = len(web.fake.requests)
    recheck(web)
    time.sleep(0.3)
    assert len(web.fake.requests) == count


@pytest.mark.parametrize("value", [
    "Some_name", "@Some_name", "t.me/Some_name", "https://t.me/s/Some_name", "http://telegram.me/Some_name/12?x=1"])
def test_channel_name(value):
    assert channel_name(value) == "Some_name"


@pytest.mark.parametrize("value", ["", "abc", "https://evil.com/Some_name", "a b c d", "t.me/c/123/4"])
def test_bad_channel_name(value):
    with pytest.raises(ChannelError):
        channel_name(value)


def test_parse_media_links_and_service_messages():
    photo = '<a class="tgme_widget_message_photo_wrap" href="x"></a>'
    joined = post_html("abcd", 3, "Channel created").replace("js-widget_message\"", "js-widget_message service_message\"")
    posts = parse_page(page_html("T", [
        post_html("abcd", 1, '<a href="https://a.b/c">here</a> <a href="?q=%23tag">#tag</a> '
                             '<i class="emoji"><b>😀</b></i> <a href="https://t.me/x_y_z">@x_y_z</a>', photo),
        post_html("abcd", 2, ""), joined]), "abcd").posts
    assert [(p["message_id"], p["text"], p["media"]) for p in posts] == [
        (1, "here (https://a.b/c) #tag 😀 @x_y_z", "Photo"), (2, "", "Open in Telegram to view")]


def test_upgrade_erases_login_and_keeps_public_channels(tmp_path):
    (tmp_path / "telegram.session").write_text("old login")
    (tmp_path / "settings.json").write_text(json.dumps({"api_id": 1, "api_hash": "secret"}))
    Database(tmp_path / "bot.db").close()
    with sqlite3.connect(tmp_path / "bot.db") as old:
        old.execute("INSERT INTO channels (id, access_hash, title, username, last_message_id) VALUES (555, 9, 'News', 'News', 98)")
        old.execute("INSERT INTO channels (id, access_hash, title) VALUES (556, 9, 'Secret club')")
    old.close()
    with start(tmp_path) as web:
        sign_in(web)
        wait_for(lambda: len(web.db.posts(limit=999)) == 2)
        wait_for(lambda: "private channel or group" in web.get("/channels").text)
        assert web.get("/telegram").status_code == 404
    assert not (tmp_path / "telegram.session").exists()
    assert "secret" not in (tmp_path / "settings.json").read_text()


def test_temporary_password(tmp_path):
    with start(tmp_path, temporary_password=True) as web:
        sign_in(web)
        old_cookies = dict(web.cookies)
        assert web.get("/channels").url.path == "/settings"

        def change(current, new, repeat=None):
            return web.post("/settings/password", data={"current": current, "new": new, "repeat": repeat or new})
        assert change("wrong", "my own password").status_code == 401
        assert change(PASSWORD, "short").status_code == 400
        assert change(PASSWORD, "my own password", "other password").status_code == 400
        assert change(PASSWORD, PASSWORD).status_code == 400
        assert "Password changed" in change(PASSWORD, "my own password").text
        assert web.get("/").url.path == "/"
        web.cookies.clear()
        web.cookies.update(old_cookies)
        assert web.get("/").url.path == "/login"  # other browsers are signed out
    assert "my own password" not in (tmp_path / "settings.json").read_text()

    with start(tmp_path) as web:  # survives a restart
        assert sign_in(web).status_code == 401
        assert sign_in(web, "my own password").url.path == "/"
    with start(tmp_path, password="a new hosting password") as web:  # forgotten: reset from hosting
        assert sign_in(web, "my own password").status_code == 401
        assert sign_in(web, "a new hosting password").status_code == 200


def connect_group(web):
    sign_in(web)
    add(web, "News")
    wait_for(lambda: len(web.db.posts(limit=999)) == 60)
    assert "does not accept" in web.post("/group/connect", data={"token": TOKEN[:-1] + "B"}).text
    assert "@my_bot" in web.post("/group/connect", data={"token": TOKEN}).text
    assert "Nothing found" in web.post("/group/find").text
    web.fake.updates = [{"my_chat_member": {"chat": {"id": -100, "type": "supergroup", "title": "My group"}}},
                        {"message": {"chat": {"id": 5, "type": "private"}}}]
    assert 'value="-100"' in web.post("/group/find").text
    web.post("/group/choose", data={"chat_id": "-100"})
    page = web.post("/group/channels", data={"channel": str(web.db.channels()[0]["id"])}).text
    assert "Saved" in page and "checked" in page and TOKEN not in page


def test_copies_only_new_posts_without_links_or_names(web, caplog):
    connect_group(web)
    recheck(web)
    time.sleep(0.3)
    assert web.fake.sent == []  # nothing old
    news, single = web.fake.posts["News"], '<a class="tgme_widget_message_photo_wrap" href="https://t.me/News/{0}{1}"></a>'
    news.update({101: 'Goal! <a href="https://a.b/c">Watch here</a><br/>Join t.me/News<br/>@News', 102: "@only_name",
                 103: "Photo by @someone", 104: "Album www.site.com", 110: "@News"})
    web.fake.html = {103: single.format(103, ""), 104: single.format(104, "?single") + single.format(105, "?single"),
                     110: single.format(110, "")}
    recheck(web)
    wait_for(lambda: web.db.channels()[0]["shared_up_to"] == 110)
    sent = [(m, {k: v for k, v in p.items() if k not in ("chat_id", "link_preview_options")}) for m, p in web.fake.sent]
    assert sent == [
        ("sendMessage", {"text": "Goal! Watch here\nJoin"}),
        ("copyMessage", {"from_chat_id": "@News", "message_id": 103, "caption": "Photo by"}),
        ("copyMessages", {"from_chat_id": "@News", "message_ids": [104, 105], "remove_caption": True}),
        ("sendMessage", {"text": "Album"}),
        ("copyMessage", {"from_chat_id": "@News", "message_id": 110, "caption": ""}),
    ]
    assert all(p["chat_id"] == -100 for _, p in web.fake.sent)
    assert TOKEN not in caplog.text


def test_removed_bot_stops_and_resumes_without_loss(web):
    connect_group(web)
    web.fake.posts["News"].update({101: "one", 102: "two"})
    web.fake.reply = {"error_code": 403, "description": "Forbidden: bot was kicked"}
    recheck(web)
    wait_for(lambda: "cannot post there" in web.get("/group").text)
    assert web.fake.sent == []
    recheck(web)
    wait_for(lambda: [p["text"] for _, p in web.fake.sent] == ["one", "two"])
    wait_for(lambda: "cannot post" not in web.get("/group").text)


def test_waits_when_told_to(web):
    connect_group(web)
    web.fake.posts["News"][101] = "one"
    web.fake.reply = {"error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 1}}
    recheck(web)
    wait_for(lambda: [p["text"] for _, p in web.fake.sent] == ["one"])


def test_respects_channels_that_forbid_copying(web):
    connect_group(web)
    web.fake.protected = True
    web.fake.posts["News"][101] = "one"
    recheck(web)
    wait_for(lambda: "does not allow copying" in web.get("/group").text)
    assert web.fake.sent == [] and not web.db.channels()[0]["shared"]
    assert "does not allow its posts" in web.post("/group/channels", data={"channel": str(web.db.channels()[0]["id"])}).text


def test_channels_can_be_found_and_used(web):
    connect_group(web)
    web.post("/group/change")
    assert web.config.bot == {"token": TOKEN, "username": "my_bot"}
    channel = {"id": -200, "type": "channel", "title": "My channel"}
    left = {"id": -300, "type": "channel", "title": "Old channel"}
    web.fake.updates += [{"my_chat_member": {"chat": channel, "new_chat_member": {"status": "administrator"}}},
                         {"channel_post": {"chat": channel}}, {"channel_post": {"chat": left}},
                         {"my_chat_member": {"chat": left, "new_chat_member": {"status": "left"}}}]
    page = web.post("/group/find").text
    assert page.count("My channel") == 1 and "My group" in page and "Old channel" not in page
    assert "My channel" in web.post("/group/choose", data={"chat_id": "-200"}).text
    web.post("/group/test")
    assert web.fake.sent[-1][1]["chat_id"] == -200
    # That channel is also the followed one: copying it into itself is refused.
    web.fake.sent.clear()
    web.fake.posts["News"][101] = "one"
    recheck(web)
    wait_for(lambda: "cannot be copied there" in web.get("/group").text)
    assert not web.db.channels()[0]["shared"] and web.fake.sent == []
    assert "cannot be copied there" in web.post("/group/channels", data={"channel": str(web.db.channels()[0]["id"])}).text


def test_disconnect_forgets_the_token(web):
    connect_group(web)
    web.post("/group/disconnect")
    assert not web.db.channels()[0]["shared"]
    assert TOKEN not in (web.config.data_dir / "settings.json").read_text()


@pytest.mark.parametrize("text, expected", [
    ("ዜና @tikvahethsport", "ዜና"), ("ሊንክt.me/abc ይመልከቱ", "ሊንክ ይመልከቱ"),
    ("Mail me@site.com now", "Mail now"), ("Read (https://a.b/c_(d)) more", "Read more"),
    ("Arsenal 2.1 Chelsea. Next 3.5", "Arsenal 2.1 Chelsea. Next 3.5"), ("Goal.He scored", "Goal.He scored"),
    ("#sport 10:30", "#sport 10:30"), ("https://t.me/+AbC", ""), ("bit.ly/x", ""), ("Visit Example.COM!", "Visit !"),
    ("a\n\n@x\n\nb", "a\n\nb"), ("tg://resolve?domain=x", "")])
def test_clean(text, expected):
    assert sharing.clean(text) == expected


def test_linkify():
    assert str(linkify('see https://a.b/?x=1&y=2, "ok"')) == (
        'see <a href="https://a.b/?x=1&amp;y=2" target="_blank" rel="noopener noreferrer">'
        "https://a.b/?x=1&amp;y=2</a>, &#34;ok&#34;")
