"""Shared skills: reusable instructions applied to every LLM call via the hub."""

from __future__ import annotations

import re
import sqlite3
import threading
import time
import uuid
from typing import Any

from llm_motherboard.components import ComponentError

NAME_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
MAX_DESCRIPTION_CHARS = 1024
MAX_INSTRUCTIONS_BYTES = 32 * 1024


class SkillStore:
    """Thread-safe SQLite storage for shared skills.

    Uses its own connection so it can share the chat history database file (WAL)
    or run standalone with ":memory:" in tests. Errors are raised as
    ComponentError with an HTTP status so the hub can relay them directly.
    """

    __COLUMNS = "id, name, description, instructions, enabled, created_at, updated_at"

    def __init__(self, path: str = ":memory:") -> None:
        self.__connection = sqlite3.connect(path, check_same_thread=False)
        self.__connection.row_factory = sqlite3.Row
        self.__lock = threading.Lock()
        if path != ":memory:":
            self.__connection.execute("PRAGMA journal_mode=WAL")
            self.__connection.execute("PRAGMA synchronous=NORMAL")
        with self.__connection:
            self.__connection.execute("""
                CREATE TABLE IF NOT EXISTS skills (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    description TEXT NOT NULL DEFAULT '',
                    instructions TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """)

    def close(self) -> None:
        with self.__lock:
            self.__connection.close()

    def list(self) -> list[dict[str, Any]]:
        with self.__lock:
            rows = self.__connection.execute(
                f"SELECT {self.__COLUMNS} FROM skills ORDER BY name COLLATE NOCASE"
            ).fetchall()
        return [self.__skill(row) for row in rows]

    def enabled(self) -> list[dict[str, Any]]:
        return [skill for skill in self.list() if skill["enabled"]]

    def get(self, name: str) -> dict[str, Any]:
        with self.__lock:
            row = self.__connection.execute(
                f"SELECT {self.__COLUMNS} FROM skills WHERE name = ?", (name,)
            ).fetchone()
        if row is None:
            raise ComponentError(404, f"skill {name} not found")
        return self.__skill(row)

    def create(self, request: dict[str, Any]) -> dict[str, Any]:
        name = request.get("name")
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            raise ComponentError(
                400,
                "name must be 1-64 letters, numbers, dots, underscores, or hyphens",
            )
        description = self.__description(request.get("description", ""))
        instructions = self.__instructions(request.get("instructions"))
        enabled = self.__enabled(request.get("enabled", True))
        now = time.time()
        try:
            with self.__lock, self.__connection:
                self.__connection.execute(
                    f"INSERT INTO skills ({self.__COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        uuid.uuid4().hex,
                        name,
                        description,
                        instructions,
                        int(enabled),
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError as error:
            raise ComponentError(409, f"skill {name} already exists") from error
        return self.get(name)

    def update(self, name: str, request: dict[str, Any]) -> dict[str, Any]:
        current = self.get(name)
        new_name = request.get("name", current["name"])
        if new_name != current["name"]:
            raise ComponentError(400, "skills cannot be renamed")
        description = (
            self.__description(request["description"])
            if "description" in request
            else current["description"]
        )
        instructions = (
            self.__instructions(request["instructions"])
            if "instructions" in request
            else current["instructions"]
        )
        enabled = (
            self.__enabled(request["enabled"])
            if "enabled" in request
            else current["enabled"]
        )
        with self.__lock, self.__connection:
            self.__connection.execute(
                "UPDATE skills SET description = ?, instructions = ?, enabled = ?, "
                "updated_at = ? WHERE id = ?",
                (description, instructions, int(enabled), time.time(), current["id"]),
            )
        return self.get(current["name"])

    def delete(self, name: str) -> None:
        with self.__lock, self.__connection:
            deleted = self.__connection.execute(
                "DELETE FROM skills WHERE name = ?", (name,)
            ).rowcount
        if not deleted:
            raise ComponentError(404, f"skill {name} not found")

    @staticmethod
    def __skill(row: sqlite3.Row) -> dict[str, Any]:
        skill = dict(row)
        skill["enabled"] = bool(skill["enabled"])
        return skill

    @staticmethod
    def __description(value: Any) -> str:
        if not isinstance(value, str) or len(value) > MAX_DESCRIPTION_CHARS:
            raise ComponentError(
                400,
                f"description must be a string of at most {MAX_DESCRIPTION_CHARS} "
                "characters",
            )
        return value.strip()

    @staticmethod
    def __instructions(value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ComponentError(400, "instructions must be a non-empty string")
        if len(value.encode()) > MAX_INSTRUCTIONS_BYTES:
            raise ComponentError(
                400, f"instructions must be at most {MAX_INSTRUCTIONS_BYTES} bytes"
            )
        return value

    @staticmethod
    def __enabled(value: Any) -> bool:
        if not isinstance(value, bool):
            raise ComponentError(400, "enabled must be a boolean")
        return value
