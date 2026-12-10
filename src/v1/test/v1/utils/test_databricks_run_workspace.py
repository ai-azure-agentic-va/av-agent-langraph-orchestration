"""The run's Databricks workspace (``v1.core.tools.databricks.run_workspace``).

The workspaces are set through ``set_workspaces`` on
``v1.core.tools.databricks.workspace_mapping``; the run's ``configurable`` is replaced on the
``run_workspace`` module. Every configured workspace is usable; a saved alias that is no
longer configured is refused, never redirected to another workspace.

Runs standalone (``python test_databricks_run_workspace.py``) or under pytest.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

from databricks_test_support import routed_to, run_tests, valid_workspace

import v1.core.tools.databricks.run_workspace as rw
from v1.core.tools.databricks.workspace_mapping import (
    WORKSPACE_UNAVAILABLE_MESSAGE,
    WorkspaceUnavailable,
)
from v1.core.tools.databricks.routing import Routing, set_routing
from v1.core.tools.databricks.run_workspace import (
    WORKSPACE_KEY,
    chat_workspace,
    run_workspace,
    workspace_unavailable_payload,
)
from v1.core.tools.databricks.workspace_mapping import set_workspaces

TWO = {
    "claims": {"host": "https://adb-claims.azuredatabricks.net", "sql_warehouse_id": "w1"},
    "shared": {"host": "https://adb-shared.azuredatabricks.net", "sql_warehouse_id": "w2"},
}


@contextlib.contextmanager
def _run(
    configurable: dict | None,
    *,
    outside_run: bool = False,
    workspaces: dict[str, dict[str, Any]] = TWO,
):
    """A run with ``configurable`` over ``workspaces`` (in order)."""

    def fake_get_config() -> object:
        if outside_run:
            raise RuntimeError("Called get_config outside of a runnable context")
        return {"configurable": configurable}

    saved = rw.get_config
    set_workspaces(tuple(valid_workspace(a, e) for a, e in workspaces.items()))
    rw.get_config = fake_get_config
    try:
        yield
    finally:
        rw.get_config = saved
        set_workspaces(())


def _refused() -> None:
    try:
        result = run_workspace()
    except WorkspaceUnavailable as exc:
        assert str(exc) == WORKSPACE_UNAVAILABLE_MESSAGE, str(exc)
    else:
        raise AssertionError(f"expected WorkspaceUnavailable, got {result!r}")


def test_run_workspace_resolves_configurable_alias() -> None:
    assert WORKSPACE_KEY == "databricks_workspace"
    with _run({WORKSPACE_KEY: "claims"}):
        workspace, fallback = run_workspace()
        assert (workspace.alias, workspace.host, fallback) == ("claims", "https://adb-claims.azuredatabricks.net", False)
    with _run({WORKSPACE_KEY: "shared"}):
        workspace, fallback = run_workspace()
        assert (workspace.alias, fallback) == ("shared", False)
    # No alias (or "default"): the default (first) workspace, flagged as a fallback.
    for configurable in ({}, {WORKSPACE_KEY: None}, {WORKSPACE_KEY: "default"}, None):
        with _run(configurable):
            workspace, fallback = run_workspace()
            assert (workspace.alias, fallback) == ("claims", True), configurable
    # Outside a run: no alias, so the default.
    with _run(None, outside_run=True):
        workspace, fallback = run_workspace()
        assert (workspace.alias, fallback) == ("claims", True)
    # The default follows the mapping's order.
    reordered = {"shared": TWO["shared"], "claims": TWO["claims"]}
    with _run({}, workspaces=reordered):
        workspace, fallback = run_workspace()
        assert (workspace.alias, workspace.host, fallback) == ("shared", "https://adb-shared.azuredatabricks.net", True)


def test_run_workspace_stale_alias_refused() -> None:
    """A saved alias that is not configured is refused, never substituted."""

    # Removed from the config.
    with _run({WORKSPACE_KEY: "gone"}):
        _refused()
    # A malformed or blank alias is refused, not read as missing (which would fall back).
    for alias in (7, ["shared"], {"alias": "shared"}, "", "   "):
        with _run({WORKSPACE_KEY: alias}):
            _refused()
    # No workspace configured: refused, with or without an alias.
    for configurable in ({}, {WORKSPACE_KEY: "claims"}):
        with _run(configurable, workspaces={}):
            _refused()


def test_chat_workspace_ignores_routing() -> None:
    claims, shared = valid_workspace("claims", TWO["claims"]), valid_workspace("shared", TWO["shared"])
    with _run({WORKSPACE_KEY: "claims"}), routed_to("run-7"):
        assert run_workspace() == chat_workspace() == (claims, False)
        set_routing("run-7", Routing(workspace=shared, routed_from=claims, catalog="c"))
        assert run_workspace() == (shared, False)
        assert chat_workspace() == (claims, False)
        set_routing("run-7", None)
        assert run_workspace() == (claims, False)


def test_workspace_unavailable_payload() -> None:
    assert json.loads(workspace_unavailable_payload()) == {
        "status": "error",
        "message": WORKSPACE_UNAVAILABLE_MESSAGE,
    }


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
