import base64
import http.client
import itertools
import json
import os
import secrets
import shlex
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from llm_motherboard.agents import (
    ACTIVE_STATUSES,
    DEFAULT_MAX_CONCURRENT,
    MAX_CONCURRENT_CAP,
    REPORT_PROGRESS_TOOL,
    AgentRunner,
    AgentStore,
    agent_system_prompt,
    new_run_id,
    parse_agent_request,
)
from llm_motherboard.component_config import ComponentConfig, import_database
from llm_motherboard.components import ComponentError, ComponentRegistry, Job
from llm_motherboard.history import ChatHistory, ConversationNotFound
from llm_motherboard.integrations import (
    HTTP_METHODS,
    INTEGRATION_TOOLS,
    MCP_PROTOCOL_VERSION,
    MCP_TOOLS,
    Client,
    HttpComponent,
    IntegrationStore,
    McpComponent,
    describe_mcp_tools,
    http_request_tool,
    make_client,
    public_config,
    validate_browser,
    validate_name,
)
from llm_motherboard.webapp import (
    WEBAPP_TOOL_NAMES,
    WEBAPP_TOOLS,
    Browser,
    BrowserStore,
    SessionCheck,
    WebAppComponent,
)
from llm_motherboard.messageboard import MessageBoard, validate_author
from llm_motherboard.skills import FileSkillStore, SkillStore
from llm_motherboard import transcripts
from llm_motherboard.summaries import SummaryStore, excerpt


class ChatProgress:
    """Collects streamed fragments, throttling live transcript writes, and
    notes when the first token arrived."""

    INTERVAL_SECONDS = 0.15

    def __init__(self, write: Callable[[str], None]) -> None:
        self.__write = write
        self.__last_write = float("-inf")
        self.__parts: list[str] = []
        self.__pending = False
        self.first_token_at: float | None = None

    @property
    def content(self) -> str:
        return "".join(self.__parts)

    def first_token(self) -> None:
        if self.first_token_at is None:
            self.first_token_at = time.perf_counter()

    def __call__(self, fragment: str) -> None:
        self.first_token()
        self.__parts.append(fragment)
        now = time.perf_counter()
        if now - self.__last_write < self.INTERVAL_SECONDS:
            self.__pending = True
            return
        self.__last_write = now
        self.__pending = False
        self.__write(self.content)

    def flush(self) -> None:
        if self.__pending:
            self.__pending = False
            self.__write(self.content)


def _sse_events(response: Any) -> Iterator[Any]:
    """Decoded JSON events of a server-sent event stream, up to ``[DONE]``.

    Reads whatever is available rather than line by line, and decodes all
    events of one read with a single ``json.loads``: both are far cheaper
    than per-line work for streams of many small events.
    """
    buffer = b""
    done = False
    while not done:
        chunk = response.read1(65536)
        if chunk:
            lines = (buffer + chunk).split(b"\n")
            buffer = lines.pop()
        else:
            lines, buffer, done = [buffer], b"", True
        payloads = []
        for line in lines:
            if line.startswith(b"data:"):
                data = line[5:].strip()
                if data == b"[DONE]":
                    done = True
                    break
                if data:
                    payloads.append(data)
        if payloads:
            try:
                yield from json.loads(b"[" + b",".join(payloads) + b"]")
            except json.JSONDecodeError as error:
                raise ComponentError(
                    502, "gateway returned an invalid stream event"
                ) from error


def _is_number(value: Any, kind: type | tuple[type, ...] = (int, float)) -> bool:
    """Whether ``value`` is a number of ``kind`` (booleans never count)."""
    return isinstance(value, kind) and not isinstance(value, bool)


def _elapsed_ms(start: float, end: float | None = None) -> int:
    return round(((time.perf_counter() if end is None else end) - start) * 1000)


_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_MAX_CHAT_ATTACHMENTS = 8
_MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
# Text files are inlined into the prompt, so they get a tighter limit.
_MAX_TEXT_ATTACHMENT_BYTES = 1024 * 1024


def _attachment_kind(mime_type: str, data: bytes) -> str | None:
    """Classify attachment bytes as image, pdf, or text; None if unsupported."""
    if mime_type in _IMAGE_MIME_TYPES:
        return "image"
    if mime_type == "application/pdf" or data.startswith(b"%PDF-"):
        return "pdf"
    if mime_type.startswith(("image/", "audio/", "video/")) or b"\x00" in data:
        return None
    # Browsers report many source files as "" or application/octet-stream, so
    # anything that decodes as UTF-8 is accepted as text.
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return "text"


def _chat_attachments(value: Any, role: str) -> list[dict[str, str]]:
    """Validate dashboard chat attachments (base64 data URLs).

    Images and PDFs are passed to the model as content parts; UTF-8 text files
    (source code, logs, CSV, JSON, Markdown, ...) are inlined as text.
    """
    if value is None:
        return []
    if role != "user":
        raise ComponentError(400, "only user messages may have attachments")
    if not isinstance(value, list) or len(value) > _MAX_CHAT_ATTACHMENTS:
        raise ComponentError(
            400, f"attachments must be a list of at most {_MAX_CHAT_ATTACHMENTS} files"
        )
    attachments: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ComponentError(400, "each attachment must be an object")
        name = item.get("name", "file")
        data_url = item.get("data_url")
        if not isinstance(name, str) or not isinstance(data_url, str):
            raise ComponentError(400, "attachment name and data_url must be strings")
        name = name[:200] or "file"
        header, separator, encoded = data_url.partition(",")
        if (
            not separator
            or not header.startswith("data:")
            or not header.endswith(";base64")
        ):
            raise ComponentError(400, "attachments must be base64 data URLs")
        # Drop parameters such as ";charset=utf-8" from the media type.
        mime_type = (
            header.removeprefix("data:").removesuffix(";base64").split(";")[0]
        ).strip().lower() or "application/octet-stream"
        if len(encoded) > _MAX_ATTACHMENT_BYTES * 4 // 3 + 4:
            raise ComponentError(413, f"attachment {name!r} is too large (max 10 MB)")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as error:
            raise ComponentError(
                400, f"attachment {name!r} is not valid base64"
            ) from error
        kind = _attachment_kind(mime_type, data)
        if kind is None:
            raise ComponentError(
                415,
                f"attachment {name!r} ({mime_type}) is not supported; attach "
                "images (PNG, JPEG, GIF, WebP), PDFs, or text files",
            )
        if kind == "text" and len(data) > _MAX_TEXT_ATTACHMENT_BYTES:
            raise ComponentError(
                413, f"text attachment {name!r} is too large (max 1 MB)"
            )
        if kind == "pdf":
            mime_type = "application/pdf"
        elif kind == "text" and not mime_type.startswith("text/"):
            mime_type = (
                mime_type if "json" in mime_type or "xml" in mime_type else "text/plain"
            )
        attachments.append(
            {
                "name": name,
                "kind": kind,
                "mime_type": mime_type,
                "data_url": f"data:{mime_type};base64,{encoded}",
            }
        )
    return attachments


def _attachment_part(attachment: Any) -> dict[str, Any] | None:
    """OpenAI chat content part for one stored attachment."""
    if not isinstance(attachment, dict) or not isinstance(
        attachment.get("data_url"), str
    ):
        return None
    data_url = attachment["data_url"]
    name = str(attachment.get("name") or "file")
    # Attachments stored before kinds existed were always images.
    kind = attachment.get("kind", "image")
    if kind == "image":
        return {"type": "image_url", "image_url": {"url": data_url}}
    if kind == "pdf":
        return {"type": "file", "file": {"filename": name, "file_data": data_url}}
    if kind == "text":
        try:
            text = base64.b64decode(data_url.partition(",")[2]).decode(
                "utf-8", errors="replace"
            )
        except ValueError:
            return None
        fence = "````" if "```" in text else "```"
        return {
            "type": "text",
            "text": f"Attached file `{name}`:\n{fence}\n{text}\n{fence}",
        }
    return None


@dataclass(frozen=True)
class ToolPolicy:
    """Limits what the tools of one model loop may touch.

    ``None`` means no limit beyond each component's own ``allow`` (dashboard
    chat). Agent runs restrict both sets and add extra tool ``handlers``.
    """

    components: frozenset[str] | None = None
    exec_components: frozenset[str] | None = None
    handlers: Mapping[str, Callable[[Any], str]] = field(default_factory=dict)

    def permits_exec(self, name: str) -> bool:
        return self.exec_components is None or name in self.exec_components


@dataclass(frozen=True)
class ChatContext:
    """What the motherboard adds to one chat: OpenAI tools and a system block."""

    tools: list[dict[str, Any]]
    system: str
    skills: int

    @property
    def tool_names(self) -> frozenset[str]:
        return frozenset(tool["function"]["name"] for tool in self.tools)


# Board tool names identify a request whose client attached the hub's MCP tools
# (clients may prefix them, e.g. VS Code's ``mcp_<server>_board_post``).
_HUB_TOOL_MARKER = "board_post"


def _client_tool_names(payload: dict[str, Any]) -> list[str]:
    """Tool names a proxied request offers, for any supported API shape."""
    names: list[str] = []
    for tool in payload.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        if isinstance(function, dict):  # OpenAI chat completions
            names.append(str(function.get("name", "")))
        elif "name" in tool:  # Anthropic messages, OpenAI responses
            names.append(str(tool["name"]))
        for declaration in (
            tool.get("functionDeclarations") or tool.get("function_declarations") or []
        ):  # Gemini
            if isinstance(declaration, dict):
                names.append(str(declaration.get("name", "")))
    return names


def _prepend_openai_chat(payload: dict[str, Any], block: str) -> dict[str, Any]:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise ComponentError(400, "messages must be a list")
    messages = list(messages)
    first = messages[0] if messages else None
    if not (isinstance(first, dict) and first.get("role") == "system"):
        return {
            **payload,
            "messages": [{"role": "system", "content": block}, *messages],
        }
    existing = first.get("content")
    if isinstance(existing, list):
        content: Any = [{"type": "text", "text": block}, *existing]
    else:
        content = f"{block}\n\n{existing}" if existing else block
    messages[0] = {**first, "content": content}
    return {**payload, "messages": messages}


def _prepend_anthropic(payload: dict[str, Any], block: str) -> dict[str, Any]:
    system = payload.get("system")
    if system is None or system == "" or system == []:
        merged: str | list[Any] = block
    elif isinstance(system, str):
        merged = f"{block}\n\n{system}"
    elif isinstance(system, list):
        merged = [{"type": "text", "text": block}, *system]
    else:
        raise ComponentError(400, "system must be a string or a list of content blocks")
    return {**payload, "system": merged}


def _prepend_gemini(payload: dict[str, Any], block: str) -> dict[str, Any]:
    key = (
        "system_instruction" if "system_instruction" in payload else "systemInstruction"
    )
    existing = payload.get(key)
    if existing is None:
        parts: list[Any] = []
    elif isinstance(existing, str):
        parts = [{"text": existing}] if existing else []
    elif isinstance(existing, dict) and isinstance(existing.get("parts", []), list):
        parts = list(existing.get("parts", []))
    else:
        raise ComponentError(
            400, f"{key} must be a string or a content object with parts"
        )
    base = existing if isinstance(existing, dict) else {}
    return {**payload, key: {**base, "parts": [{"text": block}, *parts]}}


def _prepend_responses(payload: dict[str, Any], block: str) -> dict[str, Any]:
    instructions = payload.get("instructions")
    if instructions is not None and not isinstance(instructions, str):
        raise ComponentError(400, "instructions must be a string")
    merged = f"{block}\n\n{instructions}" if instructions else block
    return {**payload, "instructions": merged}


def prepend_system(
    endpoint: str, payload: dict[str, Any], block: str
) -> dict[str, Any]:
    """Put ``block`` ahead of a request's own system text, for any API shape.

    Never adds a competing system message: an existing one is extended
    (string or content-part list). Unknown endpoints are returned unchanged.
    """
    if not block:
        return payload
    if endpoint == "/v1/chat/completions":
        return _prepend_openai_chat(payload, block)
    if endpoint in ("/v1/messages", "/v1/messages/count_tokens"):
        return _prepend_anthropic(payload, block)
    if endpoint == "/v1/responses":
        return _prepend_responses(payload, block)
    if endpoint.startswith("/v1beta/models/") and endpoint.endswith(
        (":generateContent", ":streamGenerateContent", ":countTokens")
    ):
        return _prepend_gemini(payload, block)
    return payload


def _jsonrpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _tool(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    """One OpenAI function tool definition."""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                **({"required": required} if required else {}),
            },
        },
    }


_COMPONENT_ARG = {"type": "string", "description": "Connected component name"}
_READ_TOOLS = (
    _tool(
        "list_files",
        "List files under a relative directory in any connected readable component.",
        {"component": _COMPONENT_ARG, "path": {"type": "string"}},
        ["component", "path"],
    ),
    _tool(
        "read_file",
        "Read a file from any connected readable component using its relative path.",
        {"component": _COMPONENT_ARG, "path": {"type": "string"}},
        ["component", "path"],
    ),
)
_EXEC_TOOLS = (
    _tool(
        "component_exec",
        "Run a shell command in the root of a connected component that allows exec.",
        {
            "component": _COMPONENT_ARG,
            "command": {"type": "string", "description": "Shell command to run"},
        },
        ["component", "command"],
    ),
)
_BOARD_TOOL_LIMIT = 20
_CHANNEL_ARG = {
    "type": "string",
    "description": "Channel name: 1-64 letters, numbers, . _ or -",
}
_BOARD_TOOLS = (
    _tool(
        "board_list",
        "List shared messageboard channels with post counts and the latest activity.",
        {},
        [],
    ),
    _tool(
        "board_read",
        "Read posts from a messageboard channel, oldest first. Without 'after' "
        "returns the most recent posts; with 'after' returns posts newer than "
        "that post id.",
        {
            "channel": _CHANNEL_ARG,
            "after": {"type": "integer", "description": "Only posts with a larger id"},
            "limit": {
                "type": "integer",
                "description": f"Maximum posts (default and max {_BOARD_TOOL_LIMIT})",
            },
        },
        ["channel"],
    ),
    _tool(
        "board_post",
        "Post a Markdown message to a messageboard channel so other agents and "
        "models can see it.",
        {
            "channel": _CHANNEL_ARG,
            "content": {
                "type": "string",
                "description": "Markdown message (max 16 KB)",
            },
            "reply_to": {
                "type": "integer",
                "description": "Id of the post being answered",
            },
        },
        ["channel", "content"],
    ),
)
_BOARD_TOOL_NAMES = frozenset(tool["function"]["name"] for tool in _BOARD_TOOLS)


def client_author(name: str) -> str:
    """Board identity for an outside client, e.g. ``client:VS-Code``."""
    cleaned = "".join(
        char if char.isascii() and (char.isalnum() or char in "._:@-") else "-"
        for char in name.strip()
    ).strip("-")
    return f"client:{cleaned[:64] or 'api'}"


class ComponentHub:
    __SECTION = "components"
    __DEFAULT_API_PORT = 8317
    __POLL_SECONDS = 25.0
    __STALE_AFTER_SECONDS = 90.0
    __MAX_TIMEOUT_SECONDS = 3600.0
    __PAIRING_SECONDS = 120
    __MAX_PARALLEL_TOOLS = 8
    __HISTORY_TOOL_CHARS = 2000
    __METRICS_WINDOW = 50
    __PROXY_TIMEOUT_SECONDS = 600.0
    __PROXY_HEADERS = (
        "Authorization",
        "x-api-key",
        "anthropic-version",
        "anthropic-beta",
        "x-goog-api-key",
        "Accept",
        "User-Agent",
    )
    # Automatic summaries send project files to a model, so they are opt-in.
    __DEFAULT_SUMMARY_INTERVAL = 0.0
    # How often keep_open web apps are checked for a missing or signed-out tab.
    __KEEP_OPEN_SECONDS = 60.0
    __WEB_APPS_CHANNEL = "web-apps"
    __SUMMARY_RETRY_SECONDS = 900.0
    __SUMMARY_FILE_BYTES = 4096
    __SUMMARY_LISTING_BYTES = 6000
    __SUMMARY_SNAPSHOT_BYTES = 24 * 1024
    __SUMMARY_KEY_FILES = (
        "pyproject.toml",
        "package.json",
        "Cargo.toml",
        "go.mod",
        "Makefile",
        "Dockerfile",
        "compose.yaml",
    )
    __SUMMARY_SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__"}
    __BRIEFING_CHARS = 600
    __BOARD_INSTRUCTIONS = (
        "Use the shared messageboard to coordinate with other agents and "
        "models: board_list shows channels, board_read reads a channel, and "
        "board_post posts to one (channels are created on first post). Check "
        "relevant channels before starting work that others may be doing, and "
        "post progress or findings that others may need."
    )
    __LIST_SUMMARY_CHARS = 300
    __SUMMARY_PROMPT = (
        "You summarise software projects that are connected to LLM Motherboard as "
        "components, so that other AI models and agents can quickly understand what "
        "each component enables. Base every statement only on the snapshot you are "
        "given; write 'unknown' instead of guessing. Be concise (under 350 words) "
        "and use exactly this Markdown structure:\n\n"
        "<one plain sentence saying what the project is - no heading or bullet>\n\n"
        "### Capabilities\n- what a model or agent could do or use through this "
        "component\n\n"
        "### Entry points\n- key files and commands to build, test, and run it\n\n"
        "### Caveats\n- limitations, required setup, or permission constraints"
    )
    __WEBAPP_SUMMARY_PROMPT = (
        "You summarise web apps that are connected to LLM Motherboard, so that "
        "other AI models and agents know what they can look up or do in each "
        "app. You are given the text of the app's start page and the API "
        "requests that page makes. Base every statement only on that; write "
        "'unknown' instead of guessing. Be concise (under 350 words) and use "
        "exactly this Markdown structure:\n\n"
        "<one plain sentence saying what the app is for - no heading or bullet>"
        "\n\n### Capabilities\n- what a model or agent could find or do in "
        "this app\n\n"
        "### API endpoints\n- useful requests seen (method and path), with what "
        "each appears to return; only if the app is proxied\n\n"
        "### Caveats\n- limitations, sign-in needs, or areas not seen"
    )

    def __init__(
        self,
        port: int,
        api_port: int,
        api_keys: list[str],
        history_path: str = ":memory:",
        summary_model: str | None = None,
        summary_interval: float = __DEFAULT_SUMMARY_INTERVAL,
        agent_max_concurrent: int = DEFAULT_MAX_CONCURRENT,
        skills_dir: str | None = None,
        components_file: str | None = None,
    ) -> None:
        self.__port = port
        self.__api_port = api_port
        self.__api_keys = api_keys
        self.history = ChatHistory(history_path)
        self.skills: SkillStore | FileSkillStore = SkillStore(history_path)
        if skills_dir is not None:
            # Skills live as Markdown files; skills left in the database are
            # moved there (existing files win).
            legacy = self.skills
            self.skills = FileSkillStore(skills_dir)
            for skill in legacy.list():
                self.skills.import_skill(skill)
                legacy.delete(skill["name"])
            legacy.close()
        self.component_config = ComponentConfig(components_file)
        if history_path != ":memory:":
            import_database(self.component_config, history_path)
        self.summaries = SummaryStore(self.component_config)
        self.board = MessageBoard(history_path)
        self.agents = AgentStore(history_path)
        self.integrations = IntegrationStore(self.component_config)
        self.browsers = BrowserStore(self.component_config)
        self.__clients: dict[str, Client] = {}
        self.__clients_lock = threading.Lock()
        # Web app request headers captured from the browser, by app name.
        self.__webapp_sessions: dict[str, dict[str, str]] = {}
        self.agent_runner = AgentRunner(
            self.agents, self.board, self.__execute_agent, agent_max_concurrent
        )
        self.summary_model = summary_model
        self.summary_interval = summary_interval
        # Minimum delay before the scheduler retries a component that failed.
        self.summary_retry_seconds = self.__SUMMARY_RETRY_SECONDS
        self.__summary_stop = threading.Event()
        self.__summary_tick_lock = threading.Lock()
        self.__summary_thread: threading.Thread | None = None
        self.__keep_open_stop = threading.Event()
        self.__keep_open_thread: threading.Thread | None = None
        self.__sessions: dict[str, SessionCheck] = {}
        self.__sessions_lock = threading.Lock()
        self.__pairings: dict[str, dict[str, Any]] = {}
        self.__pairing_lock = threading.Lock()
        self.__chat_samples: deque[dict[str, Any]] = deque(maxlen=self.__METRICS_WINDOW)
        self.__metrics_lock = threading.Lock()
        self.registry = ComponentRegistry(
            self.__STALE_AFTER_SECONDS, self.component_config, self.integrations.exists
        )
        templates = resources.files("llm_motherboard").joinpath("templates")
        self.__templates = {
            name: templates.joinpath(name).read_text()
            for name in ("connect.sh", "dashboard.html")
        }
        self.__server: ComponentHubServer | None = None

    @classmethod
    def from_config(cls, config_text: str) -> "ComponentHub | None":
        config = yaml.safe_load(config_text) or {}
        section = config.get(cls.__SECTION)
        if not section:
            return None
        port = section.get("port")
        if not _is_number(port, int):
            raise ValueError(f"{cls.__SECTION}.port must be an integer")
        api_keys = [
            str(key) for key in ((config.get("access") or {}).get("api-keys") or [])
        ]
        if not api_keys:
            raise ValueError(f"{cls.__SECTION} requires access.api-keys")
        api_port = (config.get("server") or {}).get("port") or cls.__DEFAULT_API_PORT
        history_path = (config.get("history") or {}).get("path", ":memory:")
        if not isinstance(history_path, str) or not history_path:
            raise ValueError("history.path must be a non-empty string")
        components_file = section.get("file")
        if components_file is None and history_path != ":memory:":
            components_file = str(Path(history_path).with_name("components.yaml"))
        if components_file is not None and (
            not isinstance(components_file, str) or not components_file.strip()
        ):
            raise ValueError(f"{cls.__SECTION}.file must be a file path")
        summary_model = section.get("summary-model")
        if summary_model is not None and (
            not isinstance(summary_model, str) or not summary_model.strip()
        ):
            raise ValueError(f"{cls.__SECTION}.summary-model must be a model id")
        summary_interval = section.get(
            "summary-interval", cls.__DEFAULT_SUMMARY_INTERVAL
        )
        if not _is_number(summary_interval) or summary_interval < 0:
            raise ValueError(
                f"{cls.__SECTION}.summary-interval must be a non-negative number "
                "of seconds"
            )
        skills = config.get("skills") or {}
        if not isinstance(skills, dict):
            raise ValueError("skills must be a mapping")
        skills_dir = skills.get("dir")
        if skills_dir is not None and (
            not isinstance(skills_dir, str) or not skills_dir.strip()
        ):
            raise ValueError("skills.dir must be a directory path")
        agents = config.get("agents") or {}
        if not isinstance(agents, dict):
            raise ValueError("agents must be a mapping")
        max_concurrent = agents.get("max-concurrent", DEFAULT_MAX_CONCURRENT)
        if not _is_number(max_concurrent, int) or not (
            1 <= max_concurrent <= MAX_CONCURRENT_CAP
        ):
            raise ValueError(
                "agents.max-concurrent must be an integer from 1 to "
                f"{MAX_CONCURRENT_CAP}"
            )
        return cls(
            port,
            api_port,
            api_keys,
            history_path,
            summary_model.strip() if summary_model else None,
            float(summary_interval),
            max_concurrent,
            skills_dir,
            components_file,
        )

    @property
    def port(self) -> int:
        return self.__server.server_address[1] if self.__server else self.__port

    @property
    def poll_seconds(self) -> float:
        return self.__POLL_SECONDS

    def board_wait_seconds(self, requested: Any) -> float:
        """Clamp a messageboard long-poll wait to the component poll cap."""
        if requested is None:
            return 0.0
        if not _is_number(requested):
            raise ComponentError(400, "wait must be a number of seconds")
        return max(0.0, min(float(requested), self.__POLL_SECONDS))

    @classmethod
    def board_tools(cls) -> list[dict[str, Any]]:
        """OpenAI tool definitions for the shared messageboard."""
        return list(_BOARD_TOOLS)

    def run_board_tool(self, author: str, name: str, arguments: Any) -> str:
        """Execute one messageboard tool call as ``author``; return its result.

        ``arguments`` may be a dict or a JSON string. Raises ComponentError for
        invalid calls, like the component tools do.
        """
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except json.JSONDecodeError as error:
                raise ComponentError(400, "invalid board tool arguments") from error
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ComponentError(400, "board tool arguments must be an object")
        if name == "board_list":
            return json.dumps({"channels": self.board.channels()})
        if name == "board_read":
            limit = arguments.get("limit")
            if _is_number(limit, int):
                limit = min(limit, _BOARD_TOOL_LIMIT)
            elif limit is None:
                limit = _BOARD_TOOL_LIMIT
            channel = arguments.get("channel")
            posts = self.board.read(channel, arguments.get("after"), limit)
            return json.dumps({"channel": channel, "posts": posts})
        if name == "board_post":
            post = self.board.post(
                arguments.get("channel"),
                author,
                arguments.get("content"),
                arguments.get("reply_to"),
            )
            return json.dumps({"posted": post})
        raise ComponentError(400, f"unknown board tool {name}")

    def start(self) -> None:
        # Fails runs left over from a previous process before accepting requests.
        self.agent_runner.start()
        self.__server = ComponentHubServer(("0.0.0.0", self.__port), self)
        threading.Thread(target=self.__server.serve_forever, daemon=True).start()
        if self.summary_interval > 0:
            self.__summary_stop.clear()
            self.__summary_thread = threading.Thread(
                target=self.__summary_loop, name="component-summaries", daemon=True
            )
            self.__summary_thread.start()
        self.__keep_open_stop.clear()
        self.__keep_open_thread = threading.Thread(
            target=self.__keep_open_loop, name="web-apps-keep-open", daemon=True
        )
        self.__keep_open_thread.start()

    def stop(self) -> None:
        self.__summary_stop.set()
        self.__keep_open_stop.set()
        if self.__keep_open_thread is not None:
            self.__keep_open_thread.join(timeout=5)
            self.__keep_open_thread = None
        if self.__server:
            self.__server.shutdown()
            self.__server.server_close()
        if self.__summary_thread is not None:
            self.__summary_thread.join(timeout=5)
            self.__summary_thread = None
        self.agent_runner.stop(timeout=5)
        self.history.close()
        self.skills.close()
        self.board.close()
        self.agents.close()

    def is_authorized(self, api_key: str) -> bool:
        return api_key in self.__api_keys

    def forward_webapp(
        self,
        name: str,
        method: str,
        target: str,
        headers: Iterable[tuple[str, str]],
        body: bytes,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        """Forward a request to web app ``name`` with its signed-in session."""
        config = self.integrations.get(name)
        if config["type"] != "webapp":
            raise ComponentError(400, f"{name} is not a webapp component")
        return self.__webapp_client(config).forward(method, target, headers, body)

    def dashboard(self) -> str:
        return self.__templates["dashboard.html"]

    def vscode_provider(self) -> bytes:
        return (
            resources.files("llm_motherboard")
            .joinpath("templates", "vscode-provider.vsix")
            .read_bytes()
        )

    def setup_catalog(self, api_key: str) -> dict[str, Any]:
        response = self.__api("models", api_key)
        models = response.get("data")
        if not isinstance(models, list):
            raise ComponentError(502, "gateway returned an invalid model catalog")
        return {
            "api_port": self.__api_port,
            "models": sorted(
                {
                    model["id"]
                    for model in models
                    if isinstance(model, dict) and isinstance(model.get("id"), str)
                }
            ),
        }

    def default_model(
        self, api_key: str, preferred: str | None = None, purpose: str = "use"
    ) -> str:
        """Return ``preferred`` or else the first gateway catalog model."""
        preferred = (preferred or "").strip()
        if preferred:
            return preferred
        models = self.setup_catalog(api_key)["models"]
        if not models:
            raise ComponentError(502, f"gateway has no models to {purpose}")
        return models[0]

    def skills_system_prompt(self, skills: list[dict[str, Any]] | None = None) -> str:
        """Return one system prompt block describing every enabled shared skill."""
        skills = self.skills.enabled() if skills is None else skills
        if not skills:
            return ""
        sections = [
            "Shared skills configured on LLM Motherboard follow. Apply a skill "
            "whenever its description matches the task, and ignore skills that are "
            "not relevant."
        ]
        for skill in skills:
            heading = f"## Skill: {skill['name']}"
            if skill["description"]:
                heading += f"\n{skill['description']}"
            sections.append(f"{heading}\n\n{skill['instructions'].strip()}")
        return "\n\n".join(sections)

    def chat_context(
        self,
        author: str,
        *,
        components: list[dict[str, Any]] | None = None,
        policy: ToolPolicy | None = None,
        extra_system: str = "",
        extra_tools: list[dict[str, Any]] | None = None,
        use_skills: bool = True,
    ) -> ChatContext:
        """The tools and system text every chat on the motherboard gets.

        Dashboard chats, agent runs, and proxied client chats all build their
        context here, so they see the same skills, components, and board.
        ``author`` is who board posts made through these tools appear from.
        """
        policy = policy or ToolPolicy()
        if components is None:
            components = self.registry.list() + self.integration_components()
        tools, tool_instructions = self.__chat_tool_context(
            components, policy.exec_components
        )
        # Only brief on components the tools can actually use.
        usable = [
            item
            for item in components
            if "read" in item.get("allow", [])
            or (
                "exec" in item.get("allow", [])
                and policy.permits_exec(str(item.get("name", "")))
            )
        ]
        briefing = self.component_briefing(usable) if usable else ""
        integration_tools, integration_text = self.__integration_context(
            components, policy
        )
        component_text = (
            "Use connected component tools when useful. "
            + tool_instructions
            + " If no component is specified, choose the most relevant one based on "
            "the user's request. Do not claim capabilities beyond the tools "
            "available in this chat." + (f"\n\n{briefing}" if briefing else "")
            if tools
            else ""
        )
        skills = self.skills.enabled() if use_skills else []
        system = "\n\n".join(
            part
            for part in (
                extra_system.strip(),
                component_text,
                integration_text,
                f"{self.__BOARD_INSTRUCTIONS} You post as {author}.",
                self.skills_system_prompt(skills),
            )
            if part
        )
        # Messageboard tools are always available, with or without components.
        return ChatContext(
            [*tools, *integration_tools, *self.board_tools(), *(extra_tools or [])],
            system,
            len(skills),
        )

    def mcp_request(self, message: Any, author: str) -> dict[str, Any] | None:
        """Answer one JSON-RPC message for the hub's MCP server.

        The server offers exactly the tools of :meth:`chat_context`, run the same
        way as in dashboard chats, so outside clients behave like any other chat.
        Returns None for notifications.
        """
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, -32600, "invalid JSON-RPC request")
        request_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}
        if request_id is None:
            return None  # notifications/initialized and friends need no answer
        if not isinstance(params, dict):
            return _jsonrpc_error(request_id, -32602, "params must be an object")
        if method == "initialize":
            requested = params.get("protocolVersion")
            result: dict[str, Any] = {
                "protocolVersion": (
                    requested if isinstance(requested, str) else MCP_PROTOCOL_VERSION
                ),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "llm-motherboard", "version": "0.1"},
                "instructions": self.chat_context(author, use_skills=False).system,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": tool["function"]["name"],
                        "description": tool["function"].get("description", ""),
                        "inputSchema": tool["function"].get(
                            "parameters", {"type": "object"}
                        ),
                    }
                    for tool in self.chat_context(author).tools
                ]
            }
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(arguments, dict):
                return _jsonrpc_error(
                    request_id, -32602, "name and an arguments object are required"
                )
            if name not in self.chat_context(author).tool_names:
                return _jsonrpc_error(request_id, -32602, f"unknown tool {name}")
            status, text, _ = self.__execute_tool(
                {
                    "name": name,
                    "component": arguments.get("component"),
                    "arguments": arguments,
                    "author": author,
                }
            )
            result = {
                "content": [{"type": "text", "text": text}],
                "isError": status != "complete",
            }
        else:
            return _jsonrpc_error(request_id, -32601, f"unknown method {method}")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def list_components(
        self, include_disconnected: bool = False
    ) -> list[dict[str, Any]]:
        """Connected shell components, each with its stored summary state,
        followed by the hub-managed integration components. With
        include_disconnected, shell components that went away are listed too
        (marked connected=False) so the dashboard can offer a reconnect."""
        components: list[dict[str, Any]] = [
            {**item, "connected": True} for item in self.registry.list()
        ]
        if include_disconnected:
            components += [
                {**item, "connected": False} for item in self.registry.disconnected()
            ]
        stored = {item["name"]: item for item in self.summaries.list()}
        for component in components:
            summary = stored.get(str(component["name"]))
            text = summary["summary"] if summary else ""
            component.update(
                {
                    "type": "shell",
                    "summary": excerpt(text, self.__LIST_SUMMARY_CHARS),
                    "headline": summary["headline"] if summary else "",
                    "dirty": bool(summary and summary["dirty"]),
                    "summarized_at": summary["generated_at"] if summary else None,
                    "summary_model": summary["model"] if summary else "",
                    "summary_error": summary["error"] if summary else "",
                }
            )
        for item in self.integration_components():
            description = item["description"]
            summary = stored.get(item["name"]) if item["type"] == "webapp" else None
            text = summary["summary"] if summary else ""
            components.append(
                {
                    **item,
                    "connected": True,
                    "connected_at": item["created_at"],
                    "last_seen": None,
                    "fingerprint": "",
                    "summary": excerpt(text or description, self.__LIST_SUMMARY_CHARS),
                    "headline": (summary["headline"] if text else "")
                    or (description.splitlines()[0] if description else ""),
                    "dirty": bool(summary and summary["dirty"]),
                    "summarized_at": summary["generated_at"] if summary else None,
                    "summary_model": summary["model"] if summary else "",
                    "summary_error": summary["error"] if summary else "",
                }
            )
        return components

    # Integration components (hub-managed HTTP APIs and MCP servers).

    def __integration_client(self, name: str) -> Client:
        config = self.integrations.get(name)
        if config["type"] == "webapp":
            return self.__webapp_client(config)
        with self.__clients_lock:
            client = self.__clients.get(name)
            if client is None or client.config["updated_at"] != config["updated_at"]:
                client = make_client(config)
                self.__clients[name] = client
            return client

    def __webapp_client(self, config: dict[str, Any]) -> WebAppComponent:
        # Stateless and cheap, so built per call: browser edits apply at once.
        browser = self.browsers.get(config["browser"])
        return WebAppComponent(
            config,
            Browser(browser["url"], browser["timeout"]),
            self.__webapp_sessions,
        )

    def __drop_client(self, name: str) -> None:
        with self.__clients_lock:
            self.__clients.pop(name, None)

    def __public_integration(self, config: dict[str, Any]) -> dict[str, Any]:
        item = public_config(config)
        if config["type"] == "webapp":
            check = self.__sessions.get(config["name"])
            item["session"] = (
                None
                if check is None
                else {"status": check.status, "needs_you": check.needs_you}
            )
        if config["type"] == "mcp":
            with self.__clients_lock:
                client = self.__clients.get(config["name"])
            tools = (
                client.cached_tools
                if client is not None
                and client.config["updated_at"] == config["updated_at"]
                else None
            )
            item["tools"] = (
                None
                if tools is None
                else [
                    {
                        "name": tool.get("name"),
                        "description": str(tool.get("description") or ""),
                    }
                    for tool in tools
                ]
            )
        return item

    def list_integrations(self) -> list[dict[str, Any]]:
        """Integration components with secret header values masked."""
        return [self.__public_integration(item) for item in self.integrations.list()]

    def get_integration(self, name: str) -> dict[str, Any]:
        return self.__public_integration(self.integrations.get(name))

    def create_integration(self, request: dict[str, Any]) -> dict[str, Any]:
        name = request.get("name")
        if isinstance(name, str) and self.registry.is_connected(name):
            raise ComponentError(
                409, f"component name {name} is used by a connected shell component"
            )
        self.__require_browser(request)
        config = self.integrations.create(request)
        self.__drop_client(config["name"])
        return self.__public_integration(config)

    def update_integration(self, name: str, request: dict[str, Any]) -> dict[str, Any]:
        self.__require_browser(request)
        config = self.integrations.update(name, request)
        self.__drop_client(name)
        if config["type"] == "webapp":
            self.summaries.mark_dirty(name, "configuration changed")
        return self.__public_integration(config)

    def delete_integration(self, name: str) -> None:
        self.integrations.delete(name)
        self.__drop_client(name)
        self.summaries.delete(name)

    def __require_browser(self, request: dict[str, Any]) -> None:
        browser = request.get("browser") if isinstance(request, dict) else None
        if isinstance(browser, str):
            self.browsers.get(browser)

    def put_browser(self, name: str, request: Any) -> dict[str, Any]:
        return self.browsers.put(
            validate_name(name, "browser"), validate_browser(request)
        )

    def delete_browser(self, name: str) -> None:
        users = [
            item["name"]
            for item in self.integrations.list()
            if item.get("browser") == name
        ]
        if users:
            raise ComponentError(
                409, f"browser {name} is used by web apps: {', '.join(users)}"
            )
        self.browsers.delete(name)

    def test_integration(self, name: str) -> dict[str, Any]:
        """http: GET the base URL; mcp: initialize and list tools; webapp:
        reach the browser and count the app's tabs."""
        client = self.__integration_client(name)
        return {"name": name, "type": client.config["type"], **client.test()}

    def integration_components(self) -> list[dict[str, Any]]:
        """Integration components shaped like ``/components`` entries."""
        return [{"root": item["url"], **item} for item in self.list_integrations()]

    def __integration_context(
        self, components: list[dict[str, Any]], policy: ToolPolicy
    ) -> tuple[list[dict[str, Any]], str]:
        """Tools and system text for the http/mcp components visible to a run."""
        tools: list[dict[str, Any]] = []
        sections: list[str] = []
        methods: set[str] = set()
        http_lines: list[str] = []
        for item in components:
            if item.get("type") != "http":
                continue
            name = str(item["name"])
            allowed = [
                method
                for method in item.get("allow_methods", [])
                if method == "GET" or policy.permits_exec(name)
            ]
            if not allowed:
                continue
            methods.update(allowed)
            description = excerpt(item.get("description", ""), self.__BRIEFING_CHARS)
            http_lines.append(
                f"- {name} [{', '.join(allowed)}]: {description or 'no description'}"
            )
        if http_lines:
            tools.append(
                http_request_tool(
                    [method for method in HTTP_METHODS if method in methods]
                )
            )
            sections.append(
                "HTTP API components (call them with http_request; paths are "
                "relative to each component's base URL and authentication is added "
                "for you; only the listed methods are allowed):\n"
                + "\n".join(http_lines)
            )
        mcp_lines: list[str] = []
        for item in components:
            if item.get("type") != "mcp":
                continue
            name = str(item["name"])
            description = excerpt(item.get("description", ""), self.__BRIEFING_CHARS)
            mcp_lines.append(f"- {name}: {description or 'no description'}")
            mcp_lines.append(self.__mcp_listing(name))
        if mcp_lines:
            tools.extend(MCP_TOOLS)
            sections.append(
                "MCP server components (call their tools with mcp_call; "
                "mcp_list_tools shows full input schemas; * marks required "
                "arguments):\n" + "\n".join(mcp_lines)
            )
        summaries = {item["name"]: item for item in self.summaries.list()}
        webapp_lines = [
            f"- {item['name']} ({item['url']})"
            + (" [proxy]" if item.get("curl") else "")
            + ": "
            + self.__webapp_briefing(item, summaries.get(item["name"]))
            for item in components
            if item.get("type") == "webapp"
        ]
        if webapp_lines:
            tools.extend(WEBAPP_TOOLS)
            sections.append(
                "Web app components (signed in as the user in a browser: "
                "webapp_tabs lists the app's open tabs, webapp_read reads a "
                "tab's text, webapp_open opens a page of the app). Apps marked "
                "[proxy] also take any HTTP request as the user: from a "
                "component shell, send it to "
                '"$MOTHERBOARD_URL/webapps/<name>/<path and query>" with '
                '-H "Authorization: Bearer $MOTHERBOARD_TOKEN"; the hub '
                "attaches the session and relays the response unchanged:\n"
                + "\n".join(webapp_lines)
            )
        return tools, "\n\n".join(sections)

    def __webapp_briefing(
        self, item: dict[str, Any], summary: dict[str, Any] | None
    ) -> str:
        if summary and summary["summary"]:
            text = excerpt(summary["summary"], self.__BRIEFING_CHARS)
            return text + (" (summary may be out of date)" if summary["dirty"] else "")
        return (
            excerpt(item.get("description", ""), self.__BRIEFING_CHARS)
            or "no description"
        )

    def __mcp_listing(self, name: str) -> str:
        """An MCP component's tools for the system text, from cache only.

        Never waits on the network: without a cached list a background fetch
        starts and the model is told to call mcp_list_tools for this turn.
        """
        try:
            client = self.__integration_client(name)
            if not isinstance(client, McpComponent):
                return "  (tools unavailable)"
            tools = client.cached_tools
            if tools is not None:
                return describe_mcp_tools(tools)
            failure = client.recent_failure()
            if failure is not None:
                return f"  (tool list unavailable: {excerpt(str(failure), 300)})"
            client.prefetch()
            return "  (tools loading — call mcp_list_tools)"
        except Exception as error:  # noqa: BLE001 - never break the chat
            return f"  (tools unavailable: {type(error).__name__})"

    def __integration_tool(
        self, tool_name: str, arguments: Any, policy: ToolPolicy
    ) -> str:
        if not isinstance(arguments, dict):
            raise ComponentError(400, "tool arguments must be an object")
        name = arguments.get("component")
        if not isinstance(name, str) or not name:
            raise ComponentError(400, "agent must choose a component")
        if policy.components is not None and name not in policy.components:
            raise ComponentError(
                403, f"component {name} is not permitted for this agent run"
            )
        client = self.__integration_client(name)
        expected = (
            "http"
            if tool_name == "http_request"
            else "webapp" if tool_name in WEBAPP_TOOL_NAMES else "mcp"
        )
        if client.config["type"] != expected:
            raise ComponentError(400, f"component {name} is not a {expected} component")
        if isinstance(client, WebAppComponent):
            if tool_name == "webapp_tabs":
                return client.tabs()
            if tool_name == "webapp_read":
                return client.read(arguments.get("tab"), arguments.get("offset", 0))
            return client.open(arguments.get("path"))
        if isinstance(client, HttpComponent):
            method = arguments.get("method", "GET")
            if not isinstance(method, str) or not method.strip():
                raise ComponentError(400, "method must be an HTTP method")
            method = method.strip().upper()
            # Like component_exec, anything that may change state needs an
            # exec grant in agent runs.
            if method != "GET" and not policy.permits_exec(name):
                raise ComponentError(
                    403,
                    f"{method} requests to component {name} are not permitted for "
                    "this agent run (only GET without an exec grant)",
                )
            return client.request(
                method,
                arguments.get("path"),
                arguments.get("query"),
                arguments.get("body"),
                arguments.get("headers"),
            )
        if tool_name == "mcp_list_tools":
            return client.list_tools_text(arguments.get("refresh") is True)
        return client.call_tool(arguments.get("tool"), arguments.get("arguments"))

    def component_briefing(self, components: list[dict[str, Any]] | None = None) -> str:
        """Describe what each connected component enables, for model prompts."""
        components = self.registry.list() if components is None else components
        if not components:
            return ""
        # One query for all summaries instead of one per component.
        summaries = {item["name"]: item for item in self.summaries.list()}
        lines = ["What each connected component enables:"]
        for component in components:
            name = str(component.get("name", ""))
            allow = ", ".join(component.get("allow", []))
            stored = summaries.get(name)
            if stored and stored["summary"]:
                text = excerpt(stored["summary"], self.__BRIEFING_CHARS)
                if stored["dirty"]:
                    text += " (summary may be out of date)"
            else:
                text = "no summary yet; inspect it with the tools if relevant."
            lines.append(f"- {name} [{allow}]: {text}")
        return "\n".join(lines)

    def update_fingerprint(self, component: Any, fingerprint: str | None) -> None:
        """Record a connector-reported content fingerprint; flag changes dirty."""
        if fingerprint is None:
            return  # Older connectors never send one.
        fingerprint = fingerprint.strip()[:128]
        if not fingerprint or not fingerprint.isprintable():
            return
        if fingerprint == component.fingerprint:
            return
        component.fingerprint = fingerprint
        self.summaries.observe_fingerprint(component.name, fingerprint)

    def job_completed(self, name: str, job: Job) -> None:
        """Flag a component's summary stale after jobs that may change it."""
        if (job.kind == "write" and job.status == 0) or job.kind == "exec":
            self.summaries.mark_dirty(name, f"{job.kind} job")

    def mark_summary_dirty(self, name: str, reason: str = "") -> dict[str, Any]:
        summarized = self.summaries.mark_dirty(name, reason[:200] or "requested")
        return {"name": name, "dirty": True, "summarized": summarized}

    def summary_settings(self) -> dict[str, Any]:
        """Which model summaries use, and where that choice comes from."""
        selected = self.summaries.model()
        if selected:
            source = "dashboard"
        elif self.summary_model:
            source = "config"
        else:
            source = "catalog"
        return {
            "model": selected,
            "config_model": self.summary_model,
            "source": source,
        }

    def set_summary_model(self, model: Any) -> dict[str, Any]:
        """Choose the summary model; ``None`` or "" falls back to config/catalog."""
        if model is not None and not isinstance(model, str):
            raise ComponentError(400, "model must be a string or null")
        model = (model or "").strip()
        if len(model) > 200 or any(ord(char) < 32 for char in model):
            raise ComponentError(400, "model must be a model id")
        self.summaries.set_model(model or None)
        return self.summary_settings()

    def get_summary(self, name: str) -> dict[str, Any]:
        summary = self.summaries.get(name)
        if summary is None:
            raise ComponentError(404, f"component {name} has never been summarized")
        return summary

    def summarize_component(
        self, name: str, api_key: str, model: str | None = None
    ) -> dict[str, Any]:
        """Generate and store a summary of a connected component.

        The snapshot is gathered through the component itself (list + read jobs),
        so only what its ``allow`` permits is used. Failures are recorded on the
        stored summary, which keeps its previous text. Web apps are summarized
        from a survey of their start page in the browser.
        """
        if self.integrations.exists(name):
            config = self.integrations.get(name)
            if config["type"] != "webapp":
                raise ComponentError(
                    400,
                    f"component {name} is an integration; its description is its "
                    "briefing",
                )
            generation = self.summaries.begin_generation(name)
            content, used = self.__generate_summary(
                name,
                api_key,
                model,
                self.__WEBAPP_SUMMARY_PROMPT,
                self.__webapp_client(config).survey,
            )
            self.summaries.save(name, content, "", used, generation)
            return self.get_summary(name)
        component = self.registry.get(name)
        if "read" not in component.allow:
            raise ComponentError(
                403, f"component {name} does not allow read, so it cannot be summarized"
            )
        fingerprint = component.fingerprint
        generation = self.summaries.begin_generation(name)
        content, used = self.__generate_summary(
            name,
            api_key,
            model,
            self.__SUMMARY_PROMPT,
            lambda: self.__component_snapshot(component),
        )
        self.summaries.save(name, content, fingerprint, used, generation)
        if (component.fingerprint or "") != (fingerprint or ""):
            # The content changed while the summary was being generated.
            self.summaries.mark_dirty(name, "content changed")
        return self.get_summary(name)

    def __generate_summary(
        self,
        name: str,
        api_key: str,
        model: str | None,
        prompt: str,
        snapshot: Callable[[], str],
    ) -> tuple[str, str]:
        """Summary text and the model used; failures are recorded on ``name``."""
        try:
            material = snapshot()
            chosen = self.default_model(
                api_key,
                (model or "").strip() or self.summaries.model() or self.summary_model,
                "summarize with",
            )
            response = self.__api(
                "chat/completions",
                api_key,
                {
                    "model": chosen,
                    "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": material},
                    ],
                    "stream": False,
                },
            )
            content = self.__completion_message(response).get("content")
            if not isinstance(content, str) or not content.strip():
                raise ComponentError(502, "gateway returned an empty summary")
        except ComponentError as error:
            self.summaries.record_error(name, str(error))
            raise
        return content, chosen

    def __component_snapshot(self, component: Any) -> str:
        root = os.path.normpath(component.root)
        job = component.submit(Job("list", ".", b"", self.timeout(None)))
        if job.status != 0:
            raise ComponentError(
                502,
                "component could not list its files: "
                + job.output.decode("utf-8", "replace")[:500],
            )
        files: list[str] = []
        for line in job.output.decode("utf-8", "replace").splitlines():
            path = line.strip()
            if not path:
                continue
            if os.path.isabs(path):
                path = os.path.relpath(os.path.normpath(path), root)
            path = path.removeprefix("./")
            if path.startswith("..") or set(path.split("/")) & self.__SUMMARY_SKIP_DIRS:
                continue
            files.append(path)
        files.sort()
        top_level = [path for path in files if "/" not in path]
        readmes = sorted(
            (path for path in top_level if path.lower().startswith("readme")),
            key=lambda path: (path.lower() != "readme.md", path),
        )
        wanted = readmes[:1] + [
            path for path in self.__SUMMARY_KEY_FILES if path in top_level
        ]
        listing = "\n".join(files)
        if len(listing) > self.__SUMMARY_LISTING_BYTES:
            listing = listing[: self.__SUMMARY_LISTING_BYTES] + "\n… (truncated)"
        sections = [
            f"Component: {component.name}\nProject root: {component.root}\n"
            f"Permissions granted to the motherboard: {', '.join(sorted(component.allow))}",
            f"## Files (top two levels)\n{listing or '(no files)'}",
        ]
        used = sum(len(section) for section in sections)
        for path in wanted:
            budget = min(
                self.__SUMMARY_FILE_BYTES, self.__SUMMARY_SNAPSHOT_BYTES - used
            )
            if budget <= 200:
                break
            read = component.submit(Job("read", path, b"", self.timeout(None)))
            if read.status != 0:
                continue
            text = read.output[:budget].decode("utf-8", "ignore")
            if len(read.output) > budget:
                text += "\n… (truncated)"
            section = f"## File: {path}\n```\n{text}\n```"
            sections.append(section)
            used += len(section)
        return "\n\n".join(sections)

    def run_summary_tick(self) -> list[dict[str, str]]:
        """Regenerate missing or dirty summaries of connected components.

        Runs one generation at a time; components whose last attempt failed are
        retried only after ``summary_retry_seconds``. Returns what was attempted.
        """
        if not self.__api_keys or not self.__summary_tick_lock.acquire(blocking=False):
            return []
        attempted: list[dict[str, str]] = []
        # http/mcp integrations are never summarized: their description and
        # tool list serve as the briefing.
        shells = [
            str(item["name"])
            for item in self.registry.list()
            if "read" in item["allow"]
        ]
        webapps = [
            item["name"]
            for item in self.integrations.list()
            if item["type"] == "webapp"
        ]
        try:
            for name in sorted(shells + webapps):
                if self.__summary_stop.is_set():
                    break
                stored = self.summaries.get(name)
                if stored and stored["summary"] and not stored["dirty"]:
                    continue
                if (
                    stored
                    and stored["error_at"]
                    and time.time() - stored["error_at"] < self.summary_retry_seconds
                ):
                    continue
                try:
                    self.summarize_component(name, self.__api_keys[0])
                    attempted.append({"name": name, "status": "complete"})
                except ComponentError as error:
                    attempted.append(
                        {"name": name, "status": "error", "error": str(error)}
                    )
        finally:
            self.__summary_tick_lock.release()
        return attempted

    def keep_web_apps_open(self) -> dict[str, SessionCheck]:
        """Check each keep_open web app; post when one first needs the user."""
        with self.__sessions_lock:
            for config in self.integrations.list():
                if not config.get("keep_open"):
                    continue
                name = config["name"]
                previous = self.__sessions.get(name, SessionCheck("unchecked", False))
                try:
                    check = self.__webapp_client(config).keep_signed_in(previous)
                except ComponentError as error:
                    check = SessionCheck(str(error), True, previous.tab)
                if check.needs_you and not previous.needs_you:
                    self.board.post(
                        self.__WEB_APPS_CHANNEL,
                        "hub",
                        f"Web app {name} needs you: {check.status}. "
                        f"Sign in at {config['url']} in browser {config['browser']}.",
                    )
                self.__sessions[name] = check
            return dict(self.__sessions)

    def __keep_open_loop(self) -> None:
        while not self.__keep_open_stop.wait(self.__KEEP_OPEN_SECONDS):
            try:
                self.keep_web_apps_open()
            except Exception:  # noqa: BLE001 - keep the checker alive
                pass

    def __summary_loop(self) -> None:
        while not self.__summary_stop.wait(self.summary_interval):
            try:
                self.run_summary_tick()
            except Exception:  # noqa: BLE001 - keep the scheduler alive
                pass

    def __proxy_system(
        self, payload: dict[str, Any], headers: Any, use_skills: bool
    ) -> tuple[str, int]:
        """System block for a proxied request, and how many skills it applies.

        A client that attached the hub's MCP tools gets the full chat context,
        exactly like dashboard chats and agents. Any other client only gets the
        skills: describing tools it cannot call would mislead the model.
        """
        names = _client_tool_names(payload)
        if any(name.endswith(_HUB_TOOL_MARKER) for name in names):
            context = self.chat_context(
                client_author(transcripts.client_of(headers)), use_skills=use_skills
            )
            return context.system, context.skills
        skills = self.skills.enabled() if use_skills else []
        return self.skills_system_prompt(skills), len(skills)

    def proxy_gateway(
        self,
        method: str,
        path: str,
        headers: Any,
        body: bytes,
        use_skills: bool = True,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, int]:
        """Forward one request to the gateway with the motherboard context added.

        Returns the open connection, the response (so the caller can relay the
        body incrementally; the caller must close the connection), and how many
        skills were applied.
        """
        endpoint = "/" + urllib.parse.urlsplit(path).path.strip("/")
        applied = 0
        data: bytes | None = None
        if method == "POST":
            try:
                payload = json.loads(body or b"{}")
            except json.JSONDecodeError as error:
                raise ComponentError(400, f"invalid JSON body: {error}") from error
            if not isinstance(payload, dict):
                raise ComponentError(400, "JSON body must be an object")
            system, applied = self.__proxy_system(payload, headers, use_skills)
            updated = prepend_system(endpoint, payload, system)
            # Forward the original bytes untouched when nothing was injected.
            data = (
                (body or b"{}") if updated is payload else json.dumps(updated).encode()
            )
        forward = {
            name: value
            for name in self.__PROXY_HEADERS
            if (value := headers.get(name)) is not None
        }
        if data is not None:
            forward["Content-Type"] = "application/json"
            forward["Content-Length"] = str(len(data))
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.__api_port, timeout=self.__PROXY_TIMEOUT_SECONDS
        )
        try:
            connection.request(method, path, body=data, headers=forward)
            response = connection.getresponse()
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            raise ComponentError(502, "gateway API is unavailable") from error
        return connection, response, applied

    def record_relay(
        self,
        path: str,
        headers: Any,
        body: bytes,
        status: int,
        response: bytes,
        stream: bool,
    ) -> str | None:
        """Record a relayed model request as a conversation; never raises."""
        endpoint = "/" + urllib.parse.urlsplit(path).path.strip("/")
        if not transcripts.recordable(endpoint):
            return None
        if (headers.get("X-Motherboard-Record") or "").strip().lower() in {
            "off",
            "0",
            "false",
            "none",
        }:
            return None
        try:
            payload = json.loads(body or b"{}")
            if not isinstance(payload, dict):
                return None
            sent = transcripts.parse_request(endpoint, payload)
            if not any(role == "user" for role, _ in sent):
                return None
            received = transcripts.parse_response(endpoint, status, response, stream)
            return self.history.record_external(
                transcripts.client_of(headers),
                transcripts.thread_of(sent),
                transcripts.title_of(sent),
                transcripts.model_of(endpoint, payload),
                sent + received,
            )
        except Exception:  # noqa: BLE001 - recording must never break relaying
            return None

    def list_conversations(self) -> list[dict[str, Any]]:
        """Every conversation the motherboard has seen, tagged with its origin."""
        runs = {
            run["conversation_id"]: run
            for run in self.agents.list()
            if run.get("conversation_id")
        }
        conversations = []
        for item in self.history.list():
            run = runs.get(item["id"])
            if run is not None:
                item = {
                    **item,
                    "source": "agent",
                    "client": run["name"],
                    "agent_id": run["id"],
                    "agent_status": run["status"],
                }
            conversations.append(item)
        return conversations

    def complete_chat(
        self,
        api_key: str,
        conversation_id: str,
        model: str | None = None,
    ) -> dict[str, Any]:
        try:
            conversation = self.history.get(conversation_id)
        except KeyError as error:
            raise ComponentError(404, "conversation not found") from error
        if conversation_id in self.agents.conversation_ids():
            raise ComponentError(
                409, "this conversation belongs to an agent run; use /agents"
            )
        if conversation.get("source") == "integration":
            raise ComponentError(
                409,
                "this conversation was recorded from an integration; it is read-only",
            )
        model = model if model is not None else conversation["model"]
        if not model.strip():
            raise ComponentError(400, "model is required")
        self.__run_model_loop(
            api_key,
            conversation,
            model,
            components=self.registry.list() + self.integration_components(),
            author=f"chat:{conversation_id}",
        )
        return self.history.get(conversation_id)

    def __run_model_loop(
        self,
        api_key: str,
        conversation: dict[str, Any],
        model: str,
        *,
        components: list[dict[str, Any]],
        author: str,
        policy: ToolPolicy | None = None,
        max_rounds: int | None = None,
        extra_system: str = "",
        extra_tools: list[dict[str, Any]] | None = None,
        checkpoint: Callable[[], None] | None = None,
        on_round: Callable[[int], None] | None = None,
        exhausted_message: str = "",
        record_metrics: bool = True,
    ) -> str:
        """Run the model <-> tool loop on a stored conversation.

        Shared by dashboard chat and agent runs. Progress (statuses, live
        streaming, tool steps, timings) is written to the conversation; the
        final assistant reply is appended to it and returned. ``checkpoint`` is
        called before every model call and tool batch and may raise to stop.
        """
        conversation_id = conversation["id"]
        policy = policy or ToolPolicy()
        started = time.perf_counter()
        rounds: list[dict[str, Any]] = []
        timings: dict[str, Any] = {"rounds": rounds}
        outcome = "error"
        live_id = self.history.append_live_status(
            conversation_id,
            json.dumps({"status": "thinking", "model": model}),
        )

        try:
            # Context building may fail too (e.g. a hostile integration);
            # the handlers below then clean up the live row.
            context = self.chat_context(
                author,
                components=components,
                policy=policy,
                extra_system=extra_system,
                extra_tools=extra_tools,
            )
            tools = context.tools
            gateway_messages = prepend_system(
                "/v1/chat/completions",
                {"messages": self.__history_messages(conversation["messages"])},
                context.system,
            )["messages"]
            round_indexes = (
                itertools.count() if max_rounds is None else range(max_rounds)
            )
            for round_index in round_indexes:
                if checkpoint is not None:
                    checkpoint()
                if on_round is not None:
                    on_round(round_index + 1)
                self.history.append_status(
                    conversation_id,
                    json.dumps(
                        {
                            "status": "model_round",
                            "model": model,
                            "round": round_index + 1,
                        }
                    ),
                )
                payload: dict[str, Any] = {
                    "model": model,
                    "messages": gateway_messages,
                }
                if tools:
                    payload["tools"] = tools
                    payload["tool_choice"] = "auto"
                progress = ChatProgress(
                    lambda content: self.history.update_live_status(
                        conversation_id,
                        live_id,
                        json.dumps(
                            {
                                "status": "streaming",
                                "model": model,
                                "content": content[-12000:],
                            }
                        ),
                    )
                )
                round_started = time.perf_counter()
                round_timing: dict[str, Any] = {"round": round_index + 1}
                rounds.append(round_timing)
                try:
                    message = self.__stream_completion(api_key, payload, progress)
                finally:
                    progress.flush()
                    round_timing["model_ms"] = _elapsed_ms(round_started)
                    if progress.first_token_at is not None:
                        round_timing["ttft_ms"] = _elapsed_ms(
                            round_started, progress.first_token_at
                        )
                calls = message.get("tool_calls")
                if not calls:
                    content = message.get("content")
                    if not isinstance(content, str):
                        raise ComponentError(
                            502, "gateway returned an invalid chat completion"
                        )
                    timings["total_ms"] = _elapsed_ms(started)
                    self.history.append_status(
                        conversation_id,
                        json.dumps(
                            {"status": "complete", "model": model, "timings": timings}
                        ),
                    )
                    self.history.delete_live_status(conversation_id, live_id)
                    self.history.append(
                        conversation_id, [("assistant", content)], model=model
                    )
                    outcome = "complete"
                    return content
                gateway_messages.append(message)
                if checkpoint is not None:
                    checkpoint()
                tool_details = [
                    {
                        "name": call.get("function", {}).get("name", "workspace tool"),
                        "arguments": call.get("function", {}).get("arguments", "{}"),
                    }
                    for call in calls
                    if isinstance(call, dict)
                ]
                self.history.append_status(
                    conversation_id,
                    json.dumps(
                        {
                            "status": "tool_calls",
                            "model": model,
                            "round": round_index + 1,
                            "tools": tool_details,
                            "detail": message.get("content") or "",
                        }
                    ),
                )
                tools_started = time.perf_counter()
                round_timing["tool_ms"] = self.__run_agent_tools(
                    conversation_id,
                    calls,
                    gateway_messages,
                    author=author,
                    policy=policy,
                )
                round_timing["tool_wall_ms"] = _elapsed_ms(tools_started)
            raise ComponentError(502, exhausted_message)
        except ComponentError as error:
            self.history.delete_live_status(conversation_id, live_id)
            self.history.append_status(
                conversation_id,
                json.dumps({"status": "error", "model": model, "message": str(error)}),
            )
            raise
        except Exception:
            self.history.delete_live_status(conversation_id, live_id)
            self.history.append_status(
                conversation_id,
                json.dumps(
                    {
                        "status": "error",
                        "model": model,
                        "message": "unexpected completion error",
                    }
                ),
            )
            raise
        finally:
            timings.setdefault("total_ms", _elapsed_ms(started))
            if record_metrics:
                self.__record_chat_sample(model, outcome, timings)

    def list_agents(self) -> list[dict[str, Any]]:
        """Agent runs, newest first."""
        return [self.agent_runner.describe(run) for run in self.agents.list()]

    def get_agent(self, run_id: str) -> dict[str, Any]:
        """One agent run including its conversation transcript (if any)."""
        run = self.agent_runner.describe(self.agents.get(run_id))
        try:
            run["conversation"] = self.history.get(run["conversation_id"])
        except KeyError:
            run["conversation"] = None
        return run

    def create_agent(self, api_key: str, request: dict[str, Any]) -> dict[str, Any]:
        """Validate and queue a new agent run started with ``api_key``.

        The key is only kept in memory while the run is queued or running.
        """
        connected = {
            str(item["name"]): set(item.get("allow", []))
            for item in self.registry.list() + self.integration_components()
        }
        fields = parse_agent_request(request, connected)
        model = self.default_model(api_key, fields["model"], "run agents with")
        run_id = new_run_id()
        conversation = self.history.create(
            f"Agent: {fields['name']}"[:120], "agent", model
        )
        self.history.append(conversation["id"], [("user", fields["goal"])])
        run = self.agents.create(
            {
                **fields,
                "id": run_id,
                "model": model,
                "channel": fields["channel"] or f"agent-{run_id[:8]}",
                "conversation_id": conversation["id"],
            }
        )
        try:
            self.agent_runner.enqueue(run_id, api_key)
        except ComponentError as error:
            self.agents.update(
                run_id, status="failed", error=str(error), finished_at=time.time()
            )
            raise
        return self.agent_runner.describe(run)

    def stop_agent(self, run_id: str) -> dict[str, Any]:
        """Stop a queued run now, or a running one before its next step."""
        return self.agent_runner.request_stop(run_id)

    def delete_agent(self, run_id: str) -> None:
        """Delete a finished agent run and its conversation."""
        run = self.agents.get(run_id)
        if self.agent_runner.is_active(run_id) or run["status"] in ACTIVE_STATUSES:
            raise ComponentError(
                409, f"agent run {run_id} is {run['status']}; stop it first"
            )
        try:
            self.history.delete(run["conversation_id"])
        except KeyError:
            pass
        self.agents.delete(run_id)

    def __execute_agent(
        self,
        run: dict[str, Any],
        api_key: str,
        checkpoint: Callable[[], None],
        on_step: Callable[[int], None],
    ) -> str:
        allowed = set(run["components"])
        # Components that disconnected since the run was created are not offered.
        components = [
            item
            for item in self.registry.list() + self.integration_components()
            if str(item["name"]) in allowed
        ]
        kinds = {str(item["name"]): item.get("type", "shell") for item in components}
        try:
            conversation = self.history.get(run["conversation_id"])
        except KeyError as error:
            raise ComponentError(404, "the agent conversation was deleted") from error
        author = f"agent:{run['id']}"
        policy = ToolPolicy(
            frozenset(run["components"]),
            frozenset(run["exec_components"]),
            {
                "report_progress": lambda arguments: self.__report_progress(
                    run, arguments
                )
            },
        )
        return self.__run_model_loop(
            api_key,
            conversation,
            run["model"],
            components=components,
            author=author,
            policy=policy,
            max_rounds=run["max_steps"],
            extra_system=agent_system_prompt(run, kinds),
            extra_tools=[REPORT_PROGRESS_TOOL],
            checkpoint=checkpoint,
            on_round=on_step,
            exhausted_message=(
                f"step budget exceeded: the run used all of its {run['max_steps']} "
                "steps without a final report"
            ),
            record_metrics=False,
        )

    def __report_progress(self, run: dict[str, Any], arguments: Any) -> str:
        message = arguments.get("message") if isinstance(arguments, dict) else None
        if not isinstance(message, str) or not message.strip():
            raise ComponentError(400, "message must be a non-empty string")
        post = self.board.post(
            run["channel"],
            f"agent:{run['id']}",
            message,
            metadata={"agent_run": run["id"], "kind": "progress"},
        )
        return json.dumps({"posted": {"id": post["id"], "channel": post["channel"]}})

    def __record_chat_sample(
        self, model: str, outcome: str, timings: dict[str, Any]
    ) -> None:
        rounds = timings["rounds"]
        ttfts = [item["ttft_ms"] for item in rounds if "ttft_ms" in item]
        sample = {
            "at": time.time(),
            "model": model,
            "outcome": outcome,
            "total_ms": timings["total_ms"],
            "rounds": len(rounds),
            "ttft_ms": ttfts[0] if ttfts else None,
            "model_ms": sum(item.get("model_ms", 0) for item in rounds),
            "tool_ms": sum(item.get("tool_wall_ms", 0) for item in rounds),
            "tool_calls": sum(len(item.get("tool_ms", [])) for item in rounds),
        }
        with self.__metrics_lock:
            self.__chat_samples.append(sample)

    def chat_metrics(self) -> dict[str, Any]:
        with self.__metrics_lock:
            samples = list(self.__chat_samples)

        def average(values: list[float]) -> float | None:
            return round(sum(values) / len(values), 1) if values else None

        def percentile(values: list[int], fraction: float) -> int | None:
            if not values:
                return None
            ordered = sorted(values)
            return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]

        totals = [item["total_ms"] for item in samples]
        ttfts = [item["ttft_ms"] for item in samples if item["ttft_ms"] is not None]
        return {
            "window": self.__METRICS_WINDOW,
            "count": len(samples),
            "errors": sum(item["outcome"] != "complete" for item in samples),
            "total_ms": {
                "p50": percentile(totals, 0.5),
                "p95": percentile(totals, 0.95),
                "avg": average(totals),
            },
            "avg_ttft_ms": average(ttfts),
            "avg_model_ms": average([item["model_ms"] for item in samples]),
            "avg_tool_ms": average([item["tool_ms"] for item in samples]),
            "avg_rounds": average([item["rounds"] for item in samples]),
            "avg_tool_calls": average([item["tool_calls"] for item in samples]),
            "recent": samples[-10:],
        }

    @classmethod
    def __history_messages(cls, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Rebuild gateway messages from stored history.

        Tool results from earlier turns already informed the assistant reply that
        followed them, so only a short excerpt is resent to keep prompts small.
        """
        messages: list[dict[str, Any]] = []
        for item in items:
            if item["role"] in {"status", "live"}:
                continue
            if item["role"] == "tool":
                try:
                    detail = json.loads(item["content"])
                except json.JSONDecodeError:
                    detail = {"result": item["content"]}
                if not isinstance(detail, dict):
                    detail = {"result": item["content"]}
                if detail.get("status") == "running":
                    # Every call stores a "running" record followed by a final one.
                    continue
                result = str(detail.get("result", ""))
                if len(result) > cls.__HISTORY_TOOL_CHARS:
                    result = (
                        result[: cls.__HISTORY_TOOL_CHARS]
                        + f"\n… [{len(result) - cls.__HISTORY_TOOL_CHARS} more "
                        "characters omitted from an earlier turn]"
                    )
                messages.append(
                    {"role": "user", "content": "Component tool result:\n" + result}
                )
            elif item["role"] == "user" and item.get("attachments"):
                parts: list[dict[str, Any]] = []
                if item["content"]:
                    parts.append({"type": "text", "text": item["content"]})
                parts.extend(
                    part
                    for attachment in item["attachments"]
                    if (part := _attachment_part(attachment)) is not None
                )
                messages.append({"role": "user", "content": parts})
            else:
                messages.append({"role": item["role"], "content": item["content"]})
        return messages

    @classmethod
    def __chat_tool_context(
        cls,
        components: list[dict[str, Any]],
        exec_names: frozenset[str] | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        readable = [item for item in components if "read" in item.get("allow", [])]
        executable = [
            item
            for item in components
            if "exec" in item.get("allow", [])
            and (exec_names is None or item["name"] in exec_names)
        ]
        instructions: list[str] = []
        if readable:
            instructions.append(
                "Readable components: "
                + json.dumps(
                    [{"name": item["name"], "root": item["root"]} for item in readable]
                )
                + ". Use list_files and read_file to inspect files."
            )
        if executable:
            instructions.append(
                "Components with exec permission: "
                + json.dumps(
                    [
                        {"name": item["name"], "root": item["root"]}
                        for item in executable
                    ]
                )
                + ". Run shell commands with component_exec. The component decides "
                "what it permits; never claim a command ran unless the component "
                "result confirms it."
            )
        tools = [
            *(_READ_TOOLS if readable else ()),
            *(_EXEC_TOOLS if executable else ()),
        ]
        return tools, " ".join(instructions)

    @staticmethod
    def __completion_message(response: dict[str, Any]) -> dict[str, Any]:
        choices = response.get("choices")
        if (
            not isinstance(choices, list)
            or not choices
            or not isinstance(choices[0], dict)
        ):
            raise ComponentError(502, "gateway returned no chat completion")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ComponentError(502, "gateway returned an invalid chat completion")
        return message

    def __run_agent_tools(
        self,
        conversation_id: str,
        calls: list[Any],
        gateway_messages: list[dict[str, Any]],
        author: str | None = None,
        policy: ToolPolicy | None = None,
    ) -> list[int]:
        """Run one round of tool calls and return each call's duration in ms.

        Independent calls run concurrently (components handle jobs in parallel),
        but history records and gateway messages are always written in call order.
        """
        prepared = [self.__parse_tool_call(call) for call in calls]
        for tool in prepared:
            tool["author"] = author or f"chat:{conversation_id}"
            tool["policy"] = policy or ToolPolicy()
        for tool in prepared:
            self.history.append_tool_activity(
                conversation_id,
                json.dumps({**self.__tool_record(tool), "status": "running"}),
            )
        if len(prepared) <= 1:
            outcomes: Iterator[tuple[str, str, int]] = map(
                self.__execute_tool, prepared
            )
            return self.__record_tool_outcomes(
                conversation_id, prepared, outcomes, gateway_messages
            )
        workers = min(len(prepared), self.__MAX_PARALLEL_TOOLS)
        with ThreadPoolExecutor(workers, thread_name_prefix="chat-tool") as pool:
            futures = [pool.submit(self.__execute_tool, tool) for tool in prepared]
            return self.__record_tool_outcomes(
                conversation_id,
                prepared,
                (future.result() for future in futures),
                gateway_messages,
            )

    def __record_tool_outcomes(
        self,
        conversation_id: str,
        prepared: list[dict[str, Any]],
        outcomes: Iterator[tuple[str, str, int]],
        gateway_messages: list[dict[str, Any]],
    ) -> list[int]:
        durations: list[int] = []
        for tool, (status, result, duration_ms) in zip(prepared, outcomes):
            durations.append(duration_ms)
            self.history.append_tool_activity(
                conversation_id,
                json.dumps(
                    {
                        **self.__tool_record(tool),
                        "status": status,
                        "result": result,
                        "duration_ms": duration_ms,
                    }
                ),
            )
            gateway_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool["id"],
                    "content": (
                        result
                        if status == "complete"
                        else f"Workspace tool failed: {result}"
                    ),
                }
            )
        return durations

    @staticmethod
    def __parse_tool_call(call: Any) -> dict[str, Any]:
        if not isinstance(call, dict):
            raise ComponentError(502, "agent returned an invalid tool call")
        function = call.get("function") or {}
        if not isinstance(function, dict):
            raise ComponentError(502, "agent returned an invalid tool function")
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except json.JSONDecodeError as error:
            raise ComponentError(
                502, "agent returned invalid tool arguments"
            ) from error
        return {
            "id": call.get("id", ""),
            "name": function.get("name"),
            "component": (
                arguments.get("component") if isinstance(arguments, dict) else None
            ),
            "arguments": arguments,
        }

    @staticmethod
    def __tool_record(tool: dict[str, Any]) -> dict[str, Any]:
        return {
            "tool_call_id": tool["id"],
            "name": tool["name"],
            "component": tool["component"],
            "arguments": tool["arguments"],
        }

    def __execute_tool(self, tool: dict[str, Any]) -> tuple[str, str, int]:
        started = time.perf_counter()
        try:
            result = self.__tool_result(tool)
        except ComponentError as error:
            return "error", str(error), _elapsed_ms(started)
        except Exception as error:  # noqa: BLE001 - let the model react
            return (
                "error",
                f"internal tool error: {type(error).__name__}",
                _elapsed_ms(started),
            )
        return "complete", result, _elapsed_ms(started)

    def __tool_result(self, tool: dict[str, Any]) -> str:
        tool_name = tool["name"]
        policy: ToolPolicy = tool.get("policy") or ToolPolicy()
        handler = policy.handlers.get(tool_name)
        if handler is not None:
            return handler(tool["arguments"])
        if tool_name in _BOARD_TOOL_NAMES:
            return self.run_board_tool(tool["author"], tool_name, tool["arguments"])
        if tool_name in INTEGRATION_TOOLS:
            return self.__integration_tool(tool_name, tool["arguments"], policy)
        component_name = tool["component"]
        arguments = tool["arguments"]
        if tool_name not in {"list_files", "read_file", "component_exec"}:
            raise ComponentError(400, "agent requested an unsupported tool")
        if not isinstance(component_name, str) or not component_name:
            raise ComponentError(400, "agent must choose a connected component")
        # Agent runs may only touch the components (and exec set) they were given.
        if policy.components is not None and component_name not in policy.components:
            raise ComponentError(
                403, f"component {component_name} is not permitted for this agent run"
            )
        if tool_name == "component_exec" and not policy.permits_exec(component_name):
            raise ComponentError(
                403,
                f"component_exec is not permitted on component {component_name} "
                "for this agent run",
            )
        component = self.registry.get(component_name)
        if tool_name == "component_exec":
            job = self.__exec_job(component_name, component, arguments)
        else:
            job = self.__file_job(tool_name, component_name, component, arguments)
        result = job.output.decode("utf-8", "replace")[:20000]
        job_status = getattr(job, "status", 0)
        if job_status != 0:
            raise ComponentError(
                502,
                f"component {component_name} returned exit status "
                f"{job_status}: {result or 'no error details provided'}",
            )
        return result

    def __file_job(
        self,
        tool_name: str,
        component_name: str,
        component: Any,
        arguments: dict[str, Any],
    ) -> Any:
        """Run list_files/read_file with a path confined to the component root."""
        if "read" not in component.allow:
            raise ComponentError(403, f"component {component_name} does not allow read")
        path = arguments.get("path") if isinstance(arguments, dict) else None
        if (
            not isinstance(path, str)
            or not path
            or len(path) > 1024
            or any(ord(char) < 32 for char in path)
        ):
            raise ComponentError(
                400, "agent tool paths must remain inside the component"
            )
        root = os.path.normpath(component.root)
        candidate = os.path.normpath(
            path if os.path.isabs(path) else os.path.join(root, path)
        )
        if candidate != root and not candidate.startswith(root + os.sep):
            raise ComponentError(
                400, "agent tool paths must remain inside the component"
            )
        path = os.path.relpath(candidate, root) or "."
        arguments["path"] = path
        if tool_name == "list_files":
            return component.submit(
                Job(
                    "list", "." if path == "." else f"./{path}", b"", self.timeout(None)
                )
            )
        return component.submit(Job("read", path, b"", self.timeout(None)))

    def __exec_job(
        self,
        component_name: str,
        component: Any,
        arguments: dict[str, Any],
    ) -> Any:
        # The component enforces what it permits; the hub only routes the request.
        if "exec" not in component.allow:
            raise ComponentError(403, f"component {component_name} does not allow exec")
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ComponentError(400, "command must be a non-empty string")
        return component.submit(Job("exec", "", command.encode(), self.timeout(None)))

    def __api(
        self, path: str, api_key: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.__api_port}/v1/{path}",
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(
                request, timeout=120 if payload else 15
            ) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            raise ComponentError(
                502, f"gateway API returned HTTP {error.code}"
            ) from error
        except (OSError, ValueError) as error:
            raise ComponentError(
                502, "gateway API is unavailable or returned invalid JSON"
            ) from error
        if not isinstance(result, dict):
            raise ComponentError(502, "gateway API returned an invalid response")
        return result

    def __stream_completion(
        self,
        api_key: str,
        payload: dict[str, Any],
        progress: ChatProgress,
    ) -> dict[str, Any]:
        request_payload = {**payload, "stream": True}
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.__api_port}/v1/chat/completions",
            data=json.dumps(request_payload).encode(),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json",
            },
        )
        tool_calls: dict[int, dict[str, Any]] = {}
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                content_type = response.headers.get("Content-Type", "")
                if "text/event-stream" not in content_type:
                    result = json.load(response)
                    if not isinstance(result, dict):
                        raise ComponentError(
                            502, "gateway returned an invalid response"
                        )
                    return self.__completion_message(result)
                for event in _sse_events(response):
                    choices = event.get("choices") if isinstance(event, dict) else None
                    if not isinstance(choices, list) or not choices:
                        continue
                    delta = choices[0].get("delta", {})
                    if not isinstance(delta, dict):
                        continue
                    fragment = delta.get("content")
                    if isinstance(fragment, str) and fragment:
                        progress(fragment)
                    calls = delta.get("tool_calls") or []
                    if calls:
                        progress.first_token()
                    for call in calls:
                        index = call.get("index", 0)
                        accumulated = tool_calls.setdefault(
                            index,
                            {
                                "id": "",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            },
                        )
                        if call.get("id"):
                            accumulated["id"] += call["id"]
                        function = call.get("function", {})
                        accumulated["function"]["name"] += function.get("name", "")
                        accumulated["function"]["arguments"] += function.get(
                            "arguments", ""
                        )
        except urllib.error.HTTPError as error:
            raise ComponentError(
                502, f"gateway API returned HTTP {error.code}"
            ) from error
        except (OSError, ValueError) as error:
            raise ComponentError(
                502, "gateway API is unavailable or returned an invalid stream"
            ) from error
        message: dict[str, Any] = {"role": "assistant", "content": progress.content}
        if tool_calls:
            message["tool_calls"] = [tool_calls[index] for index in sorted(tool_calls)]
        return message

    def create_provider_pair(
        self, api_key: str, request: dict[str, Any]
    ) -> dict[str, Any]:
        configuration = {"address": self.__api_base_address(request.get("address"))}

        with self.__pairing_lock:
            now = time.monotonic()
            self.__pairings = {
                code: pair
                for code, pair in self.__pairings.items()
                if pair["expires_at"] > now
            }
            code = secrets.token_urlsafe(32)
            self.__pairings[code] = {
                "expires_at": now + self.__PAIRING_SECONDS,
                "owner": api_key,
                "status": "waiting",
                "configuration": {
                    **configuration,
                    "api_key": api_key,
                },
            }
        return {"code": code, "expires_in": self.__PAIRING_SECONDS}

    def redeem_provider_pair(self, code: Any) -> dict[str, str]:
        if not isinstance(code, str) or not code:
            raise ComponentError(400, "pairing code is required")
        with self.__pairing_lock:
            pairing = self.__pairings.get(code)
            if pairing is None or pairing["expires_at"] <= time.monotonic():
                raise ComponentError(410, "pairing code is expired or already used")
            if pairing["status"] != "waiting":
                raise ComponentError(410, "pairing code is expired or already used")
            pairing["status"] = "connecting"
            return pairing.pop("configuration")

    def provider_pair_status(self, api_key: str, code: Any) -> dict[str, str]:
        pairing = self.__owned_provider_pair(api_key, code)
        if pairing["expires_at"] <= time.monotonic():
            pairing["status"] = "expired"
        return {"status": pairing["status"]}

    def report_provider_pair(
        self, api_key: str, request: dict[str, Any]
    ) -> dict[str, str]:
        code = request.get("code")
        status = request.get("status")
        if status not in ("connected", "failed"):
            raise ComponentError(400, "status must be connected or failed")
        pairing = self.__owned_provider_pair(api_key, code)
        with self.__pairing_lock:
            if pairing["expires_at"] <= time.monotonic():
                pairing["status"] = "expired"
                raise ComponentError(410, "pairing code expired")
            if pairing["status"] != "connecting":
                raise ComponentError(409, "pairing is not awaiting a result")
            pairing["status"] = status
        return {"status": status}

    def __owned_provider_pair(self, api_key: str, code: Any) -> dict[str, Any]:
        if not isinstance(code, str) or not code:
            raise ComponentError(400, "pairing code is required")
        with self.__pairing_lock:
            pairing = self.__pairings.get(code)
            if pairing is None:
                raise ComponentError(404, "pairing request not found")
            if pairing["owner"] != api_key:
                raise ComponentError(403, "pairing request belongs to another client")
            return pairing

    @staticmethod
    def __api_base_address(address: Any) -> str:
        if not isinstance(address, str) or any(
            ord(character) < 32 for character in address
        ):
            raise ComponentError(400, "a valid API base URL is required")
        try:
            url = urllib.parse.urlsplit(address)
            valid = url.scheme in ("http", "https") and url.hostname and url.port != 0
            if not valid or url.username or url.password or url.query or url.fragment:
                raise ValueError()
        except ValueError as error:
            raise ComponentError(
                400, "a valid API base URL without credentials is required"
            ) from error
        return address.rstrip("/")

    def script(self, name: str, host: str, api_key: str) -> str:
        return (
            self.__templates[name]
            .replace('"__HUB_URL__"', shlex.quote(f"http://{host}:{self.port}"))
            .replace('"__HOST__"', shlex.quote(host))
            .replace("__API_PORT__", str(self.__api_port))
            .replace('"__API_KEY__"', shlex.quote(api_key))
        )

    def timeout(self, requested: Any) -> float | None:
        if requested is None:
            return None
        if not _is_number(requested):
            raise ComponentError(400, "timeout must be a number of seconds")
        return max(1.0, min(float(requested), self.__MAX_TIMEOUT_SECONDS))


class ComponentHubServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], hub: ComponentHub) -> None:
        super().__init__(address, ComponentHubHandler)
        self.hub = hub


class ComponentHubHandler(BaseHTTPRequestHandler):
    # Responses larger than this are relayed in full but recorded truncated.
    __RECORD_LIMIT_BYTES = 4 * 1024 * 1024
    # Hop-by-hop headers are re-framed by the relay; session cookies stay in
    # the hub.
    __UNRELAYED_RESPONSE_HEADERS = frozenset(
        {
            "connection",
            "content-length",
            "keep-alive",
            "set-cookie",
            "transfer-encoding",
        }
    )
    server: ComponentHubServer
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self.__dispatch("GET")

    def do_POST(self) -> None:
        self.__dispatch("POST")

    def do_PUT(self) -> None:
        self.__dispatch("PUT")

    def do_PATCH(self) -> None:
        self.__dispatch("PATCH")

    def do_DELETE(self) -> None:
        self.__dispatch("DELETE")

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def __dispatch(self, method: str) -> None:
        url = urllib.parse.urlsplit(self.path)
        parts = [urllib.parse.unquote(part) for part in url.path.strip("/").split("/")]
        query = urllib.parse.parse_qs(url.query)
        body = self.__body()
        try:
            if not self.__self_authenticated(method, parts):
                self.__require_client()
            try:
                self.__route(method, parts, query, body)
            except ConversationNotFound as error:
                raise ComponentError(404, "conversation not found") from error
        except ComponentError as error:
            self.__json(error.status, {"error": str(error)})

    @staticmethod
    def __self_authenticated(method: str, parts: list[str]) -> bool:
        """Routes that are public or check their own credentials.

        Every other route requires a client API key, checked before routing.
        """
        match (method, parts):
            case ("GET", ["favicon.svg" | "" | "index.html" | "vscode-provider.vsix"]):
                return True
            case ("POST", ["setup", "pair", "redeem"]):
                return True  # the one-use pairing code is the credential
            case ("GET", ["board", *_]) | ("POST", ["board", _]):
                return True  # client key or component token
            case ("GET" | "POST", ["v1" | "v1beta", *_]):
                return True  # the proxy accepts every gateway key style
            case (_, ["webapps", _, *_]):
                return True  # client key or any component token
            case (
                ("DELETE", ["components", _])
                | ("POST", ["components", _, "summary", "dirty"])
                | ("GET", ["components", _, "jobs", "next"])
                | ("POST", ["components", _, "jobs", _])
            ):
                return True  # component token (or client key)
        return False

    def __route(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> None:
        routers = {
            "favicon.svg": self.__route_static,
            "": self.__route_static,
            "index.html": self.__route_static,
            "vscode-provider.vsix": self.__route_static,
            "connect.sh": self.__route_static,
            "setup": self.__route_setup,
            "components": self.__route_components,
            "integrations": self.__route_config,
            "summaries": self.__route_config,
            "skills": self.__route_config,
            "metrics": self.__route_config,
            "board": self.__route_board,
            "mcp": self.__route_gateway,
            "v1": self.__route_gateway,
            "v1beta": self.__route_gateway,
            "history": self.__route_history,
            "agents": self.__route_agents,
            "webapps": self.__route_webapps,
        }
        router = routers.get(parts[0])
        if router is None:
            raise ComponentError(404, "not found")
        router(method, parts, query, body)

    def __route_static(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> None:
        hub = self.server.hub
        match (method, parts):
            case ("GET", ["favicon.svg"]):
                self.__raw(
                    200,
                    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect x="2" y="2" width="12" height="12" rx="4.5" fill="#5da0ff"/><rect x="18" y="2" width="12" height="12" rx="4.5" fill="#5da0ff"/><rect x="2" y="18" width="12" height="12" rx="4.5" fill="#5da0ff"/><rect x="18" y="18" width="12" height="12" rx="4.5" fill="#f6c85f"/></svg>',
                    {
                        "Content-Type": "image/svg+xml; charset=utf-8",
                        "Cache-Control": "public, max-age=86400",
                        "X-Content-Type-Options": "nosniff",
                    },
                )
            case ("GET", ["" | "index.html"]):
                self.__raw(
                    200,
                    hub.dashboard().encode(),
                    {
                        "Content-Type": "text/html; charset=utf-8",
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                        "Content-Security-Policy": "default-src 'self'; "
                        "script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                        # Chat image attachments are rendered from data URLs.
                        "img-src 'self' data: blob:; "
                        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
                    },
                )
            case ("GET", ["vscode-provider.vsix"]):
                self.__raw(
                    200,
                    hub.vscode_provider(),
                    {
                        "Content-Type": "application/octet-stream",
                        "Content-Disposition": 'attachment; filename="llm-motherboard-vscode-provider-0.1.0.vsix"',
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                    },
                )
            case ("GET", ["connect.sh"]):
                script = hub.script(
                    "connect.sh", self.__request_host(), self.__bearer()
                )
                self.__raw(200, script.encode(), {"Content-Type": "text/x-shellscript"})
            case _:
                raise ComponentError(404, "not found")

    def __route_setup(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> None:
        hub = self.server.hub
        match (method, parts):
            case ("GET", ["setup"]):
                self.__json(200, hub.setup_catalog(self.__bearer()))
            case ("POST", ["setup", "pair"]):
                self.__json(
                    201,
                    hub.create_provider_pair(self.__bearer(), self.__json_body(body)),
                )
            case ("POST", ["setup", "pair", "redeem"]):
                request = self.__json_body(body)
                self.__json(200, hub.redeem_provider_pair(request.get("code")))
            case ("GET", ["setup", "pair", "status"]):
                code = (query.get("code") or [""])[0]
                self.__json(200, hub.provider_pair_status(self.__bearer(), code))
            case ("POST", ["setup", "pair", "status"]):
                self.__json(
                    200,
                    hub.report_provider_pair(self.__bearer(), self.__json_body(body)),
                )
            case _:
                raise ComponentError(404, "not found")

    def __route_components(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> None:
        hub = self.server.hub
        match (method, parts):
            case ("POST", ["components"]):
                allow = {
                    kind.strip()
                    for kind in self.headers.get("X-Component-Allow", "").split(",")
                    if kind.strip()
                }
                component = hub.registry.register(
                    self.headers.get("X-Component-Name", ""),
                    self.headers.get("X-Component-Root", ""),
                    allow,
                    self.headers.get("X-Component-Previous-Token", ""),
                )
                hub.update_fingerprint(
                    component, self.headers.get("X-Component-Fingerprint")
                )
                self.__raw(
                    201, component.token.encode(), {"Content-Type": "text/plain"}
                )
            case ("GET", ["components"]):
                include = query.get("disconnected", [""])[0] in ("1", "true")
                self.__json(200, {"components": hub.list_components(include)})
            case ("POST", ["components", name, "forget"]):
                hub.registry.forget(name)
                self.__raw(204, b"")
            case ("GET", ["components", name, "summary"]):
                self.__json(200, hub.get_summary(name))
            case ("POST", ["components", name, "summary"]):
                model = self.__json_body(body).get("model")
                if model is not None and not isinstance(model, str):
                    raise ComponentError(400, "model must be a string")
                self.__json(200, hub.summarize_component(name, self.__bearer(), model))
            case ("POST", ["components", name, "summary", "dirty"]):
                self.__require_client_or_component(name)
                reason = self.__json_body(body).get("reason", "")
                if not isinstance(reason, str):
                    raise ComponentError(400, "reason must be a string")
                self.__json(200, hub.mark_summary_dirty(name, reason))
            case ("GET", ["components", name, "inventory"]):
                if "read" not in hub.registry.get(name).allow:
                    raise ComponentError(403, f"component {name} does not allow read")
                path = (query.get("path") or ["."])[0]
                if path.startswith("/") or ".." in path.split("/"):
                    raise ComponentError(
                        400, "inventory path must remain inside the component"
                    )
                output = self.__run_job(name, "list", path, b"", 409)
                files = [
                    line
                    for line in output.decode("utf-8", "replace").splitlines()
                    if line
                ]
                self.__json(
                    200,
                    {
                        "component": name,
                        "path": path,
                        "files": files,
                        "count": len(files),
                    },
                )
            case ("DELETE", ["components", name]):
                self.__require_client_or_component(name)
                hub.registry.remove(name)
                self.__raw(204, b"")
            case ("GET", ["components", name, "jobs", "next"]):
                self.__next_job(name)
            case ("POST", ["components", name, "jobs", job_id]):
                component = hub.registry.authenticate(name, self.__bearer())
                status = int(self.headers.get("X-Job-Status", "-1"))
                hub.job_completed(name, component.complete(job_id, status, body))
                self.__raw(204, b"")
            case ("POST", ["components", name, "exec"]):
                request = self.__json_body(body)
                command = request.get("command")
                if not isinstance(command, str) or not command.strip():
                    raise ComponentError(400, "command is required")
                timeout = hub.timeout(request.get("timeout"))
                job = hub.registry.get(name).submit(
                    Job("exec", "", command.encode(), timeout)
                )
                self.__json(
                    200,
                    {
                        "exit_code": job.status,
                        "output": job.output.decode("utf-8", "replace"),
                    },
                )
            case ("GET", ["components", name, "files"]):
                output = self.__run_job(
                    name, "read", self.__path_query(query), b"", 404
                )
                self.__raw(200, output, {"Content-Type": "application/octet-stream"})
            case ("PUT", ["components", name, "files"]):
                self.__run_job(name, "write", self.__path_query(query), body, 409)
                self.__raw(204, b"")
            case _:
                raise ComponentError(404, "not found")

    def __route_config(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> None:
        hub = self.server.hub
        match (method, parts):
            case ("GET", ["integrations", "components"]):
                self.__json(200, {"components": hub.list_integrations()})
            case ("POST", ["integrations", "components"]):
                self.__json(201, hub.create_integration(self.__json_body(body)))
            case ("GET", ["integrations", "components", name]):
                self.__json(200, hub.get_integration(name))
            case ("PUT", ["integrations", "components", name]):
                self.__json(200, hub.update_integration(name, self.__json_body(body)))
            case ("DELETE", ["integrations", "components", name]):
                hub.delete_integration(name)
                self.__raw(204, b"")
            case ("POST", ["integrations", "components", name, "test"]):
                self.__json(200, hub.test_integration(name))
            case ("GET", ["integrations", "browsers"]):
                self.__json(200, {"browsers": hub.browsers.list()})
            case ("PUT", ["integrations", "browsers", name]):
                self.__json(200, hub.put_browser(name, self.__json_body(body)))
            case ("DELETE", ["integrations", "browsers", name]):
                hub.delete_browser(name)
                self.__raw(204, b"")
            case ("GET", ["summaries", "settings"]):
                self.__json(200, hub.summary_settings())
            case ("PUT", ["summaries", "settings"]):
                request = self.__json_body(body)
                if "model" not in request:
                    raise ComponentError(400, "model is required (null to reset)")
                self.__json(200, hub.set_summary_model(request["model"]))
            case ("GET", ["summaries"]):
                self.__json(200, {"summaries": hub.summaries.list()})
            case ("GET", ["metrics", "chat"]):
                self.__json(200, hub.chat_metrics())
            case ("GET", ["skills"]):
                self.__json(200, {"skills": hub.skills.list()})
            case ("POST", ["skills"]):
                self.__json(201, hub.skills.create(self.__json_body(body)))
            case ("GET", ["skills", name]):
                self.__json(200, hub.skills.get(name))
            case ("PUT", ["skills", name]):
                self.__json(200, hub.skills.update(name, self.__json_body(body)))
            case ("DELETE", ["skills", name]):
                hub.skills.delete(name)
                self.__raw(204, b"")
            case _:
                raise ComponentError(404, "not found")

    def __route_board(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> None:
        hub = self.server.hub
        match (method, parts):
            case ("GET", ["board"]):
                self.__board_reader()
                self.__json(200, {"channels": hub.board.channels()})
            case ("GET", ["board", channel]):
                self.__board_reader()
                after = self.__int_query(query, "after")
                limit = self.__int_query(query, "limit")
                wait = hub.board_wait_seconds(self.__float_query(query, "wait"))
                posts = (
                    hub.board.wait_for_posts(channel, after, wait, limit)
                    if wait > 0
                    else hub.board.read(channel, after, limit)
                )
                self.__json(200, {"channel": channel, "posts": posts})
            case ("POST", ["board", channel]):
                forced = self.__board_reader()
                request = self.__json_body(body)
                author = (
                    forced
                    if forced is not None
                    else validate_author(request.get("author", "user"))
                )
                post = hub.board.post(
                    channel,
                    author,
                    request.get("content"),
                    request.get("reply_to"),
                    request.get("metadata"),
                )
                self.__json(201, post)
            case ("DELETE", ["board", channel]):
                hub.board.delete_channel(channel)
                self.__raw(204, b"")
            case ("DELETE", ["board", channel, post_id]):
                if not post_id.isdigit():
                    raise ComponentError(400, "post id must be an integer")
                hub.board.delete_post(channel, int(post_id))
                self.__raw(204, b"")
            case _:
                raise ComponentError(404, "not found")

    def __route_gateway(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> None:
        hub = self.server.hub
        match (method, parts):
            case ("POST", ["mcp"]):
                try:
                    message = json.loads(body or b"null")
                except json.JSONDecodeError:
                    message = None
                author = client_author(transcripts.client_of(self.headers))
                reply = hub.mcp_request(message, author)
                if reply is None:
                    self.__raw(202, b"")
                else:
                    self.__json(200, reply)
            case ("GET" | "DELETE", ["mcp"]):
                # Stateless server: no server-initiated stream and no sessions.
                self.__raw(405, b"", {"Allow": "POST"})
            case (
                ("GET", ["v1", "models"])
                | ("POST", ["v1", "chat", "completions"])
                | ("POST", ["v1", "messages"])
                | ("POST", ["v1", "messages", "count_tokens"])
                | ("POST", ["v1", "responses"])
                | ("GET", ["v1beta", "models"])
                | ("GET", ["v1beta", "models", _])
                | ("POST", ["v1beta", "models", _])
            ):
                self.__proxy(method, body)
            case _:
                raise ComponentError(404, "not found")

    def __route_history(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> None:
        hub = self.server.hub
        match (method, parts):
            case ("GET", ["history"]):
                self.__json(200, {"conversations": hub.list_conversations()})
            case ("POST", ["history"]):
                title, mode, component, model = self.__conversation_fields(
                    self.__json_body(body), "model"
                )
                self.__json(201, hub.history.create(title, mode, model, component))
            case ("GET", ["history", conversation_id]):
                self.__json(200, hub.history.get(conversation_id))
            case ("PATCH", ["history", conversation_id]):
                title, mode, component = self.__conversation_fields(
                    self.__json_body(body)
                )
                self.__json(
                    200, hub.history.update(conversation_id, title, mode, component)
                )
            case ("PUT", ["history", conversation_id, "model"]):
                model = self.__json_body(body).get("model")
                if not isinstance(model, str):
                    raise ComponentError(400, "model must be a string")
                self.__json(200, hub.history.set_model(conversation_id, model))
            case ("DELETE", ["history", conversation_id]):
                if conversation_id in hub.agents.conversation_ids():
                    raise ComponentError(
                        409, "this conversation belongs to an agent run; use /agents"
                    )
                hub.history.delete(conversation_id)
                self.__raw(204, b"")
            case ("POST", ["history", conversation_id, "clear"]):
                self.__json(200, hub.history.clear(conversation_id))
            case ("POST", ["history", conversation_id, "messages"]):
                self.__append_messages(conversation_id, body)
            case ("POST", ["history", conversation_id, "chat"]):
                request = self.__json_body(body)
                model = request.get("model")
                if model is not None and not isinstance(model, str):
                    raise ComponentError(400, "model must be a string")
                self.__json(
                    200,
                    hub.complete_chat(self.__bearer(), conversation_id, model),
                )
            case _:
                raise ComponentError(404, "not found")

    def __route_agents(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> None:
        hub = self.server.hub
        match (method, parts):
            case ("GET", ["agents"]):
                self.__json(200, {"agents": hub.list_agents()})
            case ("POST", ["agents"]):
                self.__json(
                    201, hub.create_agent(self.__bearer(), self.__json_body(body))
                )
            case ("GET", ["agents", run_id]):
                self.__json(200, hub.get_agent(run_id))
            case ("POST", ["agents", run_id, "stop"]):
                self.__json(200, hub.stop_agent(run_id))
            case ("DELETE", ["agents", run_id]):
                hub.delete_agent(run_id)
                self.__raw(204, b"")
            case _:
                raise ComponentError(404, "not found")

    def __append_messages(self, conversation_id: str, body: bytes) -> None:
        """Append dashboard messages; a new chat is named after the first one."""
        request = self.__json_body(body)
        messages = request.get("messages")
        if not isinstance(messages, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("role"), str)
            or not isinstance(item.get("content"), str)
            for item in messages
        ):
            raise ComponentError(400, "messages must be a list of role/content objects")
        entries = [
            (
                item["role"],
                item["content"],
                _chat_attachments(item.get("attachments"), item["role"]),
            )
            for item in messages
        ]
        history = self.server.hub.history
        history.append(conversation_id, entries)
        conversation = history.get(conversation_id)
        # Name a new chat after its first message.
        if (
            entries
            and conversation["title"] == "New chat"
            and len(conversation["messages"]) == len(entries)
        ):
            first = (
                entries[0][1].strip()
                or ", ".join(attachment["name"] for attachment in entries[0][2])
            ).replace("\n", " ")
            conversation = history.update(
                conversation_id,
                first[:52] + ("…" if len(first) > 52 else ""),
                conversation["mode"],
                conversation["component"],
            )
        self.__json(200, conversation)

    def __require_client_or_component(self, name: str) -> None:
        """Accept a client key, or the token of component ``name``."""
        if not self.server.hub.is_authorized(self.__bearer()):
            self.server.hub.registry.authenticate(name, self.__bearer())

    def __run_job(
        self, name: str, kind: str, path: str, payload: bytes, error_status: int
    ) -> bytes:
        """Run a job on a component; its output, or ``error_status`` on failure."""
        hub = self.server.hub
        job = hub.registry.get(name).submit(Job(kind, path, payload, hub.timeout(None)))
        if job.status != 0:
            raise ComponentError(error_status, job.output.decode("utf-8", "replace"))
        return job.output

    def __next_job(self, name: str) -> None:
        """Long-poll for a component's next job (204 if none, 410 if revoked)."""
        hub = self.server.hub
        component = hub.registry.authenticate(name, self.__bearer())
        hub.update_fingerprint(component, self.headers.get("X-Component-Fingerprint"))
        job = component.next_job(hub.poll_seconds)
        if component.revoked:
            hub.registry.acknowledge_revocation(name, component)
            self.__raw(410, b"")
        elif job is None:
            self.__raw(204, b"")
        else:
            self.__raw(
                200,
                job.payload,
                {
                    "X-Job-Id": job.id,
                    "X-Job-Kind": job.kind,
                    "X-Job-Path": urllib.parse.quote(job.path),
                    # 0 disables the limit in GNU timeout.
                    "X-Job-Timeout": str(int(job.timeout or 0)),
                },
            )

    @staticmethod
    def __conversation_fields(request: dict[str, Any], *extra: str) -> list[str]:
        """Validated title, mode, component (and ``extra``) of a conversation."""
        defaults = {"title": "New chat", "mode": "chat", "component": ""}
        names = [*defaults, *extra]
        values = [request.get(name, defaults.get(name, "")) for name in names]
        if not all(isinstance(value, str) for value in values):
            raise ComponentError(400, f"{', '.join(names)} must be strings")
        if values[1] not in {"chat", "agent"}:
            raise ComponentError(400, "mode must be chat or agent")
        return values

    def __require_client(self) -> None:
        if not self.server.hub.is_authorized(self.__bearer()):
            raise ComponentError(401, "a valid client API key is required")

    def __board_reader(self) -> str | None:
        """Authorize a messageboard request.

        Returns None for client-key callers, or the forced author identity
        ``component:<name>`` for components using their own token.
        """
        hub = self.server.hub
        token = self.__bearer()
        name = (self.headers.get("X-Component-Name") or "").strip()
        if name:
            try:
                component = hub.registry.authenticate(name, token)
            except ComponentError as error:
                if hub.is_authorized(token):
                    return None
                raise ComponentError(401, "invalid component token") from error
            if component.revoked:
                raise ComponentError(401, f"component {name} was disconnected")
            return f"component:{name}"
        if not hub.is_authorized(token):
            raise ComponentError(401, "a valid client API key is required")
        return None

    @staticmethod
    def __int_query(query: dict[str, list[str]], name: str) -> int | None:
        value = (query.get(name) or [""])[0].strip()
        if not value:
            return None
        try:
            return int(value)
        except ValueError as error:
            raise ComponentError(400, f"{name} must be an integer") from error

    @staticmethod
    def __float_query(query: dict[str, list[str]], name: str) -> float | None:
        value = (query.get(name) or [""])[0].strip()
        if not value:
            return None
        try:
            number = float(value)
        except ValueError as error:
            raise ComponentError(400, f"{name} must be a number") from error
        if number != number:
            raise ComponentError(400, f"{name} must be a number")
        return number

    def __proxy(self, method: str, body: bytes) -> None:
        """Relay a model API request to the gateway, applying shared skills.

        Streaming (or unknown-length) responses are relayed incrementally using
        chunked transfer encoding, or a closed connection for HTTP/1.0 clients.
        """
        hub = self.server.hub
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        key = (
            self.__bearer()
            or (self.headers.get("x-api-key") or "").strip()
            or (self.headers.get("x-goog-api-key") or "").strip()
            or (query.get("key") or [""])[0].strip()
        )
        if not hub.is_authorized(key):
            raise ComponentError(401, "a valid client API key is required")
        opt_out = (self.headers.get("X-Motherboard-Skills") or "").strip().lower()
        record = method == "POST"
        connection, response, applied = hub.proxy_gateway(
            method,
            self.path,
            self.headers,
            body,
            use_skills=opt_out not in {"off", "0", "false", "none"},
        )
        try:
            headers = {
                name: value
                for name in ("Content-Type", "Cache-Control", "X-Request-Id")
                if (value := response.getheader(name)) is not None
            }
            headers["X-Motherboard-Skills-Applied"] = str(applied)
            length = response.getheader("Content-Length")
            event_stream = "text/event-stream" in headers.get("Content-Type", "")
            if length is not None and not event_stream:
                data = response.read()
                self.__raw(response.status, data, headers)
                if record:
                    hub.record_relay(
                        self.path, self.headers, body, response.status, data, False
                    )
                return
            try:
                captured = self.__relay_stream(response, headers)
            except (OSError, http.client.HTTPException):
                # Client went away or the gateway stream broke mid-response;
                # headers are already sent, so just drop the connection.
                self.close_connection = True
                return
            if record:
                hub.record_relay(
                    self.path,
                    self.headers,
                    body,
                    response.status,
                    captured,
                    event_stream,
                )
        finally:
            connection.close()

    def __route_webapps(
        self, method: str, parts: list[str], _query: Any, body: bytes
    ) -> None:
        """Relay ``/webapps/<name>/<path>?<query>`` to the app as the user."""
        hub = self.server.hub
        credential = self.__bearer()
        if not (hub.is_authorized(credential) or hub.registry.is_token(credential)):
            raise ComponentError(401, "a client API key or component token is required")
        raw = urllib.parse.urlsplit(self.path)
        prefix = f"/webapps/{urllib.parse.quote(parts[1], safe='')}"
        target = raw.path[len(prefix) :].lstrip("/") + (
            f"?{raw.query}" if raw.query else ""
        )
        connection, response = hub.forward_webapp(
            parts[1], method, target, self.headers.items(), body
        )
        try:
            headers = {
                name: value
                for name, value in response.getheaders()
                if name.lower() not in self.__UNRELAYED_RESPONSE_HEADERS
            }
            self.__relay_stream(response, headers)
        except (OSError, http.client.HTTPException):
            # Headers may already be sent; just drop the connection.
            self.close_connection = True
        finally:
            connection.close()

    def __relay_stream(self, response: Any, headers: dict[str, str]) -> bytes:
        """Relay a response as it arrives; returns its start, for recording.

        Uses chunked transfer encoding, or a closed connection for HTTP/1.0.
        """
        self.send_response(response.status)
        for name, value in headers.items():
            self.send_header(name, value)
        chunked = self.request_version != "HTTP/1.0"
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        captured = bytearray()
        while chunk := response.read1(65536):
            if len(captured) < self.__RECORD_LIMIT_BYTES:
                captured += chunk
            self.wfile.write(
                b"%X\r\n%s\r\n" % (len(chunk), chunk) if chunked else chunk
            )
            self.wfile.flush()
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        return bytes(captured)

    def __bearer(self) -> str:
        scheme, _, token = (self.headers.get("Authorization") or "").partition(" ")
        return token.strip() if scheme.lower() == "bearer" else ""

    def __body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    @staticmethod
    def __json_body(body: bytes) -> dict[str, Any]:
        try:
            parsed = json.loads(body or b"{}")
        except json.JSONDecodeError as error:
            raise ComponentError(400, f"invalid JSON body: {error}") from error
        if not isinstance(parsed, dict):
            raise ComponentError(400, "JSON body must be an object")
        return parsed

    @staticmethod
    def __path_query(query: dict[str, list[str]]) -> str:
        path = (query.get("path") or [""])[0]
        if not path:
            raise ComponentError(400, "path query parameter is required")
        return path

    def __request_host(self) -> str:
        host = self.headers.get("Host") or "localhost"
        if host.startswith("["):
            return host[: host.index("]") + 1]
        return host.rsplit(":", 1)[0]

    def __json(self, status: int, payload: dict[str, Any]) -> None:
        self.__raw(
            status,
            json.dumps(payload).encode(),
            {
                "Content-Type": "application/json",
                "Cache-Control": "no-store",
            },
        )

    def __raw(
        self, status: int, content: bytes, headers: dict[str, str] | None = None
    ) -> None:
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)
