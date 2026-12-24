"""Copies new posts to the owner's group or channel through their own bot, without links or @names."""
import asyncio
import logging
import re

import httpx

from .config import Config
from .db import Database

log = logging.getLogger("sharing")
PAUSE = 3.5  # Telegram allows about 20 messages a minute in a group
KINDS = {"group": "Group", "supergroup": "Group", "channel": "Channel"}
TOKEN = re.compile(r"\d{6,14}:[A-Za-z0-9_-]{30,60}")
CAPTION_LIMIT, TEXT_LIMIT = 1024, 4096

_TLD = ("com|net|org|info|biz|io|me|tv|co|app|dev|xyz|site|online|shop|store|club|live|news|link|top|vip|pro|bet|"
        "win|fun|gg|ly|et|uk|us|eu|ru|de|fr|in|ke|ng|za|ae|tr|cc|to|ai|edu|gov")
_START = r"(?<![A-Za-z0-9@._-])"  # not \b: letters of other scripts may touch a link
REMOVE = re.compile("|".join([
    r"[ \t]*\((?:https?|tg)://\S+\)",  # address the reader adds after a hidden link
    r"(?:https?|tg|ftp)://\S+",
    _START + r"www\.\S+",
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+",
    _START + r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}/\S*",
    _START + rf"(?:[A-Za-z0-9-]+\.)+(?:{_TLD})(?![A-Za-z0-9_-])",
    r"@[A-Za-z0-9_]+",
]), re.I)


def clean(text: str) -> str:
    """Remove links, email addresses and @names, and lines that held nothing else."""
    lines = []
    for line in text.split("\n"):
        kept = REMOVE.sub("", line)
        if kept != line:
            kept = re.sub(r"\(\s*\)|\[\s*\]", "", kept)
            kept = re.sub(r"[ \t]{2,}", " ", kept).strip(" \t|-–—•")
            if not re.search(r"\w", kept):
                continue
        lines.append(kept)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


class ShareError(Exception):
    """A problem that is safe to show to the user."""


class ApiError(Exception):
    def __init__(self, code: int, text: str, parameters: dict):
        self.code, self.text, self.parameters = code, text.lower(), parameters


class Sharer:
    def __init__(self, config: Config, db: Database, transport=None):
        self.config, self.db = config, db
        # The address of every request holds the token: keep it out of the logs.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self.http = httpx.AsyncClient(base_url="https://api.telegram.org", transport=transport, timeout=60)
        self.error = ""

    async def call(self, method: str, token: str | None = None, **params):
        try:
            response = await self.http.post(f"/bot{token or self.config.bot['token']}/{method}", json=params)
            data = response.json()
        except (httpx.HTTPError, ValueError):
            raise ShareError("Could not reach Telegram. Trying again soon.") from None
        if data.get("ok"):
            return data["result"]
        raise ApiError(data.get("error_code", 0), data.get("description", ""), data.get("parameters") or {})

    # --- setup ---

    async def connect(self, token: str):
        token = token.strip()
        if not TOKEN.fullmatch(token):
            raise ShareError("That is not a bot token. Copy the whole token from BotFather.")
        try:
            me = await self.call("getMe", token)
        except ApiError:
            raise ShareError("Telegram does not accept that token. Copy it again from BotFather.") from None
        self.config.save_bot({"token": token, "username": me["username"]})
        self.error = ""

    async def find_chats(self) -> list[dict]:
        try:
            updates = await self.call("getUpdates", allowed_updates=["message", "channel_post", "my_chat_member"])
        except ApiError as exc:
            if exc.code == 409:
                raise ShareError("Another program is already using this bot. Make a new bot in BotFather "
                                 "for this dashboard.") from None
            raise ShareError("Telegram refused that. Check that the bot still exists.") from None
        chats = {}
        for update in updates:
            event = update.get("message") or update.get("channel_post") or update.get("my_chat_member") or {}
            chat = event.get("chat", {})
            if chat.get("type") not in KINDS:
                continue
            chats[chat["id"]] = {"id": chat["id"], "title": chat.get("title", "No name"), "kind": KINDS[chat["type"]]}
            if event.get("new_chat_member", {}).get("status") in ("left", "kicked"):  # removed since
                del chats[chat["id"]]
        return sorted(chats.values(), key=lambda c: (c["kind"], c["title"].casefold()))

    async def choose_chat(self, chat_id: int):
        try:
            chat = await self.call("getChat", chat_id=chat_id)
        except ApiError:
            raise ShareError("The bot is not in that group or channel. Add it, then search again.") from None
        if chat.get("type") not in KINDS:
            raise ShareError("That is not a group or channel.")
        self.config.save_bot({**self.config.bot, "group": chat["id"], "title": chat.get("title", "No name"),
                              "kind": KINDS[chat["type"]], "chat_username": chat.get("username", "")})
        self.error = ""

    async def send_test(self):
        try:
            await self.call("sendMessage", chat_id=self.config.bot["group"], text="Test: this bot can post here.")
        except ApiError as exc:
            raise ShareError(self.group_problem(exc) or "Telegram refused the test message.") from None
        self.error = ""

    def is_target(self, channel) -> bool:
        """Copying a channel into itself would never end."""
        return channel["username"].lower() == self.config.bot.get("chat_username", "").lower()

    async def refuses_copies(self, username: str) -> bool:
        """True when the channel's owner has turned off copying."""
        try:
            return bool((await self.call("getChat", chat_id=f"@{username}")).get("has_protected_content"))
        except ApiError:
            raise ShareError(f"The bot cannot see @{username}.") from None

    # --- copying ---

    def group_problem(self, exc: ApiError) -> str | None:
        if exc.code == 401:
            return "The bot token no longer works. Connect the bot again."
        if exc.code == 403 or "chat not found" in exc.text or "rights" in exc.text:
            return ("The bot cannot post there. In a channel it must be an admin that can post messages; "
                    "in a group it must be a member that can send messages.")
        return None

    async def post(self, channel, post):
        """Send one post. Posts whose text cannot be cleaned are left out."""
        group, source = self.config.bot["group"], f"@{channel['username']}"
        text, media = clean(post["text"]), post["media"]
        if media in ("Poll", "Open in Telegram to view"):
            return
        if media:
            try:
                if post["album"]:
                    ids = [int(i) for i in post["album"].split(",")]
                    await self.call("copyMessages", chat_id=group, from_chat_id=source,
                                    message_ids=ids, remove_caption=True)
                else:
                    caption = text if len(text) <= CAPTION_LIMIT else ""
                    # An empty caption replaces the original, which may hold links.
                    await self.call("copyMessage", chat_id=group, from_chat_id=source,
                                    message_id=post["message_id"], caption=caption)
                    if caption:
                        text = ""
            except ApiError as exc:
                if exc.code != 400 or self.group_problem(exc) or exc.parameters:
                    raise
                log.warning("Media of post %s could not be copied", post["message_id"])
        if text:
            await self.call("sendMessage", chat_id=group, text=text[:TEXT_LIMIT],
                            link_preview_options={"is_disabled": True})

    async def share_new(self, channel_id: int) -> int:
        """Send unsent posts of a channel, oldest first. Returns seconds to wait if Telegram says so."""
        channel = self.db.channel(channel_id)
        if not channel["shared"] or not self.config.bot.get("group"):
            return 0
        if self.is_target(channel):
            self.db.set_shared(channel_id, False)
            self.error = f"{channel['title']} is where the bot posts, so it cannot be copied there."
            return 0
        if channel["shared_up_to"] is None:  # just turned on, before its first check
            self.db.mark_shared(channel_id, channel["last_message_id"])
            return 0
        posts = self.db.unshared_posts(channel_id, channel["shared_up_to"])
        try:
            if posts and await self.refuses_copies(channel["username"]):
                self.db.set_shared(channel_id, False)
                self.error = f"{channel['title']} does not allow copying, so it was turned off."
                return 0
            for post in posts:
                try:
                    await self.post(channel, post)
                except ApiError as exc:
                    if exc.parameters.get("retry_after"):
                        return int(exc.parameters["retry_after"])
                    if new_id := exc.parameters.get("migrate_to_chat_id"):
                        self.config.save_bot({**self.config.bot, "group": new_id})
                        return 5
                    if problem := self.group_problem(exc):
                        raise ShareError(problem) from None
                    if exc.code >= 500:
                        raise ShareError("Telegram has a problem. Trying again soon.") from None
                    log.warning("Post %s was refused and skipped", post["message_id"])
                self.db.mark_shared(channel_id, post["message_id"])
                await asyncio.sleep(PAUSE)
            if posts:
                self.error = ""
                log.info("Channel %s: %d posts sent to the group", channel_id, len(posts))
        except ShareError as exc:
            self.error = str(exc)
            log.warning("Copying stopped: %s", exc)
        return 0

    async def close(self):
        await self.http.aclose()
