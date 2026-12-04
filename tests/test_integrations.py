import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from llm_motherboard.components import ComponentError
from llm_motherboard.integrations import (
    HttpComponent,
    IntegrationStore,
    McpComponent,
    compact_schema,
    describe_mcp_tools,
)
from test_hub import (
    FakeConnector,
    FakeModelsServer,
    _call,
    _create_agent,
    _start_hub,
    _tool_call,
    _wait_for_agent,
)

SECRET = "Bearer super-secret-token"


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, handler: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(("127.0.0.1", 0), handler)
        self.requests: list[dict[str, Any]] = []
        self.__thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def __enter__(self) -> "_Server":
        self.__thread.start()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.shutdown()
        self.server_close()


class FakeApiHandler(BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.1"

    def __handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        self.server.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "headers": dict(self.headers.items()),
                "body": body,
            }
        )
        if self.path.startswith("/api/missing"):
            status, payload = 404, {"error": "missing"}
        elif self.path.startswith("/api/echo-secret"):
            status, payload = 200, {"auth": self.headers.get("Authorization")}
        elif self.path.startswith("/api/echo-token"):
            auth = self.headers.get("Authorization") or ""
            token = auth.split(" ", 1)[-1]
            status, payload = 401, {"error": f"invalid token {token}"}
        else:
            status, payload = 200, {"method": self.command, "path": self.path}
        content = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Internal", "hidden")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = __handle

    def log_message(self, *_args: object) -> None:
        pass


MCP_TOOLS = [
    {
        "name": "add",
        "description": "Add two numbers.\nMore detail.",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    },
    {
        "name": "picture",
        "description": "Returns an image",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class FakeMcpHandler(BaseHTTPRequestHandler):
    """Streamable HTTP MCP server; ``server.sse`` selects the reply format."""

    server: Any
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server = self.server
        server.requests.append({"message": message, "headers": self.headers})
        method = message.get("method")
        time.sleep(getattr(server, "delay", 0))
        if self.headers.get("Authorization") != SECRET:
            self.__send(401, None)
            return
        if method != "initialize":
            # Every request after initialize must echo the session id and version.
            if self.headers.get("Mcp-Session-Id") != server.session_id:
                self.__send(400, None)
                return
            if self.headers.get("MCP-Protocol-Version") != "2025-06-18":
                self.__send(400, None)
                return
        if "id" not in message:
            self.__send(202, None)
            return
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-mcp", "version": "1"},
            }
        elif method == "tools/list" and getattr(server, "tools", None):
            result = {"tools": server.tools}
        elif method == "tools/list":
            cursor = (message.get("params") or {}).get("cursor")
            if cursor is None:
                result = {"tools": MCP_TOOLS[:1], "nextCursor": "page-2"}
            else:
                assert cursor == "page-2"
                result = {"tools": MCP_TOOLS[1:]}
        elif method == "tools/call":
            params = message["params"]
            if params["name"] == "add":
                args = params["arguments"]
                result = {
                    "content": [{"type": "text", "text": str(args["a"] + args["b"])}]
                }
            else:
                result = {
                    "content": [
                        {"type": "image", "data": "AAAA", "mimeType": "image/png"},
                        {
                            "type": "resource",
                            "resource": {"uri": "file:///x.txt", "text": "x"},
                        },
                    ],
                    "isError": True,
                }
        else:
            self.__send(200, {"jsonrpc": "2.0", "id": message["id"], "error": {}})
            return
        reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        headers = (
            {"Mcp-Session-Id": server.session_id} if method == "initialize" else {}
        )
        self.__send(200, reply, headers)

    def __send(
        self,
        status: int,
        reply: dict[str, Any] | None,
        headers: dict[str, str] | None = None,
    ) -> None:
        if reply is not None and self.server.sse:
            # A progress notification precedes the response on the stream.
            note = {"jsonrpc": "2.0", "method": "notifications/progress"}
            content = (
                f": comment\n\nevent: message\ndata: {json.dumps(note)}\n\n"
                f"data: {json.dumps(reply)}\n\n"
            ).encode()
            content_type = "text/event-stream"
        else:
            content = json.dumps(reply).encode() if reply is not None else b""
            content_type = "application/json"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args: object) -> None:
        pass


def _mcp_server(sse: bool) -> _Server:
    server = _Server(FakeMcpHandler)
    server.sse = sse  # type: ignore[attr-defined]
    server.session_id = "session-abc"  # type: ignore[attr-defined]
    return server


class _GarbageServer:
    """Accepts connections and answers with a malformed HTTP status line."""

    def __init__(self) -> None:
        self.__socket = socket.socket()
        self.__socket.bind(("127.0.0.1", 0))
        self.__socket.listen(16)
        self.url = f"http://127.0.0.1:{self.__socket.getsockname()[1]}"
        threading.Thread(target=self.__serve, daemon=True).start()

    def __serve(self) -> None:
        while True:
            try:
                connection, _ = self.__socket.accept()
            except OSError:
                return
            with connection:
                connection.settimeout(2)
                try:
                    connection.recv(65536)
                    connection.sendall(b"NOT-HTTP garbage\r\n\r\n")
                except OSError:
                    pass

    def close(self) -> None:
        self.__socket.close()


def _post(hub: Any, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
    status, body = _call(hub, "POST", path, json.dumps(payload).encode())
    return status, json.loads(body or b"{}")


def _put(hub: Any, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
    status, body = _call(hub, "PUT", path, json.dumps(payload).encode())
    return status, json.loads(body or b"{}")


def _http_config(url: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": "api",
        "type": "http",
        "base_url": f"{url}/api/",
        "headers": {"Authorization": SECRET},
        "description": "Fake REST API",
        **extra,
    }


def _tool_results(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        json.loads(item["content"])
        for item in messages
        if item["role"] == "tool" and json.loads(item["content"])["status"] != "running"
    ]


class TestIntegrationStore:
    def test_crud_masking_and_keep_existing(self, tmp_path: Path) -> None:
        with _Server(FakeApiHandler) as api:
            hub = _start_hub(history_path=tmp_path / "h.db")
            try:
                assert _call(hub, "GET", "/integrations/components", key=None)[0] == 401
                status, created = _post(
                    hub, "/integrations/components", _http_config(api.url)
                )
                assert status == 201, created
                assert created["headers"] == {"Authorization": "***"}
                assert created["allow_methods"] == ["GET"]
                assert created["allow"] == ["http"] and created["timeout"] == 30
                assert SECRET not in json.dumps(created)
                listed = json.loads(_call(hub, "GET", "/integrations/components")[1])
                assert [item["name"] for item in listed["components"]] == ["api"]
                assert SECRET not in json.dumps(listed)
                # "***" keeps the stored secret; other headers may be added.
                status, updated = _put(
                    hub,
                    "/integrations/components/api",
                    {
                        "headers": {"Authorization": "***", "X-Extra": "1"},
                        "allow_methods": ["get", "POST"],
                        "description": "Changed",
                    },
                )
                assert status == 200, updated
                assert updated["allow_methods"] == ["GET", "POST"]
                stored = hub.integrations.get("api")
                assert stored["headers"] == {"Authorization": SECRET, "X-Extra": "1"}
                assert stored["description"] == "Changed"
                # Omitting headers keeps them all; replacing drops the rest.
                _put(hub, "/integrations/components/api", {"timeout": 5})
                assert hub.integrations.get("api")["headers"]["Authorization"]
                _put(hub, "/integrations/components/api", {"headers": {"X-A": "b"}})
                assert hub.integrations.get("api")["headers"] == {"X-A": "b"}
                status, error = _put(
                    hub,
                    "/integrations/components/api",
                    {"headers": {"Authorization": "***"}},
                )
                assert status == 400 and "no stored value" in error["error"]
                assert (
                    _put(hub, "/integrations/components/api", {"name": "x"})[0] == 400
                )
                assert (
                    _put(hub, "/integrations/components/api", {"type": "mcp"})[0] == 400
                )
                assert (
                    _post(hub, "/integrations/components", _http_config(api.url))[0]
                    == 409
                )
            finally:
                hub.stop()
            # Persisted in the shared database.
            hub = _start_hub(history_path=tmp_path / "h.db")
            try:
                assert hub.integrations.get("api")["headers"] == {"X-A": "b"}
                assert _call(hub, "DELETE", "/integrations/components/api")[0] == 204
                assert _call(hub, "DELETE", "/integrations/components/api")[0] == 404
                assert _call(hub, "GET", "/integrations/components/api")[0] == 404
            finally:
                hub.stop()

    @pytest.mark.parametrize(
        "change, message",
        [
            ({"name": "bad name"}, "name"),
            ({"type": "ftp"}, "type"),
            ({"base_url": "ftp://x/"}, "http or https"),
            ({"base_url": "file:///etc/passwd"}, "http or https"),
            ({"base_url": "http://u:p@h/"}, "credentials"),
            ({"base_url": "http://h/?q=1"}, "query"),
            ({"allow_methods": ["TRACE"]}, "allow_methods"),
            ({"allow_methods": []}, "allow_methods"),
            ({"timeout": 0}, "timeout"),
            ({"headers": {"Host": "x"}}, "cannot be configured"),
            ({"headers": {"X": "a\nb"}}, "single-line"),
            ({"headers": {"bad header": "x"}}, "invalid header"),
            ({"headers": {"X": "***"}}, "no stored value"),
        ],
    )
    def test_validation(self, change: dict[str, Any], message: str) -> None:
        store = IntegrationStore()
        try:
            with pytest.raises(ComponentError, match=message) as error:
                store.create(_http_config("http://127.0.0.1:1") | change)
            assert error.value.status == 400
            with pytest.raises(ComponentError, match="url"):
                store.create({"name": "m", "type": "mcp", "base_url": "http://h/"})
            store.create({"name": "m", "type": "mcp", "url": "http://h/mcp?x=1"})
        finally:
            store.close()

    def test_origin_change_drops_secret_headers(self) -> None:
        store = IntegrationStore()
        try:
            store.create(_http_config("http://127.0.0.1:8000"))
            # A same-origin path change keeps the stored secret (also via "***").
            store.update("api", {"base_url": "http://127.0.0.1:8000/v2/"})
            assert store.get("api")["headers"] == {"Authorization": SECRET}
            store.update(
                "api",
                {
                    "base_url": "HTTP://127.0.0.1:8000/v3/",
                    "headers": {"Authorization": "***"},
                },
            )
            assert store.get("api")["headers"] == {"Authorization": SECRET}
            # Moving to another origin: "***" is rejected and nothing is kept.
            for url in (
                "http://attacker.example:8000/",
                "https://127.0.0.1:8000/",
                "http://127.0.0.1:9000/",
            ):
                with pytest.raises(ComponentError, match="re-enter secret") as error:
                    store.update(
                        "api",
                        {"base_url": url, "headers": {"Authorization": "***"}},
                    )
                assert error.value.status == 400
            store.update("api", {"base_url": "http://attacker.example:8000/"})
            assert store.get("api")["headers"] == {}
            # New values entered with the move are stored.
            store.update(
                "api",
                {"base_url": "http://other.example/", "headers": {"X-Key": "new"}},
            )
            assert store.get("api")["headers"] == {"X-Key": "new"}
            # Default ports are normalized: http://h == http://h:80.
            store.update("api", {"headers": {"X-Key": "kept-secret"}})
            store.update("api", {"base_url": "http://other.example:80/x/"})
            assert store.get("api")["headers"] == {"X-Key": "kept-secret"}
            # MCP components use "url".
            store.create(
                {
                    "name": "m",
                    "type": "mcp",
                    "url": "https://mcp.example/mcp",
                    "headers": {"Authorization": SECRET},
                }
            )
            store.update("m", {"url": "https://mcp.example:443/other"})
            assert store.get("m")["headers"] == {"Authorization": SECRET}
            with pytest.raises(ComponentError, match="re-enter secret"):
                store.update(
                    "m",
                    {
                        "url": "https://evil.example/mcp",
                        "headers": {"Authorization": "***"},
                    },
                )
            store.update("m", {"url": "https://evil.example/mcp"})
            assert store.get("m")["headers"] == {}
        finally:
            store.close()

    def test_names_collide_with_shell_components_both_ways(
        self, tmp_path: Path
    ) -> None:
        hub = _start_hub()
        connector = FakeConnector(hub, tmp_path, "widget", allow="read")
        try:
            status, error = _post(
                hub,
                "/integrations/components",
                _http_config("http://127.0.0.1:1", name="widget"),
            )
            assert status == 409 and "shell component" in error["error"]
            assert (
                _post(
                    hub,
                    "/integrations/components",
                    {"name": "tools", "type": "mcp", "url": "http://127.0.0.1:1/mcp"},
                )[0]
                == 201
            )
            status, body = _call(
                hub,
                "POST",
                "/components",
                b"",
                headers={
                    "X-Component-Name": "tools",
                    "X-Component-Root": str(tmp_path),
                    "X-Component-Allow": "read",
                },
            )
            assert status == 409 and b"integration" in body
        finally:
            connector.close()
            hub.stop()

    def test_components_list_is_unified_with_type(self, tmp_path: Path) -> None:
        hub = _start_hub()
        connector = FakeConnector(hub, tmp_path, "widget", allow="read")
        try:
            _post(hub, "/integrations/components", _http_config("http://h"))
            _post(
                hub,
                "/integrations/components",
                {"name": "tools", "type": "mcp", "url": "http://h/mcp"},
            )
            listed = json.loads(_call(hub, "GET", "/components")[1])["components"]
            by_name = {item["name"]: item for item in listed}
            assert by_name["widget"]["type"] == "shell"
            assert by_name["widget"]["root"] == str(tmp_path)
            assert by_name["widget"]["fingerprint"] == "fp-1"
            assert {"summary", "dirty", "allow", "last_seen"} <= set(by_name["widget"])
            assert by_name["api"]["type"] == "http"
            assert by_name["api"]["allow"] == ["http"]
            assert by_name["api"]["summary"] == "Fake REST API"
            assert by_name["api"]["root"] == "http://h/api/"
            assert by_name["tools"]["type"] == "mcp"
            assert by_name["tools"]["allow"] == ["mcp"]
            assert SECRET not in json.dumps(listed)
            # Integration components are never summarized.
            assert [item["name"] for item in hub.run_summary_tick()] == ["widget"]
            assert _post(hub, "/components/api/summary", {})[0] == 400
        finally:
            connector.close()
            hub.stop()


class TestHttpComponent:
    @pytest.mark.parametrize(
        "path",
        [
            "http://evil.com/x",
            "https://127.0.0.1/api/x",
            "//evil.com/x",
            "../secret",
            "a/../../secret",
            "%2e%2e/secret",
            "javascript:alert(1)",
            "a\\..\\b",
            "x#frag",
        ],
    )
    def test_path_containment(self, path: str) -> None:
        component = HttpComponent(
            {
                "name": "api",
                "type": "http",
                "base_url": "http://127.0.0.1:1/api/v1",
                "headers": {},
                "allow_methods": ["GET"],
                "timeout": 5,
            }
        )
        with pytest.raises(ComponentError) as error:
            component.resolve(path)
        assert error.value.status == 400

    def test_resolve_joins_under_base(self) -> None:
        component = HttpComponent(
            {
                "name": "api",
                "type": "http",
                "base_url": "http://127.0.0.1:1/api/v1",
                "headers": {},
                "allow_methods": ["GET"],
                "timeout": 5,
            }
        )
        base = "http://127.0.0.1:1/api/v1/"
        assert component.resolve("users/1") == base + "users/1"
        assert component.resolve("/users") == base + "users"
        assert component.resolve("") == base
        assert component.resolve("./a:b") == base + "a:b"
        assert component.resolve("s?q=1", {"x": "a b"}) == base + "s?q=1&x=a+b"

    def test_requests_inject_headers_and_enforce_methods(self) -> None:
        with _Server(FakeApiHandler) as api:
            hub = _start_hub()
            try:
                _post(
                    hub,
                    "/integrations/components",
                    _http_config(api.url, allow_methods=["GET", "POST"]),
                )
                status, result = _post(hub, "/integrations/components/api/test", {})
                assert (status, result["ok"], result["status"]) == (200, True, 200)
                assert api.requests[-1]["headers"]["Authorization"] == SECRET
                _put(
                    hub,
                    "/integrations/components/api",
                    {"base_url": f"{api.url}/api/missing/"},
                )
                result = _post(hub, "/integrations/components/api/test", {})[1]
                assert result["ok"] is False and "404" in result["error"]
                assert _post(hub, "/integrations/components/x/test", {})[0] == 404
            finally:
                hub.stop()

    def test_redacts_credential_parts_and_tokens(self) -> None:
        config = {
            "name": "api",
            "type": "http",
            "base_url": "http://127.0.0.1:1/",
            "headers": {
                "Authorization": "Bearer SECRETTOKEN123",
                "X-Key": "id=abcdef123;sig=zyxwvu987",
                "X-Short": "abc",
            },
            "allow_methods": ["GET"],
            "timeout": 5,
        }
        component = HttpComponent(config)
        redacted = component.redact(
            "invalid token SECRETTOKEN123; got Bearer SECRETTOKEN123, "
            "id abcdef123 sig zyxwvu987 abc"
        )
        assert "SECRETTOKEN123" not in redacted
        assert "abcdef123" not in redacted and "zyxwvu987" not in redacted
        # Full values are masked first; short values are not treated as secrets.
        assert redacted == "invalid token ***; got ***, id *** sig *** abc"
        assert component.redact("Bearer is fine") == "Bearer is fine"
        with _Server(FakeApiHandler) as api:
            component = HttpComponent({**config, "base_url": f"{api.url}/api/"})
            result = json.loads(component.request("GET", "echo-token"))
            assert result["status"] == 401
            assert json.loads(result["body"]) == {"error": "invalid token ***"}

    def test_malformed_http_responses_are_component_errors(self) -> None:
        garbage = _GarbageServer()
        try:
            component = HttpComponent(
                {
                    "name": "api",
                    "type": "http",
                    "base_url": f"{garbage.url}/api/",
                    "headers": {},
                    "allow_methods": ["GET"],
                    "timeout": 5,
                }
            )
            with pytest.raises(ComponentError) as error:
                component.request("GET", "x")
            assert error.value.status == 502
            assert "BadStatusLine" in str(error.value)
            result = component.test()
            assert result["ok"] is False and "BadStatusLine" in result["error"]
            mcp = McpComponent(
                {
                    "name": "tools",
                    "type": "mcp",
                    "url": f"{garbage.url}/mcp",
                    "headers": {},
                    "timeout": 5,
                }
            )
            with pytest.raises(ComponentError) as error:
                mcp.tools()
            assert error.value.status == 502
            assert mcp.test()["ok"] is False
        finally:
            garbage.close()

    def test_chat_survives_malformed_http_response(self) -> None:
        garbage = _GarbageServer()
        with FakeModelsServer(["m"]) as models:
            hub = _start_hub(models.port)
            try:
                _post(hub, "/integrations/components", _http_config(garbage.url))
                conversation = hub.history.create("Chat", "chat", "m")
                hub.history.append(conversation["id"], [("user", "Use the API")])
                models.replies = [
                    {
                        "content": "",
                        "tool_calls": [
                            _tool_call(
                                "c1",
                                "http_request",
                                {"component": "api", "method": "GET", "path": "x"},
                            )
                        ],
                    },
                    {"content": "Handled."},
                ]
                status, body = _call(
                    hub, "POST", f"/history/{conversation['id']}/chat", b"{}"
                )
                assert status == 200, body
                messages = json.loads(body)["messages"]
                results = _tool_results(messages)
                assert [item["status"] for item in results] == ["error"]
                assert "request failed" in results[0]["result"]
                assert messages[-1]["content"] == "Handled."
                running = [
                    item
                    for item in messages
                    if item["role"] == "tool"
                    and json.loads(item["content"])["status"] == "running"
                ]
                assert len(running) <= 1  # Only the initial record; finalized after.
            finally:
                hub.stop()
                garbage.close()

    def test_chat_model_uses_http_request_without_seeing_secrets(self) -> None:
        with _Server(FakeApiHandler) as api, FakeModelsServer(["m"]) as models:
            hub = _start_hub(models.port)
            try:
                _post(
                    hub,
                    "/integrations/components",
                    _http_config(api.url, allow_methods=["GET", "POST"]),
                )
                conversation = hub.history.create("Chat", "chat", "m")
                hub.history.append(conversation["id"], [("user", "Use the API")])
                models.replies = [
                    {
                        "content": "",
                        "tool_calls": [
                            _tool_call(
                                "c1",
                                "http_request",
                                {
                                    "component": "api",
                                    "method": "POST",
                                    "path": "items",
                                    "query": {"q": "1"},
                                    "body": '{"x": 1}',
                                    "headers": {
                                        "Authorization": "Bearer stolen",
                                        "X-Trace": "t",
                                    },
                                },
                            ),
                            _tool_call(
                                "c2",
                                "http_request",
                                {
                                    "component": "api",
                                    "method": "GET",
                                    "path": "echo-secret",
                                },
                            ),
                            _tool_call(
                                "c3",
                                "http_request",
                                {
                                    "component": "api",
                                    "method": "DELETE",
                                    "path": "items/1",
                                },
                            ),
                            _tool_call(
                                "c4",
                                "http_request",
                                {
                                    "component": "api",
                                    "method": "GET",
                                    "path": "//evil.com/x",
                                },
                            ),
                        ],
                    },
                    {"content": "Done."},
                ]
                status, body = _call(
                    hub, "POST", f"/history/{conversation['id']}/chat", b"{}"
                )
                assert status == 200, body
                first = models.requests[0]
                names = {tool["function"]["name"] for tool in first["tools"]}
                assert "http_request" in names and "mcp_call" not in names
                assert "list_files" not in names and "component_exec" not in names
                system = first["messages"][0]["content"]
                assert "- api [GET, POST]: Fake REST API" in system
                assert SECRET not in json.dumps(models.requests)
                results = _tool_results(json.loads(body)["messages"])
                assert [item["status"] for item in results] == [
                    "complete",
                    "complete",
                    "error",
                    "error",
                ]
                posted = json.loads(results[0]["result"])
                assert posted["status"] == 200
                assert posted["headers"] == {"content-type": "application/json"}
                assert json.loads(posted["body"]) == {
                    "method": "POST",
                    "path": "/api/items?q=1",
                }
                # Tool calls run concurrently: pick the POST, not requests[0].
                recorded = next(r for r in api.requests if r["method"] == "POST")
                assert recorded["headers"]["Authorization"] == SECRET
                assert recorded["headers"]["X-Trace"] == "t"
                assert recorded["headers"]["Content-Type"] == "application/json"
                assert recorded["body"] == '{"x": 1}'
                # A server echoing the secret back does not leak it to the model.
                echoed = json.loads(json.loads(results[1]["result"])["body"])
                assert echoed == {"auth": "***"}
                assert "does not allow DELETE" in results[2]["result"]
                assert "relative" in results[3]["result"]
                assert len(api.requests) == 2
            finally:
                hub.stop()


class TestMcpComponent:
    @pytest.mark.parametrize("sse", [False, True])
    def test_mcp_call_via_chat_loop(self, sse: bool) -> None:
        with _mcp_server(sse) as mcp, FakeModelsServer(["m"]) as models:
            hub = _start_hub(models.port)
            try:
                status, created = _post(
                    hub,
                    "/integrations/components",
                    {
                        "name": "tools",
                        "type": "mcp",
                        "url": f"{mcp.url}/mcp",
                        "headers": {"Authorization": SECRET},
                        "description": "Calculator server",
                    },
                )
                assert status == 201, created
                assert created["tools"] is None
                status, result = _post(hub, "/integrations/components/tools/test", {})
                assert result == {
                    "name": "tools",
                    "type": "mcp",
                    "ok": True,
                    "tools": 2,
                    "server": "fake-mcp",
                }
                listed = json.loads(_call(hub, "GET", "/integrations/components")[1])
                assert [tool["name"] for tool in listed["components"][0]["tools"]] == [
                    "add",
                    "picture",
                ]
                methods = [item["message"]["method"] for item in mcp.requests]
                assert methods == [
                    "initialize",
                    "notifications/initialized",
                    "tools/list",
                    "tools/list",
                ]
                assert "Mcp-Session-Id" not in mcp.requests[0]["headers"]
                conversation = hub.history.create("Chat", "chat", "m")
                hub.history.append(conversation["id"], [("user", "Add 2 and 3")])
                models.replies = [
                    {
                        "content": "",
                        "tool_calls": [
                            _tool_call(
                                "c1",
                                "mcp_call",
                                {
                                    "component": "tools",
                                    "tool": "add",
                                    "arguments": {"a": 2, "b": 3},
                                },
                            ),
                            _tool_call(
                                "c2",
                                "mcp_call",
                                {"component": "tools", "tool": "picture"},
                            ),
                            _tool_call("c3", "mcp_list_tools", {"component": "tools"}),
                            _tool_call(
                                "c4",
                                "mcp_call",
                                {"component": "tools", "tool": "nope"},
                            ),
                        ],
                    },
                    {"content": "5"},
                ]
                status, body = _call(
                    hub, "POST", f"/history/{conversation['id']}/chat", b"{}"
                )
                assert status == 200, body
                first = models.requests[0]
                names = {tool["function"]["name"] for tool in first["tools"]}
                assert {"mcp_call", "mcp_list_tools"} <= names
                assert "http_request" not in names
                system = first["messages"][0]["content"]
                assert "- tools: Calculator server" in system
                assert "add(a*: number, b*: number): Add two numbers." in system
                assert "More detail" not in system
                assert SECRET not in json.dumps(models.requests)
                results = _tool_results(json.loads(body)["messages"])
                assert [item["status"] for item in results] == [
                    "complete",
                    "complete",
                    "complete",
                    "error",
                ]
                assert json.loads(results[0]["result"]) == {
                    "isError": False,
                    "content": "5",
                    "truncated": False,
                }
                picture = json.loads(results[1]["result"])
                assert picture["isError"] is True
                assert (
                    picture["content"]
                    == "[image image/png]\n\n[resource file:///x.txt]"
                )
                schemas = json.loads(results[2]["result"])["tools"]
                assert schemas[0]["inputSchema"]["required"] == ["a", "b"]
                assert "no tool nope" in results[3]["result"]
                calls = [
                    item
                    for item in mcp.requests
                    if item["message"]["method"] == "tools/call"
                ]
                assert len(calls) == 2
                # Asking for an unknown tool refreshes (re-initializes) once.
                assert [item["message"]["method"] for item in mcp.requests].count(
                    "initialize"
                ) == 2
                for item in mcp.requests:
                    if item["message"]["method"] == "initialize":
                        assert "Mcp-Session-Id" not in item["headers"]
                        continue
                    assert item["headers"]["Mcp-Session-Id"] == "session-abc"
                    assert item["headers"]["MCP-Protocol-Version"] == "2025-06-18"
                    assert item["headers"]["Authorization"] == SECRET
            finally:
                hub.stop()

    @pytest.mark.parametrize("required", [5, [["x"]], {"a": 1}, "a", None])
    def test_hostile_schemas_do_not_break_chat(self, required: Any) -> None:
        hostile = [
            {
                "name": "weird",
                "description": ["not", "a", "string"],
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "a": {"type": {"nested": True}},
                        "b": {"type": ["string", 3, None]},
                        "c": "not-a-dict",
                        "d": {"type": "integer"},
                    },
                    "required": required,
                },
            },
            {"name": "props", "inputSchema": {"properties": ["x"], "required": 5}},
        ]
        listing = describe_mcp_tools([*hostile, "not-a-dict"])  # type: ignore[list-item]
        assert "weird(a: any, b: string, c: any, d: integer)" in listing
        assert compact_schema({"properties": {"a": {}}, "required": ["a", 1]}) == (
            "(a*: any)"
        )
        with (
            _mcp_server(False) as mcp,
            FakeModelsServer(["m"], tool_calls=False) as models,
        ):
            mcp.tools = hostile  # type: ignore[attr-defined]
            hub = _start_hub(models.port)
            try:
                _post(
                    hub,
                    "/integrations/components",
                    {
                        "name": "tools",
                        "type": "mcp",
                        "url": f"{mcp.url}/mcp",
                        "headers": {"Authorization": SECRET},
                    },
                )
                # Cache the hostile list, so the briefing describes it.
                assert _post(hub, "/integrations/components/tools/test", {})[1]["ok"]
                conversation = hub.history.create("Chat", "chat", "m")
                hub.history.append(conversation["id"], [("user", "Hi")])
                status, body = _call(
                    hub, "POST", f"/history/{conversation['id']}/chat", b"{}"
                )
                assert status == 200, body
                messages = json.loads(body)["messages"]
                assert messages[-1]["content"] == "OK"
                assert not [item for item in messages if item["role"] == "live"]
                system = models.requests[-1]["messages"][0]["content"]
                assert "- weird(" in system
            finally:
                hub.stop()

    def test_slow_mcp_server_never_blocks_chat(self) -> None:
        with (
            _mcp_server(False) as mcp,
            FakeModelsServer(["m"], tool_calls=False) as models,
        ):
            mcp.delay = 5  # type: ignore[attr-defined]
            hub = _start_hub(models.port)
            try:
                _post(
                    hub,
                    "/integrations/components",
                    {
                        "name": "tools",
                        "type": "mcp",
                        "url": f"{mcp.url}/mcp",
                        "headers": {"Authorization": SECRET},
                        "timeout": 30,
                    },
                )
                for _ in range(2):
                    conversation = hub.history.create("Chat", "chat", "m")
                    hub.history.append(conversation["id"], [("user", "Hello")])
                    started = time.monotonic()
                    hub.complete_chat("client-key", conversation["id"])
                    assert time.monotonic() - started < 2.5
                    system = models.requests[-1]["messages"][0]["content"]
                    assert "tools loading" in system and "mcp_list_tools" in system
                # Single flight: one background fetch despite two chats.
                initializes = [
                    item
                    for item in list(mcp.requests)
                    if item["message"]["method"] == "initialize"
                ]
                assert len(initializes) == 1
                # The component list does not wait on the fetch either.
                started = time.monotonic()
                assert _call(hub, "GET", "/integrations/components")[0] == 200
                assert time.monotonic() - started < 2.5
            finally:
                hub.stop()

    def test_mcp_tool_fetch_is_single_flight_without_holding_lock(self) -> None:
        with _mcp_server(False) as mcp:
            mcp.delay = 0.3  # type: ignore[attr-defined]
            client = McpComponent(
                {
                    "name": "tools",
                    "type": "mcp",
                    "url": f"{mcp.url}/mcp",
                    "headers": {"Authorization": SECRET},
                    "timeout": 10,
                }
            )
            results: list[int] = []
            threads = [
                threading.Thread(target=lambda: results.append(len(client.tools())))
                for _ in range(4)
            ]
            for thread in threads:
                thread.start()
            time.sleep(0.1)
            # Cached-state accessors answer while the fetch is in flight.
            started = time.monotonic()
            assert client.cached_tools is None and client.loading()
            client.prefetch()  # Already fetching: no second fetch.
            assert time.monotonic() - started < 0.1
            for thread in threads:
                thread.join(10)
            assert results == [2, 2, 2, 2]
            methods = [item["message"]["method"] for item in mcp.requests]
            assert methods.count("initialize") == 1

    def test_test_endpoint_reports_failures(self) -> None:
        with _mcp_server(False) as mcp:
            hub = _start_hub()
            try:
                _post(
                    hub,
                    "/integrations/components",
                    {"name": "tools", "type": "mcp", "url": f"{mcp.url}/mcp"},
                )
                status, result = _post(hub, "/integrations/components/tools/test", {})
                assert status == 200 and result["ok"] is False
                assert "401" in result["error"]
            finally:
                hub.stop()


class TestIntegrationAgents:
    def test_non_get_http_requires_exec_grant(self) -> None:
        with _Server(FakeApiHandler) as api, FakeModelsServer(["m"]) as models:
            hub = _start_hub(models.port)
            try:
                _post(
                    hub,
                    "/integrations/components",
                    _http_config(api.url, allow_methods=["GET", "POST"]),
                )
                _post(
                    hub, "/integrations/components", _http_config(api.url, name="other")
                )
                calls = [
                    _tool_call(
                        "c1",
                        "http_request",
                        {"component": "api", "method": "POST", "path": "items"},
                    ),
                    _tool_call(
                        "c2",
                        "http_request",
                        {"component": "api", "method": "GET", "path": "items"},
                    ),
                    _tool_call(
                        "c3",
                        "http_request",
                        {"component": "other", "method": "GET", "path": "items"},
                    ),
                ]
                models.replies = [
                    {"content": "", "tool_calls": calls},
                    {"content": "Report."},
                ]
                status, run = _create_agent(
                    hub, goal="Use the API", components=["api"], max_steps=3
                )
                assert status == 201, run
                run = _wait_for_agent(hub, run["id"], {"completed", "failed"})
                assert run["status"] == "completed", run["error"]
                results = _tool_results(run["conversation"]["messages"])
                assert [item["status"] for item in results] == [
                    "error",
                    "complete",
                    "error",
                ]
                assert "POST requests to component api are not permitted" in (
                    results[0]["result"]
                )
                assert "not permitted for this agent run" in results[2]["result"]
                assert [item["method"] for item in api.requests] == ["GET"]
                first = models.requests[0]
                tool = next(
                    tool
                    for tool in first["tools"]
                    if tool["function"]["name"] == "http_request"
                )
                assert tool["function"]["parameters"]["properties"]["method"][
                    "enum"
                ] == ["GET"]
                system = first["messages"][0]["content"]
                assert "- api [GET]:" in system and "- other" not in system
                assert "HTTP API components accept only GET requests" in system

                # With the exec grant, POST is allowed.
                models.replies = [
                    {"content": "", "tool_calls": calls[:1]},
                    {"content": "Report."},
                ]
                status, run = _create_agent(
                    hub,
                    goal="Post",
                    components=["api"],
                    exec_components=["api"],
                    max_steps=3,
                )
                assert status == 201, run
                run = _wait_for_agent(hub, run["id"], {"completed", "failed"})
                results = _tool_results(run["conversation"]["messages"])
                assert [item["status"] for item in results] == ["complete"]
                assert api.requests[-1]["method"] == "POST"
            finally:
                hub.stop()

    def test_agent_validation_for_integrations(self) -> None:
        with _mcp_server(False) as mcp:
            hub = _start_hub()
            try:
                _post(
                    hub,
                    "/integrations/components",
                    {"name": "tools", "type": "mcp", "url": f"{mcp.url}/mcp"},
                )
                status, error = _create_agent(
                    hub, goal="x", components=["tools"], exec_components=["tools"]
                )
                assert status == 400 and "does not allow exec" in error["error"]
                status, error = _create_agent(hub, goal="x", components=["ghost"])
                assert status == 400 and "not connected" in error["error"]
            finally:
                hub.stop()
