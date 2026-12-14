import re
import secrets
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from llm_motherboard.component_config import ComponentConfig


class ComponentError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Job:
    kind: str
    path: str
    payload: bytes
    timeout: float | None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    done: threading.Event = field(default_factory=threading.Event)
    status: int = 0
    output: bytes = b""


class Component:
    KINDS = ("exec", "read", "write")

    def __init__(self, name: str, root: str, allow: set[str]) -> None:
        self.name = name
        self.root = root
        self.allow = allow
        self.token = secrets.token_urlsafe(32)
        self.connected_at = time.time()
        self.last_seen = self.connected_at
        self.revoked = False
        # Content fingerprint reported by the connector ("" for older connectors).
        self.fingerprint = ""
        self.__queue: deque[Job] = deque()
        self.__pending: dict[str, Job] = {}
        self.__condition = threading.Condition()

    def describe(self) -> dict[str, object]:
        return {
            "name": self.name,
            "root": self.root,
            "allow": sorted(self.allow),
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
            "fingerprint": self.fingerprint,
        }

    def submit(self, job: Job) -> Job:
        if job.kind not in self.allow and not (
            job.kind == "list" and "read" in self.allow
        ):
            raise ComponentError(
                403, f"component {self.name} does not allow {job.kind}"
            )
        with self.__condition:
            self.__queue.append(job)
            self.__pending[job.id] = job
            self.__condition.notify_all()
        if not job.done.wait(job.timeout):
            with self.__condition:
                self.__pending.pop(job.id, None)
                if job in self.__queue:
                    self.__queue.remove(job)
            raise ComponentError(504, f"component {self.name} did not respond in time")
        return job

    def next_job(self, wait_seconds: float) -> Job | None:
        self.last_seen = time.time()
        with self.__condition:
            if not self.__queue and not self.revoked:
                self.__condition.wait(wait_seconds)
            self.last_seen = time.time()
            if self.revoked or not self.__queue:
                return None
            return self.__queue.popleft()

    def complete(self, job_id: str, status: int, output: bytes) -> Job:
        with self.__condition:
            job = self.__pending.pop(job_id, None)
        if job is None:
            raise ComponentError(404, f"unknown job {job_id}")
        job.status = status
        job.output = output
        job.done.set()
        return job

    def revoke(self) -> None:
        with self.__condition:
            self.revoked = True
            for job in self.__pending.values():
                job.status = -1
                job.output = b"component disconnected"
                job.done.set()
            self.__pending.clear()
            self.__queue.clear()
            self.__condition.notify_all()


class ComponentRegistry:
    """Connected shell components. Every project that has connected is saved in
    the components file's ``projects`` section, so clients can list it as
    disconnected (and offer a reconnect command) until it is forgotten."""

    __NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

    def __init__(
        self,
        stale_after_seconds: float,
        config: ComponentConfig,
        is_reserved: Callable[[str], bool] | None = None,
    ) -> None:
        self.__stale_after = stale_after_seconds
        self.__config = config
        # Names owned by other component types (e.g. hub-managed integrations).
        self.__is_reserved = is_reserved
        self.__components: dict[str, Component] = {}
        self.__revoked: dict[str, Component] = {}
        self.__lock = threading.Lock()

    def register(
        self, name: str, root: str, allow: set[str], replace_token: str = ""
    ) -> Component:
        if not self.__NAME.match(name):
            raise ComponentError(400, "component name must match [A-Za-z0-9._-]{1,64}")
        unknown = allow - set(Component.KINDS)
        if not allow or unknown:
            raise ComponentError(400, f"allow must be a subset of {Component.KINDS}")
        if self.__is_reserved is not None and self.__is_reserved(name):
            raise ComponentError(
                409, f"component name {name} is used by an integration component"
            )
        with self.__lock:
            self.__drop_stale()
            existing = self.__components.get(name)
            if existing is not None:
                if replace_token and secrets.compare_digest(
                    existing.token, replace_token
                ):
                    del self.__components[name]
                    existing.revoke()
                else:
                    raise ComponentError(409, f"component {name} is already connected")
            component = Component(name, root, allow)
            self.__revoked.pop(name, None)
            self.__components[name] = component
        self.__config.update(
            "projects",
            lambda projects: projects.update(
                {
                    name: {
                        "root": root,
                        "allow": sorted(allow),
                        "connected_at": component.connected_at,
                        "disconnected_at": None,
                    }
                }
            ),
        )
        return component

    def get(self, name: str) -> Component:
        with self.__lock:
            self.__drop_stale()
            component = self.__components.get(name)
        if component is None:
            raise ComponentError(404, f"component {name} is not connected")
        return component

    def authenticate(self, name: str, token: str) -> Component:
        with self.__lock:
            self.__drop_stale()
            component = self.__components.get(name) or self.__revoked.get(name)
        if component is None:
            raise ComponentError(404, f"component {name} is not connected")
        if not secrets.compare_digest(component.token, token):
            raise ComponentError(401, "invalid component token")
        return component

    def is_token(self, token: str) -> bool:
        """Whether ``token`` belongs to a connected component."""
        with self.__lock:
            self.__drop_stale()
            components = list(self.__components.values())
        return bool(token) and any(
            secrets.compare_digest(component.token, token) for component in components
        )

    def remove(self, name: str) -> None:
        with self.__lock:
            component = self.__components.pop(name, None)
            if component is not None:
                self.__revoked[name] = component
        if component is None:
            raise ComponentError(404, f"component {name} is not connected")
        component.revoke()
        self.__save_disconnected(component)

    def forget(self, name: str) -> None:
        """Delete a disconnected project from the components file."""
        if self.is_connected(name):
            raise ComponentError(409, f"component {name} is connected")

        def change(projects: dict[str, Any]) -> None:
            if projects.pop(name, None) is None:
                raise ComponentError(404, f"component {name} is not known")

        self.__config.update("projects", change)

    def disconnected(self) -> list[dict[str, object]]:
        """Saved projects that are not connected now."""
        with self.__lock:
            self.__drop_stale()
            connected = set(self.__components)
        projects = self.__config.section("projects")
        return [
            {
                "name": name,
                "root": entry["root"],
                "allow": entry["allow"],
                "connected_at": entry["connected_at"],
                "last_seen": entry["disconnected_at"],
                "fingerprint": "",
                "disconnected_at": entry["disconnected_at"],
            }
            for name, entry in projects.items()
            if name not in connected
        ]

    def acknowledge_revocation(self, name: str, component: Component) -> None:
        with self.__lock:
            if self.__revoked.get(name) is component:
                del self.__revoked[name]

    def list(self) -> list[dict[str, object]]:
        with self.__lock:
            self.__drop_stale()
            return [component.describe() for component in self.__components.values()]

    def is_connected(self, name: str) -> bool:
        with self.__lock:
            self.__drop_stale()
            return name in self.__components

    def __drop_stale(self) -> None:
        # Caller holds self.__lock.
        cutoff = time.time() - self.__stale_after
        for name, component in list(self.__components.items()):
            if component.last_seen < cutoff:
                del self.__components[name]
                component.revoke()
                self.__save_disconnected(component)

    def __save_disconnected(self, component: Component) -> None:
        disconnected_at = time.time()

        def change(projects: dict[str, Any]) -> None:
            entry = projects.get(component.name)
            # A reconnect may already have replaced the entry.
            if entry is not None and entry["connected_at"] == component.connected_at:
                entry["disconnected_at"] = disconnected_at

        self.__config.update("projects", change)
