"""Persistent component summaries: what each component enables, for models/agents.

Summaries are keyed by component name so they survive disconnects and restarts.
A summary is flagged ``dirty`` when the component reports a new content
fingerprint, after jobs that may change it, or when explicitly requested.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any

from llm_motherboard.component_config import ComponentConfig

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
    """Component summaries, kept in the components file's ``summaries`` section.

    The chosen summary model is ``settings.summary-model`` in the same file.
    """

    def __init__(self, config: ComponentConfig) -> None:
        self.__config = config
        self.__lock = threading.Lock()
        # Per component: (number of dirty marks so far, latest reason). A
        # generation remembers the count when it starts; marks made while it
        # runs keep the saved summary dirty.
        self.__marks: dict[str, tuple[int, str]] = {}

    def model(self) -> str | None:
        """The summary model chosen on the dashboard, if any."""
        return self.__config.section("settings").get("summary-model")

    def set_model(self, model: str | None) -> None:
        """Choose the summary model; ``None`` clears the choice."""

        def change(settings: dict[str, Any]) -> None:
            if model is None:
                settings.pop("summary-model", None)
            else:
                settings["summary-model"] = model

        self.__config.update("settings", change)

    def get(self, name: str) -> dict[str, Any] | None:
        entry = self.__config.section("summaries").get(name)
        return None if entry is None else self.__summary(name, entry)

    def list(self) -> list[dict[str, Any]]:
        section = self.__config.section("summaries")
        return [self.__summary(name, section[name]) for name in sorted(section)]

    def delete(self, name: str) -> None:
        """Forget a component's summary, if any."""
        self.__config.update("summaries", lambda section: section.pop(name, None))

    def begin_generation(self, name: str) -> int:
        """A token for ``save``: dirty marks made after this call survive it."""
        with self.__lock:
            return self.__marks.get(name, (0, ""))[0]

    def __note_mark(self, name: str, reason: str) -> None:
        with self.__lock:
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
        with self.__lock:
            count, reason = self.__marks.get(name, (0, ""))
        dirty = generation is not None and count != generation
        entry = {
            "summary": cap_summary(summary),
            "fingerprint": fingerprint[:MAX_FINGERPRINT_CHARS],
            "dirty": dirty,
            "dirty_reason": reason if dirty else "",
            "model": model,
            "generated_at": now,
            "updated_at": now,
            "error": "",
            "error_at": None,
        }
        self.__config.update("summaries", lambda section: section.update({name: entry}))

    def record_error(self, name: str, error: str) -> None:
        """Remember a failed generation; any previous summary is kept."""
        now = time.time()

        def change(section: dict[str, Any]) -> None:
            entry = section.setdefault(name, self.__empty(now))
            entry.update(
                updated_at=now,
                error=error[:MAX_ERROR_CHARS] or "unknown error",
                error_at=now,
            )

        self.__config.update("summaries", change)

    def mark_dirty(self, name: str, reason: str = "") -> bool:
        """Flag an existing summary as stale. Cheap no-op if already dirty.

        Returns True when a stored summary exists (dirty now or already).
        """
        self.__note_mark(name, reason)
        entry = self.__config.section("summaries").get(name)
        if entry is None:
            return False
        if not entry["dirty"]:
            change = {"dirty": True, "dirty_reason": reason, "updated_at": time.time()}
            self.__config.update(
                "summaries", lambda section: section[name].update(change)
            )
        return True

    def observe_fingerprint(self, name: str, fingerprint: str) -> bool:
        """Mark the summary dirty if it was generated for different content.

        A summary generated before any fingerprint was known (older connector,
        or the connector had not computed one yet) adopts this fingerprint as
        its baseline instead. Returns True when this call flagged it dirty.
        """
        fingerprint = fingerprint[:MAX_FINGERPRINT_CHARS]
        if not fingerprint:
            return False
        # A new fingerprint is reported: any summary being generated now may
        # describe the old content.
        self.__note_mark(name, "content changed")
        entry = self.__config.section("summaries").get(name)
        if entry is None:
            return False
        if not entry["fingerprint"]:
            if entry["generated_at"] is None:
                return False
            change = {"fingerprint": fingerprint}
        elif not entry["dirty"] and entry["fingerprint"] != fingerprint:
            change = {
                "dirty": True,
                "dirty_reason": "content changed",
                "updated_at": time.time(),
            }
        else:
            return False
        self.__config.update("summaries", lambda section: section[name].update(change))
        return "dirty" in change

    @staticmethod
    def __empty(now: float) -> dict[str, Any]:
        return {
            "summary": "",
            "fingerprint": "",
            "dirty": False,
            "dirty_reason": "",
            "model": "",
            "generated_at": None,
            "updated_at": now,
            "error": "",
            "error_at": None,
        }

    @staticmethod
    def __summary(name: str, entry: dict[str, Any]) -> dict[str, Any]:
        return {"name": name, **entry, "headline": headline(entry["summary"])}
