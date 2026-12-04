import json
import os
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
    __APPROVAL_SECONDS = 600.0
    __AUTO_APPROVED_COMMANDS = {"date", "pwd"}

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
        self.__pending_approvals: dict[str, dict[str, Any]] = {}
        self.__approval_lock = threading.Lock()
        self.registry = ComponentRegistry(self.__STALE_AFTER_SECONDS)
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

    def decide_tool_approval(
        self, conversation_id: str, approval_id: str, approved: bool
    ) -> None:
        with self.__approval_lock:
            approval = self.__pending_approvals.get(approval_id)
            if approval is None or approval["conversation_id"] != conversation_id:
                raise ComponentError(404, "pending tool approval not found")
            if approval["decision"] is not None:
                raise ComponentError(409, "tool approval already decided")
            approval["decision"] = approved
            approval["event"].set()

    def __request_tool_approval(
        self, conversation_id: str, component: str, command: str
    ) -> str:
        approval_id = secrets.token_urlsafe(24)
        approval = {
            "conversation_id": conversation_id,
            "component": component,
            "command": command,
            "decision": None,
            "event": threading.Event(),
        }
        with self.__approval_lock:
            self.__pending_approvals[approval_id] = approval
        self.history.append_tool_activity(
            conversation_id,
            json.dumps(
                {
                    "name": "component_exec",
                    "component": component,
                    "arguments": {"command": command, "approval_id": approval_id},
                    "status": "approval_pending",
                    "result": "",
                }
            ),
        )
        return approval_id

    def __wait_tool_approval(self, approval_id: str) -> bool:
        with self.__approval_lock:
            approval = self.__pending_approvals.get(approval_id)
        if approval is None:
            raise ComponentError(404, "pending tool approval not found")
        if not approval["event"].wait(self.__APPROVAL_SECONDS):
            with self.__approval_lock:
                self.__pending_approvals.pop(approval_id, None)
            raise ComponentError(408, "command approval expired")
        with self.__approval_lock:
            self.__pending_approvals.pop(approval_id, None)
        return approval["decision"] is True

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
        self,
        api_key: str,
        conversation_id: str,
        model: str | None = None,
        auto_approve_commands: bool = False,
    ) -> dict[str, Any]:
        try:
            conversation = self.history.get(conversation_id)
        except KeyError as error:
            raise ComponentError(404, "conversation not found") from error
        model = model if model is not None else conversation["model"]
        if not model.strip():
            raise ComponentError(400, "model is required")
        live_id = self.history.append_live_status(
            conversation_id,
            json.dumps({"status": "thinking", "model": model}),
        )

        gateway_messages: list[dict[str, Any]] = []
        for item in conversation["messages"]:
            if item["role"] in {"status", "live"}:
                continue
            if item["role"] == "tool":
                try:
                    detail = json.loads(item["content"])
                except json.JSONDecodeError:
                    detail = {"result": item["content"]}
                gateway_messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Component tool result:\n"
                            + str(detail.get("result", ""))[:20000]
                        ),
                    }
                )
            else:
                gateway_messages.append(
                    {"role": item["role"], "content": item["content"]}
                )
        tools, tool_instructions = self.__chat_tool_context(
            self.registry.list(), auto_approve_commands
        )
        if tools:
            gateway_messages.insert(
                0,
                {
                    "role": "system",
                    "content": (
                        "Use connected component tools when useful. "
                        + tool_instructions
                        + " If no component is specified, choose the most relevant one "
                        "based on the user's request. Do not claim capabilities beyond "
                        "the tools available in this chat."
                    ),
                },
            )
        try:
            for round_index in range(5):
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
                    "stream": False,
                }
                if tools:
                    payload["tools"] = tools
                    payload["tool_choice"] = "auto"
                message = self.__stream_completion(
                    api_key,
                    payload,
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
                    ),
                )
                calls = message.get("tool_calls")
                if not calls:
                    content = message.get("content")
                    if not isinstance(content, str):
                        raise ComponentError(
                            502, "gateway returned an invalid chat completion"
                        )
                    self.history.append_status(
                        conversation_id,
                        json.dumps({"status": "complete", "model": model}),
                    )
                    self.history.delete_live_status(conversation_id, live_id)
                    self.history.append(
                        conversation_id, [("assistant", content)], model=model
                    )
                    return self.history.get(conversation_id)
                gateway_messages.append(message)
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
                self.__run_agent_tools(
                    conversation_id,
                    calls,
                    gateway_messages,
                    auto_approve_commands,
                )
            raise ComponentError(
                502, "assistant exceeded the maximum tool-call rounds"
            )
        except ComponentError as error:
            self.history.delete_live_status(conversation_id, live_id)
            self.history.append_status(
                conversation_id,
                json.dumps(
                    {"status": "error", "model": model, "message": str(error)}
                ),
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

    @classmethod
    def __chat_tool_context(
        cls,
        components: list[dict[str, Any]],
        auto_approve_commands: bool = False,
    ) -> tuple[list[dict[str, Any]], str]:
        readable = [item for item in components if "read" in item.get("allow", [])]
        executable = [item for item in components if "exec" in item.get("allow", [])]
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
                + ". You may request a shell command with component_exec. The user must "
                "approve the exact command before execution; do not claim it ran until "
                "an approved result is returned."
            )
            instructions.append(
                "Auto-approval is "
                + ("enabled" if auto_approve_commands else "disabled")
                + ". "
                + (
                    "Only exact date and pwd diagnostics may run without asking for "
                    "confirmation. "
                    if auto_approve_commands
                    else "Wait for explicit user approval before executing each command. "
                )
                + "All other commands require explicit approval. Never claim a command "
                "ran unless the component result confirms it."
            )
        tools = cls.__agent_tools(bool(readable), bool(executable))
        return tools, " ".join(instructions)

    @staticmethod
    def __agent_tools(
        include_read_tools: bool = True, include_exec_tool: bool = False
    ) -> list[dict[str, Any]]:
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "list_files",
                    "description": "List files under a relative directory in any connected readable component.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "component": {
                                "type": "string",
                                "description": "Connected component name",
                            },
                            "path": {"type": "string"},
                        },
                        "required": ["component", "path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file from any connected readable component using its relative path.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "component": {
                                "type": "string",
                                "description": "Connected component name",
                            },
                            "path": {"type": "string"},
                        },
                        "required": ["component", "path"],
                    },
                },
            },
        ]
        if not include_read_tools:
            tools = []
        if include_exec_tool:
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": "component_exec",
                        "description": (
                            "Request a shell command on a connected component that "
                            "allows exec. Execution waits for explicit user approval "
                            "of the exact command."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "component": {
                                    "type": "string",
                                    "description": "Connected component name",
                                },
                                "command": {
                                    "type": "string",
                                    "description": "Exact command to request approval for",
                                },
                            },
                            "required": ["component", "command"],
                        },
                    },
                }
            )
        return tools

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
        auto_approve_commands: bool = False,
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
                raise ComponentError(
                    502, "agent returned invalid tool arguments"
                ) from error
            path = arguments.get("path") if isinstance(arguments, dict) else None
            component_name = (
                arguments.get("component") if isinstance(arguments, dict) else None
            )
            activity = json.dumps(
                {
                    "tool_call_id": call.get("id", ""),
                    "name": tool_name,
                    "component": component_name,
                    "arguments": arguments,
                    "status": "running",
                }
            )
            self.history.append_tool_activity(conversation_id, activity)
            try:
                if tool_name not in {"list_files", "read_file", "component_exec"}:
                    raise ComponentError(400, "agent requested an unsupported tool")
                if not isinstance(component_name, str) or not component_name:
                    raise ComponentError(400, "agent must choose a connected component")
                component = self.registry.get(component_name)
                if tool_name == "component_exec":
                    job, approval_id = self.__approved_exec_job(
                        conversation_id,
                        component_name,
                        component,
                        arguments,
                        auto_approve_commands,
                    )
                    arguments["approval_id"] = approval_id
                elif "read" not in component.allow:
                    raise ComponentError(
                        403, f"component {component_name} does not allow read"
                    )
                else:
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
                        safe_path = "." if path == "." else f"./{path}"
                        job = component.submit(
                            Job("list", safe_path, b"", self.timeout(None))
                        )
                    else:
                        job = component.submit(
                            Job("read", path, b"", self.timeout(None))
                        )
                result = job.output.decode("utf-8", "replace")[:20000]
                job_status = getattr(job, "status", 0)
                if job_status != 0:
                    raise ComponentError(
                        502,
                        f"component {component_name} returned exit status "
                        f"{job_status}: {result or 'no error details provided'}",
                    )
                tool_id = call.get("id", "")
                tool_record = json.dumps(
                    {
                        "tool_call_id": call.get("id", ""),
                        "name": tool_name,
                        "component": component_name,
                        "arguments": arguments,
                        "status": "complete",
                        "result": result,
                    }
                )
                self.history.append_tool_activity(conversation_id, tool_record)
            except ComponentError as error:
                tool_record = json.dumps(
                    {
                        "tool_call_id": call.get("id", ""),
                        "name": tool_name,
                        "component": component_name,
                        "arguments": arguments,
                        "status": "error",
                        "result": str(error),
                    }
                )
                self.history.append_tool_activity(conversation_id, tool_record)
                gateway_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id", ""),
                        "content": f"Workspace tool failed: {error}",
                    }
                )
                continue
            gateway_messages.append(
                {"role": "tool", "tool_call_id": tool_id, "content": result}
            )

    def __approved_exec_job(
        self,
        conversation_id: str,
        component_name: str,
        component: Any,
        arguments: dict[str, Any],
        auto_approve_commands: bool,
    ) -> tuple[Any, str]:
        if "exec" not in component.allow:
            raise ComponentError(403, f"component {component_name} does not allow exec")
        command = arguments.get("command")
        if (
            not isinstance(command, str)
            or not command.strip()
            or len(command) > 4096
            or any(ord(char) < 32 and char not in "\n\t" for char in command)
        ):
            raise ComponentError(
                400, "command must be non-empty and at most 4096 characters"
            )
        if auto_approve_commands and command.strip() in self.__AUTO_APPROVED_COMMANDS:
            approval_id = ""
        else:
            approval_id = self.__request_tool_approval(
                conversation_id, component_name, command
            )
            if not self.__wait_tool_approval(approval_id):
                raise ComponentError(403, "user denied command execution")
        component = self.registry.get(component_name)
        if "exec" not in component.allow:
            raise ComponentError(403, f"component {component_name} does not allow exec")
        job = component.submit(Job("exec", "", command.encode(), self.timeout(None)))
        return job, approval_id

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
        on_content: Any,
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
        content = ""
        message: dict[str, Any] = {"role": "assistant", "content": ""}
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
                for raw_line in response:
                    line = raw_line.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError as error:
                        raise ComponentError(
                            502, "gateway returned an invalid stream event"
                        ) from error
                    choices = event.get("choices") if isinstance(event, dict) else None
                    if not isinstance(choices, list) or not choices:
                        continue
                    delta = choices[0].get("delta", {})
                    if not isinstance(delta, dict):
                        continue
                    fragment = delta.get("content")
                    if isinstance(fragment, str) and fragment:
                        content += fragment
                        message["content"] = content
                        on_content(content)
                    for call in delta.get("tool_calls", []):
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
                script = hub.script(
                    "connect.sh", self.__request_host(), self.__bearer()
                )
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
                    hub.report_provider_pair(self.__bearer(), self.__json_body(body)),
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
                    self.headers.get("X-Component-Previous-Token", ""),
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
                    raise ComponentError(
                        400, "inventory path must remain inside the component"
                    )
                job = component.submit(Job("list", path, b"", hub.timeout(None)))
                if job.status:
                    raise ComponentError(409, job.output.decode("utf-8", "replace"))
                files = [
                    line
                    for line in job.output.decode("utf-8", "replace").splitlines()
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
                if not all(
                    isinstance(value, str) for value in (title, mode, model, component)
                ):
                    raise ComponentError(
                        400, "title, mode, model, and component must be strings"
                    )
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
                if not all(
                    isinstance(value, str) for value in (title, mode, component)
                ):
                    raise ComponentError(
                        400, "title, mode, and component must be strings"
                    )
                if mode not in {"chat", "agent"}:
                    raise ComponentError(400, "mode must be chat or agent")
                try:
                    self.__json(
                        200, hub.history.update(conversation_id, title, mode, component)
                    )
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
                    raise ComponentError(
                        400, "messages must be a list of role/content objects"
                    )
                try:
                    existing = hub.history.get(conversation_id)
                    hub.history.append(
                        conversation_id,
                        [(item["role"], item["content"]) for item in messages],
                    )
                    if (
                        not existing["messages"]
                        and existing["title"] == "New chat"
                        and messages
                    ):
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
                auto_approve = request.get("auto_approve_commands", False)
                if not isinstance(auto_approve, bool):
                    raise ComponentError(
                        400, "auto_approve_commands must be a boolean"
                    )
                self.__json(
                    200,
                    hub.complete_chat(
                        self.__bearer(), conversation_id, model, auto_approve
                    ),
                )
            case ("POST", ["history", conversation_id, "approvals", approval_id]):
                self.__require_client()
                approved = self.__json_body(body).get("approved")
                if not isinstance(approved, bool):
                    raise ComponentError(400, "approved must be a boolean")
                hub.decide_tool_approval(conversation_id, approval_id, approved)
                self.__json(200, {"approval_id": approval_id, "approved": approved})
            case ("DELETE", ["components", name]):
                if not hub.is_authorized(self.__bearer()):
                    hub.registry.authenticate(name, self.__bearer())
                hub.registry.remove(name)
                self.__raw(204, b"")
            case ("GET", ["components", name, "jobs", "next"]):
                component = hub.registry.authenticate(name, self.__bearer())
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
