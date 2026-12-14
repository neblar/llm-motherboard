"""Web app components: access to one signed-in web app.

A web app (e.g. Datadog) is a site at one origin, opened in a named browser
from the components file's ``browsers`` section. The hub drives the browser
through Chrome's DevTools endpoint (``--remote-debugging-port``). Models see
only the web app's tabs, read their text, and open pages under its URL. Apps
with a ``curl`` block are also proxied: requests to the hub's
``/webapps/<name>/<path>`` are forwarded to the app with session headers
captured from the browser, which callers never see.

For ``keep_open`` apps the hub itself checks every minute that a tab is open
and signed in; with ``sign_in_button`` set it clicks that one button on the
app's sign-in page so company single sign-on can complete. It never types.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

import websocket

from llm_motherboard.component_config import ComponentConfig
from llm_motherboard.components import ComponentError

RESULT_CAP_CHARS = 20_000
_TARGET_ID = re.compile(r"[A-Za-z0-9]{1,64}")
# How long a survey watches the app's page for the API requests it makes.
SURVEY_SECONDS = 10.0
SURVEY_TEXT_CHARS = 8000
SURVEY_MAX_REQUESTS = 150
# One expression, so the origin check and the text come from the same moment.
_READ_PAGE = (
    "({origin: location.origin, url: location.href, title: document.title, "
    "text: document.body ? document.body.innerText : ''})"
)
_NETWORK_ERRORS = (OSError, ValueError, websocket.WebSocketException)
# Elements a sign-in button may be; matched on their exact visible label.
_CLICKABLE = "button, a, [role=button], input[type=submit], input[type=button]"
# Responses that mean the captured session no longer works.
_SESSION_REJECTED = (401, 403)
# Hop-by-hop headers, plus the caller's hub credential and the host, which the
# proxy sets itself.
_UNFORWARDED_REQUEST_HEADERS = frozenset(
    {
        "authorization",
        "connection",
        "content-length",
        "host",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


def _click_script(origin: str, path: str, label: str) -> str:
    """Click the element labelled ``label``, only while on the sign-in page."""
    return (
        "(() => {"
        f"if (location.origin !== {json.dumps(origin)} || "
        f"!location.pathname.startsWith({json.dumps(path)})) return false;"
        f"const target = [...document.querySelectorAll({json.dumps(_CLICKABLE)})]"
        ".find(element => (element.innerText || element.value || '').trim() === "
        f"{json.dumps(label)});"
        "if (!target) return false; target.click(); return true;"
        "})()"
    )


def _request_shape(method: str, url: str) -> str:
    """``METHOD /path?name=&other=``: query values may identify people."""
    split = urllib.parse.urlsplit(url)
    names = [name for name, _ in urllib.parse.parse_qsl(split.query, True)]
    query = "&".join(f"{name}=" for name in dict.fromkeys(names))
    return f"{method} {split.path or '/'}" + (f"?{query}" if query else "")


@dataclass(frozen=True)
class SessionCheck:
    """One keep-open check: what happened, and the tab the hub is minding."""

    status: str
    needs_you: bool
    tab: str | None = None
    # Clicked since the app was last seen signed in; no second click until then.
    clicked: bool = False


def origin_of(url: str) -> str:
    """``scheme://host[:port]``, lowercase, default ports omitted."""
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port
    default = {"http": 80, "https": 443}.get(scheme)
    host = (parts.hostname or "").lower()
    return f"{scheme}://{host}" + ("" if port in (None, default) else f":{port}")


class Browser:
    """A Chrome instance reached through its DevTools endpoint."""

    def __init__(self, url: str, timeout: float) -> None:
        endpoint = urllib.parse.urlsplit(url)
        self.__http = f"{endpoint.scheme}://{endpoint.netloc}"
        self.__websocket = (
            f"{'wss' if endpoint.scheme == 'https' else 'ws'}://{endpoint.netloc}"
        )
        self.__timeout = timeout

    def version(self) -> str:
        return str(self.__devtools("GET", "/json/version").get("Browser", ""))

    def pages(self) -> list[dict[str, Any]]:
        return [
            tab for tab in self.__devtools("GET", "/json/list") if tab["type"] == "page"
        ]

    def open(self, url: str) -> dict[str, Any]:
        return self.__devtools("PUT", "/json/new?" + urllib.parse.quote(url, safe=""))

    def close(self, tab_id: str) -> None:
        # DevTools replies with plain text here, not JSON, so read it raw.
        try:
            with urllib.request.urlopen(
                f"{self.__http}/json/close/{tab_id}", timeout=self.__timeout
            ) as response:
                response.read()
        except _NETWORK_ERRORS:
            pass

    def capture_request(
        self, page_url: str, match: Callable[[str, str, str], bool], seconds: float
    ) -> dict[str, Any] | None:
        """Open ``page_url``, return the first request ``match`` accepts.

        ``match`` is called with (method, url, resource_type). The result holds
        the request URL and the headers Chrome actually sent (cookie included);
        nothing is persisted here. Returns None if nothing matched in time.
        """
        tab = self.open(page_url)
        try:
            return self.__sniff(tab["id"], match, seconds)
        finally:
            self.close(tab["id"])

    def watch(
        self, tab_id: str, match: Callable[[str, str, str], bool], seconds: float
    ) -> list[dict[str, str]]:
        """Method and URL of each request ``match`` accepts within ``seconds``.

        Headers are not kept: they carry the session.
        """
        seen: list[dict[str, str]] = []
        with contextlib.closing(self.__network_events(tab_id, seconds)) as events:
            for event in events:
                if event.get("method") != "Network.requestWillBeSent":
                    continue
                params = event["params"]
                request = params["request"]
                if match(request["method"], request["url"], params.get("type", "")):
                    seen.append({"method": request["method"], "url": request["url"]})
        return seen

    def __sniff(
        self, tab_id: str, match: Callable[[str, str, str], bool], seconds: float
    ) -> dict[str, Any] | None:
        candidates: dict[str, dict[str, Any]] = {}
        wire: dict[str, dict[str, str]] = {}
        with contextlib.closing(self.__network_events(tab_id, seconds)) as events:
            for event in events:
                self.__collect(event, match, candidates, wire)
                ready = next((rid for rid in candidates if rid in wire), None)
                if ready is not None:
                    return {
                        "url": candidates[ready]["url"],
                        "headers": {
                            name: value
                            for name, value in wire[ready].items()
                            if not name.startswith(":")
                        },
                    }
        return None

    def __network_events(self, tab_id: str, seconds: float) -> Iterator[dict[str, Any]]:
        """The tab's DevTools events for ``seconds``, with Network enabled."""
        connection = websocket.create_connection(
            f"{self.__websocket}/devtools/page/{tab_id}",
            timeout=self.__timeout,
            suppress_origin=True,
        )
        try:
            connection.send(json.dumps({"id": 1, "method": "Network.enable"}))
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                connection.settimeout(max(0.1, deadline - time.monotonic()))
                try:
                    yield json.loads(connection.recv())
                except (
                    websocket.WebSocketTimeoutException,
                    websocket.WebSocketConnectionClosedException,
                ):
                    return
        finally:
            connection.close()

    @staticmethod
    def __collect(
        event: dict[str, Any],
        match: Callable[[str, str, str], bool],
        candidates: dict[str, dict[str, Any]],
        wire: dict[str, dict[str, str]],
    ) -> None:
        params = event.get("params", {})
        if event.get("method") == "Network.requestWillBeSent":
            request = params["request"]
            if match(request["method"], request["url"], params.get("type", "")):
                candidates[params["requestId"]] = {"url": request["url"]}
        elif event.get("method") == "Network.requestWillBeSentExtraInfo":
            wire[params["requestId"]] = params["headers"]

    def evaluate(self, tab_id: str, expression: str) -> Any:
        """The value of ``expression`` run in the tab."""
        try:
            connection = websocket.create_connection(
                f"{self.__websocket}/devtools/page/{tab_id}",
                timeout=self.__timeout,
                suppress_origin=True,
            )
        except _NETWORK_ERRORS as error:
            raise ComponentError(
                502, f"could not attach to tab {tab_id}: {type(error).__name__}"
            ) from error
        try:
            connection.send(
                json.dumps(
                    {
                        "id": 1,
                        "method": "Runtime.evaluate",
                        "params": {"expression": expression, "returnByValue": True},
                    }
                )
            )
            reply = json.loads(connection.recv())
            while reply.get("id") != 1:
                reply = json.loads(connection.recv())
        except _NETWORK_ERRORS as error:
            raise ComponentError(
                502, f"reading tab {tab_id} failed: {type(error).__name__}"
            ) from error
        finally:
            connection.close()
        result = reply.get("result", {})
        if "error" in reply or "exceptionDetails" in result:
            raise ComponentError(502, f"reading tab {tab_id} failed in the page")
        return result["result"]["value"]

    def __devtools(self, method: str, path: str) -> Any:
        request = urllib.request.Request(self.__http + path, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.__timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            error.close()
            raise ComponentError(
                502, f"browser DevTools returned HTTP {error.code}"
            ) from error
        except _NETWORK_ERRORS as error:
            raise ComponentError(
                502, f"browser DevTools unreachable: {type(error).__name__}"
            ) from error


class WebAppComponent:
    """One web app, read through a browser; only its own origin is visible."""

    def __init__(
        self,
        config: dict[str, Any],
        browser: Browser,
        sessions: dict[str, dict[str, str]],
    ) -> None:
        """``sessions`` caches captured request headers by app name; the caller
        owns it so they outlive this object, and never exposes it."""
        self.config = config
        self.name: str = config["name"]
        self.__url: str = config["url"]
        self.__origin = origin_of(config["url"])
        self.__browser = browser
        self.__sessions = sessions

    def tabs(self) -> str:
        return json.dumps(
            {
                "component": self.name,
                "tabs": [
                    {"id": tab["id"], "title": tab["title"], "url": tab["url"]}
                    for tab in self.__tabs()
                ],
            }
        )

    def read(self, tab_id: Any, offset: Any = 0) -> str:
        """The text of one of the app's tabs from ``offset``, 20,000 chars max."""
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ComponentError(400, "offset must be a non-negative integer")
        if not isinstance(tab_id, str) or not _TARGET_ID.fullmatch(tab_id):
            raise ComponentError(400, "tab must be an id from webapp_tabs")
        if tab_id not in {tab["id"] for tab in self.__tabs()}:
            raise ComponentError(404, f"no {self.name} tab {tab_id}")
        page = self.__browser.evaluate(tab_id, _READ_PAGE)
        # The tab may have navigated away since it was listed.
        if page["origin"] != self.__origin:
            raise ComponentError(403, f"tab {tab_id} has left {self.name}")
        text = page["text"]
        end = offset + RESULT_CAP_CHARS
        return json.dumps(
            {
                "title": page["title"],
                "url": page["url"],
                "offset": offset,
                "total_chars": len(text),
                "next_offset": end if end < len(text) else None,
                "text": text[offset:end],
            }
        )

    def open(self, path: Any) -> str:
        """Open ``path`` (relative to the app's URL) in a new tab."""
        url = self.__resolve(path)
        tab = self.__browser.open(url)
        return json.dumps({"id": tab["id"], "url": url})

    def forward(
        self,
        method: str,
        target: str,
        headers: Iterable[tuple[str, str]],
        body: bytes,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        """Send a request to the app as the signed-in user; return the open
        connection and its response for the caller to relay and close.

        ``target`` is a path and query relative to the app's URL. The headers of
        the app's ``curl`` request are captured from the browser, replace any
        sent with the same names, and are recaptured once if the app rejects
        them. Everything else passes through unchanged.
        """
        if not self.config.get("curl"):
            raise ComponentError(400, f"{self.name} has no curl request configured")
        url = self.__resolve(target)
        forwarded = [
            (name, value)
            for name, value in headers
            if name.lower() not in _UNFORWARDED_REQUEST_HEADERS
        ]
        session = self.__sessions.get(self.name) or self.__capture()[1]
        connection, response = self.__send(method, url, forwarded, body, session)
        if response.status in _SESSION_REJECTED:
            connection.close()
            session = self.__capture()[1]
            connection, response = self.__send(method, url, forwarded, body, session)
        return connection, response

    def __resolve(self, path: Any) -> str:
        if not isinstance(path, str):
            raise ComponentError(400, "path must be a string")
        url = urllib.parse.urljoin(self.__url, path)
        if origin_of(url) != self.__origin:
            raise ComponentError(403, f"path must stay on {self.__origin}")
        return url

    def __send(
        self,
        method: str,
        url: str,
        headers: list[tuple[str, str]],
        body: bytes,
        session: dict[str, str],
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        split = urllib.parse.urlsplit(url)
        if split.scheme == "https":
            context = ssl.create_default_context(
                cafile=self.config["curl"].get("cacert")
            )
            # Match curl: corporate TLS-inspection roots (e.g. Zscaler) often
            # fail Python 3.13's strict X.509 profile. The chain is still verified.
            context.verify_flags &= ~ssl.VERIFY_X509_STRICT
            connection: http.client.HTTPConnection = http.client.HTTPSConnection(
                split.netloc, context=context
            )
        else:
            connection = http.client.HTTPConnection(split.netloc)
        replaced = {name.lower() for name in session}
        connection.putrequest(
            method,
            (split.path or "/") + (f"?{split.query}" if split.query else ""),
            skip_accept_encoding=True,
        )
        try:
            for name, value in headers:
                if name.lower() not in replaced:
                    connection.putheader(name, value)
            for name, value in session.items():
                connection.putheader(name, value)
            if body:
                connection.putheader("Content-Length", str(len(body)))
            connection.endheaders(body or None)
            return connection, connection.getresponse()
        except (*_NETWORK_ERRORS, http.client.HTTPException) as error:
            connection.close()
            raise ComponentError(
                502, f"{self.name} request failed: {type(error).__name__}: {error}"
            ) from error

    def keep_signed_in(self, previous: SessionCheck) -> SessionCheck:
        """Open the app if no tab is on it and sign in where configured.

        While the tab ``previous`` was minding is away on the sign-in provider,
        no other tab is opened.
        """
        pages = self.__browser.pages()
        tabs = [tab for tab in pages if origin_of(str(tab["url"])) == self.__origin]
        if not tabs:
            away = next((tab for tab in pages if tab["id"] == previous.tab), None)
            if away is not None:
                provider = origin_of(str(away["url"]))
                return SessionCheck(
                    f"waiting for sign-in at {provider}",
                    True,
                    previous.tab,
                    previous.clicked,
                )
            tab = self.__browser.open(self.__url)["id"]
            return SessionCheck("opened", False, tab, previous.clicked)
        signed_out = next((tab for tab in tabs if self.__on_sign_in_page(tab)), None)
        if signed_out is None:
            return SessionCheck("signed in", False, previous.tab)
        tab = signed_out["id"]
        button = self.config.get("sign_in_button")
        if button is None:
            return SessionCheck("signed out", True, tab)
        if previous.clicked:
            return SessionCheck("sign-in did not complete", True, tab, True)
        script = _click_script(self.__origin, self.config["sign_in_path"], button)
        if not self.__browser.evaluate(tab, script):
            return SessionCheck(f"no “{button}” button to click", True, tab)
        return SessionCheck(f"clicked “{button}”", False, tab, True)

    def __on_sign_in_page(self, tab: dict[str, Any]) -> bool:
        path = self.config.get("sign_in_path")
        return path is not None and urllib.parse.urlsplit(
            str(tab["url"])
        ).path.startswith(path)

    def __capture(self) -> tuple[str, dict[str, str]]:
        """URL and kept headers of the app's configured signed-in request,
        seen in the browser; the headers replace the cached session.

        Cookies alone are not enough: some apps (e.g. Splunk) also need
        headers and cookies the browser only shows on live requests.
        """
        curl = self.config.get("curl")
        if not curl:
            raise ComponentError(400, f"{self.name} has no curl request configured")
        marker: str = curl["path"]
        keep: list[str] = curl["headers"]

        def match(method: str, url: str, resource_type: str) -> bool:
            split = urllib.parse.urlsplit(url)
            return (
                method == "GET"
                and f"{split.scheme}://{split.netloc}" == self.__origin
                and marker in split.path
                and resource_type in ("XHR", "Fetch")
            )

        page = urllib.parse.urljoin(self.__url, curl["page"])
        found = self.__browser.capture_request(page, match, curl["seconds"])
        if found is None:
            raise ComponentError(
                504, f"no signed-in {self.name} request seen; is it signed in?"
            )
        lowered = {name.lower() for name in keep}
        headers = {
            name: value
            for name, value in found["headers"].items()
            if name.lower() in lowered
        }
        self.__sessions[self.name] = headers
        return found["url"], headers

    def survey(self) -> str:
        """What the app offers, for a capabilities summary: the text of its
        start page and the API requests that page makes (method and path, with
        query values dropped). Opens the page in a new tab, then closes it.
        """
        curl = self.config.get("curl")
        page = urllib.parse.urljoin(self.__url, curl["page"] if curl else "")

        def same_origin_api(_method: str, url: str, resource_type: str) -> bool:
            return origin_of(url) == self.__origin and resource_type in ("XHR", "Fetch")

        tab = self.__browser.open(page)["id"]
        try:
            requests = self.__browser.watch(tab, same_origin_api, SURVEY_SECONDS)
            shown = self.__browser.evaluate(tab, _READ_PAGE)
        finally:
            self.__browser.close(tab)
        if shown["origin"] != self.__origin:
            raise ComponentError(
                409, f"{self.name} left for {shown['origin']}; is it signed in?"
            )
        calls = sorted(
            {_request_shape(item["method"], item["url"]) for item in requests}
        )
        listing = "\n".join(calls[:SURVEY_MAX_REQUESTS]) or "(none seen)"
        if len(calls) > SURVEY_MAX_REQUESTS:
            listing += f"\n… ({len(calls) - SURVEY_MAX_REQUESTS} more)"
        text = shown["text"][:SURVEY_TEXT_CHARS]
        return (
            f"Web app: {self.name}\nURL: {self.__url}\n"
            f"Description: {self.config.get('description') or '(none)'}\n"
            f"Proxied: {'yes' if curl else 'no'}\n\n"
            f"## API requests made by {shown['url']}\n{listing}\n\n"
            f"## Page text: {shown['title']}\n{text}"
        )

    def test(self) -> dict[str, Any]:
        try:
            version = self.__browser.version()
            tabs = self.__tabs()
        except ComponentError as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "browser": version, "tabs": len(tabs)}

    def __tabs(self) -> list[dict[str, Any]]:
        return [
            tab
            for tab in self.__browser.pages()
            if origin_of(str(tab["url"])) == self.__origin
        ]


class BrowserStore:
    """Browsers in the components file's ``browsers`` section (name -> url,
    timeout); web apps refer to them by name."""

    def __init__(self, config: ComponentConfig) -> None:
        self.__config = config

    def list(self) -> list[dict[str, Any]]:
        section = self.__config.section("browsers")
        return [{"name": name, **section[name]} for name in sorted(section)]

    def get(self, name: str) -> dict[str, Any]:
        entry = self.__config.section("browsers").get(name)
        if entry is None:
            raise ComponentError(404, f"browser {name} not found")
        return {"name": name, **entry}

    def put(self, name: str, entry: dict[str, Any]) -> dict[str, Any]:
        """Create or replace a browser (``entry`` is already validated)."""

        def change(section: dict[str, Any]) -> None:
            created_at = section.get(name, {}).get("created_at", time.time())
            section[name] = {
                **entry,
                "created_at": created_at,
                "updated_at": time.time(),
            }

        self.__config.update("browsers", change)
        return self.get(name)

    def delete(self, name: str) -> None:
        def change(section: dict[str, Any]) -> None:
            if section.pop(name, None) is None:
                raise ComponentError(404, f"browser {name} not found")

        self.__config.update("browsers", change)


WEBAPP_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "webapp_tabs",
            "description": "List the open tabs of a web app component (id, title, url).",
            "parameters": {
                "type": "object",
                "properties": {
                    "component": {
                        "type": "string",
                        "description": "Web app component name",
                    }
                },
                "required": ["component"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "webapp_read",
            "description": (
                "Read the visible text of a web app tab from webapp_tabs, 20,000 "
                "characters at a time; pass next_offset to continue."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "component": {
                        "type": "string",
                        "description": "Web app component name",
                    },
                    "tab": {"type": "string", "description": "Tab id"},
                    "offset": {
                        "type": "integer",
                        "description": "Character offset to start from",
                    },
                },
                "required": ["component", "tab"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "webapp_open",
            "description": (
                "Open a page of a web app in a new tab; returns its tab id. The "
                "path is relative to the app's URL. Pages may need a moment to "
                "load before webapp_read."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "component": {
                        "type": "string",
                        "description": "Web app component name",
                    },
                    "path": {
                        "type": "string",
                        "description": "Path and query, e.g. logs?query=service:web",
                    },
                },
                "required": ["component", "path"],
            },
        },
    },
]
WEBAPP_TOOL_NAMES = frozenset(tool["function"]["name"] for tool in WEBAPP_TOOLS)
