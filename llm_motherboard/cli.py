import os
from pathlib import Path
from string import Template

from class_argparse import ClassArgParser

from llm_motherboard.env import Env


class MotherboardCLI(ClassArgParser):
    def __init__(self) -> None:
        super().__init__(name="LLM Motherboard")
        self.__env = Env()

    def serve(self, arguments: list[str]) -> None:
        template_path = Path(self.__env.CLIPROXYAPI_CONFIG_TEMPLATE)
        config_path = Path(self.__env.CLIPROXYAPI_CONFIG)
        config_template = Template(template_path.read_text())
        config_path.write_text(config_template.substitute(os.environ))

        executable = self.__env.CLIPROXYAPI_EXECUTABLE
        command = [executable, "-config", str(config_path), *arguments]
        os.execv(executable, command)
