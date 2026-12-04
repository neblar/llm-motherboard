import re
import secrets
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field


class ComponentError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Job:
    kind: str
    path: str
    payload: bytes
    timeout: float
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
    __NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
    # How many disconnected components are remembered for the dashboard.
    MAX_DISCONNECTED = 200

    def __init__(
        self,
        stale_after_seconds: float,
        is_reserved: Callable[[str], bool] | None = None,
    ) -> None:
        self.__stale_after = stale_after_seconds
        # Names owned by other component types (e.g. hub-managed integrations).
        self.__is_reserved = is_reserved
        self.__components: dict[str, Component] = {}
        self.__revoked: dict[str, Component] = {}
        # Last known description of components that went away, so clients can
        # show them as disconnected and offer a reconnect command.
        self.__disconnected: dict[str, dict[str, object]] = {}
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
            self.__disconnected.pop(name, None)
            self.__components[name] = component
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

    def remove(self, name: str) -> None:
        with self.__lock:
            component = self.__components.pop(name, None)
            if component is not None:
                self.__revoked[name] = component
                self.__remember_disconnected(component)
        if component is None:
            raise ComponentError(404, f"component {name} is not connected")
        component.revoke()

    def forget(self, name: str) -> None:
        """Drop a disconnected component from the remembered list."""
        with self.__lock:
            if self.__disconnected.pop(name, None) is None:
                raise ComponentError(404, f"component {name} is not known")

    def disconnected(self) -> list[dict[str, object]]:
        with self.__lock:
            self.__drop_stale()
            return [
                dict(entry)
                for name, entry in self.__disconnected.items()
                if name not in self.__components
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
        cutoff = time.time() - self.__stale_after
        for name, component in list(self.__components.items()):
            if component.last_seen < cutoff:
                del self.__components[name]
                self.__remember_disconnected(component)
                component.revoke()

    def __remember_disconnected(self, component: Component) -> None:
        entry = component.describe()
        entry["disconnected_at"] = time.time()
        self.__disconnected.pop(component.name, None)
        self.__disconnected[component.name] = entry
        while len(self.__disconnected) > self.MAX_DISCONNECTED:
            del self.__disconnected[next(iter(self.__disconnected))]
