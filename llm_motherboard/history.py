from __future__ import annotations

import sqlite3
import threading
import uuid
from typing import Any


class ChatHistory:
    def __init__(self, path: str = ":memory:") -> None:
        self.__connection = sqlite3.connect(path, check_same_thread=False)
        self.__connection.row_factory = sqlite3.Row
        self.__lock = threading.Lock()
        if path != ":memory:":
            # WAL + NORMAL avoids an fsync per commit; chat progress writes are
            # frequent and individually unimportant, so this is a safe trade.
            self.__connection.execute("PRAGMA journal_mode=WAL")
            self.__connection.execute("PRAGMA synchronous=NORMAL")
        with self.__connection:
            self.__connection.executescript("""
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    component TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL DEFAULT (unixepoch('now')),
                    updated_at REAL NOT NULL DEFAULT (unixepoch('now'))
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL DEFAULT (unixepoch('now'))
                );
                """)
            columns = {
                row["name"]
                for row in self.__connection.execute("PRAGMA table_info(conversations)")
            }
            if "model" not in columns:
                self.__connection.execute(
                    "ALTER TABLE conversations ADD COLUMN model TEXT NOT NULL DEFAULT ''"
                )
            if "component" not in columns:
                self.__connection.execute(
                    "ALTER TABLE conversations ADD COLUMN component TEXT NOT NULL DEFAULT ''"
                )
            message_columns = {
                row["name"]
                for row in self.__connection.execute("PRAGMA table_info(messages)")
            }
            if "model" not in message_columns:
                self.__connection.execute(
                    "ALTER TABLE messages ADD COLUMN model TEXT NOT NULL DEFAULT ''"
                )

    def create(
        self, title: str, mode: str, model: str = "", component: str = ""
    ) -> dict[str, Any]:
        conversation_id = uuid.uuid4().hex
        with self.__lock, self.__connection:
            self.__connection.execute(
                "INSERT INTO conversations (id, title, mode, model, component) "
                "VALUES (?, ?, ?, ?, ?)",
                (conversation_id, title or "New chat", mode, model, component),
            )
        return self.get(conversation_id)

    def list(self) -> list[dict[str, Any]]:
        with self.__lock:
            rows = self.__connection.execute(
                "SELECT id, title, mode, model, component, created_at, updated_at "
                "FROM conversations ORDER BY updated_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def get(self, conversation_id: str) -> dict[str, Any]:
        with self.__lock:
            row = self.__connection.execute(
                "SELECT id, title, mode, model, component, created_at, updated_at "
                "FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                raise KeyError(conversation_id)
            messages = self.__connection.execute(
                "SELECT id, role, content, model, created_at FROM messages "
                "WHERE conversation_id = ? ORDER BY id",
                (conversation_id,),
            ).fetchall()
        result = dict(row)
        result["messages"] = [dict(message) for message in messages]
        return result

    def append(
        self, conversation_id: str, messages: list[tuple[str, str]], model: str = ""
    ) -> None:
        with self.__lock, self.__connection:
            if (
                self.__connection.execute(
                    "SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)
                ).fetchone()
                is None
            ):
                raise KeyError(conversation_id)
            self.__connection.executemany(
                "INSERT INTO messages (conversation_id, role, content, model) VALUES (?, ?, ?, ?)",
                [
                    (
                        conversation_id,
                        role,
                        content,
                        model if role == "assistant" else "",
                    )
                    for role, content in messages
                ],
            )
            self.__connection.execute(
                "UPDATE conversations SET updated_at = unixepoch('now') WHERE id = ?",
                (conversation_id,),
            )

    def append_tool_activity(self, conversation_id: str, content: str) -> int:
        with self.__lock, self.__connection:
            cursor = self.__connection.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'tool', ?)",
                (conversation_id, content),
            )
            self.__connection.execute(
                "UPDATE conversations SET updated_at = unixepoch('now') WHERE id = ?",
                (conversation_id,),
            )
            return int(cursor.lastrowid)

    def append_status(self, conversation_id: str, content: str) -> int:
        with self.__lock, self.__connection:
            cursor = self.__connection.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'status', ?)",
                (conversation_id, content),
            )
            self.__connection.execute(
                "UPDATE conversations SET updated_at = unixepoch('now') WHERE id = ?",
                (conversation_id,),
            )
            return int(cursor.lastrowid)

    def append_live_status(self, conversation_id: str, content: str) -> int:
        with self.__lock, self.__connection:
            cursor = self.__connection.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'live', ?)",
                (conversation_id, content),
            )
            return int(cursor.lastrowid)

    def update_status(
        self, conversation_id: str, message_id: int, content: str
    ) -> None:
        with self.__lock, self.__connection:
            self.__connection.execute(
                "UPDATE messages SET content = ? WHERE id = ? AND conversation_id = ? AND role = 'status'",
                (content, message_id, conversation_id),
            )

    def update_live_status(
        self, conversation_id: str, message_id: int, content: str
    ) -> None:
        with self.__lock, self.__connection:
            self.__connection.execute(
                "UPDATE messages SET content = ? WHERE id = ? AND conversation_id = ? AND role = 'live'",
                (content, message_id, conversation_id),
            )

    def delete_live_status(self, conversation_id: str, message_id: int) -> None:
        with self.__lock, self.__connection:
            self.__connection.execute(
                "DELETE FROM messages WHERE id = ? AND conversation_id = ? AND role = 'live'",
                (message_id, conversation_id),
            )

    def update_tool_activity(
        self, conversation_id: str, message_id: int, content: str
    ) -> None:
        with self.__lock, self.__connection:
            self.__connection.execute(
                "UPDATE messages SET content = ? WHERE id = ? AND conversation_id = ? AND role = 'tool'",
                (content, message_id, conversation_id),
            )

    def update(
        self,
        conversation_id: str,
        title: str,
        mode: str,
        component: str = "",
    ) -> dict[str, Any]:
        with self.__lock, self.__connection:
            result = self.__connection.execute(
                "UPDATE conversations SET title = ?, mode = ?, component = ?, "
                "updated_at = unixepoch('now') "
                "WHERE id = ?",
                (title or "New chat", mode or "chat", component, conversation_id),
            )
            if result.rowcount == 0:
                raise KeyError(conversation_id)
        return self.get(conversation_id)

    def set_model(self, conversation_id: str, model: str) -> dict[str, Any]:
        with self.__lock, self.__connection:
            result = self.__connection.execute(
                "UPDATE conversations SET model = ?, updated_at = unixepoch('now') "
                "WHERE id = ?",
                (model, conversation_id),
            )
            if result.rowcount == 0:
                raise KeyError(conversation_id)
        return self.get(conversation_id)

    def set_context(
        self, conversation_id: str, mode: str, component: str
    ) -> dict[str, Any]:
        with self.__lock, self.__connection:
            result = self.__connection.execute(
                "UPDATE conversations SET mode = ?, component = ?, updated_at = unixepoch('now') "
                "WHERE id = ?",
                (mode, component, conversation_id),
            )
            if result.rowcount == 0:
                raise KeyError(conversation_id)
        return self.get(conversation_id)

    def delete(self, conversation_id: str) -> None:
        with self.__lock, self.__connection:
            result = self.__connection.execute(
                "DELETE FROM conversations WHERE id = ?", (conversation_id,)
            )
            if result.rowcount == 0:
                raise KeyError(conversation_id)

    def clear(self, conversation_id: str) -> dict[str, Any]:
        with self.__lock, self.__connection:
            if (
                self.__connection.execute(
                    "SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)
                ).fetchone()
                is None
            ):
                raise KeyError(conversation_id)
            self.__connection.execute(
                "DELETE FROM messages WHERE conversation_id = ?", (conversation_id,)
            )
            self.__connection.execute(
                "UPDATE conversations SET updated_at = unixepoch('now') WHERE id = ?",
                (conversation_id,),
            )
        return self.get(conversation_id)

    def close(self) -> None:
        self.__connection.close()
