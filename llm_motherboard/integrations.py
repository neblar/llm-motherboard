"""Hub-managed integration components: HTTP APIs and remote MCP servers.

Unlike shell components (projects connected by ``connect.sh``), integration
components are defined by the user, persisted in the components file, and
called directly by the hub. Configured header values are
secrets: they are added server-side to outgoing requests and are never returned
through the API, the dashboard, or to models.
"""

from __future__ import annotations

import http.client
import itertools
import json
import posixpath
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from typing import Any

from llm_motherboard.webapp import WEBAPP_TOOL_NAMES, WebAppComponent
from llm_motherboard.component_config import ComponentConfig
from llm_motherboard.components import ComponentError

TYPES = ("http", "mcp", "webapp")
HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
NAME_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
HEADER_NAME_PATTERN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}")
FORBIDDEN_HEADERS = frozenset(
    {"host", "content-length", "transfer-encoding", "connection"}
)
MASK = "***"
MAX_HEADERS = 32
MAX_HEADER_VALUE_CHARS = 8192
MAX_DESCRIPTION_CHARS = 2000
MAX_URL_CHARS = 2048
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 300.0
RESULT_CAP_BYTES = 20 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_TOOL_PAGES = 20
MCP_PROTOCOL_VERSION = "2025-06-18"
# Prompt budget for one MCP component's tool listing in the system text.
MCP_PROMPT_CHARS = 4000
MCP_TOOL_LINE_CHARS = 240
# After a failed tool-list fetch, reuse the error (instead of waiting out the
# timeout on every model round) until this many seconds pass or a refresh.
MCP_FAILURE_BACKOFF_SECONDS = 60.0
INTEGRATION_TOOLS = (
    frozenset({"http_request", "mcp_call", "mcp_list_tools"}) | WEBAPP_TOOL_NAMES
)
_SKIP_SECRET_CHARS = 6
_SECRET_SEPARATORS = re.compile(r"[\s,;:=]+")
_AUTH_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9!#$%&'*+.^_`|~-]*\s+(\S.*)$")
# Network failures of urllib/http.client that are not OSError/ValueError.
_NETWORK_ERRORS = (OSError, ValueError, http.client.HTTPException)


def _error(status: int, message: str) -> ComponentError:
    return ComponentError(status, message)


def _describe(error: Exception) -> str:
    """A short message for a network failure (some carry no text)."""
    text = str(error).strip()
    name = type(error).__name__
    return f"{name}: {text[:300]}" if text else name


def _cap(text: str, limit: int = RESULT_CAP_BYTES) -> tuple[str, bool]:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text, False
    return data[:limit].decode("utf-8", "ignore"), True


def _validate_url(value: Any, field_name: str, allow_query: bool) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > MAX_URL_CHARS
        or any(ord(char) < 33 for char in value.strip())
    ):
        raise _error(400, f"{field_name} must be an http or https URL")
    value = value.strip()
    try:
        url = urllib.parse.urlsplit(value)
        port_ok = url.port != 0
    except ValueError as error:
        raise _error(400, f"{field_name} must be an http or https URL") from error
    if url.scheme not in ("http", "https") or not url.hostname or not port_ok:
        raise _error(400, f"{field_name} must be an http or https URL")
    if url.username or url.password:
        raise _error(400, f"{field_name} must not contain credentials; use headers")
    if url.fragment or (url.query and not allow_query):
        raise _error(
            400,
            f"{field_name} must not contain a "
            + ("fragment" if allow_query else "query string or fragment"),
        )
    return value


def _validate_headers(value: Any, existing: dict[str, str] | None) -> dict[str, str]:
    """Validate configured headers; ``"***"`` keeps an existing value."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _error(400, "headers must be an object of header name to value")
    if len(value) > MAX_HEADERS:
        raise _error(400, f"at most {MAX_HEADERS} headers may be configured")
    previous = {name.lower(): item for name, item in (existing or {}).items()}
    headers: dict[str, str] = {}
    for name, item in value.items():
        if not isinstance(name, str) or not HEADER_NAME_PATTERN.fullmatch(name):
            raise _error(400, f"invalid header name {name!r}")
        if name.lower() in FORBIDDEN_HEADERS:
            raise _error(400, f"header {name} cannot be configured")
        if any(key.lower() == name.lower() for key in headers):
            raise _error(400, f"header {name} is configured twice")
        if item == MASK:
            if name.lower() not in previous:
                raise _error(
                    400, f"header {name} has no stored value to keep; enter a value"
                )
            item = previous[name.lower()]
        if (
            not isinstance(item, str)
            or len(item) > MAX_HEADER_VALUE_CHARS
            or any(char in item for char in "\r\n\0")
        ):
            raise _error(400, f"header {name} must be a single-line string")
        headers[name] = item
    return headers


def _validate_description(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > MAX_DESCRIPTION_CHARS:
        raise _error(
            400,
            f"description must be a string of at most {MAX_DESCRIPTION_CHARS} "
            "characters",
        )
    return value.strip()


def _validate_timeout(value: Any) -> float:
    if value is None:
        return DEFAULT_TIMEOUT
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not 1 <= value <= MAX_TIMEOUT
    ):
        raise _error(
            400, f"timeout must be a number of seconds from 1 to {MAX_TIMEOUT:g}"
        )
    return float(value)


def _validate_methods(value: Any) -> list[str]:
    if value is None:
        return ["GET"]
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise _error(400, f"allow_methods must be a list drawn from {HTTP_METHODS}")
    methods = {item.strip().upper() for item in value}
    if not methods or methods - set(HTTP_METHODS):
        raise _error(
            400, f"allow_methods must be a non-empty subset of {list(HTTP_METHODS)}"
        )
    return [method for method in HTTP_METHODS if method in methods]


def validate_browser(request: Any) -> dict[str, Any]:
    """A browser: its DevTools URL and request timeout."""
    if not isinstance(request, dict):
        raise _error(400, "JSON body must be an object")
    unknown = set(request) - {"url", "timeout"}
    if unknown:
        raise _error(400, f"unknown browser fields: {', '.join(sorted(unknown))}")
    return {
        "url": _validate_url(request.get("url"), "url", False),
        "timeout": _validate_timeout(request.get("timeout")),
    }


def validate_name(value: Any, kind: str) -> str:
    if not isinstance(value, str) or not NAME_PATTERN.fullmatch(value):
        raise _error(400, f"{kind} name must match [A-Za-z0-9._-]{{1,64}}")
    return value


def _origin(url: str) -> tuple[str, str, int | None]:
    """(scheme, host, port) with default ports normalized."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return ("", url, None)
    scheme = parts.scheme.lower()
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return (scheme, (parts.hostname or "").lower(), port)


_WEBAPP_FIELDS = (
    "browser",
    "keep_open",
    "sign_in_path",
    "sign_in_button",
    "curl",
)
MAX_SIGN_IN_CHARS = 200
MAX_CURL_HEADERS = 50
# Default DevTools sniff window for a signed-in request, in seconds.
DEFAULT_CURL_SECONDS = 15.0
MAX_CURL_SECONDS = 60.0


def _validate_curl(value: Any) -> dict[str, Any] | None:
    """A capture request: the page to load, the API path to match, headers to
    keep in the saved curl, a sniff window, and an optional CA cert file."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _error(400, "curl must be an object")
    unknown = set(value) - {"page", "path", "headers", "seconds", "cacert"}
    if unknown:
        raise _error(400, f"unknown curl fields: {', '.join(sorted(unknown))}")
    headers = value.get("headers")
    if (
        not isinstance(headers, list)
        or not headers
        or len(headers) > MAX_CURL_HEADERS
        or not all(isinstance(name, str) and name.strip() for name in headers)
    ):
        raise _error(400, f"curl.headers must be 1 to {MAX_CURL_HEADERS} header names")
    seconds = value.get("seconds", DEFAULT_CURL_SECONDS)
    if (
        not isinstance(seconds, (int, float))
        or isinstance(seconds, bool)
        or not 0 < seconds <= MAX_CURL_SECONDS
    ):
        raise _error(
            400, f"curl.seconds must be above 0 and at most {MAX_CURL_SECONDS}"
        )
    cacert = _validate_optional_text(value.get("cacert"), "curl.cacert")
    return {
        "page": _validate_optional_text(value.get("page"), "curl.page") or "/",
        "path": _validate_required_text(value.get("path"), "curl.path"),
        "headers": [name.strip() for name in headers],
        "seconds": float(seconds),
        "cacert": cacert,
    }


def _validate_required_text(value: Any, field_name: str) -> str:
    text = _validate_optional_text(value, field_name)
    if text is None:
        raise _error(400, f"{field_name} is required")
    return text


def _validate_optional_text(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > MAX_SIGN_IN_CHARS
    ):
        raise _error(400, f"{field_name} must be 1 to {MAX_SIGN_IN_CHARS} characters")
    return value.strip()


def _validate_webapp(
    request: dict[str, Any], pick: Callable[[str], Any]
) -> dict[str, Any]:
    for field in ("headers", "timeout"):
        if field in request:
            raise _error(400, f"webapp components do not take {field}")
    keep_open = pick("keep_open")
    if not isinstance(keep_open, bool | None):
        raise _error(400, "keep_open must be true or false")
    sign_in_path = _validate_optional_text(pick("sign_in_path"), "sign_in_path")
    sign_in_button = _validate_optional_text(pick("sign_in_button"), "sign_in_button")
    if sign_in_path is not None and not sign_in_path.startswith("/"):
        raise _error(400, "sign_in_path must start with /")
    if sign_in_button is not None and sign_in_path is None:
        raise _error(400, "sign_in_button needs sign_in_path")
    if sign_in_path is not None and not keep_open:
        raise _error(400, "sign_in_path needs keep_open")
    return {
        "url": _validate_url(pick("url"), "url", False),
        "browser": validate_name(pick("browser"), "browser"),
        "keep_open": bool(keep_open),
        "sign_in_path": sign_in_path,
        "sign_in_button": sign_in_button,
        "curl": _validate_curl(pick("curl")),
    }


def validate_config(
    request: dict[str, Any], existing: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Normalize a create (``existing`` is None) or partial update request."""
    if not isinstance(request, dict):
        raise _error(400, "JSON body must be an object")
    if existing is None:
        name = validate_name(request.get("name"), "component")
        kind = request.get("type")
        if kind not in TYPES:
            raise _error(400, "type must be http, mcp or webapp")
        current: dict[str, Any] = {}
    else:
        name, kind, current = existing["name"], existing["type"], existing
        if request.get("name", name) != name:
            raise _error(400, "integration components cannot be renamed")
        if request.get("type", kind) != kind:
            raise _error(400, "the type of an integration component cannot change")

    def pick(key: str) -> Any:
        return request[key] if key in request else current.get(key)

    config: dict[str, Any] = {
        "name": name,
        "type": kind,
        "description": _validate_description(pick("description")),
    }
    if kind != "http" and "allow_methods" in request:
        raise _error(400, "allow_methods applies only to http components")
    if kind == "webapp":
        return config | _validate_webapp(request, pick)
    for field in _WEBAPP_FIELDS:
        if field in request:
            raise _error(400, f"{field} applies only to webapp components")
    config["timeout"] = _validate_timeout(pick("timeout"))
    if kind == "http":
        if "url" in request and "base_url" not in request:
            raise _error(400, "http components use base_url, not url")
        url_key = "base_url"
        config["base_url"] = _validate_url(pick("base_url"), "base_url", False)
        config["allow_methods"] = _validate_methods(pick("allow_methods"))
    else:
        if "base_url" in request and "url" not in request:
            raise _error(400, "mcp components use url, not base_url")
        url_key = "url"
        config["url"] = _validate_url(pick("url"), "url", True)
    # Stored secrets stay bound to the origin they were entered for: moving the
    # component to another scheme/host/port requires re-entering them, so a key
    # holder cannot repoint it at their own server to collect the secrets.
    stored_headers: dict[str, str] | None = current.get("headers") or {}
    if existing is not None and _origin(str(current.get(url_key) or "")) != _origin(
        config[url_key]
    ):
        stored_headers = None
        if isinstance(request.get("headers"), dict) and any(
            item == MASK for item in request["headers"].values()
        ):
            raise _error(
                400, "re-enter secret header values when changing the URL origin"
            )
    if "headers" in request:
        config["headers"] = _validate_headers(request["headers"], stored_headers)
    else:
        config["headers"] = dict(stored_headers or {})
    return config


def public_config(config: dict[str, Any]) -> dict[str, Any]:
    """The config without secrets: header values are masked."""
    result = {
        key: value
        for key, value in config.items()
        if key not in ("headers", "created_at", "updated_at")
    }
    result["headers"] = {name: MASK for name in config.get("headers") or {}}
    result["created_at"] = config.get("created_at")
    result["updated_at"] = config.get("updated_at")
    result["allow"] = [config["type"]]
    result["url"] = config.get("url") or config.get("base_url")
    return result


class IntegrationStore:
    """Integration components, kept in the components file's ``integrations``
    section (name -> config, including secret header values)."""

    def __init__(self, config: ComponentConfig) -> None:
        """Validate the stored entries and fill in defaults for hand-edited ones."""
        self.__config = config
        stored = config.section("integrations")
        normalized = {
            name: self.__normalize(name, entry) for name, entry in stored.items()
        }
        if normalized != stored:
            config.update("integrations", lambda section: section.update(normalized))

    @staticmethod
    def __normalize(name: str, entry: dict[str, Any]) -> dict[str, Any]:
        try:
            config = validate_config({**entry, "name": name})
        except ComponentError as error:
            raise ValueError(f"integrations.{name}: {error}") from error
        del config["name"]
        created_at = entry.get("created_at", time.time())
        config["created_at"] = created_at
        config["updated_at"] = entry.get("updated_at", created_at)
        return config

    def exists(self, name: str) -> bool:
        return name in self.__config.section("integrations")

    def list(self) -> list[dict[str, Any]]:
        """Every integration including secrets (internal use only)."""
        section = self.__config.section("integrations")
        return [{"name": name, **section[name]} for name in sorted(section)]

    def get(self, name: str) -> dict[str, Any]:
        entry = self.__config.section("integrations").get(name)
        if entry is None:
            raise _error(404, f"integration component {name} not found")
        return {"name": name, **entry}

    def create(self, request: dict[str, Any]) -> dict[str, Any]:
        config = validate_config(request)
        name = config.pop("name")
        now = time.time()

        def change(section: dict[str, Any]) -> None:
            if name in section:
                raise _error(409, f"integration component {name} already exists")
            section[name] = {**config, "created_at": now, "updated_at": now}

        self.__config.update("integrations", change)
        return self.get(name)

    def update(self, name: str, request: dict[str, Any]) -> dict[str, Any]:
        existing = self.get(name)
        config = validate_config(request, existing)
        del config["name"]
        config.update(created_at=existing["created_at"], updated_at=time.time())
        self.__config.update(
            "integrations", lambda section: section.update({name: config})
        )
        return self.get(name)

    def delete(self, name: str) -> None:
        def change(section: dict[str, Any]) -> None:
            if section.pop(name, None) is None:
                raise _error(404, f"integration component {name} not found")

        self.__config.update("integrations", change)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return 3xx responses as-is: following them could leak configured headers
    to another host or escape the base URL."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class _Client:
    def __init__(self, config: dict[str, Any]) -> None:
        self.name: str = config["name"]
        self.config = config
        self.timeout: float = config["timeout"]
        self._headers: dict[str, str] = dict(config.get("headers") or {})
        secrets: set[str] = set()
        for value in self._headers.values():
            value = value.strip()
            secrets.add(value)
            scheme = _AUTH_SCHEME.match(value)
            if scheme:
                # "Bearer X": X is the credential; the scheme word is not secret.
                value = scheme.group(1).strip()
                secrets.add(value)
            secrets.update(_SECRET_SEPARATORS.split(value))
        # Longest first, so a full value is masked before its parts.
        self.__secrets = sorted(
            (item for item in secrets if len(item) >= _SKIP_SECRET_CHARS),
            key=len,
            reverse=True,
        )

    def redact(self, text: str) -> str:
        """Mask configured header values (and their credential parts or tokens)
        that a server may echo back."""
        for value in self.__secrets:
            text = text.replace(value, MASK)
        return text


class HttpComponent(_Client):
    """Calls an HTTP/REST API below a fixed base URL."""

    __PATH_SAFE = "/%:@!$&'()*+,;=-._~"

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self.allow_methods: list[str] = config["allow_methods"]
        base = urllib.parse.urlsplit(config["base_url"])
        base_path = base.path if base.path.endswith("/") else base.path + "/"
        self.__base = base._replace(path=base_path, query="", fragment="")

    def resolve(self, path: Any, query: Any = None) -> str:
        """Join a relative ``path`` (and query) onto the base URL, or raise 400."""
        if path is None:
            path = ""
        if (
            not isinstance(path, str)
            or len(path) > MAX_URL_CHARS
            or any(ord(char) < 32 or char == "\\" for char in path)
        ):
            raise _error(400, "path must be a relative URL path string")
        if path.startswith("//"):
            raise _error(400, "path must be relative to the base URL, not a host")
        try:
            parts = urllib.parse.urlsplit(path)
        except ValueError as error:
            raise _error(400, "path is not a valid relative URL") from error
        if parts.scheme or parts.netloc:
            raise _error(
                400,
                "path must be relative to the base URL; absolute URLs are not "
                "allowed (prefix a path containing ':' with './')",
            )
        if parts.fragment:
            raise _error(400, "path must not contain a fragment")
        segments = parts.path.lstrip("/").split("/")
        # Drop "." segments (also lets "./a:b" express a path containing ":").
        relative = "/".join(segment for segment in segments if segment != ".")
        if ".." in urllib.parse.unquote(relative).split("/"):
            raise _error(400, "path must stay under the base URL ('..' not allowed)")
        full_path = self.__base.path + urllib.parse.quote(
            relative, safe=self.__PATH_SAFE
        )
        url = urllib.parse.urlunsplit(
            (
                self.__base.scheme,
                self.__base.netloc,
                full_path,
                self.__query(parts.query, query),
                "",
            )
        )
        check = urllib.parse.urlsplit(url)
        normalized = posixpath.normpath(urllib.parse.unquote(check.path))
        base_path = posixpath.normpath(self.__base.path)
        if (
            check.scheme != self.__base.scheme
            or check.netloc != self.__base.netloc
            or not (
                normalized == base_path
                or normalized.startswith(base_path.rstrip("/") + "/")
            )
        ):
            raise _error(400, "path must stay under the base URL")
        return url

    @staticmethod
    def __query(existing: str, query: Any) -> str:
        if query is None or query == {}:
            return existing
        if not isinstance(query, dict):
            raise _error(400, "query must be an object of parameter names to values")
        pairs: list[tuple[str, str]] = []
        for key, value in query.items():
            values = value if isinstance(value, list) else [value]
            for item in values:
                if isinstance(item, bool):
                    item = "true" if item else "false"
                if not isinstance(item, (str, int, float)):
                    raise _error(400, f"query parameter {key} must be scalar")
                pairs.append((str(key), str(item)))
        encoded = urllib.parse.urlencode(pairs)
        return f"{existing}&{encoded}" if existing else encoded

    def request(
        self,
        method: str,
        path: Any,
        query: Any = None,
        body: Any = None,
        headers: Any = None,
    ) -> str:
        """Perform one request; return a JSON result for the model."""
        method = method.upper()
        if method not in self.allow_methods:
            raise _error(403, f"component {self.name} does not allow {method}")
        url = self.resolve(path, query)
        outgoing = self.__request_headers(headers)
        data: bytes | None = None
        if body is not None and body != "":
            if isinstance(body, (dict, list)):
                data = json.dumps(body).encode()
                content_type = "application/json"
            elif isinstance(body, str):
                data = body.encode()
                try:
                    json.loads(body)
                    content_type = "application/json"
                except json.JSONDecodeError:
                    content_type = "text/plain; charset=utf-8"
            else:
                raise _error(400, "body must be a string or JSON value")
            if not any(name.lower() == "content-type" for name in outgoing):
                outgoing["Content-Type"] = content_type
        outgoing.update(self._headers)  # Configured (secret) headers always win.
        request = urllib.request.Request(
            url, data=data, method=method, headers=outgoing
        )
        try:
            with _OPENER.open(request, timeout=self.timeout) as response:
                return self.__result(response.status, response.headers, response)
        except urllib.error.HTTPError as error:
            with error:
                return self.__result(error.code, error.headers, error)
        except _NETWORK_ERRORS as error:
            raise _error(
                502,
                f"component {self.name} request failed: "
                + self.redact(_describe(error)),
            ) from error

    def __request_headers(self, headers: Any) -> dict[str, str]:
        if headers is None:
            return {}
        if not isinstance(headers, dict):
            raise _error(400, "headers must be an object of header name to value")
        configured = {name.lower() for name in self._headers}
        outgoing: dict[str, str] = {}
        for name, value in headers.items():
            if not isinstance(name, str) or not HEADER_NAME_PATTERN.fullmatch(name):
                raise _error(400, f"invalid header name {name!r}")
            if not isinstance(value, str) or any(c in value for c in "\r\n\0"):
                raise _error(400, f"header {name} must be a single-line string")
            lowered = name.lower()
            if lowered in FORBIDDEN_HEADERS or lowered in configured:
                continue
            outgoing[name] = value
        return outgoing

    def __result(self, status: int, headers: Any, stream: Any) -> str:
        raw = stream.read(RESULT_CAP_BYTES + 1)
        truncated = len(raw) > RESULT_CAP_BYTES
        text = raw[:RESULT_CAP_BYTES].decode("utf-8", "ignore")
        selected = {
            name: value
            for name in ("Content-Type", "Location")
            if (value := headers.get(name)) is not None
        }
        return json.dumps(
            {
                "status": status,
                "headers": {name.lower(): value for name, value in selected.items()},
                "body": self.redact(text),
                "truncated": truncated,
            }
        )

    def test(self) -> dict[str, Any]:
        url = self.resolve("")
        request = urllib.request.Request(url, method="GET", headers=self._headers)
        try:
            with _OPENER.open(request, timeout=self.timeout) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            error.close()
            status = error.code
        except _NETWORK_ERRORS as error:
            return {
                "ok": False,
                "error": f"request failed: {self.redact(_describe(error))}",
            }
        result: dict[str, Any] = {"ok": status < 400, "status": status}
        if status >= 400:
            result["error"] = f"base URL returned HTTP {status}"
        return result


class _SessionExpired(Exception):
    pass


class McpComponent(_Client):
    """A remote MCP server spoken to over the Streamable HTTP transport."""

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self.url: str = config["url"]
        # Guards the cached state only; never held across network I/O.
        self.__lock = threading.Lock()
        self.__ids = itertools.count(1)
        self.__session_id: str | None = None
        self.__protocol: str | None = None
        self.__tools: list[dict[str, Any]] | None = None
        self.__failure: tuple[float, ComponentError] | None = None
        # Set while one thread fetches the tool list (single flight).
        self.__fetching: threading.Event | None = None
        self.server_info: dict[str, Any] = {}

    @property
    def cached_tools(self) -> list[dict[str, Any]] | None:
        tools = self.__tools
        return None if tools is None else list(tools)

    def recent_failure(self) -> ComponentError | None:
        """The last tool-list failure while it is still within its backoff."""
        failure = self.__failure
        if (
            failure is not None
            and time.monotonic() - failure[0] < MCP_FAILURE_BACKOFF_SECONDS
        ):
            return failure[1]
        return None

    def loading(self) -> bool:
        return self.__fetching is not None

    def prefetch(self) -> None:
        """Fetch the tool list in a daemon thread unless cached, already being
        fetched, or recently failed. Never blocks."""
        if (
            self.__tools is not None
            or self.__fetching is not None
            or self.recent_failure() is not None
        ):
            return

        def fetch() -> None:
            try:
                self.tools()
            except Exception:  # noqa: BLE001 - recorded as __failure
                pass

        threading.Thread(
            target=fetch, name=f"mcp-tools-{self.name}", daemon=True
        ).start()

    def tools(self, refresh: bool = False) -> list[dict[str, Any]]:
        """The server's tools, fetched on first use or when ``refresh`` is set.

        Only one thread fetches at a time; concurrent callers wait (up to the
        timeout) for that fetch instead of starting their own.
        """
        with self.__lock:
            if not refresh and self.__tools is not None:
                return list(self.__tools)
            failure = self.recent_failure()
            if not refresh and failure is not None:
                raise _error(failure.status, str(failure))
            event = self.__fetching
            leader = event is None
            if event is None:
                event = self.__fetching = threading.Event()
        if not leader:
            if not event.wait(self.timeout * 3 + 1):
                raise _error(
                    504, f"MCP component {self.name} is still listing its tools"
                )
            with self.__lock:
                if self.__tools is not None:
                    return list(self.__tools)
                failure = self.__failure
            if failure is not None:
                raise _error(failure[1].status, str(failure[1]))
            raise _error(502, f"MCP component {self.name} listed no tools")
        try:
            self.__initialize()
            tools = self.__list_tools()
        except Exception as error:
            failed = (
                error
                if isinstance(error, ComponentError)
                else _error(
                    502,
                    f"MCP component {self.name} failed to list tools: "
                    + type(error).__name__,
                )
            )
            with self.__lock:
                self.__failure = (time.monotonic(), failed)
                self.__fetching = None
            event.set()
            if failed is error:
                raise
            raise failed from error
        with self.__lock:
            self.__tools = tools
            self.__failure = None
            self.__fetching = None
        event.set()
        return list(tools)

    def call_tool(self, tool: Any, arguments: Any) -> str:
        if not isinstance(tool, str) or not tool:
            raise _error(400, "tool must be the name of an MCP tool")
        if arguments is None:
            arguments = {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except json.JSONDecodeError as error:
                raise _error(400, "arguments must be a JSON object") from error
        if not isinstance(arguments, dict):
            raise _error(400, "arguments must be an object")
        names = {item.get("name") for item in self.tools()}
        if tool not in names:
            names = {item.get("name") for item in self.tools(refresh=True)}
            if tool not in names:
                raise _error(
                    400,
                    f"MCP component {self.name} has no tool {tool}; available: "
                    + ", ".join(sorted(str(name) for name in names)),
                )
        result = self.__call("tools/call", {"name": tool, "arguments": arguments})
        return self.redact(flatten_tool_result(result))

    def list_tools_text(self, refresh: bool = False) -> str:
        tools = [
            {
                "name": item.get("name"),
                "description": item.get("description", ""),
                "inputSchema": item.get("inputSchema", {}),
            }
            for item in self.tools(refresh)
        ]
        text, truncated = _cap(json.dumps({"component": self.name, "tools": tools}))
        return text + ("\n… (truncated)" if truncated else "")

    def test(self) -> dict[str, Any]:
        try:
            tools = self.tools(refresh=True)
        except ComponentError as error:
            return {"ok": False, "error": str(error)}
        return {
            "ok": True,
            "tools": len(tools),
            "server": self.server_info.get("name", ""),
        }

    def __call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self.__tools is None:
            self.tools()
        try:
            return self.__rpc(method, params)
        except _SessionExpired:
            self.__initialize()
            try:
                return self.__rpc(method, params)
            except _SessionExpired as error:
                raise _error(
                    502, f"MCP component {self.name} rejected the session"
                ) from error

    def __initialize(self) -> None:
        # The current session stays usable until the new one replaces it, so
        # concurrent tool calls are not sent without a session meanwhile.
        try:
            result = self.__rpc(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "llm-motherboard", "version": "0.1"},
                },
            )
            protocol = result.get("protocolVersion")
            self.__protocol = (
                protocol if isinstance(protocol, str) else MCP_PROTOCOL_VERSION
            )
            info = result.get("serverInfo")
            self.server_info = info if isinstance(info, dict) else {}
            self.__rpc("notifications/initialized", None, notify=True)
        except _SessionExpired as error:
            raise _error(
                502, f"MCP component {self.name} rejected initialization"
            ) from error

    def __list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_TOOL_PAGES):
            result = self.__rpc("tools/list", {"cursor": cursor} if cursor else {})
            page = result.get("tools")
            if not isinstance(page, list):
                raise _error(502, f"MCP component {self.name} returned no tool list")
            tools.extend(
                item
                for item in page
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            )
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                break
        return tools

    def __rpc(
        self, method: str, params: dict[str, Any] | None, notify: bool = False
    ) -> dict[str, Any]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        request_id = None
        if not notify:
            request_id = next(self.__ids)
            message["id"] = request_id
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self._headers,
        }
        if method != "initialize":  # a new session starts without one
            if self.__session_id:
                headers["Mcp-Session-Id"] = self.__session_id
            if self.__protocol:
                headers["MCP-Protocol-Version"] = self.__protocol
        request = urllib.request.Request(
            self.url, data=json.dumps(message).encode(), method="POST", headers=headers
        )
        try:
            with _OPENER.open(request, timeout=self.timeout) as response:
                if method == "initialize":
                    session = response.headers.get("Mcp-Session-Id")
                    self.__session_id = session.strip() if session else None
                if notify:
                    return {}
                content_type = response.headers.get("Content-Type", "")
                if "text/event-stream" in content_type:
                    reply = self.__from_stream(response, request_id)
                else:
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise _error(502, f"MCP component {self.name} reply too large")
                    reply = self.__match(json.loads(raw or b"null"), request_id)
        except urllib.error.HTTPError as error:
            with error:
                detail = error.read(300).decode("utf-8", "replace")
            if error.code == 404 and self.__session_id and method != "initialize":
                raise _SessionExpired() from error
            raise _error(
                502,
                f"MCP component {self.name} returned HTTP {error.code}"
                + (f": {self.redact(detail)}" if detail else ""),
            ) from error
        except _NETWORK_ERRORS as error:
            raise _error(
                502,
                f"MCP component {self.name} is unavailable: "
                + self.redact(_describe(error)),
            ) from error
        if reply is None:
            raise _error(502, f"MCP component {self.name} sent no response to {method}")
        if "error" in reply:
            failure = reply["error"] if isinstance(reply["error"], dict) else {}
            raise _error(
                502,
                f"MCP component {self.name} error {failure.get('code', '')}: "
                + self.redact(str(failure.get("message", "unknown error"))),
            )
        result = reply.get("result")
        if not isinstance(result, dict):
            raise _error(502, f"MCP component {self.name} returned an invalid result")
        return result

    @staticmethod
    def __match(payload: Any, request_id: Any) -> dict[str, Any] | None:
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if (
                isinstance(item, dict)
                and item.get("id") == request_id
                and ("result" in item or "error" in item)
            ):
                return item
        return None

    def __from_stream(self, response: Any, request_id: Any) -> dict[str, Any] | None:
        data: list[str] = []
        total = 0

        def dispatch() -> dict[str, Any] | None:
            text = "\n".join(data)
            data.clear()
            if not text.strip():
                return None
            return self.__match(json.loads(text), request_id)

        for raw in response:
            total += len(raw)
            if total > MAX_RESPONSE_BYTES:
                raise _error(502, f"MCP component {self.name} stream too large")
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                if (reply := dispatch()) is not None:
                    return reply
                continue
            if line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            if field == "data":
                data.append(value[1:] if value.startswith(" ") else value)
        return dispatch()


def flatten_tool_result(result: dict[str, Any]) -> str:
    """Flatten an MCP ``tools/call`` result to capped JSON text for a model."""
    parts: list[str] = []
    content = result.get("content")
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            parts.append(str(block.get("text", "")))
        elif kind in ("image", "audio"):
            mime = block.get("mimeType")
            parts.append(f"[{kind} {mime}]" if mime else f"[{kind}]")
        elif kind == "resource":
            resource = block.get("resource")
            uri = resource.get("uri", "") if isinstance(resource, dict) else ""
            parts.append(f"[resource {uri}]")
        elif kind == "resource_link":
            parts.append(f"[resource {block.get('uri', '')}]")
        else:
            parts.append(f"[{kind}]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"]))
    text, truncated = _cap("\n\n".join(parts))
    return json.dumps(
        {
            "isError": bool(result.get("isError")),
            "content": text,
            "truncated": truncated,
        }
    )


def compact_schema(schema: Any) -> str:
    """``(a*: string, b: integer)`` for an object input schema; ``*`` = required."""
    if not isinstance(schema, dict):
        return "()"
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return "()"
    raw_required = schema.get("required")
    required = (
        {item for item in raw_required if isinstance(item, str)}
        if isinstance(raw_required, list)
        else set()
    )
    fields = []
    for key, spec in itertools.islice(properties.items(), 64):
        kind: Any = spec.get("type", "any") if isinstance(spec, dict) else "any"
        if isinstance(kind, list):
            kind = "|".join(item for item in kind if isinstance(item, str)) or "any"
        elif not isinstance(kind, str):
            kind = "any"
        fields.append(f"{str(key)[:64]}{'*' if key in required else ''}: {kind[:40]}")
    return f"({', '.join(fields)})"


def describe_mcp_tools(tools: Iterable[dict[str, Any]]) -> str:
    """Capped tool listing (name, one-line description, compact schema)."""
    lines: list[str] = []
    used = 0
    tools = [tool for tool in tools if isinstance(tool, dict)]
    for index, tool in enumerate(tools):
        raw = tool.get("description")
        description = (raw if isinstance(raw, str) else "").strip().splitlines()
        line = f"  - {tool.get('name')}{compact_schema(tool.get('inputSchema'))}"
        if description:
            line += f": {description[0]}"
        if len(line) > MCP_TOOL_LINE_CHARS:
            line = line[: MCP_TOOL_LINE_CHARS - 1] + "…"
        if used + len(line) > MCP_PROMPT_CHARS:
            lines.append(f"  - … {len(tools) - index} more tools (use mcp_list_tools)")
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines) if lines else "  (no tools)"


def http_request_tool(methods: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": "http_request",
            "description": (
                "Call an HTTP API component. The path is relative to the "
                "component's base URL; authentication is added automatically. "
                "Returns the status, content type, and body (capped at 20 KB)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "component": {
                        "type": "string",
                        "description": "HTTP API component name",
                    },
                    "method": {"type": "string", "enum": methods},
                    "path": {
                        "type": "string",
                        "description": "Path relative to the base URL, e.g. users/42",
                    },
                    "query": {
                        "type": "object",
                        "description": "Query parameters",
                        "additionalProperties": {"type": "string"},
                    },
                    "body": {
                        "type": "string",
                        "description": (
                            "Request body; JSON text is sent as application/json"
                        ),
                    },
                    "headers": {
                        "type": "object",
                        "description": "Extra request headers",
                        "additionalProperties": {"type": "string"},
                    },
                },
                "required": ["component", "method", "path"],
            },
        },
    }


MCP_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "mcp_call",
            "description": (
                "Call a tool on an MCP server component. Returns the tool's "
                "content as text plus isError."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "component": {
                        "type": "string",
                        "description": "MCP server component name",
                    },
                    "tool": {"type": "string", "description": "MCP tool name"},
                    "arguments": {
                        "type": "object",
                        "description": "Tool arguments matching its input schema",
                    },
                },
                "required": ["component", "tool"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mcp_list_tools",
            "description": (
                "List the tools of an MCP server component with their full input "
                "schemas."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "component": {
                        "type": "string",
                        "description": "MCP server component name",
                    },
                    "refresh": {
                        "type": "boolean",
                        "description": "Re-fetch the list from the server",
                    },
                },
                "required": ["component"],
            },
        },
    },
]


Client = HttpComponent | McpComponent | WebAppComponent


def make_client(config: dict[str, Any]) -> HttpComponent | McpComponent:
    return HttpComponent(config) if config["type"] == "http" else McpComponent(config)
