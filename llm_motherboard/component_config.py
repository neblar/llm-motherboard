"""The components file: every component the hub knows, as one YAML document.

Sections map a component name to its entry:

- ``projects``: shell components (root, permissions, connection times).
- ``integrations``: HTTP API, MCP server and web app components, including
  secrets.
- ``browsers``: browsers web apps are read through (DevTools URL, timeout).
- ``summaries``: generated component summaries.
- ``settings``: hub-wide component settings (``summary-model``).

The hub loads the file at startup and rewrites it after every change. Without a
path the document lives in memory only.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

import yaml

from llm_motherboard import db

SECTIONS = ("projects", "integrations", "browsers", "summaries", "settings")

T = TypeVar("T")


class _Dumper(yaml.SafeDumper):
    """Writes multi-line strings (summaries) as readable ``|`` blocks."""


_Dumper.add_representer(
    str,
    lambda dumper, text: dumper.represent_scalar(
        "tag:yaml.org,2002:str", text, style="|" if "\n" in text else None
    ),
)


class ComponentConfig:
    def __init__(self, path: str | None = None) -> None:
        self.__path = Path(path) if path else None
        self.__lock = threading.Lock()
        self.__document = self.__load()

    @property
    def path(self) -> Path | None:
        """The components file, or None when components are in memory only."""
        return self.__path

    def section(self, name: str) -> dict[str, Any]:
        """A copy of one section."""
        with self.__lock:
            return copy.deepcopy(self.__document.get(self.__known(name), {}))

    def update(self, name: str, change: Callable[[dict[str, Any]], T]) -> T:
        """Apply ``change`` to a section in place, then save the file."""
        with self.__lock:
            section = self.__document.get(self.__known(name), {})
            result = change(section)
            if section:
                self.__document[name] = section
            else:
                self.__document.pop(name, None)
            self.__save()
            return result

    @staticmethod
    def __known(name: str) -> str:
        if name not in SECTIONS:
            raise KeyError(f"unknown components file section {name}")
        return name

    def __load(self) -> dict[str, Any]:
        if self.__path is None or not self.__path.exists():
            return {}
        document = yaml.safe_load(self.__path.read_text()) or {}
        if not isinstance(document, dict):
            raise ValueError(f"{self.__path} must contain a YAML mapping")
        for name, section in document.items():
            if name not in SECTIONS:
                raise ValueError(
                    f"{self.__path}: unknown section {name!r}; "
                    f"expected one of {', '.join(SECTIONS)}"
                )
            if not isinstance(section, dict):
                raise ValueError(f"{self.__path}: {name} must be a mapping")
        return document

    def __save(self) -> None:
        if self.__path is None:
            return
        text = yaml.dump(
            self.__document, Dumper=_Dumper, sort_keys=False, allow_unicode=True
        )
        self.__path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=self.__path.parent)
        try:
            # Owner-only: integration headers hold credentials.
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(text)
            # Atomic, so mount the file's directory (not the file) in containers.
            os.replace(temporary, self.__path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


_LEGACY_TABLES = ("integration_components", "component_summaries", "summary_settings")


def import_database(config: ComponentConfig, database_path: str) -> None:
    """Move integrations and summaries from the history database into ``config``.

    Earlier versions kept them there. Entries already in the components file
    win; the legacy tables are dropped once their rows are saved.
    """
    connection = db.connect(database_path)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "integration_components" in tables:
            integrations = {
                row["name"]: {
                    **_without_name(json.loads(row["config"])),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in connection.execute(
                    "SELECT name, config, created_at, updated_at "
                    "FROM integration_components"
                )
            }
            config.update(
                "integrations", lambda section: _add_missing(section, integrations)
            )
        if "component_summaries" in tables:
            summaries = {
                row["name"]: {**_without_name(dict(row)), "dirty": bool(row["dirty"])}
                for row in connection.execute("SELECT * FROM component_summaries")
            }
            config.update("summaries", lambda section: _add_missing(section, summaries))
        if "summary_settings" in tables:
            settings = {
                "summary-model": row[0]
                for row in connection.execute(
                    "SELECT value FROM summary_settings WHERE key = 'model'"
                )
            }
            config.update("settings", lambda section: _add_missing(section, settings))
        with connection:
            for table in _LEGACY_TABLES:
                connection.execute(f"DROP TABLE IF EXISTS {table}")
    finally:
        connection.close()


def _without_name(entry: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in entry.items() if key != "name"}


def _add_missing(section: dict[str, Any], entries: dict[str, Any]) -> None:
    for name, entry in entries.items():
        section.setdefault(name, entry)
