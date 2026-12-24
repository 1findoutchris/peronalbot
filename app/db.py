import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY,
    access_hash INTEGER NOT NULL,
    title TEXT NOT NULL,
    username TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    last_message_id INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE TABLE IF NOT EXISTS posts (
    channel_id INTEGER NOT NULL REFERENCES channels(id),
    message_id INTEGER NOT NULL,
    posted_at TEXT NOT NULL,
    text TEXT NOT NULL,
    media TEXT,
    PRIMARY KEY (channel_id, message_id)
);
CREATE INDEX IF NOT EXISTS posts_by_date ON posts (posted_at DESC);
"""


class Database:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        for table, column in (("channels", "shared INTEGER NOT NULL DEFAULT 0"),
                              ("channels", "shared_up_to INTEGER"), ("posts", "album TEXT")):
            known = [row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")]
            if column.split()[0] not in known:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column}")

    def close(self):
        self.conn.close()

    def channels(self, active_only=False):
        where = "WHERE active = 1" if active_only else ""
        return self.conn.execute(
            f"SELECT * FROM channels {where} ORDER BY title COLLATE NOCASE"
        ).fetchall()

    def add_channel(self, username: str, title: str):
        """Follow a channel. One that was removed before keeps its posts."""
        with self.conn:
            known = self.conn.execute(
                "SELECT id FROM channels WHERE username = ? COLLATE NOCASE", (username,)
            ).fetchone()
            if known:
                self.conn.execute(
                    "UPDATE channels SET active = 1, error = NULL, title = ? WHERE id = ?",
                    (title, known["id"]),
                )
            else:  # access_hash is left over from the version that logged in
                self.conn.execute(
                    "INSERT INTO channels (access_hash, title, username) VALUES (0, ?, ?)",
                    (title, username),
                )

    def remove_channel(self, channel_id: int):
        with self.conn:
            self.conn.execute("UPDATE channels SET active = 0, shared = 0 WHERE id = ?", (channel_id,))

    def channel(self, channel_id: int):
        return self.conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()

    def set_shared(self, channel_id: int, shared: bool):
        """Turn copying on from now, or off. Unknown position (never checked) is NULL."""
        with self.conn:
            self.conn.execute(
                """UPDATE channels SET shared_up_to = CASE WHEN shared THEN shared_up_to
                   ELSE NULLIF(last_message_id, 0) END, shared = ? WHERE id = ?""",
                (shared, channel_id),
            )

    def mark_shared(self, channel_id: int, message_id: int):
        with self.conn:
            self.conn.execute(
                "UPDATE channels SET shared_up_to = ? WHERE id = ?", (message_id, channel_id)
            )

    def unshared_posts(self, channel_id: int, after: int):
        return self.conn.execute(
            "SELECT * FROM posts WHERE channel_id = ? AND message_id > ? ORDER BY message_id",
            (channel_id, after),
        ).fetchall()

    def save_posts(self, channel_id: int, posts: list[dict], last_message_id: int, title: str):
        with self.conn:
            self.conn.executemany(
                """INSERT OR IGNORE INTO posts
                   (channel_id, message_id, posted_at, text, media, album)
                   VALUES (:channel_id, :message_id, :posted_at, :text, :media, :album)""",
                [{"channel_id": channel_id, **p} for p in posts],
            )
            self.conn.execute(
                """UPDATE channels SET error = NULL, title = ?,
                   last_message_id = MAX(last_message_id, ?) WHERE id = ?""",
                (title, last_message_id, channel_id),
            )

    def set_error(self, channel_id: int, error: str):
        with self.conn:
            self.conn.execute(
                "UPDATE channels SET error = ? WHERE id = ?", (error, channel_id)
            )

    def posts(self, search="", channel_id=None, limit=50, offset=0):
        where, args = ["c.active = 1"], []
        if search:
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("p.text LIKE ? ESCAPE '\\'")
            args.append(f"%{escaped}%")
        if channel_id is not None:
            where.append("p.channel_id = ?")
            args.append(channel_id)
        return self.conn.execute(
            f"""SELECT p.*, c.title, c.username FROM posts p
                JOIN channels c ON c.id = p.channel_id
                WHERE {' AND '.join(where)}
                ORDER BY p.posted_at DESC, p.message_id DESC LIMIT ? OFFSET ?""",
            (*args, limit, offset),
        ).fetchall()
