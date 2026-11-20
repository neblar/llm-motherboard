import os


class Env:
    @property
    def CLIPROXYAPI_EXECUTABLE(self) -> str:
        return os.environ["CLIPROXYAPI_EXECUTABLE"]

    @property
    def CLIPROXYAPI_CONFIG_TEMPLATE(self) -> str:
        return os.environ["CLIPROXYAPI_CONFIG_TEMPLATE"]

    @property
    def CLIPROXYAPI_CONFIG(self) -> str:
        return os.environ["CLIPROXYAPI_CONFIG"]

    @property
    def PRIORITY_SYNC_INTERVAL_SECONDS(self) -> float:
        return float(os.environ.get("PRIORITY_SYNC_INTERVAL_SECONDS", "10"))
