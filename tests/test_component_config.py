import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest
import yaml

from llm_motherboard.component_config import ComponentConfig, import_database
from llm_motherboard.components import ComponentError, ComponentRegistry
from llm_motherboard.integrations import IntegrationStore
from llm_motherboard.summaries import SummaryStore

HTTP_API = {
    "name": "datadog",
    "type": "http",
    "base_url": "https://api.datadoghq.com/api/v1/",
    "headers": {"DD-API-KEY": "secret"},
}


def test_everything_survives_a_restart_in_one_owner_only_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "components.yaml"
    config = ComponentConfig(str(path))
    registry = ComponentRegistry(60, config)
    registry.register("frd-tool", "/home/workspace", {"read", "exec"})
    IntegrationStore(config).create(HTTP_API)
    summaries = SummaryStore(config)
    summaries.save("frd-tool", "A fraud tool.\n\n### Capabilities\n- x", "fp", "m")
    summaries.set_model("m")

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    restarted = ComponentConfig(str(path))
    assert [item["name"] for item in IntegrationStore(restarted).list()] == ["datadog"]
    assert IntegrationStore(restarted).get("datadog")["headers"] == {
        "DD-API-KEY": "secret"
    }
    assert SummaryStore(restarted).get("frd-tool")["headline"] == "A fraud tool."
    assert SummaryStore(restarted).model() == "m"
    projects = ComponentRegistry(60, restarted).disconnected()
    assert [(item["name"], item["root"], item["allow"]) for item in projects] == [
        ("frd-tool", "/home/workspace", ["exec", "read"])
    ]


def test_hand_edited_file_is_loaded(tmp_path: Path) -> None:
    path = tmp_path / "components.yaml"
    path.write_text(
        "integrations:\n"
        "  splunk:\n"
        "    type: http\n"
        "    base_url: https://splunk.example/\n"
    )
    store = IntegrationStore(ComponentConfig(str(path)))
    assert store.get("splunk")["allow_methods"] == ["GET"]


@pytest.mark.parametrize(
    "text, message",
    [
        ("- a\n", "mapping"),
        ("unknown: {}\n", "unknown section"),
        ("projects: []\n", "projects must be a mapping"),
    ],
)
def test_invalid_file_fails_loudly(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "components.yaml"
    path.write_text(text)
    with pytest.raises(ValueError, match=message):
        ComponentConfig(str(path))


def test_invalid_integration_fails_loudly(tmp_path: Path) -> None:
    path = tmp_path / "components.yaml"
    path.write_text("integrations:\n  bad:\n    type: ftp\n")
    with pytest.raises(ValueError, match="integrations.bad: type"):
        IntegrationStore(ComponentConfig(str(path)))


def test_forget_removes_project_but_not_a_connected_one(tmp_path: Path) -> None:
    registry = ComponentRegistry(60, ComponentConfig(str(tmp_path / "c.yaml")))
    registry.register("live", "/a", {"read"})
    registry.register("gone", "/b", {"read"})
    registry.remove("gone")
    with pytest.raises(ComponentError) as error:
        registry.forget("live")
    assert error.value.status == 409
    registry.forget("gone")
    with pytest.raises(ComponentError) as error:
        registry.forget("gone")
    assert error.value.status == 404
    assert registry.disconnected() == []


def test_imports_legacy_database_tables_once(tmp_path: Path) -> None:
    database = tmp_path / "history.sqlite"
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            "CREATE TABLE integration_components "
            "(name TEXT, type TEXT, config TEXT, created_at REAL, updated_at REAL)"
        )
        connection.execute(
            "INSERT INTO integration_components VALUES (?, 'http', ?, 1, 2)",
            ("datadog", json.dumps({**HTTP_API, "allow_methods": ["GET"]})),
        )
        connection.execute(
            "CREATE TABLE component_summaries (name TEXT, summary TEXT, "
            "fingerprint TEXT, dirty INTEGER, dirty_reason TEXT, model TEXT, "
            "generated_at REAL, updated_at REAL, error TEXT, error_at REAL)"
        )
        connection.execute(
            "INSERT INTO component_summaries "
            "VALUES ('frd-tool', 'Old', '', 1, 'exec job', 'm', 1, 2, '', NULL)"
        )
        connection.execute("CREATE TABLE summary_settings (key TEXT, value TEXT)")
        connection.execute("INSERT INTO summary_settings VALUES ('model', 'm')")
    connection.close()
    path = tmp_path / "components.yaml"
    path.write_text("summaries:\n  frd-tool:\n    summary: Kept\n")

    import_database(ComponentConfig(str(path)), str(database))

    saved = yaml.safe_load(path.read_text())
    assert saved["integrations"]["datadog"]["created_at"] == 1
    assert "name" not in saved["integrations"]["datadog"]
    assert saved["summaries"] == {"frd-tool": {"summary": "Kept"}}
    assert saved["settings"] == {"summary-model": "m"}
    connection = sqlite3.connect(database)
    assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []
    connection.close()
