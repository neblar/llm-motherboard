"""Persistent component summaries: what each component enables, for models/agents.

Summaries are keyed by component name so they survive disconnects and restarts.
A summary is flagged ``dirty`` when the component reports a new content
fingerprint, after jobs that may change it, or when explicitly requested.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from typing import Any

MAX_SUMMARY_BYTES = 8 * 1024
MAX_HEADLINE_CHARS = 200
MAX_EXCERPT_CHARS = 300
MAX_FINGERPRINT_CHARS = 128
MAX_ERROR_CHARS = 1000

_MARKUP = re.compile(r"^\s*(?:#{1,6}\s+|[-*+]\s+|>\s*)")


def cap_summary(text: str) -> str:
    """Trim a summary to MAX_SUMMARY_BYTES without splitting a character."""
    text = text.strip()
    encoded = text.encode()
    if len(encoded) <= MAX_SUMMARY_BYTES:
        return text
    return encoded[: MAX_SUMMARY_BYTES - 3].decode("utf-8", "ignore").rstrip() + "…"


def headline(summary: str) -> str:
    """Return the first meaningful line of a summary as plain text."""
    for line in summary.splitlines():
        text = _MARKUP.sub("", line).replace("**", "").strip()
        if text:
            if len(text) > MAX_HEADLINE_CHARS:
                return text[: MAX_HEADLINE_CHARS - 1].rstrip() + "…"
            return text
    return ""


def excerpt(summary: str, limit: int = MAX_EXCERPT_CHARS) -> str:
    """Collapse a Markdown summary into one compact line of at most ``limit``."""
    lines = (_MARKUP.sub("", line).strip() for line in summary.splitlines())
    text = " ".join(line for line in lines if line)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


class SummaryStore:
    """Thread-safe SQLite storage for component summaries.

    Shares the history database file (WAL) or runs standalone with ":memory:".
    """

    __COLUMNS = (
        "name, summary, fingerprint, dirty, dirty_reason, model, generated_at, "
        "updated_at, error, error_at"
    )

    def __init__(self, path: str = ":memory:") -> None:
        self.__connection = sqlite3.connect(path, check_same_thread=False)
        self.__connection.row_factory = sqlite3.Row
        self.__lock = threading.Lock()
        # Per component: (number of dirty marks so far, latest reason). A
        # generation remembers the count when it starts; marks made while it
        # runs keep the saved summary dirty.
        self.__marks: dict[str, tuple[int, str]] = {}
        if path != ":memory:":
            self.__connection.execute("PRAGMA journal_mode=WAL")
            self.__connection.execute("PRAGMA synchronous=NORMAL")
        with self.__connection:
            self.__connection.execute("""
                CREATE TABLE IF NOT EXISTS component_summaries (
                    name TEXT PRIMARY KEY,
                    summary TEXT NOT NULL DEFAULT '',
                    fingerprint TEXT NOT NULL DEFAULT '',
                    dirty INTEGER NOT NULL DEFAULT 0,
                    dirty_reason TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    generated_at REAL,
                    updated_at REAL NOT NULL,
                    error TEXT NOT NULL DEFAULT '',
                    error_at REAL
                )
                """)
            self.__connection.execute("""
                CREATE TABLE IF NOT EXISTS summary_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """)

    def close(self) -> None:
        with self.__lock:
            self.__connection.close()

    def model(self) -> str | None:
        """The summary model chosen on the dashboard, if any."""
        with self.__lock:
            row = self.__connection.execute(
                "SELECT value FROM summary_settings WHERE key = 'model'"
            ).fetchone()
        return row[0] if row else None

    def set_model(self, model: str | None) -> None:
        """Choose the summary model; ``None`` clears the choice."""
        with self.__lock, self.__connection:
            if model is None:
                self.__connection.execute(
                    "DELETE FROM summary_settings WHERE key = 'model'"
                )
            else:
                self.__connection.execute(
                    "INSERT INTO summary_settings (key, value) VALUES ('model', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (model,),
                )

    def get(self, name: str) -> dict[str, Any] | None:
        with self.__lock:
            row = self.__connection.execute(
                f"SELECT {self.__COLUMNS} FROM component_summaries WHERE name = ?",
                (name,),
            ).fetchone()
        return None if row is None else self.__summary(row)

    def list(self) -> list[dict[str, Any]]:
        with self.__lock:
            rows = self.__connection.execute(
                f"SELECT {self.__COLUMNS} FROM component_summaries ORDER BY name"
            ).fetchall()
        return [self.__summary(row) for row in rows]

    def begin_generation(self, name: str) -> int:
        """A token for ``save``: dirty marks made after this call survive it."""
        with self.__lock:
            return self.__marks.get(name, (0, ""))[0]

    def __note_mark(self, name: str, reason: str) -> None:
        # Caller holds self.__lock.
        count = self.__marks.get(name, (0, ""))[0]
        self.__marks[name] = (count + 1, reason)

    def save(
        self,
        name: str,
        summary: str,
        fingerprint: str,
        model: str,
        generation: int | None = None,
    ) -> None:
        """Store a freshly generated summary, clearing error state.

        Clears dirty unless ``generation`` (from ``begin_generation``) shows the
        component was marked dirty while the summary was being generated.
        """
        now = time.time()
        with self.__lock, self.__connection:
            dirty, reason = 0, ""
            marks = self.__marks.get(name, (0, ""))
            if generation is not None and marks[0] != generation:
                dirty, reason = 1, marks[1]
            self.__connection.execute(
                f"INSERT INTO component_summaries ({self.__COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', NULL) "
                "ON CONFLICT(name) DO UPDATE SET summary = excluded.summary, "
                "fingerprint = excluded.fingerprint, dirty = excluded.dirty, "
                "dirty_reason = excluded.dirty_reason, "
                "model = excluded.model, generated_at = excluded.generated_at, "
                "updated_at = excluded.updated_at, error = '', error_at = NULL",
                (
                    name,
                    cap_summary(summary),
                    fingerprint[:MAX_FINGERPRINT_CHARS],
                    dirty,
                    reason,
                    model,
                    now,
                    now,
                ),
            )

    def record_error(self, name: str, error: str) -> None:
        """Remember a failed generation; any previous summary is kept."""
        now = time.time()
        with self.__lock, self.__connection:
            self.__connection.execute(
                "INSERT INTO component_summaries (name, updated_at, error, error_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET "
                "updated_at = excluded.updated_at, error = excluded.error, "
                "error_at = excluded.error_at",
                (name, now, error[:MAX_ERROR_CHARS] or "unknown error", now),
            )

    def mark_dirty(self, name: str, reason: str = "") -> bool:
        """Flag an existing summary as stale. Cheap no-op if already dirty.

        Returns True when a stored summary exists (dirty now or already).
        """
        with self.__lock, self.__connection:
            self.__note_mark(name, reason)
            updated = self.__connection.execute(
                "UPDATE component_summaries SET dirty = 1, dirty_reason = ?, "
                "updated_at = ? WHERE name = ? AND dirty = 0",
                (reason, time.time(), name),
            ).rowcount
            if updated:
                return True
            return (
                self.__connection.execute(
                    "SELECT 1 FROM component_summaries WHERE name = ?", (name,)
                ).fetchone()
                is not None
            )

    def observe_fingerprint(self, name: str, fingerprint: str) -> bool:
        """Mark the summary dirty if it was generated for different content.

        A summary generated before any fingerprint was known (older connector,
        or the connector had not computed one yet) adopts this fingerprint as
        its baseline instead. Returns True when this call flagged it dirty.
        """
        fingerprint = fingerprint[:MAX_FINGERPRINT_CHARS]
        if not fingerprint:
            return False
        with self.__lock, self.__connection:
            # A new fingerprint is reported: any summary being generated now may
            # describe the old content.
            self.__note_mark(name, "content changed")
            self.__connection.execute(
                "UPDATE component_summaries SET fingerprint = ? "
                "WHERE name = ? AND fingerprint = '' AND generated_at IS NOT NULL",
                (fingerprint, name),
            )
            return bool(
                self.__connection.execute(
                    "UPDATE component_summaries SET dirty = 1, "
                    "dirty_reason = 'content changed', updated_at = ? "
                    "WHERE name = ? AND dirty = 0 AND fingerprint != '' "
                    "AND fingerprint != ?",
                    (time.time(), name, fingerprint),
                ).rowcount
            )

    @staticmethod
    def __summary(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["dirty"] = bool(item["dirty"])
        item["headline"] = headline(item["summary"])
        return item
