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
        message: dict[str, Any] = {"role": "assistant", "content": "OK"}
        if request.get("tools") and self.server.tool_calls:
            message["tool_calls"] = [{"function": {"name": "read_file"}}]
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
            assert b'<h1 id="page-title">Overview</h1>' in page
            assert b'href="#/overview"' in page
            assert b'href="#/components"' in page
            assert b'href="#/integrations"' in page
            assert b'id="connect-vscode"' in page
            assert b'href="/vscode-provider.vsix"' in page
            assert b"local (non-remote) VS Code window" in page
            assert b"Creating a one-time VS Code connection" in page
            assert b"watchVSCodePair" in page
            assert b"Live gateway models are ready in VS Code Chat" in page
            assert b"No response from VS Code" in page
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
            assert agent.wait(timeout=30) == 1
            assert self.__call(hub, "GET", "/components")[1] == b'{"components": []}'
        finally:
            agent.kill()
            hub.stop()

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
            assert agent.wait(timeout=30) != 0
            hub.stop()

    @staticmethod
    def __start_hub(api_port: int = 1) -> ComponentHub:
        config_text = (
            f"server:\n  port: {api_port}\n"
            'access:\n  api-keys:\n    - "client-key"\ncomponents:\n  port: 0\n'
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
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    @classmethod
    def __wait_for_component(cls, hub: ComponentHub, name: str) -> dict[str, Any]:
        deadline = time.time() + 15
        while time.time() < deadline:
            components = json.loads(cls.__call(hub, "GET", "/components")[1])
            for component in components["components"]:
                if component["name"] == name:
                    return component
            time.sleep(0.2)
        pytest.fail(f"component {name} never connected")
