import os
import signal
import subprocess
import sys
from pathlib import Path
from string import Template

from class_argparse import ClassArgParser

from llm_motherboard.env import Env
from llm_motherboard.hub import ComponentHub
from llm_motherboard.priorities import ProviderPriorities


class MotherboardCLI(ClassArgParser):
    def __init__(self) -> None:
        super().__init__(name="LLM Motherboard")
        self.__env = Env()

    def serve(self, arguments: list[str]) -> None:
        template_path = Path(self.__env.CLIPROXYAPI_CONFIG_TEMPLATE)
        config_path = Path(self.__env.CLIPROXYAPI_CONFIG)
        config_template = Template(template_path.read_text())
        config_text = config_template.substitute(os.environ)
        config_path.write_text(config_text)
        priorities = ProviderPriorities.from_config(config_text)
        hub = ComponentHub.from_config(config_text)

        executable = self.__env.CLIPROXYAPI_EXECUTABLE
        command = [executable, "-config", str(config_path), *arguments]
        if priorities is None and hub is None:
            os.execv(executable, command)
        if hub is not None:
            hub.start()
        sys.exit(self.__supervise(command, priorities))

    def __supervise(
        self, command: list[str], priorities: ProviderPriorities | None
    ) -> int:
        self.__proxy = subprocess.Popen(command)
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, self.__forward_signal)

        interval = self.__env.PRIORITY_SYNC_INTERVAL_SECONDS
        while True:
            try:
                return self.__proxy.wait(timeout=interval)
            except subprocess.TimeoutExpired:
                if priorities is not None:
                    priorities.try_apply()

    def __forward_signal(self, signum: int, _frame: object) -> None:
        self.__proxy.send_signal(signum)
