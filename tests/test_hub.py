import io
import json
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from llm_motherboard.hub import ComponentHub


class FakeModelsServer(HTTPServer):
    def __init__(self, model_ids: list[str], tool_calls: bool = True) -> None:
        super().__init__(("127.0.0.1", 0), FakeModelsHandler)
        self.model_ids = model_ids
        self.tool_calls = tool_calls
        self.last_request: dict[str, Any] = {}
        self.__thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self.server_address[1]

    def __enter__(self) -> "FakeModelsServer":
        self.__thread.start()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.shutdown()
        self.server_close()


class FakeModelsHandler(BaseHTTPRequestHandler):
    server: FakeModelsServer

    def do_GET(self) -> None:
        assert self.headers["Authorization"] == "Bearer client-key"
        self.__respond(
            {"data": [{"id": model_id} for model_id in self.server.model_ids]}
        )

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.last_request = request
        message: dict[str, Any] = {"role": "assistant", "content": "OK"}
        if request.get("tools") and self.server.tool_calls:
            message["tool_calls"] = [{"function": {"name": "read_file"}}]
        if request.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunks = [
                {"choices": [{"delta": {"content": "O"}}]},
                {"choices": [{"delta": {"content": "K"}}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ]
            for chunk in chunks:
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            return
        self.__respond({"choices": [{"message": message}]})

    def __respond(self, payload: dict[str, Any]) -> None:
        content = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args: object) -> None:
        pass


class TestComponentHub:
    def test_dashboard_serves_same_origin_favicon(self) -> None:
        hub = self.__start_hub()
        try:
            status, body = self.__call(hub, "GET", "/favicon.svg")
            assert status == 200
            assert body.startswith(b'<svg xmlns="http://www.w3.org/2000/svg"')
            page = self.__call(hub, "GET", "/")[1].decode()
            assert 'href="/favicon.svg"' in page
            assert 'id="edit-chat-title"' in page
            assert 'id="clear-chat"' not in page
            assert 'id="header-component-count" class="component-count"' in page
            assert 'class="component-live"' not in page
            assert page.index('id="chat-form"') < page.index('id="chat-model"')
            assert "Loading models…" in page
            assert "if (!modelsLoaded)" in page
            assert page.index(
                "await loadModels();", page.index("async function newChat()")
            ) < page.index("fetch('/history'", page.index("async function newChat()"))
            assert (
                "#chat-form { display: flex; flex: 1 1 auto; flex-direction: column; width: 100%;"
                in page
            )
            assert (
                '<h2>Conversations</h2><button id="new-chat" type="button">+ New</button>'
                in page
            )
            assert (
                ".chat-message { width: fit-content; max-width: min(760px, 88%); margin: 0 0 16px;"
                in page
            )
            assert (
                ".chat-message.assistant { margin-right: auto; margin-left: 0;" in page
            )
            assert (
                ".chat-message.user { max-width: min(680px, 82%); margin-right: 0; margin-left: auto;"
                in page
            )
            assert "chat-footnote" not in page
            assert (
                'main[data-page="chat"] > #content { display: flex; flex: 1 1 0; width: 100%; min-width: 0;'
                in page
            )
            assert (
                ".message-composer textarea { display: block; flex: 1 1 auto; width: 100%;"
                in page
            )
            assert (
                'id="chat-input" required rows="2" placeholder="Message the motherboard… (Enter to send · Shift+Enter for a new line)"'
                in page
            )
            assert (
                ".message-composer { display: flex; flex: 1 1 auto; flex-direction: column;"
                in page
            )
            assert (
                "border: 0; border-radius: 0; background: #fff; box-shadow: none;"
                in page
            )
            assert 'aria-label="Send message"' in page
            assert ".composer-hint" not in page
            assert "event.key === 'Enter' && !event.shiftKey" in page
            assert ".message-composer input" not in page
            assert "max-width: min(900px, 100%)" not in page
            assert "margin-left: 2px; transform: translateY(-.4em);" in page
            assert (
                ".chat-log { flex: 1 1 0; width: 100%; min-width: 0; min-height: 0;"
                in page
            )
            assert (
                ".chat-compose { display: flex; flex: 0 0 clamp(170px, 24vh, 280px); flex-direction: column; width: 100%; padding: 0; border-top: 1px solid #edf0f3;"
                in page
            )
            assert "background: #d92d3a; color: #fff;" in page
            assert (
                '<div class="chat-title"><h2 id="chat-heading">Start a conversation</h2><sup><button id="edit-chat-title"'
                in page
            )
            assert "workspace activity steps" not in page
        finally:
            hub.stop()

    def test_setup_catalog_uses_the_gateway_and_requires_a_key(self) -> None:
        with FakeModelsServer(
            ["claude-sonnet", "copilot/model", "claude-sonnet"]
        ) as api:
            hub = self.__start_hub(api.port)
            try:
                assert self.__call(hub, "GET", "/setup", key=None)[0] == 401
                status, body = self.__call(hub, "GET", "/setup")
                assert status == 200
                assert json.loads(body) == {
                    "api_port": api.port,
                    "models": ["claude-sonnet", "copilot/model"],
                }
            finally:
                hub.stop()

    def test_setup_catalog_reports_an_unavailable_gateway(self) -> None:
        hub = self.__start_hub()
        try:
            assert self.__call(hub, "GET", "/setup")[0] == 502
        finally:
            hub.stop()

    def test_chat_history_is_authenticated_and_persistent(self, tmp_path: Path) -> None:
        history_path = tmp_path / "history.sqlite"
        hub = self.__start_hub(history_path=history_path)
        try:
            assert self.__call(hub, "GET", "/history", key=None)[0] == 401
            status, body = self.__call(
                hub, "POST", "/history", b'{"title":"Agent work","mode":"agent"}'
            )
            assert status == 201
            conversation = json.loads(body)
            conversation_id = conversation["id"]
            status, body = self.__call(
                hub,
                "POST",
                f"/history/{conversation_id}/messages",
                b'{"messages":[{"role":"user","content":"Hello"}]}',
            )
            assert status == 200
            assert json.loads(body)["messages"][0]["content"] == "Hello"
        finally:
            hub.stop()
        hub = self.__start_hub(history_path=history_path)
        try:
            assert (
                json.loads(self.__call(hub, "GET", "/history")[1])["conversations"][0][
                    "title"
                ]
                == "Agent work"
            )
        finally:
            hub.stop()

    def test_chat_completion_and_conversation_management(self) -> None:
        with FakeModelsServer(["test-model"]) as api:
            hub = self.__start_hub(api.port)
            try:
                conversation = json.loads(
                    self.__call(hub, "POST", "/history", b'{"title":"Agent"}')[1]
                )
                conversation_id = conversation["id"]
                self.__call(
                    hub,
                    "POST",
                    f"/history/{conversation_id}/messages",
                    b'{"messages":[{"role":"user","content":"Hi"}]}',
                )
                status, body = self.__call(
                    hub,
                    "POST",
                    f"/history/{conversation_id}/chat",
                    b'{"model":"test-model"}',
                )
                assert status == 200
                result = json.loads(body)
                assert result["messages"][-1]["content"] == "OK"
                assert result["messages"][-1]["model"] == "test-model"
                assert api.last_request["stream"] is True
                progress = [
                    json.loads(item["content"])
                    for item in result["messages"]
                    if item["role"] == "status"
                ]
                assert progress == [
                    {"status": "model_round", "model": "test-model", "round": 1},
                    {"status": "complete", "model": "test-model"},
                ]
                assert api.last_request["messages"] == [
                    {"role": "user", "content": "Hi"}
                ]
                status, body = self.__call(
                    hub,
                    "PATCH",
                    f"/history/{conversation_id}",
                    b'{"title":"Renamed"}',
                )
                assert status == 200
                assert json.loads(body)["title"] == "Renamed"
                assert (
                    self.__call(hub, "POST", f"/history/{conversation_id}/clear")[0]
                    == 200
                )
                assert (
                    json.loads(
                        self.__call(hub, "GET", f"/history/{conversation_id}")[1]
                    )["messages"]
                    == []
                )
                assert (
                    self.__call(hub, "DELETE", f"/history/{conversation_id}")[0] == 204
                )
                assert self.__call(hub, "GET", f"/history/{conversation_id}")[0] == 404
            finally:
                hub.stop()

    def test_conversation_model_and_agent_workspace_are_persisted(self) -> None:
        hub = self.__start_hub()
        try:
            status, body = self.__call(
                hub,
                "POST",
                "/history",
                b'{"title":"Agent","mode":"agent","model":"model-x","component":"docs"}',
            )
            assert status == 201
            conversation_id = json.loads(body)["id"]
            result = json.loads(
                self.__call(hub, "GET", f"/history/{conversation_id}")[1]
            )
            assert (result["mode"], result["model"], result["component"]) == (
                "agent",
                "model-x",
                "docs",
            )
            updated = self.__call(
                hub,
                "PUT",
                f"/history/{conversation_id}/model",
                b'{"model":"model-y"}',
            )
            assert json.loads(updated[1])["model"] == "model-y"
        finally:
            hub.stop()

    def test_agent_tool_activity_is_visible_while_workspace_read_runs(self) -> None:
        class FakeComponent:
            allow = {"read"}
            root = "/home/workspace/frontend"

            def submit(self, job: Any) -> Any:
                class Result:
                    output = b"hello from the workspace"

                return Result()

        with FakeModelsServer(["test-model"], tool_calls=False) as api:
            hub = self.__start_hub(api.port)
            try:
                conversation = hub.history.create(
                    "Agent", "agent", "test-model", "docs"
                )
                hub.history.append(conversation["id"], [("user", "Read app.py")])
                hub.registry.get = lambda _name: FakeComponent()  # type: ignore[method-assign]
                gateway_messages: list[dict[str, Any]] = []
                hub._ComponentHub__run_agent_tools(
                    conversation["id"],
                    [
                        {
                            "id": "call-1",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"component":"docs","path":"app.py"}',
                            },
                        }
                    ],
                    gateway_messages,
                )
                messages = hub.history.get(conversation["id"])["messages"]
                activities = [
                    json.loads(item["content"])
                    for item in messages
                    if item["role"] == "tool"
                ]
                assert [item["status"] for item in activities] == [
                    "running",
                    "complete",
                ]
                activity = activities[-1]
                assert activity["component"] == "docs"
                assert activity["result"] == "hello from the workspace"
                assert gateway_messages == [
                    {
                        "role": "tool",
                        "tool_call_id": "call-1",
                        "content": "hello from the workspace",
                    }
                ]
            finally:
                hub.stop()

    def test_workspace_tool_records_connector_failure_status(self) -> None:
        class FailedComponent:
            allow = {"read"}
            root = "/home/workspace"

            def submit(self, _job: Any) -> Any:
                class Result:
                    status = 126
                    output = b"Path escapes the connected workspace"

                return Result()

        hub = self.__start_hub()
        try:
            conversation = hub.history.create("Chat", "agent", "model-x")
            hub.registry.get = lambda _name: FailedComponent()  # type: ignore[method-assign]
            gateway_messages: list[dict[str, Any]] = []
            hub._ComponentHub__run_agent_tools(
                conversation["id"],
                [
                    {
                        "id": "call-failed",
                        "function": {
                            "name": "list_files",
                            "arguments": '{"component":"docs","path":"."}',
                        },
                    }
                ],
                gateway_messages,
            )
            activities = [
                json.loads(item["content"])
                for item in hub.history.get(conversation["id"])["messages"]
                if item["role"] == "tool"
            ]
            assert [item["status"] for item in activities] == ["running", "error"]
            assert "exit status 126" in activities[-1]["result"]
            assert "Path escapes" in gateway_messages[0]["content"]
        finally:
            hub.stop()

    def test_agent_tool_calls_and_model_rounds_are_preserved(self) -> None:
        class FakeComponent:
            allow = {"read"}
            root = "/home/workspace/frontend"

            def submit(self, job: Any) -> Any:
                class Result:
                    output = b"file listing"

                assert job.kind == "list"
                assert job.path == "."
                return Result()

        hub = self.__start_hub()
        try:
            conversation = hub.history.create("Chat", "agent", "model-x")
            conversation_id = conversation["id"]
            hub.registry.get = lambda _name: FakeComponent()  # type: ignore[method-assign]
            hub.registry.list = lambda: [  # type: ignore[method-assign]
                {
                    "name": "frd-tool",
                    "root": "/home/workspace/frontend",
                    "allow": ["read"],
                }
            ]
            calls = [
                {
                    "id": "call-list",
                    "function": {
                        "name": "list_files",
                        "arguments": json.dumps(
                            {
                                "component": "frd-tool",
                                "path": "/home/workspace/frontend",
                            }
                        ),
                    },
                }
            ]
            rounds = iter(
                [
                    {"role": "assistant", "content": None, "tool_calls": calls},
                    {"role": "assistant", "content": None, "tool_calls": calls},
                    {"role": "assistant", "content": "Done"},
                ]
            )
            hub._ComponentHub__stream_completion = lambda *_args: next(rounds)  # type: ignore[method-assign]
            result = hub.complete_chat("client-key", conversation_id)
            messages = hub.history.get(conversation_id)["messages"]
            events = [
                json.loads(item["content"])
                for item in messages
                if item["role"] == "status"
            ]
            assert [event["status"] for event in events] == [
                "model_round",
                "tool_calls",
                "model_round",
                "tool_calls",
                "model_round",
                "complete",
            ]
            assert [
                event["round"] for event in events if event["status"] == "model_round"
            ] == [1, 2, 3]
            call_args = json.loads(events[1]["tools"][0]["arguments"])
            assert call_args["path"] == "/home/workspace/frontend"
            tool_events = [
                json.loads(item["content"])
                for item in messages
                if item["role"] == "tool"
            ]
            assert [item["status"] for item in tool_events] == [
                "running",
                "complete",
                "running",
                "complete",
            ]
            assert result["messages"][-1]["content"] == "Done"
            activity = next(
                item
                for item in messages
                if item["role"] == "tool"
                and json.loads(item["content"])["status"] == "complete"
            )
            assert json.loads(activity["content"])["status"] == "complete"
        finally:
            hub.stop()

    def test_agent_tool_rejects_paths_outside_component_root(self) -> None:
        class FakeComponent:
            allow = {"read"}
            root = "/home/workspace/frontend"

            def submit(self, _job: Any) -> Any:
                pytest.fail("paths outside the component must not be submitted")

        hub = self.__start_hub()
        try:
            conversation = hub.history.create("Chat", "agent", "model-x")
            hub.registry.get = lambda _name: FakeComponent()  # type: ignore[method-assign]
            hub._ComponentHub__run_agent_tools(
                conversation["id"],
                [
                    {
                        "id": "call-outside",
                        "function": {
                            "name": "list_files",
                            "arguments": '{"component":"frd-tool","path":"/home/workspace"}',
                        },
                    }
                ],
                [],
            )
            activity = json.loads(
                hub.history.get(conversation["id"])["messages"][-1]["content"]
            )
            assert activity["status"] == "error"
            assert "must remain inside the component" in activity["result"]
        finally:
            hub.stop()

    def test_chat_tools_include_all_readable_components_without_selection(self) -> None:
        hub = self.__start_hub()
        try:
            conversation = hub.history.create("Chat", "chat", "model-x")
            hub.history.append(conversation["id"], [("user", "Find the config")])
            hub.registry.list = lambda: [  # type: ignore[method-assign]
                {"name": "frontend", "root": "/projects/web", "allow": ["read"]},
                {
                    "name": "backend",
                    "root": "/projects/api",
                    "allow": ["read", "write"],
                },
                {"name": "secrets", "root": "/projects/keys", "allow": ["write"]},
            ]
            captured: dict[str, Any] = {}

            def fake_stream(
                _key: str,
                payload: dict[str, Any],
                on_content: Any,
            ) -> dict[str, Any]:
                captured.update(payload)
                on_content("Done")
                return {"role": "assistant", "content": "Done"}

            hub._ComponentHub__stream_completion = fake_stream  # type: ignore[method-assign]
            result = hub.complete_chat("client-key", conversation["id"])
            assert result["messages"][-1]["content"] == "Done"
            assert {item["function"]["name"] for item in captured["tools"]} == {
                "list_files",
                "read_file",
            }
            system = captured["messages"][0]["content"]
            assert "frontend" in system and "backend" in system
            assert "secrets" not in system
            assert (
                "component"
                in captured["tools"][0]["function"]["parameters"]["required"]
            )
        finally:
            hub.stop()

    def test_chat_command_waits_for_explicit_approval(self) -> None:
        class ExecComponent:
            allow = {"exec"}

            def submit(self, job: Any) -> Any:
                assert job.kind == "exec"
                assert job.payload == b"date"

                class Result:
                    status = 0
                    output = b"Thu Dec  4 12:00:00 UTC 2026"

                return Result()

        hub = self.__start_hub()
        try:
            conversation = hub.history.create("Chat", "agent", "model-x")
            hub.history.append(conversation["id"], [("user", "What time is it?")])
            hub.registry.list = lambda: [  # type: ignore[method-assign]
                {"name": "exec-box", "root": "/projects/exec", "allow": ["exec"]},
            ]
            hub.registry.get = lambda _name: ExecComponent()  # type: ignore[method-assign]
            calls = iter(
                [
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call-date",
                                "function": {
                                    "name": "component_exec",
                                    "arguments": json.dumps(
                                        {"component": "exec-box", "command": "date"}
                                    ),
                                },
                            }
                        ],
                    },
                    {
                        "role": "assistant",
                        "content": "The component date is Thu Dec 4.",
                    },
                ]
            )
            hub._ComponentHub__stream_completion = lambda *_args: next(calls)  # type: ignore[method-assign]
            completed: list[dict[str, Any]] = []

            def run_completion() -> None:
                completed.append(hub.complete_chat("client-key", conversation["id"]))

            worker = threading.Thread(target=run_completion)
            worker.start()
            pending: dict[str, Any] | None = None
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                messages = hub.history.get(conversation["id"])["messages"]
                pending = next(
                    (
                        json.loads(item["content"])
                        for item in messages
                        if item["role"] == "tool"
                        and json.loads(item["content"]).get("status")
                        == "approval_pending"
                    ),
                    None,
                )
                if pending:
                    break
                time.sleep(0.01)
            assert pending is not None
            assert pending["arguments"]["command"] == "date"
            assert not completed
            approval_path = (
                f"/history/{conversation['id']}/approvals/"
                f"{pending['arguments']['approval_id']}"
            )
            assert (
                self.__call(hub, "POST", approval_path, b'{"approved":true}', key=None)[
                    0
                ]
                == 401
            )
            assert (
                self.__call(
                    hub,
                    "POST",
                    f"/history/another-conversation/approvals/{pending['arguments']['approval_id']}",
                    b'{"approved":true}',
                )[0]
                == 404
            )
            status, body = self.__call(
                hub,
                "POST",
                approval_path,
                b'{"approved":true}',
            )
            assert status == 200
            worker.join(timeout=5)
            assert not worker.is_alive()
            assert (
                completed[0]["messages"][-1]["content"]
                == "The component date is Thu Dec 4."
            )
        finally:
            hub.stop()

    def test_denied_chat_command_never_reaches_component(self) -> None:
        class ExecComponent:
            allow = {"exec"}

            def submit(self, _job: Any) -> Any:
                pytest.fail("a denied command must not be submitted")

        hub = self.__start_hub()
        try:
            conversation = hub.history.create("Chat", "agent", "model-x")
            hub.history.append(conversation["id"], [("user", "What time is it?")])
            hub.registry.get = lambda _name: ExecComponent()  # type: ignore[method-assign]
            hub._ComponentHub__request_tool_approval = lambda *_args: "approval-id"  # type: ignore[method-assign]
            hub._ComponentHub__wait_tool_approval = lambda _approval_id: False  # type: ignore[method-assign]
            hub._ComponentHub__run_agent_tools(
                conversation["id"],
                [
                    {
                        "id": "call-date-denied",
                        "function": {
                            "name": "component_exec",
                            "arguments": '{"component":"exec-box","command":"date"}',
                        },
                    }
                ],
                [],
            )
            activity = json.loads(
                hub.history.get(conversation["id"])["messages"][-1]["content"]
            )
            assert activity["status"] == "error"
            assert "user denied" in activity["result"]
        finally:
            hub.stop()

    def test_auto_approve_runs_exact_diagnostic_when_enabled(self) -> None:
        class ExecComponent:
            allow = {"exec"}

            def __init__(self) -> None:
                self.commands: list[bytes] = []

            def submit(self, job: Any) -> Any:
                self.commands.append(job.payload)

                class Result:
                    status = 0
                    output = b"diagnostic output"

                return Result()

        hub = self.__start_hub()
        component = ExecComponent()
        try:
            hub.registry.get = lambda _name: component  # type: ignore[method-assign]
            hub._ComponentHub__request_tool_approval = lambda *_args: pytest.fail(  # type: ignore[method-assign]
                "the exact date diagnostic should auto-approve when enabled"
            )
            hub._ComponentHub__run_agent_tools(
                "conversation",
                [
                    {
                        "id": "call-date",
                        "function": {
                            "name": "component_exec",
                            "arguments": '{"component":"workspace","command":"date"}',
                        },
                    }
                ],
                [],
                auto_approve_commands=True,
            )
            assert component.commands == [b"date"]
        finally:
            hub.stop()

    def test_auto_approve_off_or_non_diagnostic_still_prompts(self) -> None:
        class ExecComponent:
            allow = {"exec"}

            def submit(self, _job: Any) -> Any:
                pytest.fail("a command must not run without an approval")

        hub = self.__start_hub()
        requested: list[str] = []
        try:
            hub.registry.get = lambda _name: ExecComponent()  # type: ignore[method-assign]
            hub._ComponentHub__request_tool_approval = lambda _conversation, _component, command: requested.append(command) or "approval-id"  # type: ignore[method-assign]
            hub._ComponentHub__wait_tool_approval = lambda _approval_id: False  # type: ignore[method-assign]
            for command, auto_approve in [
                ("pwd", False),
                ("rm -rf build/output", True),
            ]:
                hub._ComponentHub__run_agent_tools(
                    "conversation",
                    [
                        {
                            "id": f"call-{len(requested)}",
                            "function": {
                                "name": "component_exec",
                                "arguments": json.dumps(
                                    {"component": "workspace", "command": command}
                                ),
                            },
                        }
                    ],
                    [],
                    auto_approve_commands=auto_approve,
                )
            assert requested == ["pwd", "rm -rf build/output"]
        finally:
            hub.stop()

    def test_exec_tool_rejects_component_without_exec_permission(self) -> None:
        class ReadOnlyComponent:
            allow = {"read"}
            root = "/projects/docs"

            def submit(self, _job: Any) -> Any:
                pytest.fail("components without exec must not receive jobs")

        hub = self.__start_hub()
        try:
            conversation = hub.history.create("Chat", "agent", "model-x")
            hub.registry.get = lambda _name: ReadOnlyComponent()  # type: ignore[method-assign]
            hub._ComponentHub__run_agent_tools(
                conversation["id"],
                [
                    {
                        "id": "call-date-denied",
                        "function": {
                            "name": "component_exec",
                            "arguments": '{"component":"docs","command":"date"}',
                        },
                    }
                ],
                [],
            )
            activity = json.loads(
                hub.history.get(conversation["id"])["messages"][-1]["content"]
            )
            assert activity["status"] == "error"
            assert "does not allow exec" in activity["result"]
        finally:
            hub.stop()

    def test_workspace_tools_reject_write_only_components(self) -> None:
        class WriteOnlyComponent:
            allow = {"write"}

            def submit(self, _job: Any) -> Any:
                pytest.fail("write-only components must never receive read jobs")

        hub = self.__start_hub()
        try:
            conversation = hub.history.create("Chat", "chat", "model-x")
            hub.registry.get = lambda _name: WriteOnlyComponent()  # type: ignore[method-assign]
            hub._ComponentHub__run_agent_tools(
                conversation["id"],
                [
                    {
                        "id": "call-2",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"component":"secrets","path":"key.txt"}',
                        },
                    }
                ],
                [],
            )
            activity = json.loads(
                hub.history.get(conversation["id"])["messages"][-1]["content"]
            )
            assert activity["status"] == "error"
            assert activity["component"] == "secrets"
        finally:
            hub.stop()

    def test_vscode_pair_is_authenticated_single_use_and_secret_safe(self) -> None:
        with FakeModelsServer(
            ["economy-model", "balanced-model", "quality-model"]
        ) as api:
            hub = self.__start_hub(api.port)
            try:
                request = json.dumps(
                    {"address": f"http://127.0.0.1:{api.port}/v1"}
                ).encode()
                assert (
                    self.__call(hub, "POST", "/setup/pair", request, key=None)[0] == 401
                )
                status, body = self.__call(hub, "POST", "/setup/pair", request)
                assert status == 201
                pairing = json.loads(body)
                assert "client-key" not in body.decode()
                assert pairing["expires_in"] == 120
                status, body = self.__call(
                    hub,
                    "GET",
                    f"/setup/pair/status?code={pairing['code']}",
                )
                assert status == 200
                assert json.loads(body) == {"status": "waiting"}
                assert (
                    self.__call(
                        hub,
                        "GET",
                        f"/setup/pair/status?code={pairing['code']}",
                        key=None,
                    )[0]
                    == 401
                )

                redeem = json.dumps({"code": pairing["code"]}).encode()
                status, body = self.__call(
                    hub, "POST", "/setup/pair/redeem", redeem, key=None
                )
                assert status == 200
                assert json.loads(body) == {
                    "address": f"http://127.0.0.1:{api.port}/v1",
                    "api_key": "client-key",
                }
                assert json.loads(
                    self.__call(
                        hub,
                        "GET",
                        f"/setup/pair/status?code={pairing['code']}",
                    )[1]
                ) == {"status": "connecting"}
                complete = json.dumps(
                    {"code": pairing["code"], "status": "connected"}
                ).encode()
                assert self.__call(hub, "POST", "/setup/pair/status", complete) == (
                    200,
                    b'{"status": "connected"}',
                )
                assert json.loads(
                    self.__call(
                        hub,
                        "GET",
                        f"/setup/pair/status?code={pairing['code']}",
                    )[1]
                ) == {"status": "connected"}
                assert (
                    self.__call(hub, "POST", "/setup/pair/redeem", redeem, key=None)[0]
                    == 410
                )

                status, body = self.__call(hub, "POST", "/setup/pair", request)
                assert status == 201
                failed_code = json.loads(body)["code"]
                assert (
                    self.__call(
                        hub,
                        "POST",
                        "/setup/pair/redeem",
                        json.dumps({"code": failed_code}).encode(),
                        key=None,
                    )[0]
                    == 200
                )
                failed = json.dumps({"code": failed_code, "status": "failed"}).encode()
                assert self.__call(hub, "POST", "/setup/pair/status", failed)[0] == 200
                assert json.loads(
                    self.__call(
                        hub,
                        "GET",
                        f"/setup/pair/status?code={failed_code}",
                    )[1]
                ) == {"status": "failed"}
            finally:
                hub.stop()

    def test_dashboard_is_public_but_component_data_requires_a_key(self) -> None:
        hub = self.__start_hub()
        try:
            status, page = self.__call(hub, "GET", "/", key=None)
            assert status == 200
            assert b'<h1 id="page-title">Chat</h1>' in page
            assert b'id="chat-model"' in page
            assert b'id="chat-component"' not in page
            assert b'data-mode="agent"' not in page
            assert b"Chat currently supports listing and reading files" not in page
            assert b'id="header-component-count"' in page
            assert (
                b".workspace { min-width: 0; min-height: 100dvh; display: flex; flex-direction: column; }"
                in page
            )
            assert (
                b'main[data-page="chat"] > #content { display: flex; flex: 1 1 0; width: 100%; min-width: 0; min-height: 0; }'
                in page
            )
            assert (
                b".chat-main #chat-messages { flex: 1 1 0; width: 100%; min-width: 0; min-height: 0; margin: 0; overflow-y: auto;"
                in page
            )
            assert b"Connect to your models" in page
            assert b'id="reveal-login-key"' in page
            assert b"Overview</a>" not in page
            assert b'href="#/components"' in page
            assert b'href="#/integrations"' in page
            assert b'id="connect-vscode"' in page
            assert b'href="/vscode-provider.vsix"' in page
            assert b"local (non-remote) VS Code window" in page
            assert b"Creating a one-time VS Code connection" in page
            assert b"watchVSCodePair" in page
            assert b"Live gateway models are ready in VS Code Chat" in page
            assert b"No response from VS Code" in page
            dashboard = page.decode()
            assert "savedConversation !== activeConversation" in dashboard
            polling = dashboard.split("const timer = setInterval(async () => {", 1)[
                1
            ].split("}, 900);", 1)[0]
            assert "updateConversationProgress(snapshot)" in polling
            assert "showConversation(" not in polling
            assert "panel.replaceChildren()" not in polling
            assert b"host.docker.internal" not in page
            assert b"extensionHubAddress()" in page
            assert b'id="api-address"' not in page
            assert b"address.port = data.api_port" in page
            assert b"body: JSON.stringify({address})" in page
            for removed in (
                "apply-configuration",
                "configure-project",
                "workspace-project",
                "workspace-path",
                "workspace-uri",
                "chat-prompt",
                "open-chat",
            ):
                assert f'id="{removed}"'.encode() not in page
            assert b'id="setup-command"' not in page
            assert b'aria-label="Dashboard pages"' in page
            assert b'<label for="install-command">Install command</label>' in page
            assert b'id="copy-command"' in page
            assert b'id="reveal-key" type="checkbox"' in page
            assert b"buildInstallCommand(apiKey)" in page
            assert b"client-key" not in page
            assert self.__call(hub, "GET", "/index.html", key=None) == (200, page)
            status, extension = self.__call(
                hub, "GET", "/vscode-provider.vsix", key=None
            )
            assert status == 200
            assert extension.startswith(b"PK\x03\x04")
            with zipfile.ZipFile(io.BytesIO(extension)) as package:
                manifest = json.loads(package.read("extension/package.json"))
                icon = package.read("extension/icon.png")
                extension_source = package.read("extension/extension.js").decode()
            assert manifest["version"] == "0.1.0"
            assert "onStartupFinished" in manifest["activationEvents"]
            assert manifest["extensionKind"] == ["workspace", "ui"]
            assert manifest["icon"] == "./icon.png"
            assert icon.startswith(b"\x89PNG\r\n\x1a\n")
            width, height = struct.unpack(">II", icon[16:24])
            assert width >= 128 and height >= 128
            assert "defaultExtensionsIfInstalledLocally" in extension_source
            assert "getCurrentConnection" in extension_source
            assert "/setup/provider" not in extension_source
            assert "model: backendModel" in extension_source
            assert "name: providerQualifiedModel(metadata)" in extension_source
            assert "'github-copilot': 'copilot'" in extension_source
            assert "this.cachedModelInformation" not in extension_source
            assert "this.refreshingModelInformation" not in extension_source
            assert "Could not load LLM Motherboard model catalog" in extension_source
            assert "modelInformationSignature" in extension_source
            assert (
                "if (signature !== this.modelInformationSignature)" in extension_source
            )
            assert "const directModels = availableModels.map" in extension_source
            assert "this.modelInformationChanged.fire()" in extension_source
            assert self.__call(hub, "GET", "/components", key=None)[0] == 401
            hub.registry.register("demo", "/projects/demo", {"read"})
            status, body = self.__call(hub, "GET", "/components")
            assert status == 200
            assert json.loads(body)["components"][0]["name"] == "demo"
        finally:
            hub.stop()

    def test_is_disabled_without_a_components_section(self) -> None:
        assert ComponentHub.from_config("server:\n  port: 8317\n") is None

    def test_requires_a_client_key(self) -> None:
        hub = self.__start_hub()
        try:
            assert self.__call(hub, "GET", "/components", key=None)[0] == 401
            assert self.__call(hub, "GET", "/connect.sh", key="wrong")[0] == 401
        finally:
            hub.stop()

    def test_devices_control_a_plugged_in_project(self, tmp_path: Path) -> None:
        project = tmp_path / "demo-project"
        project.mkdir()
        (project / "app.py").write_text("print('hello')\n")
        hub = self.__start_hub()
        agent = self.__plug_in(hub, project, [])
        try:
            listed = self.__wait_for_component(hub, "demo-project")
            assert listed["root"] == str(project)
            assert listed["allow"] == ["exec", "read", "write"]

            status, body = self.__call(
                hub,
                "POST",
                "/components/demo-project/exec",
                json.dumps({"command": "python3 app.py && pwd && exit 3"}).encode(),
            )
            result = json.loads(body)
            assert status == 200
            assert result == {"exit_code": 3, "output": f"hello\n{project}\n"}

            path = urllib.parse.quote("notes/hello world.txt")
            status, _ = self.__call(
                hub, "PUT", f"/components/demo-project/files?path={path}", b"hi\n"
            )
            assert status == 204
            assert (project / "notes" / "hello world.txt").read_text() == "hi\n"

            status, body = self.__call(
                hub, "GET", f"/components/demo-project/files?path={path}"
            )
            assert (status, body) == (200, b"hi\n")
            status, _ = self.__call(
                hub, "GET", "/components/demo-project/files?path=missing.txt"
            )
            assert status == 404

            assert self.__call(hub, "DELETE", "/components/demo-project")[0] == 204
            assert agent.wait(timeout=40) == 1
            assert self.__call(hub, "GET", "/components")[1] == b'{"components": []}'
        finally:
            agent.kill()
            hub.stop()

    def test_connector_reconnects_after_motherboard_restart(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "app.py").write_text("print('hello')\n")
        hub = self.__start_hub(component_port=0)
        port = hub.port
        agent = self.__plug_in(
            hub, tmp_path, ["--name", "persistent-project", "--read-only"]
        )
        replacement: ComponentHub | None = None
        try:
            self.__wait_for_component(hub, "persistent-project")
            hub.stop()

            replacement = self.__start_hub(component_port=port)
            component = self.__wait_for_component(
                replacement, "persistent-project", timeout=40
            )
            assert component["root"] == str(tmp_path)
            assert component["allow"] == ["read"]
        finally:
            agent.terminate()
            agent.wait(timeout=35)
            if replacement:
                replacement.stop()

    def test_read_only_components_reject_exec_and_writes(self, tmp_path: Path) -> None:
        hub = self.__start_hub()
        agent = self.__plug_in(hub, tmp_path, ["--name", "docs", "--read-only"])
        try:
            self.__wait_for_component(hub, "docs")
            exec_status, _ = self.__call(
                hub, "POST", "/components/docs/exec", b'{"command": "true"}'
            )
            write_status, _ = self.__call(
                hub, "PUT", "/components/docs/files?path=x.txt", b"x"
            )
            assert (exec_status, write_status) == (403, 403)
            assert not (tmp_path / "x.txt").exists()
        finally:
            agent.terminate()
            assert agent.wait(timeout=40) != 0
            hub.stop()

    def test_agent_inventory_reads_bounded_file_list(self, tmp_path: Path) -> None:
        (tmp_path / "app.py").write_text("print('hello')\n")
        hub = self.__start_hub()
        agent = self.__plug_in(hub, tmp_path, ["--name", "docs", "--read-only"])
        try:
            self.__wait_for_component(hub, "docs")
            status, body = self.__call(hub, "GET", "/components/docs/inventory")
            assert status == 200
            result = json.loads(body)
            assert result["count"] == 1
            assert "app.py" in result["files"][0]
            denied, _ = self.__call(hub, "GET", "/components/docs/inventory?path=../")
            assert denied == 400
            exec_denied, _ = self.__call(
                hub, "POST", "/components/docs/exec", b'{"command":"true"}'
            )
            assert exec_denied == 403
        finally:
            agent.terminate()
            assert agent.wait(timeout=40) != 0
            hub.stop()

    @staticmethod
    def __start_hub(
        api_port: int = 1,
        history_path: Path | None = None,
        component_port: int = 0,
    ) -> ComponentHub:
        config_text = (
            f"server:\n  port: {api_port}\n"
            f'access:\n  api-keys:\n    - "client-key"\ncomponents:\n  port: {component_port}\n'
            + (f'history:\n  path: "{history_path}"\n' if history_path else "")
        )
        hub = ComponentHub.from_config(config_text)
        assert hub is not None
        hub.start()
        return hub

    @staticmethod
    def __call(
        hub: ComponentHub,
        method: str,
        path: str,
        body: bytes | None = None,
        key: str | None = "client-key",
    ) -> tuple[int, bytes]:
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        request = urllib.request.Request(
            f"http://127.0.0.1:{hub.port}{path}",
            data=body,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    @classmethod
    def __plug_in(
        cls, hub: ComponentHub, project: Path, arguments: list[str]
    ) -> subprocess.Popen[Any]:
        status, script = cls.__call(hub, "GET", "/connect.sh")
        assert status == 200
        return subprocess.Popen(
            ["bash", "-c", script.decode(), "connect.sh", *arguments],
            cwd=project,
            stdout=None,
            stderr=None,
        )

    @classmethod
    def __wait_for_component(
        cls, hub: ComponentHub, name: str, timeout: float = 15
    ) -> dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            components = json.loads(cls.__call(hub, "GET", "/components")[1])
            for component in components["components"]:
                if component["name"] == name:
                    return component
            time.sleep(0.2)
        pytest.fail(f"component {name} never connected")
