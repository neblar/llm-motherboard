import json
import secrets
import shlex
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any

import yaml

from llm_motherboard.components import ComponentError, ComponentRegistry, Job
from llm_motherboard.history import ChatHistory


class ComponentHub:
    __SECTION = "components"
    __DEFAULT_API_PORT = 8317
    __POLL_SECONDS = 25.0
    __STALE_AFTER_SECONDS = 90.0
    __DEFAULT_TIMEOUT_SECONDS = 120.0
    __MAX_TIMEOUT_SECONDS = 3600.0
    __PAIRING_SECONDS = 120

    def __init__(
        self,
        port: int,
        api_port: int,
        api_keys: list[str],
        history_path: str = ":memory:",
    ) -> None:
        self.__port = port
        self.__api_port = api_port
        self.__api_keys = api_keys
        self.history = ChatHistory(history_path)
        self.__pairings: dict[str, dict[str, Any]] = {}
        self.__pairing_lock = threading.Lock()
        self.registry = ComponentRegistry(self.__STALE_AFTER_SECONDS)
        templates = resources.files("llm_motherboard").joinpath("templates")
        self.__templates = {
            name: templates.joinpath(name).read_text()
            for name in ("connect.sh", "dashboard.html")
        }
        self.__server: ComponentHubServer | None = None

    @classmethod
    def from_config(
        cls, config_text: str
    ) -> "ComponentHub | None":
        config = yaml.safe_load(config_text) or {}
        section = config.get(cls.__SECTION)
        if not section:
            return None
        port = section.get("port")
        if not isinstance(port, int) or isinstance(port, bool):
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
        return cls(port, api_port, api_keys, history_path)

    @property
    def port(self) -> int:
        return self.__server.server_address[1] if self.__server else self.__port

    @property
    def poll_seconds(self) -> float:
        return self.__POLL_SECONDS

    def start(self) -> None:
        self.__server = ComponentHubServer(("0.0.0.0", self.__port), self)
        threading.Thread(target=self.__server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self.__server:
            self.__server.shutdown()
            self.__server.server_close()
        self.history.close()

    def is_authorized(self, api_key: str) -> bool:
        return api_key in self.__api_keys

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

    def complete_chat(
        self, api_key: str, conversation_id: str, model: str | None = None
    ) -> dict[str, Any]:
        try:
            conversation = self.history.get(conversation_id)
        except KeyError as error:
            raise ComponentError(404, "conversation not found") from error
        model = model if model is not None else conversation["model"]
        if not model.strip():
            raise ComponentError(400, "model is required")
        gateway_messages: list[dict[str, Any]] = []
        for item in conversation["messages"]:
            if item["role"] == "tool":
                try:
                    detail = json.loads(item["content"])
                except json.JSONDecodeError:
                    detail = {"result": item["content"]}
                gateway_messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Workspace tool result (read-only):\n"
                            + str(detail.get("result", ""))[:20000]
                        ),
                    }
                )
            else:
                gateway_messages.append(
                    {"role": item["role"], "content": item["content"]}
                )
        components = self.registry.list()
        readable_components = [item for item in components if "read" in item.get("allow", [])]
        tools = self.__agent_tools() if readable_components else []
        if tools:
            gateway_messages.insert(
                0,
                {
                    "role": "system",
                    "content": (
                        "You can inspect connected workspaces when useful. The available "
                        "component names and roots are: "
                        + json.dumps([{"name": item["name"], "root": item["root"]} for item in readable_components])
                        + ". Use list_files and read_file with the component name to inspect "
                        "any connected workspace. Access is read-only: never claim to execute "
                        "commands or change files. If no component is specified, choose the "
                        "most relevant one based on the user's request."
                    ),
                },
            )
        for _ in range(5):
            payload: dict[str, Any] = {
                "model": model,
                "messages": gateway_messages,
                "stream": False,
            }
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"
            response = self.__api("chat/completions", api_key, payload)
            message = self.__completion_message(response)
            calls = message.get("tool_calls")
            if not calls:
                content = message.get("content")
                if not isinstance(content, str):
                    raise ComponentError(502, "gateway returned an invalid chat completion")
                self.history.append(conversation_id, [("assistant", content)])
                return self.history.get(conversation_id)
            gateway_messages.append(message)
            self.__run_agent_tools(conversation_id, calls, gateway_messages)
        raise ComponentError(502, "assistant exceeded the maximum tool-call rounds")

    @staticmethod
    def __agent_tools() -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "list_files",
                    "description": "List files under a relative directory in any connected readable component.",
                    "parameters": {"type": "object", "properties": {"component": {"type": "string", "description": "Connected component name"}, "path": {"type": "string"}}, "required": ["component", "path"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file from any connected readable component using its relative path.",
                    "parameters": {"type": "object", "properties": {"component": {"type": "string", "description": "Connected component name"}, "path": {"type": "string"}}, "required": ["component", "path"]},
                },
            },
        ]

    @staticmethod
    def __completion_message(response: dict[str, Any]) -> dict[str, Any]:
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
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
    ) -> None:
        for call in calls:
            if not isinstance(call, dict):
                raise ComponentError(502, "agent returned an invalid tool call")
            function = call.get("function") or {}
            if not isinstance(function, dict):
                raise ComponentError(502, "agent returned an invalid tool function")
            tool_name = function.get("name")
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError as error:
                raise ComponentError(502, "agent returned invalid tool arguments") from error
            path = arguments.get("path") if isinstance(arguments, dict) else None
            component_name = arguments.get("component") if isinstance(arguments, dict) else None
            if tool_name not in {"list_files", "read_file"}:
                raise ComponentError(400, "agent requested an unsupported tool")
            if not isinstance(component_name, str) or not component_name:
                raise ComponentError(400, "agent must choose a connected component")
            if (
                not isinstance(path, str)
                or not path
                or len(path) > 1024
                or path.startswith("/")
                or ".." in path.split("/")
                or any(ord(char) < 32 for char in path)
            ):
                raise ComponentError(400, "agent tool paths must remain inside the component")
            activity = json.dumps(
                {"tool_call_id": call.get("id", ""), "name": tool_name, "component": component_name, "arguments": arguments, "status": "running"}
            )
            activity_id = self.history.append_tool_activity(conversation_id, activity)
            try:
                component = self.registry.get(component_name)
                if "read" not in component.allow:
                    raise ComponentError(403, f"component {component_name} does not allow read")
                if tool_name == "list_files":
                    safe_path = "." if path == "." else f"./{path}"
                    job = component.submit(Job("list", safe_path, b"", self.timeout(None)))
                else:
                    job = component.submit(Job("read", path, b"", self.timeout(None)))
                result = job.output.decode("utf-8", "replace")[:20000]
                tool_id = call.get("id", "")
                tool_record = json.dumps(
                    {"tool_call_id": call.get("id", ""), "name": tool_name, "component": component_name, "arguments": arguments, "status": "complete", "result": result}
                )
                self.history.update_tool_activity(conversation_id, activity_id, tool_record)
            except ComponentError as error:
                tool_record = json.dumps(
                    {"tool_call_id": call.get("id", ""), "name": tool_name, "component": component_name, "arguments": arguments, "status": "error", "result": str(error)}
                )
                self.history.update_tool_activity(conversation_id, activity_id, tool_record)
                raise
            gateway_messages.append(
                {"role": "tool", "tool_call_id": tool_id, "content": result}
            )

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

    def report_provider_pair(self, api_key: str, request: dict[str, Any]) -> dict[str, str]:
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

    def timeout(self, requested: Any) -> float:
        if requested is None:
            return self.__DEFAULT_TIMEOUT_SECONDS
        if not isinstance(requested, (int, float)) or isinstance(requested, bool):
            raise ComponentError(400, "timeout must be a number of seconds")
        return max(1.0, min(float(requested), self.__MAX_TIMEOUT_SECONDS))


class ComponentHubServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], hub: ComponentHub) -> None:
        super().__init__(address, ComponentHubHandler)
        self.hub = hub


class ComponentHubHandler(BaseHTTPRequestHandler):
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
            self.__route(method, parts, query, body)
        except ComponentError as error:
            self.__json(error.status, {"error": str(error)})

    def __route(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes
    ) -> None:
        hub = self.server.hub
        match (method, parts):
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
                self.__require_client()
                script = hub.script("connect.sh", self.__request_host(), self.__bearer())
                self.__raw(200, script.encode(), {"Content-Type": "text/x-shellscript"})
            case ("GET", ["setup"]):
                self.__require_client()
                self.__json(200, hub.setup_catalog(self.__bearer()))
            case ("POST", ["setup", "pair"]):
                self.__require_client()
                self.__json(
                    201,
                    hub.create_provider_pair(self.__bearer(), self.__json_body(body)),
                )
            case ("POST", ["setup", "pair", "redeem"]):
                request = self.__json_body(body)
                self.__json(200, hub.redeem_provider_pair(request.get("code")))
            case ("GET", ["setup", "pair", "status"]):
                self.__require_client()
                code = (query.get("code") or [""])[0]
                self.__json(200, hub.provider_pair_status(self.__bearer(), code))
            case ("POST", ["setup", "pair", "status"]):
                self.__require_client()
                self.__json(
                    200,
                    hub.report_provider_pair(
                        self.__bearer(), self.__json_body(body)
                    ),
                )
            case ("POST", ["components"]):
                self.__require_client()
                allow = {
                    kind.strip()
                    for kind in self.headers.get("X-Component-Allow", "").split(",")
                    if kind.strip()
                }
                component = hub.registry.register(
                    self.headers.get("X-Component-Name", ""),
                    self.headers.get("X-Component-Root", ""),
                    allow,
                )
                self.__raw(
                    201, component.token.encode(), {"Content-Type": "text/plain"}
                )
            case ("GET", ["components"]):
                self.__require_client()
                self.__json(200, {"components": hub.registry.list()})
            case ("GET", ["components", name, "inventory"]):
                self.__require_client()
                component = hub.registry.get(name)
                if "read" not in component.allow:
                    raise ComponentError(403, f"component {name} does not allow read")
                path = (query.get("path") or ["."])[0]
                if path.startswith("/") or ".." in path.split("/"):
                    raise ComponentError(400, "inventory path must remain inside the component")
                job = component.submit(Job("list", path, b"", hub.timeout(None)))
                if job.status:
                    raise ComponentError(409, job.output.decode("utf-8", "replace"))
                files = [line for line in job.output.decode("utf-8", "replace").splitlines() if line]
                self.__json(200, {"component": name, "path": path, "files": files, "count": len(files)})
            case ("GET", ["history"]):
                self.__require_client()
                self.__json(200, {"conversations": hub.history.list()})
            case ("POST", ["history"]):
                self.__require_client()
                request = self.__json_body(body)
                title = request.get("title", "New chat")
                mode = request.get("mode", "chat")
                model = request.get("model", "")
                component = request.get("component", "")
                if not all(isinstance(value, str) for value in (title, mode, model, component)):
                    raise ComponentError(400, "title, mode, model, and component must be strings")
                if mode not in {"chat", "agent"}:
                    raise ComponentError(400, "mode must be chat or agent")
                self.__json(201, hub.history.create(title, mode, model, component))
            case ("GET", ["history", conversation_id]):
                self.__require_client()
                try:
                    self.__json(200, hub.history.get(conversation_id))
                except KeyError as error:
                    raise ComponentError(404, "conversation not found") from error
            case ("PATCH", ["history", conversation_id]):
                self.__require_client()
                request = self.__json_body(body)
                title = request.get("title", "New chat")
                mode = request.get("mode", "chat")
                component = request.get("component", "")
                if not all(isinstance(value, str) for value in (title, mode, component)):
                    raise ComponentError(400, "title, mode, and component must be strings")
                if mode not in {"chat", "agent"}:
                    raise ComponentError(400, "mode must be chat or agent")
                try:
                    self.__json(200, hub.history.update(conversation_id, title, mode, component))
                except KeyError as error:
                    raise ComponentError(404, "conversation not found") from error
            case ("PUT", ["history", conversation_id, "model"]):
                self.__require_client()
                model = self.__json_body(body).get("model")
                if not isinstance(model, str):
                    raise ComponentError(400, "model must be a string")
                try:
                    self.__json(200, hub.history.set_model(conversation_id, model))
                except KeyError as error:
                    raise ComponentError(404, "conversation not found") from error
            case ("DELETE", ["history", conversation_id]):
                self.__require_client()
                try:
                    hub.history.delete(conversation_id)
                except KeyError as error:
                    raise ComponentError(404, "conversation not found") from error
                self.__raw(204, b"")
            case ("POST", ["history", conversation_id, "clear"]):
                self.__require_client()
                try:
                    self.__json(200, hub.history.clear(conversation_id))
                except KeyError as error:
                    raise ComponentError(404, "conversation not found") from error
            case ("POST", ["history", conversation_id, "messages"]):
                self.__require_client()
                request = self.__json_body(body)
                messages = request.get("messages")
                if not isinstance(messages, list) or any(
                    not isinstance(item, dict)
                    or not isinstance(item.get("role"), str)
                    or not isinstance(item.get("content"), str)
                    for item in messages
                ):
                    raise ComponentError(400, "messages must be a list of role/content objects")
                try:
                    existing = hub.history.get(conversation_id)
                    hub.history.append(
                        conversation_id,
                        [(item["role"], item["content"]) for item in messages],
                    )
                    if not existing["messages"] and existing["title"] == "New chat" and messages:
                        first = messages[0]["content"].strip().replace("\n", " ")
                        title = first[:52] + ("…" if len(first) > 52 else "")
                        hub.history.update(
                            conversation_id,
                            title,
                            existing["mode"],
                            existing["component"],
                        )
                except KeyError as error:
                    raise ComponentError(404, "conversation not found") from error
                self.__json(200, hub.history.get(conversation_id))
            case ("POST", ["history", conversation_id, "chat"]):
                self.__require_client()
                request = self.__json_body(body)
                model = request.get("model")
                if model is not None and not isinstance(model, str):
                    raise ComponentError(400, "model must be a string")
                self.__json(200, hub.complete_chat(self.__bearer(), conversation_id, model))
            case ("DELETE", ["components", name]):
                if not hub.is_authorized(self.__bearer()):
                    hub.registry.authenticate(name, self.__bearer())
                hub.registry.remove(name)
                self.__raw(204, b"")
            case ("GET", ["components", name, "jobs", "next"]):
                component = hub.registry.authenticate(name, self.__bearer())
                job = component.next_job(hub.poll_seconds)
                if component.revoked:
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
                            "X-Job-Timeout": str(int(job.timeout)),
                        },
                    )
            case ("POST", ["components", name, "jobs", job_id]):
                component = hub.registry.authenticate(name, self.__bearer())
                status = int(self.headers.get("X-Job-Status", "-1"))
                component.complete(job_id, status, body)
                self.__raw(204, b"")
            case ("POST", ["components", name, "exec"]):
                self.__require_client()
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
                self.__require_client()
                job = hub.registry.get(name).submit(
                    Job("read", self.__path_query(query), b"", hub.timeout(None))
                )
                if job.status != 0:
                    raise ComponentError(404, job.output.decode("utf-8", "replace"))
                self.__raw(
                    200, job.output, {"Content-Type": "application/octet-stream"}
                )
            case ("PUT", ["components", name, "files"]):
                self.__require_client()
                job = hub.registry.get(name).submit(
                    Job("write", self.__path_query(query), body, hub.timeout(None))
                )
                if job.status != 0:
                    raise ComponentError(409, job.output.decode("utf-8", "replace"))
                self.__raw(204, b"")
            case _:
                raise ComponentError(404, "not found")

    def __require_client(self) -> None:
        if not self.server.hub.is_authorized(self.__bearer()):
            raise ComponentError(401, "a valid client API key is required")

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
