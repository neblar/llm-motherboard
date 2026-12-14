import base64
import http.client
import io
import json
import os
import signal
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from llm_motherboard.components import ComponentError, Job
from llm_motherboard.hub import ComponentHub, prepend_system
from llm_motherboard.messageboard import MessageBoard


class FakeModelsServer(HTTPServer):
    def __init__(self, model_ids: list[str], tool_calls: bool = True) -> None:
        super().__init__(("127.0.0.1", 0), FakeModelsHandler)
        self.model_ids = model_ids
        self.tool_calls = tool_calls
        self.last_request: dict[str, Any] = {}
        # Scripted assistant messages, streamed in order before the default "OK".
        self.replies: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []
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
        self.server.requests.append(request)
        if self.server.replies and request.get("stream"):
            self.__stream_reply(self.server.replies.pop(0))
            return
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

    def __stream_reply(self, reply: dict[str, Any]) -> None:
        delta: dict[str, Any] = {"content": reply.get("content") or ""}
        if reply.get("tool_calls"):
            delta["tool_calls"] = [
                {"index": index, **call}
                for index, call in enumerate(reply["tool_calls"])
            ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunk = {"choices": [{"delta": delta}]}
        self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

    def __respond(self, payload: dict[str, Any]) -> None:
        content = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args: object) -> None:
        pass


class FakeGatewayServer(ThreadingHTTPServer):
    """Records proxied requests; can pause a stream until the test releases it."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), FakeGatewayHandler)
        self.requests: list[dict[str, Any]] = []
        self.release_stream = threading.Event()
        self.fail_status: int | None = None
        self.__thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self.server_address[1]

    def __enter__(self) -> "FakeGatewayServer":
        self.__thread.start()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.release_stream.set()
        self.shutdown()
        self.server_close()


class FakeGatewayHandler(BaseHTTPRequestHandler):
    server: FakeGatewayServer

    def do_GET(self) -> None:
        self.__record(None)
        self.__send(200, {"object": "list", "data": [{"id": "gw-model"}]})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.__record(body)
        if self.server.fail_status is not None:
            self.__send(self.server.fail_status, {"error": {"message": "upstream"}})
            return
        if not body.get("stream"):
            self.__send(200, {"choices": [{"message": {"content": "proxied"}}]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for index, piece in enumerate(["Hel", "lo", "!"]):
            chunk = {"choices": [{"delta": {"content": piece}}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
            if index == 0:
                # Hold the stream open until the client has seen the first event.
                self.server.release_stream.wait(10)
        self.wfile.write(b"data: [DONE]\n\n")

    def __record(self, body: Any) -> None:
        self.server.requests.append(
            {"path": self.path, "headers": dict(self.headers.items()), "body": body}
        )

    def __send(self, status: int, payload: dict[str, Any]) -> None:
        content = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args: object) -> None:
        pass


class TestSharedSkills:
    def test_skill_crud_validation_and_auth(self) -> None:
        hub = _start_hub()
        try:
            assert _call(hub, "GET", "/skills", key=None)[0] == 401
            assert _call(hub, "POST", "/skills", b"{}", key="wrong")[0] == 401
            assert json.loads(_call(hub, "GET", "/skills")[1]) == {"skills": []}
            status, body = _call(
                hub,
                "POST",
                "/skills",
                b'{"name":"py-style","description":"Python",'
                b'"instructions":"Use type hints."}',
            )
            assert status == 201
            skill = json.loads(body)
            assert skill["name"] == "py-style" and skill["enabled"] is True
            assert {"id", "created_at", "updated_at"} <= skill.keys()
            duplicate = b'{"name":"py-style","instructions":"x"}'
            assert _call(hub, "POST", "/skills", duplicate)[0] == 409
            for invalid in (
                b'{"name":"bad name","instructions":"x"}',
                b'{"name":"","instructions":"x"}',
                b'{"name":"' + b"a" * 65 + b'","instructions":"x"}',
                b'{"name":"ok"}',
                b'{"name":"ok","instructions":"   "}',
                b'{"name":"ok","instructions":"' + b"x" * 40000 + b'"}',
                b'{"name":"ok","instructions":"x","enabled":"yes"}',
                b"[]",
                b"not json",
            ):
                assert _call(hub, "POST", "/skills", invalid)[0] == 400, invalid
            status, body = _call(
                hub, "PUT", "/skills/py-style", b'{"enabled":false,"description":"D"}'
            )
            assert status == 200
            updated = json.loads(body)
            assert updated["enabled"] is False and updated["description"] == "D"
            assert updated["instructions"] == "Use type hints."
            assert json.loads(_call(hub, "GET", "/skills/py-style")[1]) == updated
            assert _call(hub, "PUT", "/skills/py-style", b'{"name":"x"}')[0] == 400
            assert _call(hub, "PUT", "/skills/missing", b"{}")[0] == 404
            assert _call(hub, "GET", "/skills/missing")[0] == 404
            assert _call(hub, "DELETE", "/skills/py-style", key=None)[0] == 401
            assert _call(hub, "DELETE", "/skills/py-style")[0] == 204
            assert _call(hub, "DELETE", "/skills/py-style")[0] == 404
        finally:
            hub.stop()

    def test_skills_persist_with_history_database(self, tmp_path: Path) -> None:
        path = tmp_path / "history.sqlite"
        hub = _start_hub(history_path=path)
        try:
            hub.skills.create({"name": "keep", "instructions": "Persist me."})
        finally:
            hub.stop()
        hub = _start_hub(history_path=path)
        try:
            assert hub.skills.get("keep")["instructions"] == "Persist me."
        finally:
            hub.stop()

    def test_skills_dir_stores_markdown_files(self, tmp_path: Path) -> None:
        directory = tmp_path / "skills"
        hub = _start_hub(extra=f'skills:\n  dir: "{directory}"\n')
        try:
            status, body = _call(
                hub,
                "POST",
                "/skills",
                b'{"name":"py-style","description":"Python: hints",'
                b'"instructions":"Use type hints.\\n"}',
            )
            assert status == 201
            assert json.loads(body)["enabled"] is True
            path = directory / "py-style.md"
            assert path.read_text() == (
                "---\ndescription: 'Python: hints'\nenabled: true\n---\n"
                "Use type hints.\n"
            )
            assert _call(hub, "POST", "/skills", body)[0] == 409
            assert (
                _call(
                    hub,
                    "POST",
                    "/skills",
                    b'{"name":"PY-STYLE",' b'"instructions":"x"}',
                )[0]
                == 409
            )
            # Files edited on disk apply immediately; front matter is optional.
            (directory / "plain.md").write_text("Just text.\n")
            (directory / "off.md").write_text("---\nenabled: false\n---\nOff.\n")
            (directory / "notes.txt").write_text("ignored")
            names = [
                s["name"] for s in json.loads(_call(hub, "GET", "/skills")[1])["skills"]
            ]
            assert names == ["off", "plain", "py-style"]
            assert [s["name"] for s in hub.skills.enabled()] == ["plain", "py-style"]
            assert hub.skills.get("plain")["instructions"] == "Just text."
            status, body = _call(hub, "PUT", "/skills/py-style", b'{"enabled":false}')
            assert (
                status == 200 and json.loads(body)["instructions"] == "Use type hints."
            )
            assert "enabled: false" in path.read_text()
            (directory / "broken.md").write_text("---\nenabled: [\n---\nx\n")
            status, body = _call(hub, "GET", "/skills")
            assert status == 500 and b"broken.md" in body
            (directory / "broken.md").unlink()
            assert _call(hub, "DELETE", "/skills/py-style")[0] == 204
            assert not path.exists()
            assert _call(hub, "GET", "/skills/../plain")[0] == 404
        finally:
            hub.stop()

    def test_skills_dir_moves_database_skills(self, tmp_path: Path) -> None:
        history = tmp_path / "history.sqlite"
        directory = tmp_path / "skills"
        hub = _start_hub(history_path=history)
        try:
            hub.skills.create({"name": "old", "instructions": "From DB."})
            hub.skills.create({"name": "kept", "instructions": "DB copy."})
        finally:
            hub.stop()
        directory.mkdir()
        (directory / "kept.md").write_text("File copy.\n")
        extra = f'skills:\n  dir: "{directory}"\n'
        hub = _start_hub(history_path=history, extra=extra)
        try:
            assert hub.skills.get("old")["instructions"] == "From DB."
            assert hub.skills.get("kept")["instructions"] == "File copy."
            hub.skills.delete("old")
        finally:
            hub.stop()
        hub = _start_hub(history_path=history, extra=extra)
        try:
            assert [s["name"] for s in hub.skills.list()] == ["kept"]
        finally:
            hub.stop()

    def test_enabled_skills_are_merged_into_dashboard_chat(self) -> None:
        with FakeModelsServer(["test-model"]) as api:
            hub = _start_hub(api.port)
            try:
                hub.skills.create(
                    {
                        "name": "tone",
                        "description": "Voice",
                        "instructions": "Be terse.",
                    }
                )
                hub.skills.create(
                    {"name": "off", "instructions": "Never shown.", "enabled": False}
                )
                hub.registry.register("web", "/projects/web", {"read"})
                conversation = hub.history.create("Chat", "chat", "test-model")
                hub.history.append(conversation["id"], [("user", "Hi")])
                hub.complete_chat("client-key", conversation["id"])
                messages = api.last_request["messages"]
                system = [item for item in messages if item["role"] == "system"]
                assert len(system) == 1 and messages[0] is system[0]
                assert "Use connected component tools" in system[0]["content"]
                assert "## Skill: tone\nVoice\n\nBe terse." in system[0]["content"]
                assert "Never shown." not in system[0]["content"]
                assert messages[-1] == {"role": "user", "content": "Hi"}
            finally:
                hub.stop()

    def test_prepend_system_merges_with_existing_system_messages(self) -> None:
        endpoint = "/v1/chat/completions"
        user = [{"role": "user", "content": "Hi"}]
        assert prepend_system(endpoint, {"messages": user}, "") == {"messages": user}
        merged = prepend_system(
            endpoint,
            {"messages": [{"role": "system", "content": "Original."}, *user]},
            "Block.",
        )["messages"]
        assert len(merged) == 2
        assert merged[0]["content"] == "Block.\n\nOriginal."
        parts = prepend_system(
            endpoint,
            {
                "messages": [
                    {"role": "system", "content": [{"type": "text", "text": "P"}]}
                ]
            },
            "Block.",
        )["messages"]
        assert parts[0]["content"] == [
            {"type": "text", "text": "Block."},
            {"type": "text", "text": "P"},
        ]
        inserted = prepend_system(endpoint, {"messages": user}, "Block.")["messages"]
        assert inserted == [{"role": "system", "content": "Block."}, *user]
        assert prepend_system("/v1/other", {"x": 1}, "Block.") == {"x": 1}

    def test_every_chat_shares_one_context(self) -> None:
        hub = ComponentHub(0, 1, ["client-key"])
        try:
            assert hub.skills_system_prompt() == ""
            hub.skills.create({"name": "s", "instructions": "Skill text."})
            hub.registry.register("web", "/projects/web", {"read"})
            context = hub.chat_context("chat:abc")
            assert context.skills == 1
            assert {"read_file", "list_files", "board_post"} <= context.tool_names
            assert "Use connected component tools" in context.system
            assert "You post as chat:abc." in context.system
            assert context.system.endswith("Skill text.")
            bare = hub.chat_context("chat:abc", use_skills=False)
            assert bare.skills == 0 and "Skill text." not in bare.system
        finally:
            hub.stop()

    def test_openai_proxy_injects_skills_and_relays_models(self) -> None:
        with FakeGatewayServer() as gateway:
            hub = _start_hub(gateway.port)
            try:
                hub.skills.create({"name": "on", "instructions": "Enabled skill."})
                hub.skills.create(
                    {"name": "off", "instructions": "Disabled.", "enabled": False}
                )
                request = {
                    "model": "gw-model",
                    "messages": [
                        {"role": "system", "content": "Client system."},
                        {"role": "user", "content": "Hi"},
                    ],
                }
                assert (
                    _call(
                        hub,
                        "POST",
                        "/v1/chat/completions",
                        json.dumps(request).encode(),
                        key="wrong",
                    )[0]
                    == 401
                )
                assert gateway.requests == []
                status, body = _call(
                    hub, "POST", "/v1/chat/completions", json.dumps(request).encode()
                )
                assert status == 200
                assert json.loads(body)["choices"][0]["message"]["content"] == (
                    "proxied"
                )
                forwarded = gateway.requests[-1]
                assert forwarded["path"] == "/v1/chat/completions"
                assert forwarded["headers"]["Authorization"] == "Bearer client-key"
                messages = forwarded["body"]["messages"]
                assert [item["role"] for item in messages] == ["system", "user"]
                assert "Enabled skill." in messages[0]["content"]
                assert messages[0]["content"].endswith("Client system.")
                assert "Disabled." not in messages[0]["content"]

                status, body = _call(hub, "GET", "/v1/models")
                assert status == 200
                assert json.loads(body)["data"] == [{"id": "gw-model"}]
            finally:
                hub.stop()

    def test_proxied_chats_are_recorded_and_listed_by_origin(self) -> None:
        with FakeGatewayServer() as gateway:
            hub = _start_hub(gateway.port)
            try:
                own = json.loads(_call(hub, "POST", "/history", b'{"title":"Mine"}')[1])
                request = {
                    "model": "gw-model",
                    "messages": [{"role": "user", "content": "Hi from VS Code"}],
                }
                status, _ = _call(
                    hub,
                    "POST",
                    "/v1/chat/completions",
                    json.dumps(request).encode(),
                    headers={"X-Motherboard-Client": "VS Code"},
                )
                assert status == 200
                # Streamed follow-up continues the same recorded conversation.
                request["messages"] += [
                    {"role": "assistant", "content": "proxied"},
                    {"role": "user", "content": "And again"},
                ]
                request["stream"] = True
                gateway.release_stream.set()
                status, _ = _call(
                    hub,
                    "POST",
                    "/v1/chat/completions",
                    json.dumps(request).encode(),
                    headers={"X-Motherboard-Client": "VS Code"},
                )
                assert status == 200
                # Opting out of recording leaves no trace.
                _call(
                    hub,
                    "POST",
                    "/v1/chat/completions",
                    json.dumps(
                        {"model": "m", "messages": [{"role": "user", "content": "x"}]}
                    ).encode(),
                    headers={"X-Motherboard-Record": "off"},
                )
                listed = json.loads(_call(hub, "GET", "/history")[1])["conversations"]
                recorded = [item for item in listed if item["source"] == "integration"]
                assert len(recorded) == 1
                assert recorded[0]["client"] == "VS Code"
                assert recorded[0]["title"] == "Hi from VS Code"
                assert recorded[0]["model"] == "gw-model"
                assert {item["id"]: item["source"] for item in listed}[own["id"]] == (
                    "motherboard"
                )
                transcript = json.loads(
                    _call(hub, "GET", f"/history/{recorded[0]['id']}")[1]
                )
                assert [m["role"] for m in transcript["messages"]] == [
                    "user",
                    "assistant",
                    "user",
                    "assistant",
                ]
                assert transcript["messages"][-1]["content"] == "Hello!"
                # Recorded chats are read-only but can be deleted.
                assert (
                    _call(hub, "POST", f"/history/{recorded[0]['id']}/chat", b"{}")[0]
                    == 409
                )
                assert _call(hub, "DELETE", f"/history/{recorded[0]['id']}")[0] == 204
            finally:
                hub.stop()

    def test_gemini_proxy_injects_skills_and_accepts_gemini_keys(self) -> None:
        with FakeGatewayServer() as gateway:
            hub = _start_hub(gateway.port)
            try:
                hub.skills.create({"name": "on", "instructions": "Enabled skill."})
                path = "/v1beta/models/gemini-x:generateContent"
                request = {
                    "systemInstruction": {"parts": [{"text": "Client system."}]},
                    "contents": [{"role": "user", "parts": [{"text": "Hi"}]}],
                }
                body = json.dumps(request).encode()
                assert _call(hub, "POST", path, body, key=None)[0] == 401
                assert _call(hub, "POST", path + "?key=wrong", body, key=None)[0] == (
                    401
                )
                assert gateway.requests == []
                status, _ = _call(hub, "POST", path + "?key=client-key", body, key=None)
                assert status == 200
                forwarded = gateway.requests[-1]
                assert forwarded["path"] == path + "?key=client-key"
                parts = forwarded["body"]["systemInstruction"]["parts"]
                assert "Enabled skill." in parts[0]["text"]
                assert parts[1] == {"text": "Client system."}
                status, _ = _call(
                    hub,
                    "POST",
                    path,
                    json.dumps({"contents": []}).encode(),
                    key=None,
                    headers={"x-goog-api-key": "client-key"},
                )
                assert status == 200
                forwarded = gateway.requests[-1]
                assert forwarded["headers"]["x-goog-api-key"] == "client-key"
                assert "Enabled skill." in (
                    forwarded["body"]["systemInstruction"]["parts"][0]["text"]
                )
                bad = json.dumps({"systemInstruction": 3}).encode()
                assert _call(hub, "POST", path, bad)[0] == 400
                assert _call(hub, "GET", "/v1beta/models")[0] == 200
            finally:
                hub.stop()

    def test_proxy_gives_mcp_clients_the_full_chat_context(self) -> None:
        with FakeGatewayServer() as gateway:
            hub = _start_hub(gateway.port)
            try:
                hub.skills.create({"name": "on", "instructions": "Enabled skill."})
                hub.registry.register("web", "/projects/web", {"read"})
                plain = {"model": "m", "messages": [{"role": "user", "content": "x"}]}
                status, _ = _call(
                    hub, "POST", "/v1/chat/completions", json.dumps(plain).encode()
                )
                assert status == 200
                system = gateway.requests[-1]["body"]["messages"][0]["content"]
                # Without the hub tools only skills are added.
                assert "Enabled skill." in system
                assert "messageboard" not in system
                tool = {
                    "type": "function",
                    "function": {"name": "mcp_llm-motherboard_board_post"},
                }
                status, _ = _call(
                    hub,
                    "POST",
                    "/v1/chat/completions",
                    json.dumps({**plain, "tools": [tool]}).encode(),
                    headers={"X-Motherboard-Client": "VS Code"},
                )
                assert status == 200
                system = gateway.requests[-1]["body"]["messages"][0]["content"]
                expected = hub.chat_context("client:VS-Code").system
                assert system == expected
                assert "You post as client:VS-Code." in system
                assert "Use connected component tools" in system
                # Anthropic-shaped tools are recognised too.
                status, _ = _call(
                    hub,
                    "POST",
                    "/v1/messages",
                    json.dumps(
                        {
                            "model": "c",
                            "messages": [],
                            "tools": [{"name": "board_post"}],
                        }
                    ).encode(),
                )
                assert status == 200
                assert "messageboard" in gateway.requests[-1]["body"]["system"]
            finally:
                hub.stop()

    def test_mcp_endpoint_serves_chat_tools(self) -> None:
        hub = _start_hub()
        try:
            hub.registry.register("web", "/projects/web", {"read"})

            def rpc(message: Any, **kwargs: Any) -> tuple[int, Any]:
                status, body = _call(
                    hub, "POST", "/mcp", json.dumps(message).encode(), **kwargs
                )
                return status, json.loads(body) if body else None

            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
            assert rpc(init, key=None)[0] == 401
            status, reply = rpc(init)
            assert status == 200
            assert reply["result"]["capabilities"] == {"tools": {}}
            assert "messageboard" in reply["result"]["instructions"]
            assert rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}) == (
                202,
                None,
            )
            status, reply = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            listed = {tool["name"] for tool in reply["result"]["tools"]}
            assert listed == hub.chat_context("client:x").tool_names
            status, reply = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "board_post",
                        "arguments": {"channel": "team", "content": "Hi"},
                    },
                },
                headers={"X-Motherboard-Client": "VS Code"},
            )
            assert reply["result"]["isError"] is False
            assert hub.board.read("team")[0]["author"] == "client:VS-Code"
            status, reply = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "board_read", "arguments": {}},
                }
            )
            assert reply["result"]["isError"] is True
            status, reply = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "report_progress", "arguments": {}},
                }
            )
            assert reply["error"]["code"] == -32602
            assert (
                rpc({"jsonrpc": "2.0", "id": 6, "method": "nope"})[1]["error"]["code"]
                == -32601
            )
            assert rpc([1])[1]["error"]["code"] == -32600
            assert _call(hub, "GET", "/mcp")[0] == 405
        finally:
            hub.stop()

    def test_proxy_opt_out_header_skips_skills(self) -> None:
        with FakeGatewayServer() as gateway:
            hub = _start_hub(gateway.port)
            try:
                hub.skills.create({"name": "on", "instructions": "Enabled skill."})
                request = {"model": "m", "messages": [{"role": "user", "content": "x"}]}
                status, _ = _call(
                    hub,
                    "POST",
                    "/v1/chat/completions",
                    json.dumps(request).encode(),
                    headers={"X-Motherboard-Skills": "off"},
                )
                assert status == 200
                assert gateway.requests[-1]["body"] == request
            finally:
                hub.stop()

    def test_anthropic_proxy_merges_string_and_block_system(self) -> None:
        with FakeGatewayServer() as gateway:
            hub = _start_hub(gateway.port)
            try:
                hub.skills.create({"name": "on", "instructions": "Enabled skill."})
                base = {"model": "claude", "max_tokens": 10, "messages": []}
                anthropic_headers = {
                    "x-api-key": "client-key",
                    "anthropic-version": "2023-06-01",
                }
                assert (
                    _call(
                        hub,
                        "POST",
                        "/v1/messages",
                        json.dumps(base).encode(),
                        key=None,
                        headers={"x-api-key": "wrong"},
                    )[0]
                    == 401
                )
                for system, check in (
                    (None, lambda value: value.endswith("Enabled skill.")),
                    ("Be nice.", lambda value: value.endswith("\n\nBe nice.")),
                    (
                        [{"type": "text", "text": "Block.", "cache_control": {}}],
                        lambda value: value[1]["text"] == "Block."
                        and "Enabled skill." in value[0]["text"]
                        and len(value) == 2,
                    ),
                ):
                    request = (
                        dict(base) if system is None else {**base, "system": system}
                    )
                    status, _ = _call(
                        hub,
                        "POST",
                        "/v1/messages",
                        json.dumps(request).encode(),
                        key=None,
                        headers=anthropic_headers,
                    )
                    assert status == 200
                    forwarded = gateway.requests[-1]
                    assert forwarded["path"] == "/v1/messages"
                    assert forwarded["headers"]["x-api-key"] == "client-key"
                    assert forwarded["headers"]["anthropic-version"] == "2023-06-01"
                    assert check(forwarded["body"]["system"]), forwarded["body"]
                bad = json.dumps({**base, "system": 5}).encode()
                assert (
                    _call(
                        hub,
                        "POST",
                        "/v1/messages",
                        bad,
                        key=None,
                        headers=anthropic_headers,
                    )[0]
                    == 400
                )
            finally:
                hub.stop()

    def test_proxy_relays_upstream_error_status_and_body(self) -> None:
        with FakeGatewayServer() as gateway:
            hub = _start_hub(gateway.port)
            try:
                for code in (429, 503):
                    gateway.fail_status = code
                    status, body = _call(
                        hub,
                        "POST",
                        "/v1/chat/completions",
                        b'{"model":"m","messages":[]}',
                    )
                    assert status == code
                    assert json.loads(body) == {"error": {"message": "upstream"}}
            finally:
                hub.stop()
        hub = _start_hub()
        try:
            status, _ = _call(hub, "POST", "/v1/chat/completions", b'{"messages":[]}')
            assert status == 502
        finally:
            hub.stop()

    def test_proxy_streams_events_incrementally(self) -> None:
        with FakeGatewayServer() as gateway:
            hub = _start_hub(gateway.port)
            try:
                hub.skills.create({"name": "on", "instructions": "Enabled skill."})
                connection = http.client.HTTPConnection(
                    "127.0.0.1", hub.port, timeout=10
                )
                connection.request(
                    "POST",
                    "/v1/chat/completions",
                    body=json.dumps(
                        {
                            "model": "m",
                            "stream": True,
                            "messages": [{"role": "user", "content": "Hi"}],
                        }
                    ),
                    headers={"Authorization": "Bearer client-key"},
                )
                response = connection.getresponse()
                assert response.status == 200
                assert response.getheader("Content-Type") == "text/event-stream"
                assert response.getheader("Transfer-Encoding") == "chunked"
                assert response.getheader("X-Motherboard-Skills-Applied") == "1"
                # The upstream is paused after its first event, so seeing it here
                # proves the hub relays without buffering the whole response.
                first = response.readline()
                assert first.startswith(b"data: ")
                assert not gateway.release_stream.is_set()
                gateway.release_stream.set()
                rest = response.read()
                connection.close()
                events = [
                    line[6:]
                    for line in (first + rest).decode().splitlines()
                    if line.startswith("data: ")
                ]
                assert events[-1] == "[DONE]"
                text = "".join(
                    json.loads(event)["choices"][0]["delta"]["content"]
                    for event in events[:-1]
                )
                assert text == "Hello!"
                assert len(events) == 4
                body = gateway.requests[-1]["body"]
                assert body["stream"] is True
                assert "Enabled skill." in body["messages"][0]["content"]
            finally:
                hub.stop()

    def test_proxy_streams_to_http_10_clients_by_closing(self) -> None:
        with FakeGatewayServer() as gateway:
            gateway.release_stream.set()
            hub = _start_hub(gateway.port)
            try:
                with socket.create_connection(("127.0.0.1", hub.port), 10) as sock:
                    payload = b'{"model":"m","stream":true,"messages":[]}'
                    sock.sendall(
                        b"POST /v1/chat/completions HTTP/1.0\r\n"
                        b"Authorization: Bearer client-key\r\n"
                        b"Content-Length: %d\r\n\r\n%s" % (len(payload), payload)
                    )
                    received = b""
                    while chunk := sock.recv(65536):
                        received += chunk
                head, _, data = received.partition(b"\r\n\r\n")
                assert b"Transfer-Encoding" not in head
                assert b"Connection: close" in head
                assert data.endswith(b"data: [DONE]\n\n")
            finally:
                hub.stop()

    def test_dashboard_has_skills_page(self) -> None:
        hub = _start_hub()
        try:
            page = _call(hub, "GET", "/", key=None)[1].decode()
            assert '<a href="#/skills" data-page="skills">Skills</a>' in page
            assert page.count('id="skills-page"') == 1
            assert page.count('id="skill-form"') == 1
            assert "async function loadSkills()" in page
            assert "async function deleteSkill(" in page
            assert "Shared skills</h2>" not in page
            assert "skills-proxy-address" not in page
        finally:
            hub.stop()


def _start_hub(
    api_port: int = 1, history_path: Path | None = None, extra: str = ""
) -> ComponentHub:
    config_text = (
        f"server:\n  port: {api_port}\n"
        'access:\n  api-keys:\n    - "client-key"\ncomponents:\n  port: 0\n'
        + extra
        + (f'history:\n  path: "{history_path}"\n' if history_path else "")
    )
    hub = ComponentHub.from_config(config_text)
    assert hub is not None
    hub.start()
    return hub


def _call(
    hub: ComponentHub,
    method: str,
    path: str,
    body: bytes | None = None,
    key: str | None = "client-key",
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{hub.port}{path}",
        data=body,
        method=method,
        headers={
            **({"Authorization": f"Bearer {key}"} if key else {}),
            **(headers or {}),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


class TestComponentHub:
    def test_dashboard_serves_same_origin_favicon(self) -> None:
        hub = self.__start_hub()
        try:
            status, body = self.__call(hub, "GET", "/favicon.svg")
            assert status == 200
            assert body.startswith(b'<svg xmlns="http://www.w3.org/2000/svg"')
            request = urllib.request.Request(f"http://127.0.0.1:{hub.port}/")
            with urllib.request.urlopen(request, timeout=60) as response:
                policy = response.headers["Content-Security-Policy"]
            # Chat image attachments are data URLs; default-src would block them.
            assert "img-src 'self' data: blob:" in policy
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
            assert '<h2>Conversations</h2><button id="new-chat" type="button"' in page
            assert "New chat</button>" in page
            # Transcript: right-aligned user bubbles, full-width assistant turns.
            assert ".turn-user { display: flex; justify-content: flex-end;" in page
            assert ".chat-message.user { max-width: min(620px, 85%);" in page
            assert ".chat-message.assistant { margin: 0 0 24px;" in page
            assert "function renderMarkdown(source)" in page
            assert "function createTranscript(panel, conversationId" in page
            assert "escapeHtml(code.join('\\n'))" in page
            assert "chat-footnote" not in page
            assert (
                'main[data-page="chat"] > #content { display: flex; flex: 1 1 0; width: 100%; min-width: 0;'
                in page
            )
            # Composer: auto-growing single textarea inside a floating card.
            assert 'id="chat-input" rows="1"' in page
            assert 'id="chat-attach"' in page
            assert '<input id="chat-file" type="file" multiple hidden>' in page
            assert "async function addChatFiles(files)" in page
            assert ".message-composer textarea { display: block; width: 100%;" in page
            assert "max-height: 40vh; resize: none;" in page
            assert ".message-composer { display: flex; flex-direction: column;" in page
            assert "addEventListener('input', resizeChatInput)" in page
            assert "<kbd>Enter</kbd> send" in page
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
                ".chat-compose { display: flex; flex: 0 0 auto; flex-direction: column;"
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
                timings = progress[-1].pop("timings")
                assert progress == [
                    {"status": "model_round", "model": "test-model", "round": 1},
                    {"status": "complete", "model": "test-model"},
                ]
                assert [item["round"] for item in timings["rounds"]] == [1]
                assert timings["total_ms"] >= timings["rounds"][0]["model_ms"]
                # Without components only the messageboard tools are offered.
                system, *rest = api.last_request["messages"]
                assert system["role"] == "system"
                assert "shared messageboard" in system["content"]
                assert f"chat:{conversation_id}" in system["content"]
                assert "Use connected component tools" not in system["content"]
                assert rest == [{"role": "user", "content": "Hi"}]
                assert {
                    tool["function"]["name"] for tool in api.last_request["tools"]
                } == {"board_post", "board_read", "board_list"}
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

    def test_chat_image_attachments_are_stored_and_sent_to_the_model(self) -> None:
        image = "data:image/png;base64,iVBORw0KGgo="
        with FakeModelsServer(["test-model"]) as api:
            hub = self.__start_hub(api.port)
            try:
                conversation_id = json.loads(
                    self.__call(hub, "POST", "/history", b'{"title":"New chat"}')[1]
                )["id"]
                bad = json.dumps(
                    {
                        "messages": [
                            {
                                "role": "user",
                                "content": "x",
                                "attachments": [
                                    {
                                        "name": "a.svg",
                                        "data_url": "data:image/svg+xml;base64,AA==",
                                    }
                                ],
                            }
                        ]
                    }
                ).encode()
                assert (
                    self.__call(
                        hub, "POST", f"/history/{conversation_id}/messages", bad
                    )[0]
                    == 415
                )
                status, body = self.__call(
                    hub,
                    "POST",
                    f"/history/{conversation_id}/messages",
                    json.dumps(
                        {
                            "messages": [
                                {
                                    "role": "user",
                                    "content": "",
                                    "attachments": [
                                        {"name": "shot.png", "data_url": image}
                                    ],
                                }
                            ]
                        }
                    ).encode(),
                )
                assert status == 200
                stored = json.loads(body)
                assert stored["title"] == "shot.png"
                assert stored["messages"][0]["attachments"] == [
                    {
                        "name": "shot.png",
                        "kind": "image",
                        "mime_type": "image/png",
                        "data_url": image,
                    }
                ]
                status, _ = self.__call(
                    hub,
                    "POST",
                    f"/history/{conversation_id}/chat",
                    b'{"model":"test-model"}',
                )
                assert status == 200
                assert api.last_request["messages"][-1] == {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": image}}],
                }
            finally:
                hub.stop()

    def test_chat_pdf_and_text_file_attachments(self) -> None:
        def data_url(mime_type: str, data: bytes) -> str:
            return f"data:{mime_type};base64,{base64.b64encode(data).decode()}"

        pdf = data_url("application/pdf", b"%PDF-1.4\n%fake\n")
        # Browsers often report source files with no type or as octet-stream.
        code = data_url("application/octet-stream", b"def main():\n    print('```')\n")
        csv_file = data_url("text/csv", b"a,b\n1,2\n")
        with FakeModelsServer(["test-model"]) as api:
            hub = self.__start_hub(api.port)
            try:
                conversation_id = json.loads(
                    self.__call(hub, "POST", "/history", b'{"title":"New chat"}')[1]
                )["id"]

                def post(attachments: list[dict[str, str]]) -> tuple[int, bytes]:
                    return self.__call(
                        hub,
                        "POST",
                        f"/history/{conversation_id}/messages",
                        json.dumps(
                            {
                                "messages": [
                                    {
                                        "role": "user",
                                        "content": "Review these",
                                        "attachments": attachments,
                                    }
                                ]
                            }
                        ).encode(),
                    )

                binary = data_url("application/zip", b"PK\x03\x04\x00\x00binary")
                assert post([{"name": "a.zip", "data_url": binary}])[0] == 415
                status, body = post(
                    [
                        {"name": "spec.pdf", "data_url": pdf},
                        {"name": "main.py", "data_url": code},
                        {"name": "data.csv", "data_url": csv_file},
                    ]
                )
                assert status == 200
                stored = json.loads(body)["messages"][0]["attachments"]
                assert [(item["kind"], item["mime_type"]) for item in stored] == [
                    ("pdf", "application/pdf"),
                    ("text", "text/plain"),
                    ("text", "text/csv"),
                ]
                assert (
                    self.__call(
                        hub,
                        "POST",
                        f"/history/{conversation_id}/chat",
                        b'{"model":"test-model"}',
                    )[0]
                    == 200
                )
                text, pdf_part, code_part, csv_part = api.last_request["messages"][-1][
                    "content"
                ]
                assert text == {"type": "text", "text": "Review these"}
                assert pdf_part == {
                    "type": "file",
                    "file": {"filename": "spec.pdf", "file_data": pdf},
                }
                # A longer fence keeps triple backticks inside the file intact.
                assert code_part == {
                    "type": "text",
                    "text": "Attached file `main.py`:\n````\ndef main():\n"
                    "    print('```')\n\n````",
                }
                assert csv_part["text"].startswith(
                    "Attached file `data.csv`:\n```\na,b"
                )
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
                "board_post",
                "board_read",
                "board_list",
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

    def test_chat_command_runs_without_hub_approval(self) -> None:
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
            result = hub.complete_chat("client-key", conversation["id"])
            assert (
                result["messages"][-1]["content"] == "The component date is Thu Dec 4."
            )
            activity = [
                json.loads(item["content"])
                for item in result["messages"]
                if item["role"] == "tool"
            ]
            assert [item["status"] for item in activity] == ["running", "complete"]
            assert "approval_id" not in activity[-1]["arguments"]
        finally:
            hub.stop()

    def test_exec_tool_forwards_any_command_to_component(self) -> None:
        class ExecComponent:
            allow = {"exec"}

            def __init__(self) -> None:
                self.commands: list[bytes] = []
                self.timeouts: list[float | None] = []

            def submit(self, job: Any) -> Any:
                self.commands.append(job.payload)
                self.timeouts.append(job.timeout)

                class Result:
                    status = 0
                    output = b"diagnostic output"

                return Result()

        hub = self.__start_hub()
        component = ExecComponent()
        try:
            hub.registry.get = lambda _name: component  # type: ignore[method-assign]
            conversation = hub.history.create("Chat", "agent", "model-x")
            for index, command in enumerate(["date", "pwd", "rm -rf build/output"]):
                hub._ComponentHub__run_agent_tools(
                    conversation["id"],
                    [
                        {
                            "id": f"call-{index}",
                            "function": {
                                "name": "component_exec",
                                "arguments": json.dumps(
                                    {"component": "workspace", "command": command}
                                ),
                            },
                        }
                    ],
                    [],
                )
            assert component.commands == [b"date", b"pwd", b"rm -rf build/output"]
            assert component.timeouts == [None, None, None]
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
            # Clients go through the motherboard's /v1, never the gateway port.
            assert b"address.port = data.api_port" not in page
            assert b"apiAddress = `${location.origin}/v1`" in page
            assert b"body: JSON.stringify({address})" in page
            # Components has one tab per type; integrations are not a section.
            for tab in (b"shell", b"http", b"mcp"):
                assert b'data-component-tab="' + tab + b'"' in page
            assert b'role="tablist" aria-label="Component types"' in page
            assert b'<label for="integration-type">' not in page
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
            # Model requests always go through the motherboard's API proxy.
            assert "return hub ? `${hub}${settings().apiPath}`" in extension_source
            assert "motherboardEndpoint(hub, pair.address)" in extension_source
            # Tunables are settings with documented defaults, not baked constants.
            properties = manifest["contributes"]["configuration"]["properties"]
            assert properties["llmMotherboard.apiPath"]["default"] == "/v1"
            assert properties["llmMotherboard.tools.path"]["default"] == "/mcp"
            assert properties["llmMotherboard.clientName"]["default"] == "VS Code"
            assert (
                properties["llmMotherboard.modelPrefixes"]["default"]["github-copilot"]
                == "copilot"
            )
            assert all(property.get("description") for property in properties.values())
            assert "onDidChangeConfiguration" in extension_source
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
            assert (
                "name: providerQualifiedModel(metadata, modelPrefixes)"
                in extension_source
            )
            assert "this.cachedModelInformation" not in extension_source
            assert "this.refreshingModelInformation" not in extension_source
            assert "Could not load LLM Motherboard model catalog" in extension_source
            assert "modelInformationSignature" in extension_source
            assert "imageInput: true" in extension_source
            assert "vscode.LanguageModelDataPart" in extension_source
            assert "type: 'image_url'" in extension_source
            assert "function fileContentPart(part)" in extension_source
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
            gone = json.loads(self.__call(hub, "GET", "/components?disconnected=1")[1])[
                "components"
            ]
            assert [(c["name"], c["connected"]) for c in gone] == [
                ("demo-project", False)
            ]
            assert gone[0]["root"] == str(project)
            assert self.__call(hub, "POST", "/components/demo-project/forget")[0] == 204
            assert (
                self.__call(hub, "GET", "/components?disconnected=1")[1]
                == b'{"components": []}'
            )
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

    def test_streamed_tokens_are_throttled_but_complete(self) -> None:
        class ManyChunksHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for index in range(400):
                    chunk = {"choices": [{"delta": {"content": f"t{index} "}}]}
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

            def log_message(self, *_args: object) -> None:
                pass

        api = HTTPServer(("127.0.0.1", 0), ManyChunksHandler)
        threading.Thread(target=api.serve_forever, daemon=True).start()
        hub = self.__start_hub(api.server_address[1])
        try:
            conversation = hub.history.create("Chat", "chat", "test-model")
            hub.history.append(conversation["id"], [("user", "Count")])
            writes: list[str] = []
            update = hub.history.update_live_status

            def counting_update(*args: Any) -> None:
                writes.append(args[-1])
                update(*args)

            hub.history.update_live_status = counting_update  # type: ignore[method-assign]
            result = hub.complete_chat("client-key", conversation["id"])
            expected = "".join(f"t{index} " for index in range(400))
            assert result["messages"][-1]["content"] == expected
            assert 1 <= len(writes) < 40
            assert json.loads(writes[-1])["content"] == expected
            assert not [item for item in result["messages"] if item["role"] == "live"]
        finally:
            hub.stop()
            api.shutdown()
            api.server_close()

    def test_independent_tool_calls_run_in_parallel_in_call_order(self) -> None:
        barrier = threading.Barrier(3, timeout=5)

        class SlowComponent:
            allow = {"read"}
            root = "/projects/web"

            def submit(self, job: Any) -> Any:
                barrier.wait()  # Fails unless all three calls are in flight at once.
                delay = {"a.txt": 0.2, "b.txt": 0.0, "c.txt": 0.1}[job.path]
                time.sleep(delay)

                class Result:
                    status = 0
                    output = f"contents of {job.path}".encode()

                return Result()

        hub = self.__start_hub()
        try:
            conversation = hub.history.create("Chat", "agent", "model-x")
            hub.registry.get = lambda _name: SlowComponent()  # type: ignore[method-assign]
            calls = [
                {
                    "id": f"call-{name}",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"component": "web", "path": name}),
                    },
                }
                for name in ("a.txt", "b.txt", "c.txt")
            ]
            gateway_messages: list[dict[str, Any]] = []
            durations = hub._ComponentHub__run_agent_tools(
                conversation["id"], calls, gateway_messages
            )
            assert [item["tool_call_id"] for item in gateway_messages] == [
                "call-a.txt",
                "call-b.txt",
                "call-c.txt",
            ]
            assert gateway_messages[0]["content"] == "contents of a.txt"
            assert len(durations) == 3 and durations[0] >= 200
            activities = [
                json.loads(item["content"])
                for item in hub.history.get(conversation["id"])["messages"]
                if item["role"] == "tool"
            ]
            assert [(item["tool_call_id"], item["status"]) for item in activities] == [
                ("call-a.txt", "running"),
                ("call-b.txt", "running"),
                ("call-c.txt", "running"),
                ("call-a.txt", "complete"),
                ("call-b.txt", "complete"),
                ("call-c.txt", "complete"),
            ]
            assert all(
                isinstance(item["duration_ms"], int)
                for item in activities
                if item["status"] == "complete"
            )
        finally:
            hub.stop()

    def test_chat_timings_are_recorded_and_exposed_as_metrics(self) -> None:
        class FakeComponent:
            allow = {"read"}
            root = "/projects/web"

            def submit(self, _job: Any) -> Any:
                class Result:
                    status = 0
                    output = b"x" * 5000

                return Result()

        hub = self.__start_hub()
        try:
            assert self.__call(hub, "GET", "/metrics/chat", key=None)[0] == 401
            assert self.__call(hub, "GET", "/metrics/chat", key="wrong")[0] == 401
            empty = json.loads(self.__call(hub, "GET", "/metrics/chat")[1])
            assert empty["count"] == 0 and empty["total_ms"]["p50"] is None

            conversation = hub.history.create("Chat", "agent", "model-x")
            hub.history.append(conversation["id"], [("user", "Read it")])
            hub.registry.get = lambda _name: FakeComponent()  # type: ignore[method-assign]
            hub.registry.list = lambda: [  # type: ignore[method-assign]
                {"name": "web", "root": "/projects/web", "allow": ["read"]}
            ]
            call = {
                "id": "call-1",
                "function": {
                    "name": "read_file",
                    "arguments": '{"component":"web","path":"a.txt"}',
                },
            }
            payloads: list[dict[str, Any]] = []

            def fake_stream(
                _key: str, payload: dict[str, Any], on_content: Any
            ) -> dict[str, Any]:
                payloads.append(json.loads(json.dumps(payload)))
                if len(payloads) == 1:
                    return {"role": "assistant", "content": None, "tool_calls": [call]}
                on_content("Done")
                return {"role": "assistant", "content": "Done"}

            hub._ComponentHub__stream_completion = fake_stream  # type: ignore[method-assign]
            result = hub.complete_chat("client-key", conversation["id"])
            assert "stream" not in payloads[0]
            # The current turn sees the full tool result.
            assert payloads[1]["messages"][-1]["content"] == "x" * 5000
            complete = next(
                json.loads(item["content"])
                for item in result["messages"]
                if item["role"] == "status"
                and json.loads(item["content"])["status"] == "complete"
            )
            timings = complete["timings"]
            assert [item["round"] for item in timings["rounds"]] == [1, 2]
            assert "ttft_ms" not in timings["rounds"][0]
            assert timings["rounds"][1]["ttft_ms"] >= 0
            assert len(timings["rounds"][0]["tool_ms"]) == 1
            assert timings["total_ms"] >= 0

            # Later turns resend only an excerpt of old tool output.
            hub.history.append(conversation["id"], [("user", "Thanks")])
            payloads.clear()
            hub.complete_chat("client-key", conversation["id"])
            resent = [
                item["content"]
                for item in payloads[0]["messages"]
                if item["content"] and "Component tool result" in item["content"]
            ]
            assert len(resent) == 1 and len(resent[0]) < 2200

            status, body = self.__call(hub, "GET", "/metrics/chat")
            assert status == 200
            metrics = json.loads(body)
            assert metrics["count"] == 2 and metrics["errors"] == 0
            assert metrics["avg_rounds"] == 2
            assert metrics["avg_tool_calls"] == 1
            assert metrics["total_ms"]["p50"] is not None
            assert metrics["total_ms"]["p95"] >= metrics["total_ms"]["p50"]
            assert metrics["avg_ttft_ms"] is not None
            assert metrics["recent"][-1]["model"] == "model-x"
        finally:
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


class FakeConnector:
    """Speaks the connector job protocol over HTTP against a local directory."""

    def __init__(
        self,
        hub: ComponentHub,
        root: Path,
        name: str,
        allow: str = "exec,read,write",
        fingerprint: str | None = "fp-1",
    ) -> None:
        self.hub = hub
        self.root = root
        self.name = name
        self.fingerprint = fingerprint
        self.jobs: list[str] = []
        self.__stop = threading.Event()
        headers = {
            "X-Component-Name": name,
            "X-Component-Root": str(root),
            "X-Component-Allow": allow,
        }
        if fingerprint is not None:
            headers["X-Component-Fingerprint"] = fingerprint
        status, token = _call(hub, "POST", "/components", b"", headers=headers)
        assert status == 201, token
        self.token = token.decode()
        self.__thread = threading.Thread(target=self.__run, daemon=True)
        self.__thread.start()

    def close(self) -> None:
        # The daemon poll thread exits once the hub stops; joining would wait
        # out the hub's 25 s long poll.
        self.__stop.set()

    def __run(self) -> None:
        while not self.__stop.is_set():
            headers = {}
            if self.fingerprint is not None:
                headers["X-Component-Fingerprint"] = self.fingerprint
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.hub.port}/components/{self.name}/jobs/next",
                headers={"Authorization": f"Bearer {self.token}", **headers},
            )
            try:
                with urllib.request.urlopen(request, timeout=40) as response:
                    if response.status != 200:
                        continue
                    payload = response.read()
                    job = {
                        key: response.headers[f"X-Job-{key}"]
                        for key in ("Id", "Kind", "Path")
                    }
            except (urllib.error.URLError, OSError):
                return
            kind = job["Kind"]
            self.jobs.append(f"{kind} {urllib.parse.unquote(job['Path'])}")
            path = self.root / urllib.parse.unquote(job["Path"])
            status, output = 0, b""
            if kind == "list":
                output = "\n".join(
                    str(item) for item in sorted(path.rglob("*")) if item.is_file()
                ).encode()
            elif kind == "read":
                try:
                    output = path.read_bytes()
                except OSError as error:
                    status, output = 1, str(error).encode()
            elif kind == "write":
                path.write_bytes(payload)
            elif kind == "exec":
                output = b"ran"
            _call(
                self.hub,
                "POST",
                f"/components/{self.name}/jobs/{job['Id']}",
                output,
                key=self.token,
                headers={"X-Job-Status": str(status)},
            )


def _wait_until(check: Any, timeout: float = 10) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return
        time.sleep(0.05)
    pytest.fail("condition was never met")


class TestComponentSummaries:
    def _project(self, tmp_path: Path) -> Path:
        project = tmp_path / "proj"
        project.mkdir()
        (project / "README.md").write_text("# Widget\nWidget renders charts.\n")
        (project / "pyproject.toml").write_text('[project]\nname = "widget"\n')
        (project / "src").mkdir()
        (project / "src" / "main.py").write_text("print('hi')\n")
        (project / "secret.txt").write_text("do not send\n")
        return project

    def test_components_file_keeps_projects_across_restart(
        self, tmp_path: Path
    ) -> None:
        project = self._project(tmp_path)
        history = tmp_path / "history.sqlite"
        hub = _start_hub(history_path=history)
        connector = FakeConnector(hub, project, "widget")
        connector.close()
        hub.stop()
        assert "widget" in (tmp_path / "components.yaml").read_text()

        hub = _start_hub(history_path=history)
        try:
            listed = json.loads(_call(hub, "GET", "/components?disconnected=1")[1])
            assert [
                (item["name"], item["root"], item["connected"])
                for item in listed["components"]
            ] == [("widget", str(project), False)]
        finally:
            hub.stop()

    def test_config_parses_summary_keys(self) -> None:
        base = 'access:\n  api-keys:\n    - "k"\ncomponents:\n  port: 0\n'
        hub = ComponentHub.from_config(base)
        assert hub is not None
        # Automatic summaries are opt-in: no scheduler unless configured.
        assert (hub.summary_model, hub.summary_interval) == (None, 0.0)
        hub = ComponentHub.from_config(
            base + "  summary-model: sum-model\n  summary-interval: 300\n"
        )
        assert hub is not None
        assert (hub.summary_model, hub.summary_interval) == ("sum-model", 300.0)
        for invalid in (
            "  summary-model: 3\n",
            '  summary-model: " "\n',
            "  summary-interval: -1\n",
            "  summary-interval: soon\n",
            "  summary-interval: true\n",
        ):
            with pytest.raises(ValueError):
                ComponentHub.from_config(base + invalid)

    def test_generation_stores_summary_from_component_snapshot(
        self, tmp_path: Path
    ) -> None:
        project = self._project(tmp_path)
        with FakeModelsServer(["b-model", "a-model"]) as api:
            hub = _start_hub(api.port)
            connector = FakeConnector(hub, project, "widget")
            try:
                assert _call(hub, "GET", "/components/widget/summary")[0] == 404
                status, body = _call(hub, "POST", "/components/widget/summary", b"{}")
                assert status == 200, body
                summary = json.loads(body)
                assert summary["summary"] == "OK" and summary["headline"] == "OK"
                assert summary["model"] == "a-model"  # first in sorted catalog
                assert summary["fingerprint"] == "fp-1"
                assert summary["dirty"] is False and summary["error"] == ""
                assert summary["generated_at"] > 0
                request = api.last_request
                assert request["model"] == "a-model" and not request.get("tools")
                system, user = request["messages"]
                assert (
                    system["role"] == "system"
                    and "### Capabilities" in system["content"]
                )
                assert "Widget renders charts." in user["content"]
                assert 'name = "widget"' in user["content"]
                assert "src/main.py" in user["content"]
                assert "do not send" not in user["content"]
                assert "read secret.txt" not in connector.jobs

                status, body = _call(
                    hub,
                    "POST",
                    "/components/widget/summary",
                    b'{"model":"chosen"}',
                )
                assert status == 200 and json.loads(body)["model"] == "chosen"
                assert api.last_request["model"] == "chosen"
                assert (
                    json.loads(_call(hub, "GET", "/components/widget/summary")[1])[
                        "model"
                    ]
                    == "chosen"
                )
            finally:
                connector.close()
                hub.stop()

    def test_summary_model_config_and_skills_are_not_applied(
        self, tmp_path: Path
    ) -> None:
        project = self._project(tmp_path)
        with FakeModelsServer(["a-model"]) as api:
            hub = _start_hub(api.port, extra="  summary-model: cfg-model\n")
            hub.skills.create({"name": "tone", "instructions": "Be terse."})
            connector = FakeConnector(hub, project, "widget")
            try:
                hub.summarize_component("widget", "client-key")
                assert api.last_request["model"] == "cfg-model"
                assert "Be terse." not in json.dumps(api.last_request)
            finally:
                connector.close()
                hub.stop()

    def test_dashboard_summary_model_overrides_config_and_persists(
        self, tmp_path: Path
    ) -> None:
        project = self._project(tmp_path)
        path = tmp_path / "history.sqlite"
        with FakeModelsServer(["a-model", "b-model"]) as api:
            hub = _start_hub(
                api.port, history_path=path, extra="  summary-model: cfg-model\n"
            )
            connector = FakeConnector(hub, project, "widget")
            try:
                status, body = _call(hub, "GET", "/summaries/settings")
                assert status == 200
                assert json.loads(body) == {
                    "model": None,
                    "config_model": "cfg-model",
                    "source": "config",
                }
                assert _call(hub, "GET", "/summaries/settings", key="bad")[0] == 401
                for bad in (b"{}", b'{"model": 3}', b'{"model": "a\\nb"}'):
                    assert _call(hub, "PUT", "/summaries/settings", bad)[0] == 400, bad
                status, body = _call(
                    hub, "PUT", "/summaries/settings", b'{"model": "b-model"}'
                )
                assert status == 200
                assert json.loads(body)["source"] == "dashboard"
                hub.summarize_component("widget", "client-key")
                assert api.last_request["model"] == "b-model"
                # A per-request model still wins.
                hub.summarize_component("widget", "client-key", "a-model")
                assert api.last_request["model"] == "a-model"
            finally:
                connector.close()
                hub.stop()

            hub = _start_hub(api.port, history_path=path)
            connector = FakeConnector(hub, project, "widget")
            try:
                assert hub.summary_settings()["model"] == "b-model"
                hub.summarize_component("widget", "client-key")
                assert api.last_request["model"] == "b-model"
                status, body = _call(
                    hub, "PUT", "/summaries/settings", b'{"model": null}'
                )
                assert json.loads(body) == {
                    "model": None,
                    "config_model": None,
                    "source": "catalog",
                }
                hub.summarize_component("widget", "client-key")
                assert api.last_request["model"] == "a-model"
            finally:
                connector.close()
                hub.stop()

    def test_failure_records_error_and_keeps_previous_summary(
        self, tmp_path: Path
    ) -> None:
        project = self._project(tmp_path)
        with FakeModelsServer(["a-model"]) as api:
            hub = _start_hub(api.port)
            connector = FakeConnector(hub, project, "widget")
            try:
                hub.summarize_component("widget", "client-key")
                hub.summaries.mark_dirty("widget")
                api.shutdown()
                api.server_close()
                assert _call(hub, "POST", "/components/widget/summary", b"{}")[0] == 502
                stored = hub.summaries.get("widget")
                assert stored is not None
                assert stored["summary"] == "OK" and stored["dirty"] is True
                assert "gateway" in stored["error"] and stored["error_at"]
            finally:
                connector.close()
                hub.stop()

    def test_fingerprint_change_marks_dirty_and_survives_disconnect(
        self, tmp_path: Path
    ) -> None:
        project = self._project(tmp_path)
        path = tmp_path / "history.sqlite"
        with FakeModelsServer(["a-model"]) as api:
            hub = _start_hub(api.port, history_path=path)
            connector = FakeConnector(hub, project, "widget")
            try:
                hub.summarize_component("widget", "client-key")
                time.sleep(0.3)  # Same fingerprint on polls: stays clean.
                assert hub.summaries.get("widget")["dirty"] is False
                connector.fingerprint = "fp-2"
                _call(hub, "POST", "/components/widget/exec", b'{"command":"true"}')
                hub.summaries.save("widget", "Fresh", "fp-1", "a-model")
                _wait_until(lambda: hub.summaries.get("widget")["dirty"])
                assert hub.summaries.get("widget")["dirty_reason"] == "content changed"
                assert hub.registry.get("widget").fingerprint == "fp-2"
                assert _call(hub, "DELETE", "/components/widget")[0] == 204
            finally:
                connector.close()
                hub.stop()
        hub = _start_hub(history_path=path)
        try:
            status, body = _call(hub, "GET", "/components/widget/summary")
            assert status == 200 and json.loads(body)["summary"] == "Fresh"
            assert [
                item["name"]
                for item in json.loads(_call(hub, "GET", "/summaries")[1])["summaries"]
            ] == ["widget"]
        finally:
            hub.stop()

    def test_default_hub_runs_no_summary_scheduler(self) -> None:
        hub = _start_hub()
        try:
            assert hub.summary_interval == 0
            assert not any(
                thread.name == "component-summaries" and thread.is_alive()
                for thread in threading.enumerate()
            )
        finally:
            hub.stop()

    @pytest.mark.parametrize("change", ["fingerprint", "job"])
    def test_changes_during_generation_keep_summary_dirty(
        self, tmp_path: Path, change: str
    ) -> None:
        project = self._project(tmp_path)
        with FakeModelsServer(["a-model"]) as api:
            hub = _start_hub(api.port)
            connector = FakeConnector(hub, project, "widget")
            try:
                for first in (True, False):  # Without and with a stored summary.
                    original = api.RequestHandlerClass.do_POST

                    def during_generation(handler: Any) -> None:
                        component = hub.registry.get("widget")
                        if change == "fingerprint":
                            hub.update_fingerprint(component, f"fp-during-{first}")
                        else:
                            hub.job_completed("widget", Job("exec", "", b"", 1))
                        original(handler)

                    api.RequestHandlerClass.do_POST = during_generation
                    try:
                        hub.summarize_component("widget", "client-key")
                    finally:
                        api.RequestHandlerClass.do_POST = original
                    stored = hub.summaries.get("widget")
                    assert stored["summary"] == "OK"
                    assert stored["dirty"] is True, (first, stored)
                    assert stored["dirty_reason"] in ("content changed", "exec job")
                    # Later polls with the same fingerprint keep it dirty, so the
                    # scheduler regenerates; the next clean run clears it.
                    component = hub.registry.get("widget")
                    hub.update_fingerprint(component, component.fingerprint)
                    assert hub.summaries.get("widget")["dirty"] is True
                    connector.fingerprint = component.fingerprint
                    hub.summarize_component("widget", "client-key")
                    stored = hub.summaries.get("widget")
                    assert stored["dirty"] is False, stored
                    assert stored["fingerprint"] == component.fingerprint
                    if first:
                        hub.summaries.mark_dirty("widget")
            finally:
                connector.close()
                hub.stop()

    def test_summary_without_fingerprint_adopts_first_reported_one(self) -> None:
        hub = ComponentHub(0, 1, ["client-key"])
        try:
            hub.summaries.save("legacy", "Old", "", "m")
            component = hub.registry.register("legacy", "/p", {"read"})
            hub.update_fingerprint(component, None)
            hub.update_fingerprint(component, "fp-a")
            assert hub.summaries.get("legacy")["dirty"] is False
            assert hub.summaries.get("legacy")["fingerprint"] == "fp-a"
            hub.update_fingerprint(component, "fp-b")
            assert hub.summaries.get("legacy")["dirty"] is True
        finally:
            hub.stop()

    def test_write_and_exec_jobs_mark_dirty(self, tmp_path: Path) -> None:
        project = self._project(tmp_path)
        with FakeModelsServer(["a-model"]) as api:
            hub = _start_hub(api.port)
            connector = FakeConnector(hub, project, "widget")
            try:
                hub.summarize_component("widget", "client-key")
                _call(hub, "GET", "/components/widget/files?path=README.md")
                assert hub.summaries.get("widget")["dirty"] is False
                status, _ = _call(
                    hub, "PUT", "/components/widget/files?path=new.txt", b"x"
                )
                assert status == 204 and (project / "new.txt").read_bytes() == b"x"
                stored = hub.summaries.get("widget")
                assert stored["dirty"] is True and stored["dirty_reason"] == "write job"
                hub.summarize_component("widget", "client-key")
                _call(hub, "POST", "/components/widget/exec", b'{"command":"ls"}')
                assert hub.summaries.get("widget")["dirty_reason"] == "exec job"
            finally:
                connector.close()
                hub.stop()

    def test_dirty_endpoint_auth(self, tmp_path: Path) -> None:
        project = self._project(tmp_path)
        with FakeModelsServer(["a-model"]) as api:
            hub = _start_hub(api.port)
            connector = FakeConnector(hub, project, "widget")
            try:
                url = "/components/widget/summary/dirty"
                assert _call(hub, "POST", url, b"{}", key=None)[0] == 401
                assert _call(hub, "POST", url, b"{}", key="wrong")[0] == 401
                status, body = _call(hub, "POST", url, b"{}")
                assert status == 200 and json.loads(body)["summarized"] is False
                hub.summarize_component("widget", "client-key")
                status, body = _call(
                    hub, "POST", url, b'{"reason":"deps bumped"}', key=connector.token
                )
                assert status == 200 and json.loads(body)["summarized"] is True
                stored = hub.summaries.get("widget")
                assert stored["dirty"] and stored["dirty_reason"] == "deps bumped"
                assert _call(hub, "POST", url, b'{"reason":3}')[0] == 400
                for method, path in (
                    ("GET", "/summaries"),
                    ("GET", "/components/widget/summary"),
                    ("POST", "/components/widget/summary"),
                ):
                    assert _call(hub, method, path, key=None)[0] == 401
                    assert _call(hub, method, path, key=connector.token)[0] == 401
                assert _call(hub, "GET", "/components/nope/summary")[0] == 404
                assert _call(hub, "POST", "/components/nope/summary", b"{}")[0] == 404
                assert (
                    _call(hub, "POST", "/components/widget/summary", b'{"model":1}')[0]
                    == 400
                )
            finally:
                connector.close()
                hub.stop()

    def test_read_permission_is_required(self, tmp_path: Path) -> None:
        hub = _start_hub()
        connector = FakeConnector(hub, tmp_path, "writer", allow="write")
        try:
            assert _call(hub, "POST", "/components/writer/summary", b"{}")[0] == 403
            assert hub.run_summary_tick() == []
            assert connector.jobs == []
        finally:
            connector.close()
            hub.stop()

    def test_components_list_includes_summary_fields(self, tmp_path: Path) -> None:
        project = self._project(tmp_path)
        hub = _start_hub()
        connector = FakeConnector(hub, project, "widget")
        try:
            listed = json.loads(_call(hub, "GET", "/components")[1])["components"][0]
            assert listed["summary"] == "" and listed["dirty"] is False
            assert listed["summarized_at"] is None and listed["fingerprint"] == "fp-1"
            hub.summaries.save(
                "widget",
                "Widget renders charts.\n\n### Capabilities\n" + "- x\n" * 400,
                "fp-1",
                "m",
            )
            hub.summaries.mark_dirty("widget", "test")
            listed = json.loads(_call(hub, "GET", "/components")[1])["components"][0]
            assert listed["headline"] == "Widget renders charts."
            assert listed["summary"].startswith("Widget renders charts. Capabilities x")
            assert len(listed["summary"]) <= 300
            assert listed["dirty"] is True and listed["summarized_at"] > 0
            assert listed["summary_model"] == "m" and listed["summary_error"] == ""
        finally:
            connector.close()
            hub.stop()

    def test_summary_tick_regenerates_dirty_and_backs_off_after_errors(
        self, tmp_path: Path
    ) -> None:
        project = self._project(tmp_path)
        with FakeModelsServer(["a-model"]) as api:
            hub = _start_hub(api.port, extra="  summary-interval: 0\n")
            connector = FakeConnector(hub, project, "widget")
            other = FakeConnector(hub, tmp_path, "other", allow="read")
            try:
                attempted = hub.run_summary_tick()
                assert attempted == [
                    {"name": "other", "status": "complete"},
                    {"name": "widget", "status": "complete"},
                ]
                assert hub.run_summary_tick() == []  # Nothing missing or dirty.
                hub.summaries.mark_dirty("widget")
                assert [item["name"] for item in hub.run_summary_tick()] == ["widget"]
                assert hub.summaries.get("widget")["dirty"] is False

                hub.summaries.mark_dirty("widget")
                api.shutdown()
                api.server_close()
                failed = hub.run_summary_tick()
                assert [(i["name"], i["status"]) for i in failed] == [
                    ("widget", "error")
                ]
                assert hub.run_summary_tick() == []  # Backoff after the failure.
                assert hub.summaries.get("widget")["summary"] == "OK"
                hub.summary_retry_seconds = 0
                assert [i["status"] for i in hub.run_summary_tick()] == ["error"]
            finally:
                connector.close()
                other.close()
                hub.stop()

    def test_scheduler_thread_runs_ticks_and_stops(self, tmp_path: Path) -> None:
        project = self._project(tmp_path)
        with FakeModelsServer(["a-model"]) as api:
            hub = _start_hub(api.port, extra="  summary-interval: 0.1\n")
            connector = FakeConnector(hub, project, "widget")
            try:
                _wait_until(lambda: hub.summaries.get("widget") is not None)
            finally:
                connector.close()
                hub.stop()
            assert not any(
                thread.name == "component-summaries" and thread.is_alive()
                for thread in threading.enumerate()
            )

    def test_context_building_failure_cleans_up_live_row(self) -> None:
        with FakeModelsServer(["m"], tool_calls=False) as api:
            hub = _start_hub(api.port)
            try:
                conversation = hub.history.create("Chat", "chat", "m")
                hub.history.append(conversation["id"], [("user", "Hi")])

                def broken(*_args: Any, **_kwargs: Any) -> Any:
                    raise RuntimeError("boom")

                hub.chat_context = broken  # type: ignore[method-assign]
                with pytest.raises(RuntimeError):
                    hub.complete_chat("client-key", conversation["id"])
                messages = hub.history.get(conversation["id"])["messages"]
                assert not [item for item in messages if item["role"] == "live"]
                statuses = [
                    json.loads(item["content"])
                    for item in messages
                    if item["role"] == "status"
                ]
                assert statuses[-1]["status"] == "error"
                assert api.requests == []
                samples = json.loads(_call(hub, "GET", "/metrics/chat")[1])
                assert "error" in json.dumps(samples)
            finally:
                hub.stop()

    def test_chat_system_message_includes_component_briefing(self) -> None:
        with FakeModelsServer(["test-model"], tool_calls=False) as api:
            hub = _start_hub(api.port)
            try:
                hub.registry.register("web", "/projects/web", {"read"})
                hub.registry.register("api", "/projects/api", {"read", "exec"})
                hub.summaries.save(
                    "web", "Web storefront in Django.\n\n" + "More. " * 300, "", "m"
                )
                briefing = hub.component_briefing()
                assert "- web [read]: Web storefront in Django." in briefing
                assert "- api [exec, read]: no summary yet" in briefing
                web_line = next(
                    line for line in briefing.splitlines() if "- web" in line
                )
                assert len(web_line) < 700
                conversation = hub.history.create("Chat", "chat", "test-model")
                hub.history.append(conversation["id"], [("user", "Hi")])
                hub.complete_chat("client-key", conversation["id"])
                system = api.last_request["messages"][0]
                assert system["role"] == "system"
                assert briefing in system["content"]
            finally:
                hub.stop()

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
    def test_unplugging_real_connector_stops_running_jobs(
        self, tmp_path: Path, sig: signal.Signals
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        hub = _start_hub()
        status, script = _call(hub, "GET", "/connect.sh")
        assert status == 200
        agent = subprocess.Popen(
            ["bash", "-c", script.decode(), "connect.sh"], cwd=project
        )
        pid_file = project / "pid"
        try:
            _wait_until(
                lambda: b'"proj"' in _call(hub, "GET", "/components")[1], timeout=20
            )
            command = json.dumps(
                {"command": f"echo $$ > {pid_file}; exec sleep 30", "timeout": 60}
            ).encode()
            threading.Thread(
                target=_call,
                args=(hub, "POST", "/components/proj/exec", command),
                daemon=True,
            ).start()
            _wait_until(
                lambda: pid_file.exists() and pid_file.read_text().strip(), timeout=20
            )
            pid = int(pid_file.read_text())
            os.kill(pid, 0)  # The job's command is running.
            agent.send_signal(sig)
            assert agent.wait(timeout=15) in (130, 143)

            def gone() -> bool:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return True
                # A zombie (exited, not yet reaped) counts as gone.
                try:
                    stat = Path(f"/proc/{pid}/stat").read_text()
                except OSError:
                    return True
                return stat.rsplit(")", 1)[1].split()[0] == "Z"

            _wait_until(gone, timeout=5)
            # Unplugging deregistered the component.
            _wait_until(
                lambda: b'"proj"' not in _call(hub, "GET", "/components")[1],
                timeout=5,
            )
        finally:
            agent.kill()
            hub.stop()

    def test_real_connector_sends_fingerprint(self, tmp_path: Path) -> None:
        project = self._project(tmp_path)
        hub = _start_hub()
        status, script = _call(hub, "GET", "/connect.sh")
        assert status == 200
        agent = subprocess.Popen(
            ["bash", "-c", script.decode(), "connect.sh", "--read-only"], cwd=project
        )
        try:
            _wait_until(
                lambda: any(
                    item["fingerprint"].startswith("fs:")
                    for item in json.loads(_call(hub, "GET", "/components")[1])[
                        "components"
                    ]
                ),
                timeout=20,
            )
            assert _call(hub, "DELETE", "/components/proj")[0] == 204
            assert agent.wait(timeout=40) == 1
        finally:
            agent.kill()
            hub.stop()


class TestMessageBoard:
    def test_store_crud_validation_and_listing(self) -> None:
        board = MessageBoard()
        try:
            assert board.channels() == [] and board.read("ops") == []
            first = board.post("ops", "agent:a", "# Hello", metadata={"k": 1})
            assert first["channel"] == "ops" and first["author"] == "agent:a"
            assert first["metadata"] == {"k": 1} and first["reply_to"] is None
            reply = board.post("ops", "user", "Hi back", reply_to=first["id"])
            assert reply["id"] > first["id"] and reply["reply_to"] == first["id"]
            other = board.post("research", "chat:abc", "notes")
            channels = board.channels()
            assert [item["name"] for item in channels] == ["research", "ops"]
            ops = channels[1]
            assert ops["post_count"] == 2 and ops["last_author"] == "user"
            assert ops["last_post_id"] == reply["id"] and ops["last_post_at"] > 0
            assert [p["id"] for p in board.read("ops")] == [first["id"], reply["id"]]
            assert [p["id"] for p in board.read("ops", first["id"])] == [reply["id"]]
            assert [p["id"] for p in board.read("ops", limit=1)] == [reply["id"]]
            assert board.read("ops", 0, 1)[0]["id"] == first["id"]
            for bad in (
                lambda: board.post("bad channel", "user", "x"),
                lambda: board.post("a" * 65, "user", "x"),
                lambda: board.post("ops", "bad author", "x"),
                lambda: board.post("ops", "a" * 81, "x"),
                lambda: board.post("ops", "user", "   "),
                lambda: board.post("ops", "user", 5),
                lambda: board.post("ops", "user", "x" * (16 * 1024 + 1)),
                lambda: board.post("ops", "user", "x", reply_to=other["id"]),
                lambda: board.post("ops", "user", "x", reply_to="1"),
                lambda: board.post("ops", "user", "x", metadata=[1]),
                lambda: board.post("ops", "user", "x", metadata={"v": "x" * 5000}),
                lambda: board.read("ops", after=-1),
                lambda: board.read("ops", limit=0),
            ):
                with pytest.raises(ComponentError) as error:
                    bad()
                assert error.value.status == 400
            board.delete_post("ops", first["id"])
            with pytest.raises(ComponentError) as error:
                board.delete_post("ops", first["id"])
            assert error.value.status == 404
            # Replies keep pointing at deleted parents; ids are never reused.
            assert board.read("ops")[0]["reply_to"] == first["id"]
            assert board.delete_channel("ops") == 1
            with pytest.raises(ComponentError):
                board.delete_channel("ops")
            assert board.post("ops", "user", "again")["id"] > other["id"]
        finally:
            board.close()

    def test_retention_prunes_oldest_posts_per_channel(self) -> None:
        board = MessageBoard(max_posts_per_channel=3)
        try:
            ids = [board.post("busy", "user", f"m{i}")["id"] for i in range(5)]
            board.post("quiet", "user", "keep me")
            assert [p["id"] for p in board.read("busy")] == ids[-3:]
            assert board.channels()[1]["post_count"] == 3
            assert len(board.read("quiet")) == 1
        finally:
            board.close()

    def test_persists_in_history_database(self, tmp_path: Path) -> None:
        path = str(tmp_path / "history.sqlite")
        board = MessageBoard(path)
        board.post("ops", "user", "durable")
        board.close()
        board = MessageBoard(path)
        try:
            assert board.read("ops")[0]["content"] == "durable"
        finally:
            board.close()

    def test_long_poll_wakes_on_post_and_times_out(self) -> None:
        board = MessageBoard()
        try:
            start = time.monotonic()
            assert board.wait_for_posts("ops", 0, 0.3) == []
            assert time.monotonic() - start >= 0.25
            existing = board.post("ops", "user", "old")
            timer = threading.Timer(0.2, lambda: board.post("ops", "agent:b", "fresh"))
            start = time.monotonic()
            timer.start()
            posts = board.wait_for_posts("ops", existing["id"], 10)
            elapsed = time.monotonic() - start
            timer.join()
            assert [p["content"] for p in posts] == ["fresh"]
            assert elapsed < 5
            # Posts to other channels do not satisfy the wait.
            threading.Timer(0.1, lambda: board.post("other", "user", "x")).start()
            assert board.wait_for_posts("ops", posts[-1]["id"], 0.5) == []
            # Without a cursor, existing posts return immediately.
            assert len(board.wait_for_posts("ops", None, 10)) == 2
        finally:
            board.close()

    def test_http_endpoints_and_auth(self) -> None:
        hub = _start_hub()
        try:
            content = b'{"content":"x"}'
            assert _call(hub, "GET", "/board", key=None)[0] == 401
            assert _call(hub, "GET", "/board/ops", key="wrong")[0] == 401
            assert _call(hub, "POST", "/board/ops", content, key=None)[0] == 401
            assert json.loads(_call(hub, "GET", "/board")[1]) == {"channels": []}
            status, body = _call(hub, "POST", "/board/ops", b'{"content":"Hello"}')
            assert status == 201
            first = json.loads(body)
            assert first["author"] == "user" and first["channel"] == "ops"
            payload = {
                "content": "Reply",
                "author": "agent:researcher",
                "reply_to": first["id"],
                "metadata": {"task": 7},
            }
            status, body = _call(
                hub, "POST", "/board/ops", json.dumps(payload).encode()
            )
            assert status == 201
            reply = json.loads(body)
            assert reply["author"] == "agent:researcher"
            assert reply["metadata"] == {"task": 7}
            for invalid in (
                b'{"content":""}',
                b'{"content":"x","author":"has space"}',
                b'{"content":"x","author":"' + b"a" * 65 + b'"}',
                b'{"content":"x","reply_to":99999}',
                b'{"content":"x","metadata":"str"}',
                b"[]",
            ):
                assert _call(hub, "POST", "/board/ops", invalid)[0] == 400, invalid
            assert _call(hub, "POST", "/board/bad%20name", content)[0] == 400
            listed = json.loads(_call(hub, "GET", "/board")[1])["channels"]
            assert listed[0]["name"] == "ops" and listed[0]["post_count"] == 2
            status, body = _call(hub, "GET", f"/board/ops?after={first['id']}")
            assert status == 200
            assert [p["id"] for p in json.loads(body)["posts"]] == [reply["id"]]
            assert _call(hub, "GET", "/board/ops?after=x")[0] == 400
            assert _call(hub, "GET", "/board/ops?wait=x")[0] == 400
            newest = json.loads(_call(hub, "GET", "/board/ops?limit=1")[1])["posts"]
            assert [p["id"] for p in newest] == [reply["id"]]

            # Long-poll over HTTP returns as soon as a post arrives.
            threading.Timer(
                0.3, lambda: hub.board.post("ops", "agent:late", "news")
            ).start()
            start = time.monotonic()
            status, body = _call(hub, "GET", f"/board/ops?after={reply['id']}&wait=20")
            assert status == 200 and time.monotonic() - start < 10
            assert [p["content"] for p in json.loads(body)["posts"]] == ["news"]
            start = time.monotonic()
            status, body = _call(hub, "GET", "/board/ops?after=99999&wait=0.3")
            assert json.loads(body)["posts"] == []
            assert time.monotonic() - start >= 0.25
            assert hub.board_wait_seconds(1000) == hub.poll_seconds

            # Component tokens: authorship is forced to component:<name>.
            component = hub.registry.register("api", "/projects/api", {"read"})
            token = component.token
            named = {"X-Component-Name": "api"}
            status, body = _call(
                hub,
                "POST",
                "/board/ops",
                b'{"content":"from component","author":"user"}',
                key=token,
                headers=named,
            )
            assert status == 201
            assert json.loads(body)["author"] == "component:api"
            assert _call(hub, "GET", "/board", key=token, headers=named)[0] == 200
            assert _call(hub, "GET", "/board/ops", key="bad", headers=named)[0] == 401
            nobody = {"X-Component-Name": "nobody"}
            assert _call(hub, "GET", "/board/ops", key="bad", headers=nobody)[0] == 401
            # Component tokens need the component name and cannot delete.
            assert _call(hub, "GET", "/board", key=token)[0] == 401
            assert (
                _call(hub, "DELETE", "/board/ops", key=token, headers=named)[0] == 401
            )
            hub.registry.remove("api")
            assert _call(hub, "GET", "/board", key=token, headers=named)[0] == 401

            post_path = f"/board/ops/{first['id']}"
            assert _call(hub, "DELETE", post_path, key=None)[0] == 401
            assert _call(hub, "DELETE", "/board/ops/abc")[0] == 400
            assert _call(hub, "DELETE", post_path)[0] == 204
            assert _call(hub, "DELETE", post_path)[0] == 404
            assert _call(hub, "DELETE", "/board/ops", key=None)[0] == 401
            assert _call(hub, "DELETE", "/board/ops")[0] == 204
            assert _call(hub, "DELETE", "/board/ops")[0] == 404
            assert json.loads(_call(hub, "GET", "/board")[1]) == {"channels": []}
        finally:
            hub.stop()

    def test_run_board_tool_for_each_tool(self) -> None:
        hub = ComponentHub(0, 1, ["client-key"])
        try:
            posted = json.loads(
                hub.run_board_tool(
                    "agent:planner",
                    "board_post",
                    {"channel": "plans", "content": "Step 1"},
                )
            )["posted"]
            assert posted["author"] == "agent:planner"
            arguments = {
                "channel": "plans",
                "content": "Done",
                "reply_to": posted["id"],
            }
            answer = json.loads(
                hub.run_board_tool("agent:worker", "board_post", json.dumps(arguments))
            )["posted"]
            assert answer["reply_to"] == posted["id"]
            listed = json.loads(hub.run_board_tool("agent:x", "board_list", None))
            assert listed["channels"][0]["name"] == "plans"
            assert listed["channels"][0]["last_author"] == "agent:worker"
            read = json.loads(
                hub.run_board_tool(
                    "agent:x", "board_read", {"channel": "plans", "after": posted["id"]}
                )
            )
            assert [p["content"] for p in read["posts"]] == ["Done"]
            for index in range(30):
                hub.board.post("plans", "user", f"bulk {index}")
            capped = json.loads(
                hub.run_board_tool(
                    "agent:x", "board_read", {"channel": "plans", "limit": 500}
                )
            )
            assert len(capped["posts"]) == 20
            assert capped["posts"][-1]["content"] == "bulk 29"
            for name, bad_arguments in (
                ("board_post", {"channel": "plans"}),
                ("board_read", {}),
                ("board_unknown", {}),
                ("board_post", "not json"),
                ("board_post", [1]),
            ):
                with pytest.raises(ComponentError) as error:
                    hub.run_board_tool("agent:x", name, bad_arguments)
                assert error.value.status == 400
            assert {tool["function"]["name"] for tool in hub.board_tools()} == {
                "board_post",
                "board_read",
                "board_list",
            }
        finally:
            hub.stop()

    def test_chat_model_board_post_creates_post_as_chat(self) -> None:
        with FakeModelsServer(["test-model"]) as api:
            hub = _start_hub(api.port)
            try:
                conversation = hub.history.create("Chat", "chat", "test-model")
                conversation_id = conversation["id"]
                hub.history.append(conversation_id, [("user", "Tell the team")])
                arguments = {"channel": "team", "content": "Starting **migration**"}
                api.replies = [
                    {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call-post",
                                "type": "function",
                                "function": {
                                    "name": "board_post",
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ],
                    },
                    {"content": "Posted."},
                ]
                status, body = _call(
                    hub, "POST", f"/history/{conversation_id}/chat", b"{}"
                )
                assert status == 200, body
                result = json.loads(body)
                assert result["messages"][-1]["content"] == "Posted."
                posts = hub.board.read("team")
                assert len(posts) == 1
                assert posts[0]["author"] == f"chat:{conversation_id}"
                assert posts[0]["content"] == "Starting **migration**"
                activity = [
                    json.loads(item["content"])
                    for item in result["messages"]
                    if item["role"] == "tool"
                ]
                assert [item["status"] for item in activity] == [
                    "running",
                    "complete",
                ]
                assert activity[-1]["name"] == "board_post"
                tool_message = api.requests[-1]["messages"][-1]
                assert tool_message["role"] == "tool"
                posted = json.loads(tool_message["content"])["posted"]
                assert posted["id"] == posts[0]["id"]
            finally:
                hub.stop()

    def test_dashboard_has_board_page(self) -> None:
        hub = _start_hub()
        try:
            page = _call(hub, "GET", "/", key=None)[1].decode()
            assert '<a href="#/board" data-page="board">Board</a>' in page
            assert page.count('id="board-page"') == 1
            assert page.count('id="board-form"') == 1
            assert "async function loadBoardChannels()" in page
            assert "async function pollBoard(" in page
            assert "new AbortController()" in page
        finally:
            hub.stop()


class GatedModelsServer(ThreadingHTTPServer):
    """Streams replies only after ``gate`` is set; can loop on a board tool call."""

    daemon_threads = True

    def __init__(self, tool_loop: bool = False) -> None:
        super().__init__(("127.0.0.1", 0), GatedModelsHandler)
        self.tool_loop = tool_loop
        self.gate = threading.Event()
        self.requests: list[dict[str, Any]] = []
        self.__thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self.server_address[1]

    def __enter__(self) -> "GatedModelsServer":
        self.__thread.start()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.gate.set()
        self.shutdown()
        self.server_close()


class GatedModelsHandler(BaseHTTPRequestHandler):
    server: GatedModelsServer

    def do_GET(self) -> None:
        content = json.dumps({"data": [{"id": "gated-model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(request)
        self.server.gate.wait(20)
        delta: dict[str, Any] = {"content": "done"}
        if self.server.tool_loop:
            delta = {
                "content": "",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"call-{len(self.server.requests)}",
                        "type": "function",
                        "function": {"name": "board_list", "arguments": "{}"},
                    }
                ],
            }
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunk = {"choices": [{"delta": delta}]}
        self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

    def log_message(self, *_args: object) -> None:
        pass


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _create_agent(hub: ComponentHub, **fields: Any) -> tuple[int, dict[str, Any]]:
    status, body = _call(hub, "POST", "/agents", json.dumps(fields).encode())
    return status, json.loads(body or b"{}")


def _wait_for_agent(
    hub: ComponentHub, run_id: str, statuses: set[str], timeout: float = 20
) -> dict[str, Any]:
    _wait_until(lambda: hub.agents.get(run_id)["status"] in statuses, timeout)
    return json.loads(_call(hub, "GET", f"/agents/{run_id}")[1])


class TestAgents:
    def test_config_parses_max_concurrent(self) -> None:
        base = 'access:\n  api-keys:\n    - "k"\ncomponents:\n  port: 0\n'
        hub = ComponentHub.from_config(base)
        assert hub is not None and hub.agent_runner.max_concurrent == 2
        hub = ComponentHub.from_config(base + "agents:\n  max-concurrent: 4\n")
        assert hub is not None and hub.agent_runner.max_concurrent == 4
        for bad in ("0", "true", "x", "100"):
            with pytest.raises(ValueError, match="max-concurrent"):
                ComponentHub.from_config(base + f"agents:\n  max-concurrent: {bad}\n")

    def test_agent_completes_with_result_and_board_posts(self, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        (project / "notes.txt").write_text("the answer is 42\n")
        with FakeModelsServer(["z-model", "a-model"]) as api:
            hub = _start_hub(api.port)
            connector = FakeConnector(hub, project, "widget", allow="read")
            try:
                api.replies = [
                    {
                        "content": "Reading notes.",
                        "tool_calls": [
                            _tool_call(
                                "c1",
                                "read_file",
                                {"component": "widget", "path": "notes.txt"},
                            ),
                            _tool_call(
                                "c2", "report_progress", {"message": "Read the notes"}
                            ),
                        ],
                    },
                    {"content": "## Report\nThe answer is **42**."},
                ]
                status, run = _create_agent(
                    hub, goal="Find the answer in notes.txt", components=["widget"]
                )
                assert status == 201, run
                assert run["model"] == "a-model"
                assert run["channel"] == f"agent-{run['id'][:8]}"
                assert (run["max_steps"], run["max_runtime_seconds"]) == (40, 3600)
                assert run["exec_components"] == []
                assert run["name"] == "Find the answer in notes.txt"
                run = _wait_for_agent(hub, run["id"], {"completed", "failed"})
                assert run["status"] == "completed", run["error"]
                assert run["result"] == "## Report\nThe answer is **42**."
                assert run["steps_used"] == 2
                assert run["started_at"] and run["finished_at"]
                assert "api_key" not in run and "client-key" not in json.dumps(run)
                messages = run["conversation"]["messages"]
                assert messages[0] == {**messages[0], "role": "user"}
                assert messages[-1]["content"] == run["result"]
                tool_results = [
                    json.loads(item["content"])
                    for item in messages
                    if item["role"] == "tool"
                    and json.loads(item["content"])["status"] != "running"
                ]
                assert [item["status"] for item in tool_results] == [
                    "complete",
                    "complete",
                ]
                assert "the answer is 42" in tool_results[0]["result"]
                posts = hub.board.read(run["channel"])
                assert [post["author"] for post in posts] == [f"agent:{run['id']}"] * 3
                assert "started" in posts[0]["content"]
                assert posts[1]["content"] == "Read the notes"
                assert "completed" in posts[2]["content"]
                assert "The answer is **42**." in posts[2]["content"]
                first = api.requests[0]
                system = first["messages"][0]["content"]
                assert "Find the answer in notes.txt" in system
                assert "cannot ask the user" in system
                assert "widget" in system
                names = {tool["function"]["name"] for tool in first["tools"]}
                assert "report_progress" in names and "component_exec" not in names
                assert {"read_file", "list_files", "board_post"} <= names
                # Agent transcripts are listed (tagged as agents) but read-only.
                listed = json.loads(_call(hub, "GET", "/history")[1])
                conversation_id = run["conversation_id"]
                entry = {item["id"]: item for item in listed["conversations"]}[
                    conversation_id
                ]
                assert entry["source"] == "agent"
                assert entry["agent_id"] == run["id"]
                assert (
                    _call(hub, "POST", f"/history/{conversation_id}/chat", b"{}")[0]
                    == 409
                )
                assert _call(hub, "DELETE", f"/history/{conversation_id}")[0] == 409
                agents = json.loads(_call(hub, "GET", "/agents")[1])["agents"]
                assert [item["id"] for item in agents] == [run["id"]]
                # Finished runs can be deleted together with their transcript.
                assert _call(hub, "DELETE", f"/agents/{run['id']}")[0] == 204
                assert _call(hub, "GET", f"/agents/{run['id']}")[0] == 404
                with pytest.raises(KeyError):
                    hub.history.get(conversation_id)
            finally:
                connector.close()
                hub.stop()

    def test_exec_and_components_outside_the_grant_are_refused(
        self, tmp_path: Path
    ) -> None:
        with FakeModelsServer(["m"]) as api:
            hub = _start_hub(api.port)
            widget = FakeConnector(hub, tmp_path, "widget")
            other = FakeConnector(hub, tmp_path, "other")
            try:
                api.replies = [
                    {
                        "content": "",
                        "tool_calls": [
                            _tool_call(
                                "c1",
                                "component_exec",
                                {"component": "widget", "command": "rm -rf /"},
                            ),
                            _tool_call(
                                "c2", "list_files", {"component": "other", "path": "."}
                            ),
                        ],
                    },
                    {"content": "Could not do it."},
                ]
                status, run = _create_agent(
                    hub, goal="Clean up", components=["widget"], max_steps=3
                )
                assert status == 201, run
                run = _wait_for_agent(hub, run["id"], {"completed", "failed"})
                assert run["status"] == "completed"
                results = [
                    json.loads(item["content"])
                    for item in run["conversation"]["messages"]
                    if item["role"] == "tool"
                    and json.loads(item["content"])["status"] != "running"
                ]
                assert [item["status"] for item in results] == ["error", "error"]
                assert "component_exec is not permitted" in results[0]["result"]
                assert "not permitted for this agent run" in results[1]["result"]
                assert widget.jobs == [] and other.jobs == []
                tool_messages = [
                    item
                    for item in api.requests[-1]["messages"]
                    if item["role"] == "tool"
                ]
                assert all("not permitted" in item["content"] for item in tool_messages)
                names = {tool["function"]["name"] for tool in api.requests[0]["tools"]}
                assert "component_exec" not in names
                system = api.requests[0]["messages"][0]["content"]
                assert '"other"' not in system
                assert "You may not run shell commands" in system
            finally:
                widget.close()
                other.close()
                hub.stop()

    def test_exec_is_allowed_for_granted_components(self, tmp_path: Path) -> None:
        with FakeModelsServer(["m"]) as api:
            hub = _start_hub(api.port)
            widget = FakeConnector(hub, tmp_path, "widget")
            try:
                api.replies = [
                    {
                        "content": "",
                        "tool_calls": [
                            _tool_call(
                                "c1",
                                "component_exec",
                                {"component": "widget", "command": "make test"},
                            )
                        ],
                    },
                    {"content": "Tests ran."},
                ]
                status, run = _create_agent(
                    hub,
                    goal="Run the tests",
                    components=["widget"],
                    exec_components=["widget"],
                )
                assert status == 201, run
                run = _wait_for_agent(hub, run["id"], {"completed", "failed"})
                assert run["status"] == "completed", run["error"]
                assert widget.jobs == ["exec "]
                names = {tool["function"]["name"] for tool in api.requests[0]["tools"]}
                assert "component_exec" in names
            finally:
                widget.close()
                hub.stop()

    def test_step_budget_exceeded_fails_the_run(self) -> None:
        with GatedModelsServer(tool_loop=True) as api:
            api.gate.set()
            hub = _start_hub(api.port)
            try:
                status, run = _create_agent(hub, goal="Loop forever", max_steps=2)
                assert status == 201, run
                run = _wait_for_agent(hub, run["id"], {"completed", "failed"})
                assert run["status"] == "failed"
                assert "step budget exceeded" in run["error"]
                assert run["steps_used"] == 2
                assert len(api.requests) == 2
                posts = hub.board.read(run["channel"])
                assert "step budget exceeded" in posts[-1]["content"]
                errors = [
                    json.loads(item["content"])
                    for item in run["conversation"]["messages"]
                    if item["role"] == "status"
                    and json.loads(item["content"])["status"] == "error"
                ]
                assert "step budget exceeded" in errors[-1]["message"]
            finally:
                hub.stop()

    def test_runtime_budget_exceeded_fails_the_run(self) -> None:
        with GatedModelsServer(tool_loop=True) as api:
            hub = _start_hub(api.port)
            try:
                status, run = _create_agent(
                    hub, goal="Slow", max_steps=50, max_runtime_seconds=1
                )
                assert status == 201, run
                _wait_until(lambda: len(api.requests) == 1)
                time.sleep(1.1)
                api.gate.set()
                run = _wait_for_agent(hub, run["id"], {"completed", "failed"})
                assert run["status"] == "failed"
                assert "runtime budget exceeded" in run["error"]
                assert len(api.requests) == 1
            finally:
                hub.stop()

    def test_stop_interrupts_a_running_agent(self) -> None:
        with GatedModelsServer(tool_loop=True) as api:
            hub = _start_hub(api.port)
            try:
                status, run = _create_agent(hub, goal="Keep going", max_steps=50)
                assert status == 201, run
                _wait_until(lambda: len(api.requests) == 1)
                assert hub.agents.get(run["id"])["status"] == "running"
                assert _call(hub, "DELETE", f"/agents/{run['id']}")[0] == 409
                status, body = _call(hub, "POST", f"/agents/{run['id']}/stop")
                assert status == 200, body
                assert json.loads(body)["stop_requested"] is True
                api.gate.set()
                run = _wait_for_agent(hub, run["id"], {"stopped", "failed"})
                assert run["status"] == "stopped"
                assert run["error"] == "stopped by user"
                # Stopped before the tool batch: no further model calls.
                assert len(api.requests) == 1
                assert "Run stopped" in hub.board.read(run["channel"])[-1]["content"]
                assert _call(hub, "POST", f"/agents/{run['id']}/stop")[0] == 409
                assert _call(hub, "POST", "/agents/missing/stop")[0] == 404
            finally:
                hub.stop()

    def test_concurrency_limit_queues_runs(self) -> None:
        with GatedModelsServer() as api:
            hub = _start_hub(api.port, extra="agents:\n  max-concurrent: 1\n")
            try:
                first = _create_agent(hub, goal="First")[1]
                second = _create_agent(hub, goal="Second")[1]
                third = _create_agent(hub, goal="Third")[1]
                _wait_until(lambda: len(api.requests) == 1)
                time.sleep(0.3)
                assert hub.agents.get(first["id"])["status"] == "running"
                assert hub.agents.get(second["id"])["status"] == "queued"
                assert len(api.requests) == 1
                # Stopping a queued run takes effect immediately.
                stopped = json.loads(
                    _call(hub, "POST", f"/agents/{third['id']}/stop")[1]
                )
                assert stopped["status"] == "stopped"
                api.gate.set()
                done = _wait_for_agent(hub, second["id"], {"completed", "failed"})
                assert done["status"] == "completed"
                first_run = hub.agents.get(first["id"])
                assert first_run["status"] == "completed"
                assert done["started_at"] >= first_run["finished_at"]
                assert hub.agents.get(third["id"])["started_at"] is None
                assert len(api.requests) == 2
                listed = json.loads(_call(hub, "GET", "/agents")[1])["agents"]
                assert [item["id"] for item in listed] == [
                    third["id"],
                    second["id"],
                    first["id"],
                ]
            finally:
                hub.stop()

    def test_restart_marks_running_and_queued_runs_failed(self, tmp_path: Path) -> None:
        database = tmp_path / "history.db"
        hub = _start_hub(history_path=database)
        try:
            base = {
                "name": "n",
                "goal": "g",
                "model": "m",
                "components": [],
                "exec_components": [],
                "max_steps": 5,
                "max_runtime_seconds": 60,
            }
            for run_id, run_status in (
                ("r1", "running"),
                ("r2", "queued"),
                ("r3", "completed"),
            ):
                hub.agents.create(
                    {**base, "id": run_id, "status": run_status, "channel": run_id}
                )
        finally:
            hub.stop()
        hub = _start_hub(history_path=database)
        try:
            runs = {run["id"]: run for run in hub.list_agents()}
            assert runs["r1"]["status"] == runs["r2"]["status"] == "failed"
            assert runs["r1"]["error"] == "interrupted by hub restart"
            assert runs["r2"]["error"] == "interrupted by hub restart"
            assert runs["r3"]["status"] == "completed"
            assert "interrupted by hub restart" in hub.board.read("r1")[-1]["content"]
            assert hub.board.read("r3") == []
        finally:
            hub.stop()

    def test_validation_and_auth(self, tmp_path: Path) -> None:
        with FakeModelsServer(["m"]) as api:
            hub = _start_hub(api.port)
            widget = FakeConnector(hub, tmp_path, "widget")
            reader = FakeConnector(hub, tmp_path, "reader", allow="read")
            writer = FakeConnector(hub, tmp_path, "writer", allow="write")
            try:
                assert _call(hub, "GET", "/agents", key=None)[0] == 401
                assert _call(hub, "GET", "/agents", key="wrong")[0] == 401
                assert (
                    _call(hub, "POST", "/agents", b'{"goal":"x"}', key=None)[0] == 401
                )
                assert _call(hub, "GET", "/agents/abc")[0] == 404
                cases = [
                    ({}, "goal is required"),
                    ({"goal": "   "}, "goal is required"),
                    ({"goal": "x" * 9000}, "at most 8192 bytes"),
                    (
                        {
                            "goal": "x",
                            "components": ["widget"],
                            "exec_components": ["reader"],
                        },
                        "subset of components",
                    ),
                    ({"goal": "x", "components": ["ghost"]}, "ghost is not connected"),
                    (
                        {
                            "goal": "x",
                            "components": ["reader"],
                            "exec_components": ["reader"],
                        },
                        "reader does not allow exec",
                    ),
                    ({"goal": "x", "components": ["writer"]}, "neither read nor exec"),
                    ({"goal": "x", "components": "widget"}, "list of component names"),
                    ({"goal": "x", "max_steps": 201}, "max_steps"),
                    ({"goal": "x", "max_steps": 0}, "max_steps"),
                    (
                        {"goal": "x", "max_runtime_seconds": 86401},
                        "max_runtime_seconds",
                    ),
                    ({"goal": "x", "channel": "bad channel"}, "channel"),
                ]
                for request, expected in cases:
                    status, body = _create_agent(hub, **request)
                    assert status == 400, (request, body)
                    assert expected in body["error"], (request, body)
                assert hub.list_agents() == []
                status, run = _create_agent(
                    hub,
                    name="Custom",
                    goal="ok",
                    model="chosen",
                    components=["widget", "reader"],
                    exec_components=["widget"],
                    channel="ops",
                    max_steps=200,
                    max_runtime_seconds=86400,
                )
                assert status == 201, run
                assert (run["name"], run["model"], run["channel"]) == (
                    "Custom",
                    "chosen",
                    "ops",
                )
                assert run["components"] == ["widget", "reader"]
                assert run["exec_components"] == ["widget"]
                _wait_for_agent(hub, run["id"], {"completed", "failed"})
            finally:
                widget.close()
                reader.close()
                writer.close()
                hub.stop()

    def test_dashboard_has_agents_page(self) -> None:
        hub = _start_hub()
        try:
            page = _call(hub, "GET", "/", key=None)[1].decode()
            assert '<a href="#/agents" data-page="agents">Agents</a>' in page
            assert page.count('id="agents-page"') == 1
            assert page.count('id="agent-form"') == 1
            assert page.count('id="agent-exec-warning"') == 1
            assert "async function loadAgents()" in page
            assert "async function showAgent(" in page
            assert "createTranscript(" in page
        finally:
            hub.stop()


def test_sse_events_handles_events_split_across_reads() -> None:
    from llm_motherboard.hub import _sse_events

    stream = (
        b': keep-alive\n\ndata: {"a": 1}\n\ndata: {"b": "x\\ny"}\n\n'
        b'data: [DONE]\n\ndata: {"ignored": true}\n\n'
    )
    for size in (1, 2, 7, len(stream)):
        chunks = [stream[i : i + size] for i in range(0, len(stream), size)]
        reader = io.BytesIO(b"".join(chunks))
        reader.read1 = lambda _n, r=reader, s=size: r.read(s)  # type: ignore[method-assign]
        assert list(_sse_events(reader)) == [{"a": 1}, {"b": "x\ny"}]
    # A final event without a trailing newline is still delivered.
    assert list(_sse_events(io.BytesIO(b'data: {"c": 3}'))) == [{"c": 3}]
    with pytest.raises(ComponentError):
        list(_sse_events(io.BytesIO(b"data: {not json}\n\n")))
