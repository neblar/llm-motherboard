import os
from pathlib import Path
from string import Template

from class_argparse import ClassArgParser


class MotherboardCLI(ClassArgParser):
    def __init__(self) -> None:
        super().__init__(name="LLM Motherboard")

    def serve(self, arguments: list[str]) -> None:
        config_template = Template(Path("/CLIProxyAPI/config.yaml").read_text())
        Path("/data/config.yaml").write_text(config_template.substitute(os.environ))

        executable = "/CLIProxyAPI/CLIProxyAPI"
        command = [executable, "-config", str(rendered_config), *arguments]
        os.execv(executable, command)
