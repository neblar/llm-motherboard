import os

from class_argparse import ClassArgParser


class MotherboardCLI(ClassArgParser):
    def __init__(self) -> None:
        super().__init__(name="LLM Motherboard")

    def serve(self, arguments: list[str]) -> None:
        executable = "/CLIProxyAPI/CLIProxyAPI"
        command = [
            executable,
            "--config",
            "/etc/motherboard/config.yaml",
            *arguments,
        ]
        os.execv(executable, command)
