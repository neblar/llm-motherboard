"""Shared skills: reusable instructions applied to every LLM call via the hub."""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import yaml

from llm_motherboard import db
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
        self.__connection = db.connect(path)
        self.__lock = threading.Lock()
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
        with self.__lock:
            rows = self.__connection.execute(
                f"SELECT {self.__COLUMNS} FROM skills WHERE enabled = 1 "
                "ORDER BY name COLLATE NOCASE"
            ).fetchall()
        return [self.__skill(row) for row in rows]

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
        description = _description(request.get("description", ""))
        instructions = _instructions(request.get("instructions"))
        enabled = _enabled(request.get("enabled", True))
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
            _description(request["description"])
            if "description" in request
            else current["description"]
        )
        instructions = (
            _instructions(request["instructions"])
            if "instructions" in request
            else current["instructions"]
        )
        enabled = (
            _enabled(request["enabled"]) if "enabled" in request else current["enabled"]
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


class FileSkillStore:
    """Skills stored as one Markdown file per skill, for version control.

    ``<dir>/<name>.md`` holds YAML front matter (``description``, ``enabled``)
    followed by the instructions. Files are read on every call, so edits made
    on disk (or by ``git pull``) apply without a restart. Writes are atomic and
    world-writable so the host user can edit files the container created.
    """

    __SUFFIX = ".md"

    def __init__(self, directory: str) -> None:
        self.__directory = Path(directory)
        self.__directory.mkdir(parents=True, exist_ok=True)
        self.__lock = threading.Lock()

    def close(self) -> None:
        pass

    def list(self) -> list[dict[str, Any]]:
        with self.__lock:
            paths = sorted(self.__paths(), key=lambda path: path.stem.lower())
            return [self.__read(path) for path in paths]

    def enabled(self) -> list[dict[str, Any]]:
        return [skill for skill in self.list() if skill["enabled"]]

    def get(self, name: str) -> dict[str, Any]:
        with self.__lock:
            return self.__read(self.__existing(name))

    def create(self, request: dict[str, Any]) -> dict[str, Any]:
        name = request.get("name")
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            raise ComponentError(
                400,
                "name must be 1-64 letters, numbers, dots, underscores, or hyphens",
            )
        description = _description(request.get("description", ""))
        instructions = _instructions(request.get("instructions"))
        enabled = _enabled(request.get("enabled", True))
        with self.__lock:
            if self.__find(name) is not None:
                raise ComponentError(409, f"skill {name} already exists")
            path = self.__directory / f"{name}{self.__SUFFIX}"
            self.__write(path, description, instructions, enabled)
            return self.__read(path)

    def update(self, name: str, request: dict[str, Any]) -> dict[str, Any]:
        with self.__lock:
            path = self.__existing(name)
            current = self.__read(path)
            if request.get("name", current["name"]) != current["name"]:
                raise ComponentError(400, "skills cannot be renamed")
            description = (
                _description(request["description"])
                if "description" in request
                else current["description"]
            )
            instructions = (
                _instructions(request["instructions"])
                if "instructions" in request
                else current["instructions"]
            )
            enabled = (
                _enabled(request["enabled"])
                if "enabled" in request
                else current["enabled"]
            )
            self.__write(path, description, instructions, enabled)
            return self.__read(path)

    def delete(self, name: str) -> None:
        with self.__lock:
            self.__existing(name).unlink()

    def import_skill(self, skill: dict[str, Any]) -> None:
        """Add a skill (from the legacy database) unless a file has its name."""
        try:
            self.create(skill)
        except ComponentError as error:
            if error.status != 409:
                raise

    def __paths(self) -> list[Path]:
        return [
            path
            for path in self.__directory.glob(f"*{self.__SUFFIX}")
            if path.is_file() and NAME_PATTERN.fullmatch(path.stem)
        ]

    def __find(self, name: str) -> Path | None:
        lowered = name.lower()
        return next(
            (path for path in self.__paths() if path.stem.lower() == lowered), None
        )

    def __existing(self, name: str) -> Path:
        path = self.__find(name)
        if path is None:
            raise ComponentError(404, f"skill {name} not found")
        return path

    @staticmethod
    def __read(path: Path) -> dict[str, Any]:
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        meta: Any = {}
        body = text
        try:
            if text.startswith("---\n"):
                end = text.find("\n---\n", 3)
                if end == -1:
                    raise ComponentError(500, "unterminated front matter")
                try:
                    meta = yaml.safe_load(text[4:end]) or {}
                except yaml.YAMLError as error:
                    raise ComponentError(500, f"invalid front matter: {error}")
                body = text[end + 5 :]
            if not isinstance(meta, dict):
                raise ComponentError(500, "front matter must be a mapping")
            description = _description(meta.get("description") or "")
            instructions = _instructions(body.strip("\n"))
            enabled = _enabled(meta.get("enabled", True))
        except ComponentError as error:
            raise ComponentError(500, f"skill file {path.name}: {error}") from error
        modified = path.stat().st_mtime
        return {
            "id": path.stem,
            "name": path.stem,
            "description": description,
            "instructions": instructions,
            "enabled": enabled,
            "created_at": modified,
            "updated_at": modified,
        }

    def __write(
        self, path: Path, description: str, instructions: str, enabled: bool
    ) -> None:
        meta = yaml.safe_dump(
            {"description": description, "enabled": enabled},
            sort_keys=False,
            allow_unicode=True,
            width=88,
        )
        content = f"---\n{meta}---\n{instructions.strip(chr(10))}\n"
        descriptor, temporary = tempfile.mkstemp(
            dir=self.__directory, prefix=".", suffix=".tmp"
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                file.write(content)
            os.chmod(temporary, 0o666)
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise


def _description(value: Any) -> str:
    if not isinstance(value, str) or len(value) > MAX_DESCRIPTION_CHARS:
        raise ComponentError(
            400,
            f"description must be a string of at most {MAX_DESCRIPTION_CHARS} "
            "characters",
        )
    return value.strip()


def _instructions(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ComponentError(400, "instructions must be a non-empty string")
    if len(value.encode()) > MAX_INSTRUCTIONS_BYTES:
        raise ComponentError(
            400, f"instructions must be at most {MAX_INSTRUCTIONS_BYTES} bytes"
        )
    return value


def _enabled(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ComponentError(400, "enabled must be a boolean")
    return value
