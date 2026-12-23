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

    def close(self):
        self.conn.close()

    def channels(self, active_only=False):
        where = "WHERE active = 1" if active_only else ""
        return self.conn.execute(
            f"SELECT * FROM channels {where} ORDER BY title COLLATE NOCASE"
        ).fetchall()

    def select_channels(self, selected: list[dict]):
        """Follow exactly these channels. Posts of dropped channels are kept."""
        with self.conn:
            self.conn.execute("UPDATE channels SET active = 0")
            self.conn.executemany(
                """INSERT INTO channels (id, access_hash, title, username)
                   VALUES (:id, :access_hash, :title, :username)
                   ON CONFLICT (id) DO UPDATE SET access_hash = excluded.access_hash,
                     title = excluded.title, username = excluded.username,
                     active = 1, error = NULL""",
                selected,
            )

    def save_posts(self, channel_id: int, posts: list[dict], last_message_id: int):
        with self.conn:
            self.conn.executemany(
                """INSERT OR IGNORE INTO posts
                   VALUES (:channel_id, :message_id, :posted_at, :text, :media)""",
                [{"channel_id": channel_id, **p} for p in posts],
            )
            self.conn.execute(
                """UPDATE channels SET error = NULL,
                   last_message_id = MAX(last_message_id, ?) WHERE id = ?""",
                (last_message_id, channel_id),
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
