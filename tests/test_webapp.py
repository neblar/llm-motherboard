import base64
import hashlib
import json
import struct
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from test_hub import FakeModelsServer, _call, _start_hub, _tool_call
from test_integrations import _post, _tool_results

from llm_motherboard.components import ComponentError
from llm_motherboard.integrations import validate_browser, validate_config
from llm_motherboard.webapp import Browser, SessionCheck, WebAppComponent

DATADOG = "https://app.datadoghq.com"
SPLUNK = "https://splunk.example.io"
_WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class FakeChrome(ThreadingHTTPServer):
    """DevTools HTTP endpoints plus Runtime.evaluate over a WebSocket."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), FakeChromeHandler)
        self.tabs: list[dict[str, Any]] = [
            _tab("D1", f"{DATADOG}/logs?q=fraud", "Logs | Datadog"),
            _tab("M1", "https://mail.google.com/mail/u/0/", "Inbox"),
            _tab("S1", f"{SPLUNK}:443/en-US/app/search", "Search | Splunk"),
            {**_tab("W1", f"{DATADOG}/worker.js", "worker"), "type": "worker"},
        ]
        # What the page reports when read; differs from the listing if it navigated.
        self.pages: dict[str, dict[str, str]] = {
            "D1": {"origin": DATADOG, "text": "error rate 3%\n" * 3000},
            "M1": {"origin": "https://mail.google.com", "text": "private mail"},
        }
        self.opened: list[str] = []
        self.evaluated: list[str] = []
        # Visible button labels per tab; a click records (tab, label).
        self.buttons: dict[str, list[str]] = {}
        self.clicked: list[tuple[str, str]] = []
        # Tab id a PUT /json/new reports; and network events replayed per tab.
        self.open_as = "N1"
        self.requests: dict[str, list[tuple[dict[str, Any], dict[str, str]]]] = {}
        self.__thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def __enter__(self) -> "FakeChrome":
        self.__thread.start()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.shutdown()
        self.server_close()


def _tab(tab_id: str, url: str, title: str) -> dict[str, Any]:
    return {"id": tab_id, "type": "page", "url": url, "title": title}


class FakeChromeHandler(BaseHTTPRequestHandler):
    server: FakeChrome

    def do_GET(self) -> None:
        if self.path == "/json/version":
            self.__json({"Browser": "Chrome/158.0"})
        elif self.path == "/json/list":
            self.__json(self.server.tabs)
        elif self.path.startswith("/devtools/page/"):
            self.__socket(self.path.rsplit("/", 1)[1])
        elif self.path.startswith("/json/close/"):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_error(404)

    def do_PUT(self) -> None:
        from urllib.parse import unquote

        url = unquote(self.path.split("?", 1)[1])
        self.server.opened.append(url)
        self.__json(_tab(self.server.open_as, url, ""))

    def __json(self, payload: Any) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def __socket(self, tab_id: str) -> None:
        accept = base64.b64encode(
            hashlib.sha1(
                (self.headers["Sec-WebSocket-Key"] + _WEBSOCKET_GUID).encode()
            ).digest()
        ).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        request = json.loads(self.__receive())
        if request["method"] == "Network.enable":
            self.__sniff(tab_id, request["id"])
        else:
            self.__evaluate(tab_id, request)

    def __sniff(self, tab_id: str, request_id: int) -> None:
        self.__send({"id": request_id, "result": {}})
        for request, headers in self.server.requests.get(tab_id, []):
            self.__send(
                {
                    "method": "Network.requestWillBeSent",
                    "params": {
                        "requestId": request["id"],
                        "request": {
                            "method": request["method"],
                            "url": request["url"],
                            "headers": {},
                        },
                        "type": request.get("type", "XHR"),
                    },
                }
            )
            self.__send(
                {
                    "method": "Network.requestWillBeSentExtraInfo",
                    "params": {"requestId": request["id"], "headers": headers},
                }
            )

    def __evaluate(self, tab_id: str, request: dict[str, Any]) -> None:
        tab = next(item for item in self.server.tabs if item["id"] == tab_id)
        self.server.evaluated.append(tab_id)
        expression = request["params"]["expression"]
        if "target.click()" in expression:
            label = next(
                (
                    label
                    for label in self.server.buttons.get(tab_id, [])
                    if json.dumps(label) + ");" in expression
                ),
                None,
            )
            if label is not None:
                self.server.clicked.append((tab_id, label))
            value: Any = label is not None
        else:
            page = self.server.pages[tab_id]
            value = {**page, "url": tab["url"], "title": tab["title"]}
        self.__send({"method": "Runtime.consoleAPICalled", "params": {}})
        self.__send({"id": request["id"], "result": {"result": {"value": value}}})

    def __receive(self) -> str:
        _opcode, length = self.rfile.read(2)
        length &= 0x7F
        if length == 126:
            (length,) = struct.unpack(">H", self.rfile.read(2))
        elif length == 127:
            (length,) = struct.unpack(">Q", self.rfile.read(8))
        mask = self.rfile.read(4)
        data = self.rfile.read(length)
        return bytes(byte ^ mask[index % 4] for index, byte in enumerate(data)).decode()

    def __send(self, payload: Any) -> None:
        data = json.dumps(payload).encode()
        if len(data) < 126:
            header = struct.pack(">BB", 0x81, len(data))
        elif len(data) < 1 << 16:
            header = struct.pack(">BBH", 0x81, 126, len(data))
        else:
            header = struct.pack(">BBQ", 0x81, 127, len(data))
        self.wfile.write(header + data)
        self.wfile.flush()

    def log_message(self, *_args: object) -> None:
        pass


def _datadog(chrome: FakeChrome, url: str = f"{DATADOG}/") -> WebAppComponent:
    config = validate_config(
        {"name": "datadog", "type": "webapp", "url": url, "browser": "chrome"}
    )
    return WebAppComponent(config, Browser(chrome.url, 5), {})


def _put(hub: Any, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
    status, body = _call(hub, "PUT", path, json.dumps(payload).encode())
    return status, json.loads(body or b"{}")


@pytest.mark.parametrize(
    "change, message",
    [
        ({"browser": None}, "browser name must match"),
        ({"url": "file:///etc"}, "http or https"),
        ({"headers": {"Authorization": "x"}}, "do not take headers"),
        ({"timeout": 5}, "do not take timeout"),
        ({"allow_methods": ["GET"]}, "only to http"),
    ],
)
def test_webapp_validation(change: dict[str, Any], message: str) -> None:
    request = {"name": "d", "type": "webapp", "url": DATADOG, "browser": "chrome"}
    with pytest.raises(ComponentError, match=message):
        validate_config(request | change)


def test_browser_field_only_on_webapps() -> None:
    with pytest.raises(ComponentError, match="only to webapp"):
        validate_config(
            {"name": "a", "type": "http", "base_url": DATADOG, "browser": "chrome"}
        )


@pytest.mark.parametrize(
    "request_body, message",
    [
        ({}, "url"),
        ({"url": "http://127.0.0.1:9222", "port": 1}, "unknown browser fields"),
        ([], "must be an object"),
    ],
)
def test_browser_validation(request_body: Any, message: str) -> None:
    with pytest.raises(ComponentError, match=message):
        validate_browser(request_body)


def test_tabs_lists_only_the_apps_pages() -> None:
    with FakeChrome() as chrome:
        tabs = json.loads(_datadog(chrome).tabs())["tabs"]
    assert [tab["id"] for tab in tabs] == ["D1"]


def test_read_pages_through_long_text() -> None:
    with FakeChrome() as chrome:
        datadog = _datadog(chrome)
        first = json.loads(datadog.read("D1"))
        second = json.loads(datadog.read("D1", first["next_offset"]))
    assert first["title"] == "Logs | Datadog"
    assert (first["offset"], len(first["text"]), first["total_chars"]) == (
        0,
        20_000,
        42_000,
    )
    assert (second["offset"], len(second["text"]), second["next_offset"]) == (
        20_000,
        20_000,
        40_000,
    )


@pytest.mark.parametrize("tab", ["M1", "S1"])
def test_read_refuses_other_apps_tabs_without_attaching(tab: str) -> None:
    with FakeChrome() as chrome:
        with pytest.raises(ComponentError) as error:
            _datadog(chrome).read(tab)
        assert error.value.status == 404
        assert chrome.evaluated == []


def test_read_refuses_a_tab_that_navigated_away() -> None:
    with FakeChrome() as chrome:
        chrome.pages["D1"] = {"origin": "https://mail.google.com", "text": "mail"}
        with pytest.raises(ComponentError, match="has left datadog") as error:
            _datadog(chrome).read("D1")
    assert error.value.status == 403


@pytest.mark.parametrize(
    "path",
    [
        "https://mail.google.com/",
        "//app.datadoghq.com.evil.com/",
        "http://app.datadoghq.com/",
        "javascript:alert(1)",
    ],
)
def test_open_refuses_paths_off_the_app(path: str) -> None:
    with FakeChrome() as chrome:
        with pytest.raises(ComponentError) as error:
            _datadog(chrome).open(path)
        assert error.value.status == 403
        assert chrome.opened == []


def test_open_resolves_paths_against_the_app_url() -> None:
    with FakeChrome() as chrome:
        result = json.loads(
            _datadog(chrome, f"{DATADOG}/apm/").open("services?env=prod&q=a")
        )
        assert chrome.opened == [f"{DATADOG}/apm/services?env=prod&q=a"]
    assert result == {"id": "N1", "url": f"{DATADOG}/apm/services?env=prod&q=a"}


def test_test_reports_unreachable_browser() -> None:
    config = validate_config(
        {"name": "d", "type": "webapp", "url": DATADOG, "browser": "chrome"}
    )
    result = WebAppComponent(config, Browser("http://127.0.0.1:9", 5), {}).test()
    assert result["ok"] is False and "unreachable" in result["error"]


def test_browsers_are_managed_and_protected_while_in_use() -> None:
    hub = _start_hub()
    try:
        app = {"name": "datadog", "type": "webapp", "url": DATADOG}
        status, error = _post(
            hub, "/integrations/components", app | {"browser": "chrome"}
        )
        assert status == 404 and "browser chrome not found" in error["error"]
        status, browser = _put(
            hub, "/integrations/browsers/chrome", {"url": "http://127.0.0.1:9222"}
        )
        assert status == 200
        assert (browser["name"], browser["url"], browser["timeout"]) == (
            "chrome",
            "http://127.0.0.1:9222",
            30.0,
        )
        status, _ = _post(hub, "/integrations/components", app | {"browser": "chrome"})
        assert status == 201
        status, body = _call(hub, "DELETE", "/integrations/browsers/chrome")
        assert status == 409 and b"datadog" in body
        status, body = _call(hub, "DELETE", "/integrations/components/datadog")
        assert status == 204
        status, body = _call(hub, "DELETE", "/integrations/browsers/chrome")
        assert status == 204
        status, body = _call(hub, "GET", "/integrations/browsers")
        assert json.loads(body) == {"browsers": []}
    finally:
        hub.stop()


def test_chat_model_reads_its_web_app_only() -> None:
    with FakeChrome() as chrome, FakeModelsServer(["m"]) as models:
        hub = _start_hub(models.port)
        try:
            _put(hub, "/integrations/browsers/chrome", {"url": chrome.url})
            for name, url in (("datadog", f"{DATADOG}/"), ("splunk", SPLUNK)):
                status, created = _post(
                    hub,
                    "/integrations/components",
                    {
                        "name": name,
                        "type": "webapp",
                        "url": url,
                        "browser": "chrome",
                        "description": f"{name} for the team",
                    },
                )
                assert status == 201, created
            conversation = hub.history.create("Chat", "chat", "m")
            hub.history.append(conversation["id"], [("user", "Check Datadog")])
            models.replies = [
                {
                    "content": "",
                    "tool_calls": [
                        _tool_call("c1", "webapp_tabs", {"component": "datadog"}),
                        _tool_call(
                            "c2", "webapp_read", {"component": "datadog", "tab": "S1"}
                        ),
                        _tool_call(
                            "c3", "http_request", {"component": "datadog", "path": ""}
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
            assert {"webapp_tabs", "webapp_read", "webapp_open"} <= names
            assert "http_request" not in names
            system = first["messages"][0]["content"]
            assert f"- datadog ({DATADOG}/): datadog for the team" in system
            assert f"- splunk ({SPLUNK}): splunk for the team" in system
            assert chrome.url not in json.dumps(models.requests)
            results = _tool_results(json.loads(body)["messages"])
            assert [item["status"] for item in results] == [
                "complete",
                "error",
                "error",
            ]
            assert [tab["id"] for tab in json.loads(results[0]["result"])["tabs"]] == [
                "D1"
            ]
            assert "is not a http component" in results[2]["result"]
            assert chrome.evaluated == []
        finally:
            hub.stop()


@pytest.mark.parametrize(
    "request_body, message",
    [
        ({"type": "webapp", "keep_open": "yes"}, "keep_open must be true or false"),
        ({"type": "http", "keep_open": True}, "only to webapp"),
    ],
)
def test_keep_open_validation(request_body: dict[str, Any], message: str) -> None:
    request = {"name": "d", "url": DATADOG, "base_url": DATADOG, "browser": "c"}
    with pytest.raises(ComponentError, match=message):
        validate_config(request | request_body)


def test_keep_open_defaults_to_false() -> None:
    config = validate_config(
        {"name": "d", "type": "webapp", "url": DATADOG, "browser": "chrome"}
    )
    assert config["keep_open"] is False


LOGIN = f"{DATADOG}/account/login?next=%2F"
SSO = "https://login.example.com/saml"


def _kept(chrome: FakeChrome, **extra: Any) -> WebAppComponent:
    config = validate_config(
        {
            "name": "datadog",
            "type": "webapp",
            "url": f"{DATADOG}/",
            "browser": "chrome",
            "keep_open": True,
            "sign_in_path": "/account/login",
            "sign_in_button": "Log in with SAML",
        }
        | extra
    )
    return WebAppComponent(config, Browser(chrome.url, 5), {})


def _check(app: WebAppComponent, previous: SessionCheck | None = None) -> SessionCheck:
    return app.keep_signed_in(previous or SessionCheck("unchecked", False))


@pytest.mark.parametrize(
    "change, message",
    [
        ({"sign_in_path": "account/login"}, "must start with /"),
        ({"sign_in_path": None}, "sign_in_button needs sign_in_path"),
        ({"keep_open": False}, "sign_in_path needs keep_open"),
        ({"sign_in_button": " "}, "sign_in_button must be 1 to 200"),
    ],
)
def test_sign_in_validation(change: dict[str, Any], message: str) -> None:
    request = {
        "name": "d",
        "type": "webapp",
        "url": DATADOG,
        "browser": "chrome",
        "keep_open": True,
        "sign_in_path": "/account/login",
        "sign_in_button": "Log in with SAML",
    }
    with pytest.raises(ComponentError, match=message):
        validate_config(request | change)


def test_signed_in_app_is_left_alone() -> None:
    with FakeChrome() as chrome:
        check = _check(_kept(chrome))
        assert (chrome.opened, chrome.evaluated) == ([], [])
    assert check == SessionCheck("signed in", False)


def test_missing_app_is_opened() -> None:
    with FakeChrome() as chrome:
        chrome.tabs = [tab for tab in chrome.tabs if tab["id"] != "D1"]
        check = _check(_kept(chrome))
        assert chrome.opened == [f"{DATADOG}/"]
    assert check == SessionCheck("opened", False, "N1")


def test_signed_out_app_clicks_the_sign_in_button_once() -> None:
    with FakeChrome() as chrome:
        chrome.tabs[0] = _tab("D1", LOGIN, "Datadog: Log In")
        chrome.buttons["D1"] = ["New user?", "Log in with SAML"]
        app = _kept(chrome)
        clicked = _check(app)
        stuck = _check(app, clicked)
        assert chrome.clicked == [("D1", "Log in with SAML")]
    assert clicked == SessionCheck("clicked “Log in with SAML”", False, "D1", True)
    assert stuck == SessionCheck("sign-in did not complete", True, "D1", True)


def test_signing_in_again_allows_the_next_click() -> None:
    with FakeChrome() as chrome:
        app = _kept(chrome)
        check = _check(app, SessionCheck("clicked", False, "D1", True))
    assert check == SessionCheck("signed in", False, "D1")


def test_signed_out_app_without_button_needs_you() -> None:
    with FakeChrome() as chrome:
        chrome.tabs[0] = _tab("D1", LOGIN, "Datadog: Log In")
        chrome.buttons["D1"] = ["Log in with SAML"]
        check = _check(_kept(chrome, sign_in_button=None))
        assert chrome.clicked == []
    assert check == SessionCheck("signed out", True, "D1")


def test_missing_button_needs_you() -> None:
    with FakeChrome() as chrome:
        chrome.tabs[0] = _tab("D1", LOGIN, "Datadog: Log In")
        chrome.buttons["D1"] = ["Log in with Google"]
        check = _check(_kept(chrome))
        assert chrome.clicked == []
    assert check == SessionCheck("no “Log in with SAML” button to click", True, "D1")


def test_tab_away_at_the_sign_in_provider_is_not_reopened() -> None:
    with FakeChrome() as chrome:
        chrome.tabs[0] = _tab("D1", SSO, "Sign in")
        check = _check(_kept(chrome), SessionCheck("clicked", False, "D1", True))
        assert chrome.opened == []
    assert check == SessionCheck(
        "waiting for sign-in at https://login.example.com", True, "D1", True
    )


def test_hub_posts_once_when_an_app_needs_you() -> None:
    with FakeChrome() as chrome:
        chrome.tabs[0] = _tab("D1", LOGIN, "Datadog: Log In")
        hub = _start_hub()
        try:
            _put(hub, "/integrations/browsers/chrome", {"url": chrome.url})
            status, created = _post(
                hub,
                "/integrations/components",
                {
                    "name": "datadog",
                    "type": "webapp",
                    "url": f"{DATADOG}/",
                    "browser": "chrome",
                    "keep_open": True,
                    "sign_in_path": "/account/login",
                },
            )
            assert status == 201, created
            hub.keep_web_apps_open()
            checks = hub.keep_web_apps_open()
            assert checks["datadog"] == SessionCheck("signed out", True, "D1")
            posts = hub.board.read("web-apps")
            assert [post["content"] for post in posts] == [
                f"Web app datadog needs you: signed out. Sign in at {DATADOG}/ "
                "in browser chrome."
            ]
            status, body = _call(hub, "GET", "/integrations/components/datadog")
            assert json.loads(body)["session"] == {
                "status": "signed out",
                "needs_you": True,
            }
        finally:
            hub.stop()


class FakeApp(ThreadingHTTPServer):
    """A web app API that accepts only the current session cookie."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), FakeAppHandler)
        self.cookie = "session=fresh"
        self.received: list[tuple[str, str, dict[str, str], bytes]] = []
        self.__thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def __enter__(self) -> "FakeApp":
        self.__thread.start()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.shutdown()
        self.server_close()


class FakeAppHandler(BaseHTTPRequestHandler):
    server: FakeApp

    def do_GET(self) -> None:
        self.__answer()

    def do_DELETE(self) -> None:
        self.__answer()

    def do_POST(self) -> None:
        self.__answer()

    def __answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.received.append(
            (
                self.command,
                self.path,
                {name.lower(): value for name, value in self.headers.items()},
                body,
            )
        )
        signed_in = self.headers.get("cookie") == self.server.cookie
        reply = b"x" * 50_000 if signed_in else b'{"error": "Unauthorized"}'
        self.send_response(200 if signed_in else 401)
        self.send_header(
            "Content-Type", "text/csv" if signed_in else "application/json"
        )
        self.send_header("Set-Cookie", "session=rotated")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *_args: object) -> None:
        pass


def _signed_in_request(chrome: FakeChrome, app: FakeApp, cookie: str) -> None:
    chrome.open_as = "C1"
    chrome.requests["C1"] = [
        (
            {"id": "r1", "method": "GET", "url": f"{app.url}/api/me", "type": "XHR"},
            {"cookie": cookie, "user-agent": "Chrome"},
        )
    ]


def _proxied_hub(
    chrome: FakeChrome, app: FakeApp, curl: bool = True, models_port: int = 1
) -> Any:
    hub = _start_hub(models_port)
    _put(hub, "/integrations/browsers/chrome", {"url": chrome.url})
    status, created = _post(
        hub,
        "/integrations/components",
        {
            "name": "datadog",
            "type": "webapp",
            "url": f"{app.url}/",
            "browser": "chrome",
            **(
                {"curl": {"page": "/home", "path": "/api/", "headers": ["cookie"]}}
                if curl
                else {}
            ),
        },
    )
    assert status == 201, created
    return hub


def _proxy(
    hub: Any,
    method: str,
    path: str,
    body: bytes | None = None,
    key: str | None = "client-key",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{hub.port}/webapps/datadog/{path}",
        data=body,
        method=method,
        headers={
            **({"Authorization": f"Bearer {key}"} if key else {}),
            **(headers or {}),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), error.read()


def test_proxy_forwards_any_request_with_the_session_attached() -> None:
    with FakeChrome() as chrome, FakeApp() as app:
        _signed_in_request(chrome, app, "session=fresh")
        hub = _proxied_hub(chrome, app)
        try:
            status, headers, body = _proxy(
                hub,
                "POST",
                "api/v1/query?from=now-1h",
                b"search index=fraud",
                headers={"Content-Type": "text/plain", "Cookie": "session=caller"},
            )
            deleted = _proxy(hub, "DELETE", "api/v1/monitor/7")[0]
        finally:
            hub.stop()
    assert (status, headers["Content-Type"], body) == (200, "text/csv", b"x" * 50_000)
    assert "Set-Cookie" not in headers
    assert deleted == 200
    assert chrome.opened == [f"{app.url}/home"]
    method, path, sent, payload = app.received[0]
    assert (method, path, payload) == (
        "POST",
        "/api/v1/query?from=now-1h",
        b"search index=fraud",
    )
    assert sent["cookie"] == "session=fresh"
    assert sent["content-type"] == "text/plain"
    assert "authorization" not in sent
    assert app.received[1][:2] == ("DELETE", "/api/v1/monitor/7")


def test_proxy_recaptures_a_rejected_session_once() -> None:
    with FakeChrome() as chrome, FakeApp() as app:
        _signed_in_request(chrome, app, "session=expired")
        hub = _proxied_hub(chrome, app)
        try:
            first = _proxy(hub, "GET", "api/me")[0]
            _signed_in_request(chrome, app, "session=fresh")
            second = _proxy(hub, "GET", "api/me")[0]
        finally:
            hub.stop()
    assert (first, second) == (401, 200)
    assert [sent["cookie"] for _, _, sent, _ in app.received] == [
        "session=expired",
        "session=expired",
        "session=expired",
        "session=fresh",
    ]


def test_proxy_accepts_component_tokens_and_refuses_others() -> None:
    with FakeChrome() as chrome, FakeApp() as app:
        _signed_in_request(chrome, app, "session=fresh")
        hub = _proxied_hub(chrome, app)
        try:
            status, token = _call(
                hub,
                "POST",
                "/components",
                b"",
                headers={
                    "X-Component-Name": "shell",
                    "X-Component-Root": "/work",
                    "X-Component-Allow": "exec",
                },
            )
            assert status == 201
            results = [
                _proxy(hub, "GET", "api/me", key=key)[0]
                for key in (token.decode(), "wrong", None)
            ]
        finally:
            hub.stop()
    assert results == [200, 401, 401]
    assert len(app.received) == 1


def test_proxy_needs_a_curl_block() -> None:
    with FakeChrome() as chrome, FakeApp() as app:
        hub = _proxied_hub(chrome, app, curl=False)
        try:
            status, _, body = _proxy(hub, "GET", "api/me")
        finally:
            hub.stop()
    assert status == 400 and b"no curl request configured" in body
    assert app.received == []


def test_chat_model_is_told_how_to_use_the_proxy() -> None:
    with FakeChrome() as chrome, FakeApp() as app, FakeModelsServer(["m"]) as models:
        hub = _proxied_hub(chrome, app, models_port=models.port)
        try:
            conversation = hub.history.create("Chat", "chat", "m")
            hub.history.append(conversation["id"], [("user", "Hi")])
            models.replies = [{"content": "Hello."}]
            status, body = _call(
                hub, "POST", f"/history/{conversation['id']}/chat", b"{}"
            )
        finally:
            hub.stop()
    assert status == 200, body
    system = models.requests[0]["messages"][0]["content"]
    assert f"- datadog ({app.url}/) [proxy]:" in system
    assert "$MOTHERBOARD_URL/webapps/<name>/" in system


def test_survey_lists_the_api_requests_and_text_of_the_start_page() -> None:
    with FakeChrome() as chrome:
        chrome.open_as = "D1"
        chrome.requests["D1"] = [
            (
                {
                    "id": "r1",
                    "method": "GET",
                    "url": f"{DATADOG}/api/v1/logs?q=jane%40example.com&q=x&from=1",
                },
                {"cookie": "session=secret"},
            ),
            ({"id": "r2", "method": "POST", "url": f"{DATADOG}/api/v2/query"}, {}),
            ({"id": "r3", "method": "GET", "url": "https://cdn.example/x.js"}, {}),
        ]
        survey = _datadog(chrome).survey()
    assert chrome.opened == [f"{DATADOG}/"]
    assert "GET /api/v1/logs?q=&from=\nPOST /api/v2/query\n" in survey
    assert "error rate 3%" in survey
    assert "Proxied: no" in survey
    for leaked in ("jane", "session=secret", "cdn.example"):
        assert leaked not in survey


def test_survey_refuses_an_app_that_redirected_away() -> None:
    with FakeChrome() as chrome:
        chrome.open_as = "M1"
        with pytest.raises(ComponentError, match="is it signed in"):
            _datadog(chrome).survey()


def test_webapp_summaries_are_generated_briefed_and_kept_fresh() -> None:
    with FakeChrome() as chrome, FakeModelsServer(["m"]) as models:
        chrome.open_as = "D1"
        hub = _start_hub(models.port)
        _put(hub, "/integrations/browsers/chrome", {"url": chrome.url})
        _post(
            hub,
            "/integrations/components",
            {
                "name": "datadog",
                "type": "webapp",
                "url": f"{DATADOG}/",
                "browser": "chrome",
            },
        )
        try:
            assert [item["name"] for item in hub.run_summary_tick()] == ["datadog"]
            request = models.last_request
            assert "### API endpoints" in request["messages"][0]["content"]
            assert "error rate 3%" in request["messages"][1]["content"]
            listed = {
                item["name"]: item
                for item in json.loads(_call(hub, "GET", "/components")[1])[
                    "components"
                ]
            }["datadog"]
            assert (listed["summary"], listed["dirty"]) == ("OK", False)
            assert hub.run_summary_tick() == []

            _call(
                hub,
                "PUT",
                "/integrations/components/datadog",
                json.dumps({"description": "Logs"}).encode(),
            )
            assert hub.summaries.get("datadog")["dirty"] is True
            conversation = hub.history.create("Chat", "chat", "m")
            hub.history.append(conversation["id"], [("user", "Hi")])
            models.replies = [{"content": "Hello."}]
            _call(hub, "POST", f"/history/{conversation['id']}/chat", b"{}")
            system = models.requests[-1]["messages"][0]["content"]
            assert f"- datadog ({DATADOG}/): OK (summary may be out of date)" in system

            _call(hub, "DELETE", "/integrations/components/datadog")
            assert hub.summaries.get("datadog") is None
        finally:
            hub.stop()
