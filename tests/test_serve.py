import subprocess
import sys
from pathlib import Path


class TestServe:
    def test_renders_config_and_starts_proxy(self, tmp_path: Path) -> None:
        template = tmp_path / "template.yaml"
        template.write_text('api-keys:\n  - "${CLIENT_API_KEY}"\n')
        config = tmp_path / "config.yaml"
        executable = tmp_path / "CLIProxyAPI"
        arguments_file = tmp_path / "proxy-args"
        executable.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$0" "$@" > "{arguments_file}"\n'
        )
        executable.chmod(0o755)

        subprocess.run(
            [sys.executable, "-m", "llm_motherboard", "serve"],
            env={
                "CLIENT_API_KEY": "test-key",
                "CLIPROXYAPI_CONFIG_TEMPLATE": str(template),
                "CLIPROXYAPI_CONFIG": str(config),
                "CLIPROXYAPI_EXECUTABLE": str(executable),
            },
            check=True,
        )

        rendered = config.read_text()
        assert rendered == 'api-keys:\n  - "test-key"\n'
        arguments = arguments_file.read_text().splitlines()
        assert arguments == [str(executable), "-config", str(config)]

    def test_supervises_proxy_when_provider_priorities_are_configured(
        self, tmp_path: Path
    ) -> None:
        template = tmp_path / "template.yaml"
        template.write_text(
            'management:\n  secret-key: "${MANAGEMENT_SECRET_KEY}"\n'
            "provider-priority:\n  copilot: 30\n"
        )
        config = tmp_path / "config.yaml"
        executable = tmp_path / "CLIProxyAPI"
        executable.write_text("#!/bin/sh\nsleep 0.3\nexit 3\n")
        executable.chmod(0o755)

        result = subprocess.run(
            [sys.executable, "-m", "llm_motherboard", "serve"],
            env={
                "MANAGEMENT_SECRET_KEY": "secret",
                "CLIPROXYAPI_CONFIG_TEMPLATE": str(template),
                "CLIPROXYAPI_CONFIG": str(config),
                "CLIPROXYAPI_EXECUTABLE": str(executable),
                "PRIORITY_SYNC_INTERVAL_SECONDS": "0.1",
            },
        )

        assert result.returncode == 3
        assert 'secret-key: "secret"' in config.read_text()
