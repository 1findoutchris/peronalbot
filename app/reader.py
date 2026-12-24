"""Reads public Telegram channels from their web pages, without any Telegram account."""
import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
from bs4 import BeautifulSoup, NavigableString

from .config import Config
from .db import Database
from .sharing import Sharer

log = logging.getLogger("reader")
FIRST_PAGES = 3  # a new channel: about its latest 50 posts
CATCH_UP_PAGES = 15
PAUSE = 1.5  # seconds between requests
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
MEDIA = {
    "tgme_widget_message_photo_wrap": "Photo",
    "tgme_widget_message_video_player": "Video",
    "tgme_widget_message_roundvideo_player": "Video",
    "tgme_widget_message_voice_player": "Voice",
    "tgme_widget_message_document_wrap": "File",
    "tgme_widget_message_sticker_wrap": "Sticker",
    "tgme_widget_message_poll": "Poll",
}


class ChannelError(Exception):
    """A problem with one channel that is safe to show to the user."""


class SlowDown(Exception):
    def __init__(self, seconds: int):
        self.seconds = seconds


@dataclass
class Page:
    name: str
    title: str
    posts: list[dict]


def channel_name(value: str) -> str:
    """Accepts name, @name, t.me/name or t.me/s/name, with or without https."""
    value = value.strip()
    link = re.fullmatch(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(.+)", value, re.I)
    name = link[1] if link else value
    if name.startswith(("+", "joinchat/", "c/")):
        raise ChannelError("That is a private channel. Only public ones, such as t.me/name, can be read.")
    name = re.split(r"[/?#]", name.removeprefix("s/").removeprefix("@"))[0]
    if not NAME.fullmatch(name):
        raise ChannelError("That is not a channel name. Enter something like t.me/name.")
    return name


def message_text(node) -> str:
    out = []
    for child in node.children:
        if isinstance(child, NavigableString):
            out.append(str(child))
        elif child.name == "br":
            out.append("\n")
        else:
            text = message_text(child)
            href = child.get("href", "") if child.name == "a" else ""
            # Keep the address of links hidden behind words.
            if href.startswith(("http://", "https://")) and "://" not in text and not text.startswith("@") \
                    and text.strip("/") not in href:
                text = f"{text} ({href})"
            out.append(text)
    return "".join(out)


def parse_page(html: str, name: str) -> Page:
    soup = BeautifulSoup(html, "html.parser")
    header = soup.select_one(".tgme_channel_info_header_title")
    posts = []
    for post in soup.select(".tgme_widget_message[data-post]"):
        owner, _, number = post["data-post"].partition("/")
        date = post.select_one(".tgme_widget_message_date time[datetime]")
        if "service_message" in post.get("class", []) or not number.isdigit() or not date:
            continue
        name = owner
        # Not the quoted text of a reply, which has another js- class.
        body = post.select_one(".js-message_text")
        media = next((label for css, label in MEDIA.items() if post.select_one("." + css)), None)
        text = message_text(body).strip() if body else ""
        album = sorted({int(m[1]) for a in post.select("a[href]")
                        if (m := re.search(rf"/{re.escape(owner)}/(\d+)\?single", a["href"], re.I))})
        posts.append({
            "message_id": int(number),
            "posted_at": datetime.fromisoformat(date["datetime"]).astimezone(timezone.utc).isoformat(),
            "text": text,
            "media": media or (None if text else "Open in Telegram to view"),
            "album": ",".join(map(str, album)) if len(album) > 1 else None,
        })
    if not header and not posts:
        raise ChannelError("This channel has no public web page. It may be private, a group, or misspelled.")
    return Page(name, header.get_text(strip=True) if header else name, posts)


class Reader:
    def __init__(self, config: Config, db: Database, sharer: Sharer, transport=None):
        self.config, self.db, self.sharer = config, db, sharer
        self.http = httpx.AsyncClient(
            base_url="https://t.me", transport=transport, timeout=20,
            headers={"User-Agent": "Mozilla/5.0 (compatible; channel-reader/1.0)", "Accept-Language": "en"},
        )
        self.last_check: str | None = None
        self.status = ""
        self.wake = asyncio.Event()

    async def fetch(self, name: str, before: int | None = None) -> Page:
        response = await self.http.get(f"/s/{name}", params={"before": before} if before else None)
        if response.status_code == 429:
            wait = response.headers.get("Retry-After", "")
            raise SlowDown(min(int(wait), 3600) if wait.isdigit() else 600)
        if response.is_redirect or response.status_code == 404:  # sent to the "open in app" page
            raise ChannelError("This channel has no public web page. It may be private, a group, or misspelled.")
        response.raise_for_status()
        return parse_page(response.text, name)

    async def add(self, value: str):
        try:
            page = await self.fetch(channel_name(value))
        except SlowDown as exc:
            raise ChannelError(f"Telegram asks for a pause. Try again in {exc.seconds // 60 + 1} minutes.") from exc
        except httpx.HTTPError as exc:
            log.warning("Adding a channel failed: %s", type(exc).__name__)
            raise ChannelError("Could not reach Telegram. Try again soon.") from exc
        self.db.add_channel(page.name, page.title)
        self.wake.set()

    async def check_channel(self, channel) -> int:
        if not channel["username"]:  # saved by the version that logged in
            raise ChannelError("This is a private channel or group, so it has no public web page.")
        last = channel["last_message_id"]
        found, before, title = {}, None, channel["title"]
        for number in range(CATCH_UP_PAGES if last else FIRST_PAGES):
            if number:
                await asyncio.sleep(PAUSE)
            page = await self.fetch(channel["username"], before)
            if before is None:
                title = page.title
            ids = [p["message_id"] for p in page.posts]
            found.update((p["message_id"], p) for p in page.posts if p["message_id"] > last)
            if not ids or min(ids) <= last + 1 or min(ids) == before:
                break
            before = min(ids)
        # Saved together, so a failure half-way leaves no gap.
        self.db.save_posts(channel["id"], list(found.values()), max(found, default=last), title)
        return len(found)

    async def check_all(self) -> int:
        """Check every channel once. Returns seconds Telegram asked us to wait."""
        for channel in self.db.channels(active_only=True):
            try:
                count = await self.check_channel(channel)
                log.info("Channel %s: %d new posts", channel["id"], count)
            except SlowDown as exc:
                self.status = f"Telegram asked for a pause of {exc.seconds // 60 + 1} minutes."
                return exc.seconds
            except ChannelError as exc:
                self.db.set_error(channel["id"], str(exc))
                log.warning("Channel %s has no public page", channel["id"])
            except Exception as exc:
                self.db.set_error(channel["id"], "Could not read it just now. Trying again soon.")
                log.warning("Channel %s failed: %s", channel["id"], type(exc).__name__)
            if wait := await self.sharer.share_new(channel["id"]):
                log.info("Telegram asked the bot to wait %d seconds", wait)
                return wait
            await asyncio.sleep(PAUSE)
        self.status = ""
        self.last_check = datetime.now(timezone.utc).isoformat()
        return 0

    async def run(self):
        while True:
            self.wake.clear()
            pause = 0
            try:
                pause = await self.check_all()
            except Exception:
                log.exception("Check failed")
            if pause:
                await asyncio.sleep(pause)
                continue
            try:
                await asyncio.wait_for(self.wake.wait(), self.config.poll_seconds)
            except TimeoutError:
                pass

    async def close(self):
        await self.http.aclose()
