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
