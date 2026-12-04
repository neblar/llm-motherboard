"""Long-running agents: give a goal and forget.

An agent run is a goal executed unattended by the hub with the same model/tool
loop as dashboard chat. Runs are stored in SQLite (sharing the history database);
API keys are never persisted - the key that created a run is only kept in memory
while the run is queued or running, so nothing is resumed after a restart.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from llm_motherboard.components import ComponentError
from llm_motherboard.messageboard import MessageBoard, validate_channel

STATUSES = ("queued", "running", "waiting", "completed", "failed", "stopped")
ACTIVE_STATUSES = frozenset({"queued", "running", "waiting"})
MAX_GOAL_BYTES = 8 * 1024
MAX_NAME_CHARS = 120
MAX_COMPONENTS = 32
DEFAULT_MAX_STEPS = 40
MAX_STEPS_CAP = 200
DEFAULT_MAX_RUNTIME_SECONDS = 3600
MAX_RUNTIME_CAP_SECONDS = 86400
DEFAULT_MAX_CONCURRENT = 2
MAX_CONCURRENT_CAP = 32
MAX_RESULT_CHARS = 64 * 1024
MAX_ERROR_CHARS = 2000
MAX_BOARD_RESULT_CHARS = 12 * 1024
RESTART_ERROR = "interrupted by hub restart"
SHUTDOWN_ERROR = "interrupted by hub shutdown"
STOPPED_ERROR = "stopped by user"

REPORT_PROGRESS_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "report_progress",
        "description": (
            "Post a short Markdown progress update to this agent's messageboard "
            "channel so people and other agents can follow along."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "Progress update (Markdown, max 16 KB)",
                }
            },
            "required": ["message"],
        },
    },
}


class AgentStopped(ComponentError):
    """Raised inside a run's loop when it was asked to stop."""

    def __init__(self, message: str = STOPPED_ERROR) -> None:
        super().__init__(409, message)


class AgentBudgetExceeded(ComponentError):
    """Raised inside a run's loop when its wall-time budget is used up."""

    def __init__(self, message: str) -> None:
        super().__init__(409, message)


def _component_names(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ComponentError(400, f"{field_name} must be a list of component names")
    names = list(dict.fromkeys(name.strip() for name in value if name.strip()))
    if len(names) > MAX_COMPONENTS:
        raise ComponentError(
            400, f"{field_name} may list at most {MAX_COMPONENTS} components"
        )
    return names


def _bounded_int(value: Any, field_name: str, default: int, cap: int) -> int:
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= cap:
        raise ComponentError(400, f"{field_name} must be an integer from 1 to {cap}")
    return value


def parse_agent_request(
    request: dict[str, Any], connected: dict[str, set[str]]
) -> dict[str, Any]:
    """Validate a ``POST /agents`` body against the connected components.

    ``connected`` maps each connected component name to its ``allow`` set
    (``{"http"}`` / ``{"mcp"}`` for integration components). For an http
    component an exec grant allows methods other than GET; mcp components
    need only be listed in ``components`` (their tools are the MCP server's
    responsibility), so they take no exec grant. Returns normalized fields;
    ``model`` and ``channel`` may be None (defaults are filled in by the
    caller).
    """
    goal = request.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise ComponentError(400, "goal is required")
    goal = goal.strip()
    if len(goal.encode()) > MAX_GOAL_BYTES:
        raise ComponentError(400, f"goal must be at most {MAX_GOAL_BYTES} bytes")
    name = request.get("name")
    if name is None or (isinstance(name, str) and not name.strip()):
        first_line = goal.splitlines()[0].strip()
        name = first_line[:60] + ("…" if len(first_line) > 60 else "")
    elif (
        not isinstance(name, str)
        or len(name.strip()) > MAX_NAME_CHARS
        or not name.strip().isprintable()
    ):
        raise ComponentError(
            400, f"name must be printable text of at most {MAX_NAME_CHARS} characters"
        )
    name = name.strip()
    model = request.get("model")
    if model is not None and not isinstance(model, str):
        raise ComponentError(400, "model must be a string")
    model = (model or "").strip() or None
    components = _component_names(request.get("components"), "components")
    exec_components = _component_names(
        request.get("exec_components"), "exec_components"
    )
    outside = [item for item in exec_components if item not in components]
    if outside:
        raise ComponentError(
            400,
            "exec_components must be a subset of components; not in components: "
            + ", ".join(outside),
        )
    for component in components:
        allow = connected.get(component)
        if allow is None:
            raise ComponentError(400, f"component {component} is not connected")
        if not {"read", "exec", "http", "mcp"} & allow:
            raise ComponentError(
                400, f"component {component} allows neither read nor exec"
            )
    for component in exec_components:
        if not {"exec", "http"} & connected[component]:
            raise ComponentError(400, f"component {component} does not allow exec")
    channel = request.get("channel")
    if channel is None or channel == "":
        channel = None
    else:
        channel = validate_channel(channel)
    return {
        "name": name,
        "goal": goal,
        "model": model,
        "components": components,
        "exec_components": exec_components,
        "channel": channel,
        "max_steps": _bounded_int(
            request.get("max_steps"), "max_steps", DEFAULT_MAX_STEPS, MAX_STEPS_CAP
        ),
        "max_runtime_seconds": _bounded_int(
            request.get("max_runtime_seconds"),
            "max_runtime_seconds",
            DEFAULT_MAX_RUNTIME_SECONDS,
            MAX_RUNTIME_CAP_SECONDS,
        ),
    }


def _duration(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600} h"
    if seconds % 60 == 0:
        return f"{seconds // 60} min"
    return f"{seconds} s"


def agent_system_prompt(
    run: dict[str, Any], kinds: dict[str, str] | None = None
) -> str:
    """Agent-specific system instructions (component and board text is added by
    the shared chat loop). ``kinds`` maps component names to their type
    (``shell``, ``http`` or ``mcp``); unknown names count as shell."""
    kinds = kinds or {}
    if run["components"]:
        shell_exec = [
            name
            for name in run["exec_components"]
            if kinds.get(name, "shell") == "shell"
        ]
        http_write = [
            name for name in run["exec_components"] if kinds.get(name) == "http"
        ]
        access = (
            "You may only use these components: "
            + ", ".join(run["components"])
            + ". "
            + (
                "You may run shell commands only on: " + ", ".join(shell_exec) + "."
                if shell_exec
                else "You may not run shell commands on any component."
            )
            + " There is no file-writing tool."
        )
        if any(kinds.get(name) == "http" for name in run["components"]):
            access += (
                " HTTP API components accept only GET requests"
                + (
                    " except " + ", ".join(http_write) + ", where other allowed "
                    "methods may be used"
                    if http_write
                    else ""
                )
                + "."
            )
    else:
        access = (
            "No components were granted to this run; you can only use the "
            "messageboard."
        )
    return (
        f'You are an autonomous agent named "{run["name"]}" running unattended on '
        f"LLM Motherboard (run {run['id']}).\n\n"
        f"## Goal\n{run['goal']}\n\n"
        "## How to work\n"
        "- Work autonomously until the goal is achieved. You cannot ask the user "
        "questions: make reasonable assumptions, state them in your report, and "
        "continue.\n"
        f"- Budget: at most {run['max_steps']} steps (model calls) and "
        f"{_duration(run['max_runtime_seconds'])} of wall time. Finish with a "
        "report before the budget runs out.\n"
        f"- {access}\n"
        "- Use report_progress to post short updates to your messageboard channel "
        f"`{run['channel']}` at meaningful milestones.\n\n"
        "## Finishing\n"
        "When the goal is achieved, or you conclude it cannot be achieved, reply "
        "with no tool calls and a final report in Markdown: what you did, the "
        "outcome, and any follow-ups. That reply ends the run and becomes its "
        "result."
    )


class AgentStore:
    """Thread-safe SQLite storage for agent runs (shares the history DB file)."""

    __COLUMNS = (
        "id, name, goal, model, status, components, exec_components, channel, "
        "max_steps, max_runtime_seconds, steps_used, result, error, "
        "conversation_id, created_at, started_at, finished_at, updated_at"
    )
    __UPDATABLE = frozenset(
        {"status", "steps_used", "result", "error", "started_at", "finished_at"}
    )

    def __init__(self, path: str = ":memory:") -> None:
        self.__connection = sqlite3.connect(path, check_same_thread=False)
        self.__connection.row_factory = sqlite3.Row
        self.__lock = threading.Lock()
        if path != ":memory:":
            self.__connection.execute("PRAGMA journal_mode=WAL")
            self.__connection.execute("PRAGMA synchronous=NORMAL")
        with self.__connection:
            self.__connection.execute("""
                CREATE TABLE IF NOT EXISTS agent_runs (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    model TEXT NOT NULL,
                    status TEXT NOT NULL,
                    components TEXT NOT NULL DEFAULT '[]',
                    exec_components TEXT NOT NULL DEFAULT '[]',
                    channel TEXT NOT NULL,
                    max_steps INTEGER NOT NULL,
                    max_runtime_seconds INTEGER NOT NULL,
                    steps_used INTEGER NOT NULL DEFAULT 0,
                    result TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    conversation_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    updated_at REAL NOT NULL
                )
                """)

    def close(self) -> None:
        with self.__lock:
            self.__connection.close()

    def create(self, run: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self.__lock, self.__connection:
            self.__connection.execute(
                "INSERT INTO agent_runs (id, name, goal, model, status, components, "
                "exec_components, channel, max_steps, max_runtime_seconds, "
                "conversation_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run["id"],
                    run["name"],
                    run["goal"],
                    run["model"],
                    run.get("status", "queued"),
                    json.dumps(run["components"]),
                    json.dumps(run["exec_components"]),
                    run["channel"],
                    run["max_steps"],
                    run["max_runtime_seconds"],
                    run.get("conversation_id", ""),
                    now,
                    now,
                ),
            )
        return self.get(run["id"])

    def get(self, run_id: str) -> dict[str, Any]:
        with self.__lock:
            row = self.__connection.execute(
                f"SELECT {self.__COLUMNS} FROM agent_runs WHERE id = ?", (run_id,)
            ).fetchone()
        if row is None:
            raise ComponentError(404, f"agent run {run_id} not found")
        return self.__run(row)

    def list(self) -> list[dict[str, Any]]:
        with self.__lock:
            rows = self.__connection.execute(
                f"SELECT {self.__COLUMNS} FROM agent_runs "
                "ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        return [self.__run(row) for row in rows]

    def update(self, run_id: str, **changes: Any) -> dict[str, Any]:
        unknown = set(changes) - self.__UPDATABLE
        if unknown:
            raise ValueError(f"cannot update {sorted(unknown)}")
        if changes:
            assignments = ", ".join(f"{column} = ?" for column in changes)
            with self.__lock, self.__connection:
                result = self.__connection.execute(
                    f"UPDATE agent_runs SET {assignments}, updated_at = ? "
                    "WHERE id = ?",
                    (*changes.values(), time.time(), run_id),
                )
            if result.rowcount == 0:
                raise ComponentError(404, f"agent run {run_id} not found")
        return self.get(run_id)

    def delete(self, run_id: str) -> None:
        with self.__lock, self.__connection:
            result = self.__connection.execute(
                "DELETE FROM agent_runs WHERE id = ?", (run_id,)
            )
        if result.rowcount == 0:
            raise ComponentError(404, f"agent run {run_id} not found")

    def fail_unfinished(self, error: str) -> list[str]:
        """Mark every queued/running/waiting run failed; return their ids."""
        placeholders = ", ".join("?" for _ in ACTIVE_STATUSES)
        now = time.time()
        with self.__lock, self.__connection:
            ids = [
                row["id"]
                for row in self.__connection.execute(
                    f"SELECT id FROM agent_runs WHERE status IN ({placeholders})",
                    tuple(ACTIVE_STATUSES),
                )
            ]
            self.__connection.executemany(
                "UPDATE agent_runs SET status = 'failed', error = ?, "
                "finished_at = ?, updated_at = ? WHERE id = ?",
                [(error, now, now, run_id) for run_id in ids],
            )
        return ids

    def conversation_ids(self) -> set[str]:
        with self.__lock:
            rows = self.__connection.execute(
                "SELECT conversation_id FROM agent_runs WHERE conversation_id != ''"
            ).fetchall()
        return {row["conversation_id"] for row in rows}

    @staticmethod
    def __run(row: sqlite3.Row) -> dict[str, Any]:
        run = dict(row)
        run["components"] = json.loads(run["components"])
        run["exec_components"] = json.loads(run["exec_components"])
        return run


# execute(run, api_key, checkpoint, on_step) -> final report Markdown
Executor = Callable[
    [dict[str, Any], str, Callable[[], None], Callable[[int], None]], str
]


@dataclass
class _Active:
    api_key: str
    stop: threading.Event = field(default_factory=threading.Event)


class AgentRunner:
    """Runs queued agent runs on a fixed pool of worker threads."""

    def __init__(
        self,
        store: AgentStore,
        board: MessageBoard,
        execute: Executor,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
    ) -> None:
        self.store = store
        self.max_concurrent = max_concurrent
        self.__board = board
        self.__execute = execute
        self.__queue: deque[str] = deque()
        self.__active: dict[str, _Active] = {}
        self.__condition = threading.Condition()
        self.__threads: list[threading.Thread] = []
        self.__shutdown = False

    def start(self) -> None:
        """Fail runs left over from a previous process, then start workers."""
        for run_id in self.store.fail_unfinished(RESTART_ERROR):
            self.__post_quietly(run_id, f"Run failed: {RESTART_ERROR}.")
        with self.__condition:
            self.__shutdown = False
        self.__threads = [
            threading.Thread(
                target=self.__worker, name=f"agent-worker-{index}", daemon=True
            )
            for index in range(self.max_concurrent)
        ]
        for thread in self.__threads:
            thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal every run to stop, fail queued runs, and join the workers."""
        with self.__condition:
            self.__shutdown = True
            queued = list(self.__queue)
            self.__queue.clear()
            for run_id in queued:
                self.__active.pop(run_id, None)
            for active in self.__active.values():
                active.stop.set()
            self.__condition.notify_all()
        for run_id in queued:
            self.__finish(run_id, {"status": "failed", "error": SHUTDOWN_ERROR})
        deadline = time.monotonic() + timeout
        for thread in self.__threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        self.__threads = []

    def enqueue(self, run_id: str, api_key: str) -> None:
        with self.__condition:
            if self.__shutdown:
                raise ComponentError(503, "the hub is shutting down")
            self.__active[run_id] = _Active(api_key)
            self.__queue.append(run_id)
            self.__condition.notify()

    def describe(self, run: dict[str, Any]) -> dict[str, Any]:
        with self.__condition:
            active = self.__active.get(run["id"])
        return {**run, "stop_requested": bool(active and active.stop.is_set())}

    def is_active(self, run_id: str) -> bool:
        with self.__condition:
            return run_id in self.__active

    def request_stop(self, run_id: str) -> dict[str, Any]:
        run = self.store.get(run_id)
        with self.__condition:
            if run_id in self.__queue:
                self.__queue.remove(run_id)
                self.__active.pop(run_id, None)
                queued = True
            else:
                active = self.__active.get(run_id)
                if active is None:
                    raise ComponentError(
                        409, f"agent run {run_id} is {run['status']}, not active"
                    )
                active.stop.set()
                queued = False
        if queued:
            self.__finish(
                run_id,
                {"status": "stopped", "error": f"{STOPPED_ERROR} before it started"},
            )
        return self.describe(self.store.get(run_id))

    def __worker(self) -> None:
        while True:
            with self.__condition:
                while not self.__queue and not self.__shutdown:
                    self.__condition.wait()
                if self.__shutdown:
                    return
                run_id = self.__queue.popleft()
                active = self.__active.get(run_id)
            if active is None:
                continue
            try:
                self.__run(run_id, active)
            finally:
                with self.__condition:
                    self.__active.pop(run_id, None)

    def __run(self, run_id: str, active: _Active) -> None:
        try:
            run = self.store.get(run_id)
            if run["status"] != "queued":
                return
            run = self.store.update(run_id, status="running", started_at=time.time())
            self.__post_quietly(
                run_id,
                f"Agent **{run['name']}** started with `{run['model']}`.\n\n"
                f"**Goal**\n\n{run['goal']}",
            )
        except Exception:  # noqa: BLE001 - e.g. the database closed on shutdown
            return
        deadline = time.monotonic() + run["max_runtime_seconds"]

        def checkpoint() -> None:
            if active.stop.is_set():
                raise AgentStopped(SHUTDOWN_ERROR if self.__shutdown else STOPPED_ERROR)
            if time.monotonic() >= deadline:
                raise AgentBudgetExceeded(
                    "runtime budget exceeded: the run used all of its "
                    f"{run['max_runtime_seconds']} seconds"
                )

        def on_step(step: int) -> None:
            self.store.update(run_id, steps_used=step)

        changes: dict[str, Any]
        try:
            result = self.__execute(run, active.api_key, checkpoint, on_step)
            changes = {
                "status": "completed",
                "result": result[:MAX_RESULT_CHARS],
                "error": "",
            }
        except AgentStopped as error:
            changes = {
                "status": "failed" if self.__shutdown else "stopped",
                "error": str(error),
            }
        except ComponentError as error:
            changes = {"status": "failed", "error": str(error)[:MAX_ERROR_CHARS]}
        except Exception:  # noqa: BLE001 - a run must never kill its worker
            changes = {"status": "failed", "error": "unexpected agent error"}
        self.__finish(run_id, changes)

    def __finish(self, run_id: str, changes: dict[str, Any]) -> None:
        try:
            run = self.store.update(run_id, finished_at=time.time(), **changes)
        except Exception:  # noqa: BLE001 - the database may be closed on shutdown
            return
        if run["status"] == "completed":
            result = run["result"]
            if len(result) > MAX_BOARD_RESULT_CHARS:
                result = result[:MAX_BOARD_RESULT_CHARS] + "\n\n… (truncated)"
            text = f"Run completed after {run['steps_used']} steps.\n\n{result}"
        elif run["status"] == "stopped":
            text = f"Run stopped: {run['error']}."
        else:
            text = f"Run failed: {run['error']}"
        self.__post_quietly(run_id, text, run)

    def __post_quietly(
        self, run_id: str, content: str, run: dict[str, Any] | None = None
    ) -> None:
        try:
            run = run or self.store.get(run_id)
            self.__board.post(
                run["channel"],
                f"agent:{run_id}",
                content,
                metadata={"agent_run": run_id, "status": run["status"]},
            )
        except Exception:  # noqa: BLE001 - board posts are best effort
            pass


def new_run_id() -> str:
    return uuid.uuid4().hex
