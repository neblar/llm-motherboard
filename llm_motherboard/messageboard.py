"""Shared messageboard: channels of posts that agents and models use to talk."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from typing import Any

from llm_motherboard.components import ComponentError

CHANNEL_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
AUTHOR_PATTERN = re.compile(r"[A-Za-z0-9._:@-]+")
MAX_AUTHOR_CHARS = 64
# Identities the hub derives itself (``component:<64-char name>``) may be longer.
MAX_DERIVED_AUTHOR_CHARS = 80
MAX_CONTENT_BYTES = 16 * 1024
MAX_METADATA_BYTES = 4 * 1024
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
DEFAULT_MAX_POSTS_PER_CHANNEL = 1000


def validate_channel(channel: Any) -> str:
    if not isinstance(channel, str) or not CHANNEL_PATTERN.fullmatch(channel):
        raise ComponentError(
            400,
            "channel must be 1-64 letters, numbers, dots, underscores, or hyphens",
        )
    return channel


def validate_author(author: Any, max_length: int = MAX_AUTHOR_CHARS) -> str:
    if (
        not isinstance(author, str)
        or len(author) > max_length
        or not AUTHOR_PATTERN.fullmatch(author)
    ):
        raise ComponentError(
            400,
            f"author must be 1-{max_length} letters, numbers, or . _ : @ - "
            "characters",
        )
    return author


def _optional_int(value: Any, name: str, minimum: int = 0) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ComponentError(400, f"{name} must be an integer >= {minimum}")
    return value


class MessageBoard:
    """Thread-safe SQLite storage for messageboard channels and posts.

    Shares the history database file (own connection, WAL) or runs standalone
    with ":memory:" in tests. Readers can long-poll with ``wait_for_posts``;
    every successful ``post`` wakes them. Errors are raised as ComponentError
    with an HTTP status so the hub can relay them directly.
    """

    __COLUMNS = "id, channel, author, content, reply_to, metadata, created_at"

    def __init__(
        self,
        path: str = ":memory:",
        max_posts_per_channel: int = DEFAULT_MAX_POSTS_PER_CHANNEL,
    ) -> None:
        self.max_posts_per_channel = max_posts_per_channel
        self.__connection = sqlite3.connect(path, check_same_thread=False)
        self.__connection.row_factory = sqlite3.Row
        self.__lock = threading.Lock()
        self.__posted = threading.Condition()
        self.__closed = False
        if path != ":memory:":
            self.__connection.execute("PRAGMA journal_mode=WAL")
            self.__connection.execute("PRAGMA synchronous=NORMAL")
        with self.__connection:
            # AUTOINCREMENT keeps ids monotonic even after deletions, so
            # ``after`` cursors never see a reused id.
            self.__connection.execute("""
                CREATE TABLE IF NOT EXISTS board_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    author TEXT NOT NULL,
                    content TEXT NOT NULL,
                    reply_to INTEGER,
                    metadata TEXT,
                    created_at REAL NOT NULL
                )
                """)
            self.__connection.execute(
                "CREATE INDEX IF NOT EXISTS board_posts_channel_id "
                "ON board_posts (channel, id)"
            )

    def close(self) -> None:
        with self.__posted:
            self.__closed = True
            self.__posted.notify_all()
        with self.__lock:
            self.__connection.close()

    def channels(self) -> list[dict[str, Any]]:
        """Channels with post count and last post details, most recent first."""
        with self.__lock:
            rows = self.__connection.execute("""
                SELECT p.channel AS name, c.post_count, p.id AS last_post_id,
                       p.created_at AS last_post_at, p.author AS last_author
                FROM board_posts p
                JOIN (
                    SELECT channel, COUNT(*) AS post_count, MAX(id) AS last_id
                    FROM board_posts GROUP BY channel
                ) c ON p.id = c.last_id
                ORDER BY p.id DESC
                """).fetchall()
        return [dict(row) for row in rows]

    def post(
        self,
        channel: str,
        author: str,
        content: Any,
        reply_to: Any = None,
        metadata: Any = None,
    ) -> dict[str, Any]:
        """Add a post (creating the channel implicitly) and wake waiting readers."""
        channel = validate_channel(channel)
        author = validate_author(author, MAX_DERIVED_AUTHOR_CHARS)
        if not isinstance(content, str) or not content.strip():
            raise ComponentError(400, "content must be a non-empty string")
        if len(content.encode()) > MAX_CONTENT_BYTES:
            raise ComponentError(
                400, f"content must be at most {MAX_CONTENT_BYTES} bytes"
            )
        reply_to = _optional_int(reply_to, "reply_to", 1)
        if metadata is not None and not isinstance(metadata, dict):
            raise ComponentError(400, "metadata must be a JSON object")
        encoded = json.dumps(metadata) if metadata is not None else None
        if encoded is not None and len(encoded.encode()) > MAX_METADATA_BYTES:
            raise ComponentError(
                400, f"metadata must be at most {MAX_METADATA_BYTES} bytes as JSON"
            )
        with self.__lock, self.__connection:
            if (
                reply_to is not None
                and not self.__connection.execute(
                    "SELECT 1 FROM board_posts WHERE id = ? AND channel = ?",
                    (reply_to, channel),
                ).fetchone()
            ):
                raise ComponentError(
                    400, f"reply_to post {reply_to} does not exist in {channel}"
                )
            post_id = self.__connection.execute(
                "INSERT INTO board_posts "
                "(channel, author, content, reply_to, metadata, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (channel, author, content, reply_to, encoded, time.time()),
            ).lastrowid
            self.__connection.execute(
                "DELETE FROM board_posts WHERE channel = ? AND id NOT IN ("
                "SELECT id FROM board_posts WHERE channel = ? "
                "ORDER BY id DESC LIMIT ?)",
                (channel, channel, self.max_posts_per_channel),
            )
            row = self.__connection.execute(
                f"SELECT {self.__COLUMNS} FROM board_posts WHERE id = ?", (post_id,)
            ).fetchone()
        with self.__posted:
            self.__posted.notify_all()
        return self.__post(row)

    def get(self, channel: str, post_id: int) -> dict[str, Any]:
        with self.__lock:
            row = self.__connection.execute(
                f"SELECT {self.__COLUMNS} FROM board_posts "
                "WHERE id = ? AND channel = ?",
                (post_id, channel),
            ).fetchone()
        if row is None:
            raise ComponentError(404, f"post {post_id} not found in {channel}")
        return self.__post(row)

    def read(
        self, channel: str, after: Any = None, limit: Any = None
    ) -> list[dict[str, Any]]:
        """Posts in ascending id order.

        With ``after`` the oldest ``limit`` posts newer than that id are
        returned (page forward with the last id). Without it, the newest
        ``limit`` posts are returned, still oldest first.
        """
        channel = validate_channel(channel)
        after = _optional_int(after, "after")
        limit = self.__limit(limit)
        with self.__lock:
            if after is None:
                rows = self.__connection.execute(
                    f"SELECT {self.__COLUMNS} FROM board_posts WHERE channel = ? "
                    "ORDER BY id DESC LIMIT ?",
                    (channel, limit),
                ).fetchall()
                rows.reverse()
            else:
                rows = self.__connection.execute(
                    f"SELECT {self.__COLUMNS} FROM board_posts "
                    "WHERE channel = ? AND id > ? ORDER BY id LIMIT ?",
                    (channel, after, limit),
                ).fetchall()
        return [self.__post(row) for row in rows]

    def wait_for_posts(
        self,
        channel: str,
        after_id: Any = None,
        timeout: float = 0.0,
        limit: Any = None,
    ) -> list[dict[str, Any]]:
        """Like ``read`` but blocks up to ``timeout`` seconds until posts exist.

        Returns as soon as a matching post is written (from any thread), or []
        when the timeout elapses or the board is closed.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        # Holding the condition between reading and waiting means a post made
        # in between cannot be missed: its notify waits for our wait().
        with self.__posted:
            while True:
                if self.__closed:
                    return []
                posts = self.read(channel, after_id, limit)
                if posts:
                    return posts
                if after_id is None:
                    after_id = 0
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self.__posted.wait(remaining)

    def delete_channel(self, channel: str) -> int:
        channel = validate_channel(channel)
        with self.__lock, self.__connection:
            deleted = self.__connection.execute(
                "DELETE FROM board_posts WHERE channel = ?", (channel,)
            ).rowcount
        if not deleted:
            raise ComponentError(404, f"channel {channel} not found")
        return deleted

    def delete_post(self, channel: str, post_id: int) -> None:
        channel = validate_channel(channel)
        with self.__lock, self.__connection:
            deleted = self.__connection.execute(
                "DELETE FROM board_posts WHERE id = ? AND channel = ?",
                (post_id, channel),
            ).rowcount
        if not deleted:
            raise ComponentError(404, f"post {post_id} not found in {channel}")

    @staticmethod
    def __limit(value: Any) -> int:
        if value is None:
            return DEFAULT_LIMIT
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ComponentError(400, "limit must be a positive integer")
        return min(value, MAX_LIMIT)

    @staticmethod
    def __post(row: sqlite3.Row) -> dict[str, Any]:
        post = dict(row)
        post["metadata"] = json.loads(post["metadata"]) if post["metadata"] else None
        return post
