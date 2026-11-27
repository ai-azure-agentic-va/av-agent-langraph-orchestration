"""The ``list_workspaces`` tool (``v1.core.tools.databricks.workspaces``).

The registry is set through the process's snapshot; the run's ``configurable`` is replaced
on the ``run_workspace`` module. Every configured workspace is listed (access is the
access-control file's, not the mapping's), the chat's own is marked, and nothing calls
Databricks.

Runs standalone (``python test_databricks_workspace_tool.py``).
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

from databricks_test_support import run_tests

import v1.core.tools.databricks.run_workspace as rw
import v1.core.tools.databricks.workspaces as wt
from v1.core.tools.databricks.workspace_mapping import WORKSPACE_UNAVAILABLE_MESSAGE, Workspace, validate_entry
from v1.core.tools.databricks.workspaces import (
    LIST_WORKSPACES,
    SWITCH_HINT,
    build_workspace_tools,
    list_workspaces_payload,
)
from v1.core.tools.databricks.workspace_mapping import set_workspaces
from v1.core.tools.databricks import client as databricks_client

REGISTRY = {
    "dev": {
        "label": "Dev",
        "host": "https://adb-dev.azuredatabricks.net",
        "sql_warehouse_id": "w1",
    },
    "shared": {
        "label": "Shared",
        "host": "https://adb-shared.azuredatabricks.net",
        "sql_warehouse_id": "w3",
        "data_allowlist": "main.sales",
        "jobs_enabled": False,
    },
}


def _workspace(alias: str, entry: dict[str, Any]) -> Workspace:
    ws = validate_entry(alias, entry)
    assert isinstance(ws, Workspace), (alias, ws)
    return ws


@contextlib.contextmanager
def _run(configurable: dict | None, registry=REGISTRY):
    """A run with ``configurable`` over ``registry`` (in order)."""

    saved = rw.get_config
    set_workspaces(tuple(_workspace(a, e) for a, e in registry.items()))
    rw.get_config = lambda: {"configurable": configurable}
    try:
        yield
    finally:
        rw.get_config = saved
        set_workspaces(())


def test_lists_every_configured_workspace_in_order() -> None:
    with _run({"databricks_workspace": "dev"}):
        p = json.loads(list_workspaces_payload())
    assert p["status"] == "ok", p
    assert [w["alias"] for w in p["workspaces"]] == ["dev", "shared"], p
    assert [w["label"] for w in p["workspaces"]] == ["Dev", "Shared"], p
    assert [w["jobs_enabled"] for w in p["workspaces"]] == [True, False], p


def test_reads_the_workspaces_on_its_module() -> None:
    only = (_workspace("solo", REGISTRY["shared"]),)
    saved = wt.workspaces
    wt.workspaces = lambda: only
    try:
        with _run({}):
            p = json.loads(list_workspaces_payload())
    finally:
        wt.workspaces = saved
    assert [w["alias"] for w in p["workspaces"]] == ["solo"], p


def test_marks_current_workspace() -> None:
    with _run({"databricks_workspace": "dev"}):
        p = json.loads(list_workspaces_payload())
    assert p["current"] == "dev" and [w["current"] for w in p["workspaces"]] == [True, False]
    with _run({"databricks_workspace": "shared"}):
        p = json.loads(list_workspaces_payload())
    assert p["current"] == "shared" and [w["current"] for w in p["workspaces"]] == [False, True]


def test_unknown_saved_alias_gives_null_current() -> None:
    for alias in ("gone", "", 7):
        with _run({"databricks_workspace": alias}):
            p = json.loads(list_workspaces_payload())
        assert p["status"] == "ok" and p["current"] is None, (alias, p)
        assert [w["alias"] for w in p["workspaces"]] == ["dev", "shared"], (alias, p)
        assert not any(w["current"] for w in p["workspaces"]), (alias, p)


def test_no_configured_workspace_is_unavailable_payload() -> None:
    for configurable in ({}, {"databricks_workspace": "dev"}):
        with _run(configurable, {}):
            p = json.loads(list_workspaces_payload())
        assert p == {"status": "error", "message": WORKSPACE_UNAVAILABLE_MESSAGE}, p


def test_data_open_or_limited_and_no_hosts() -> None:
    with _run({"databricks_workspace": "dev"}):
        p = json.loads(list_workspaces_payload())
    assert {"open", "limited"} == {w["data"] for w in p["workspaces"]}, p
    assert [w["data"] for w in p["workspaces"]] == ["open", "limited"], p
    text = json.dumps(p)
    assert "host" not in text and "warehouse" not in text, text
    assert "azuredatabricks" not in text and "main.sales" not in text, text
    for w in p["workspaces"]:
        assert set(w) == {"label", "alias", "current", "jobs_enabled", "data"}, w


def test_makes_no_databricks_call() -> None:
    async def refuse(host: str):
        raise AssertionError(f"Databricks called for {host}")

    saved = databricks_client.app_workspace_client
    databricks_client.app_workspace_client = refuse
    try:
        with _run({"databricks_workspace": "dev"}):
            [tool] = build_workspace_tools()
            p = json.loads(tool.invoke({}))
    finally:
        databricks_client.app_workspace_client = saved
    assert p["status"] == "ok" and p["current"] == "dev", p


def test_switch_hint_text() -> None:
    assert SWITCH_HINT == "To use another workspace, choose it in the chat's workspace picker."
    with _run({"databricks_workspace": "dev"}):
        p = json.loads(list_workspaces_payload())
    assert p["switch_hint"] == "To use another workspace, choose it in the chat's workspace picker."


def test_tool_takes_no_arguments() -> None:
    [tool] = build_workspace_tools()
    assert LIST_WORKSPACES == "list_workspaces" and tool.name == LIST_WORKSPACES
    assert not tool.args, tool.args


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
