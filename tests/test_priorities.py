import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from llm_motherboard.priorities import ProviderPriorities


class FakeManagementServer(HTTPServer):
    def __init__(self, auth_files: list[dict[str, Any]]) -> None:
        super().__init__(("127.0.0.1", 0), FakeManagementHandler)
        self.auth_files = auth_files
        self.patches: list[dict[str, Any]] = []
        self.__thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self.server_address[1]

    def __enter__(self) -> "FakeManagementServer":
        self.__thread.start()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.shutdown()
        self.server_close()


class FakeManagementHandler(BaseHTTPRequestHandler):
    server: FakeManagementServer

    def do_GET(self) -> None:
        assert self.headers["Authorization"] == "Bearer secret"
        self.__respond({"files": self.server.auth_files})

    def do_PATCH(self) -> None:
        assert self.path == "/v0/management/auth-files/fields"
        length = int(self.headers["Content-Length"])
        self.server.patches.append(json.loads(self.rfile.read(length)))
        self.__respond({"status": "ok"})

    def log_message(self, *_args: object) -> None:
        pass

    def __respond(self, body: dict[str, Any]) -> None:
        content = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


class TestProviderPriorities:
    def test_patches_only_credentials_with_a_different_priority(self) -> None:
        auth_files = [
            {"name": "copilot-a.json", "provider": "copilot", "priority": None},
            {"name": "antigravity-a.json", "provider": "antigravity", "priority": 20},
            {"name": "claude-a.json", "provider": "claude"},
        ]

        with FakeManagementServer(auth_files) as server:
            priorities = ProviderPriorities.from_config(self.__config(server.port))
            assert priorities is not None
            priorities.apply()

        assert server.patches == [{"name": "copilot-a.json", "priority": 30}]

    def test_is_disabled_without_a_priority_section(self) -> None:
        assert ProviderPriorities.from_config("server:\n  port: 8317\n") is None

    def test_requires_a_management_secret(self) -> None:
        with pytest.raises(ValueError, match="secret-key"):
            ProviderPriorities.from_config("provider-priority:\n  copilot: 30\n")

    @staticmethod
    def __config(port: int) -> str:
        return (
            f"server:\n  port: {port}\n"
            'management:\n  secret-key: "secret"\n'
            "provider-priority:\n  Copilot: 30\n  antigravity: 20\n"
        )
