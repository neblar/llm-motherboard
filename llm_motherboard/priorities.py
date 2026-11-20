import json
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any

import yaml


class ProviderPriorities:
    __SECTION = "provider-priority"
    __DEFAULT_PORT = 8317
    __AUTH_FILES_PATH = "/v0/management/auth-files"
    __AUTH_FILE_FIELDS_PATH = "/v0/management/auth-files/fields"

    def __init__(self, base_url: str, secret: str, priorities: dict[str, int]) -> None:
        self.__base_url = base_url
        self.__secret = secret
        self.__priorities = priorities

    @classmethod
    def from_config(cls, config_text: str) -> "ProviderPriorities | None":
        config = yaml.safe_load(config_text) or {}
        section = config.get(cls.__SECTION)
        if not section:
            return None
        if not cls.__is_priority_mapping(section):
            raise ValueError(f"{cls.__SECTION} must map provider names to integers")

        secret = str((config.get("management") or {}).get("secret-key") or "").strip()
        if not secret:
            raise ValueError(f"{cls.__SECTION} requires management.secret-key")
        port = (config.get("server") or {}).get("port") or cls.__DEFAULT_PORT
        priorities = {
            str(provider).strip().lower(): priority
            for provider, priority in section.items()
        }
        return cls(f"http://127.0.0.1:{port}", secret, priorities)

    def apply(self) -> None:
        auth_files = self.__request("GET", self.__AUTH_FILES_PATH).get("files") or []
        for auth_file in auth_files:
            self.__apply_to(auth_file)

    def try_apply(self) -> None:
        try:
            self.apply()
        except (OSError, ValueError, KeyError) as error:
            if not self.__is_proxy_starting(error):
                print(f"Could not apply provider priorities: {error}", file=sys.stderr)

    def __apply_to(self, auth_file: dict[str, Any]) -> None:
        provider = str(auth_file.get("provider") or auth_file.get("type") or "")
        priority = self.__priorities.get(provider.lower())
        if priority is None or auth_file.get("priority") == priority:
            return
        name = auth_file["name"]
        self.__request(
            "PATCH", self.__AUTH_FILE_FIELDS_PATH, {"name": name, "priority": priority}
        )
        print(
            f"Set priority {priority} on {provider} credential {name}", file=sys.stderr
        )

    def __request(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        request = urllib.request.Request(
            self.__base_url + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self.__secret}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            content = response.read()
        return json.loads(content) if content else {}

    @staticmethod
    def __is_priority_mapping(section: Any) -> bool:
        return isinstance(section, Mapping) and all(
            isinstance(priority, int) and not isinstance(priority, bool)
            for priority in section.values()
        )

    @staticmethod
    def __is_proxy_starting(error: Exception) -> bool:
        return isinstance(error, urllib.error.URLError) and isinstance(
            error.reason, ConnectionRefusedError
        )
