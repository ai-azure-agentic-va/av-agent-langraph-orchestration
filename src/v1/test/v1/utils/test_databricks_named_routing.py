"""Switching a run to a Databricks workspace by name, and keeping it for the chat.

Covers :func:`routing.find_workspace`, the thread memory (:func:`routing.remember_workspace`,
:func:`routing.remembered_workspace`) and the ``switch_workspace`` tool end to end over the
real router (``routed_run``: the catalog index and Databricks clients are fakes).
Runs standalone (``python test_databricks_named_routing.py``) or under pytest.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from databricks_test_support import ROUTING_INDEX, routed_run, run_tests

import v1.core.tools.databricks.routing as routing
import v1.core.tools.databricks.run_workspace as rw
import v1.core.tools.databricks.sql.selection as sql_selection
from v1.core.tools.databricks.sql.tools import build_sql_tools
from v1.core.tools.databricks.workspaces import build_workspace_tools, list_workspaces_payload

DEV = SimpleNamespace(alias="dev", label="Dev")
RPL = SimpleNamespace(alias="dbw-ops", label="dbw-ops")
PROD = SimpleNamespace(alias="prod", label="Production")
CONFIGURED = (DEV, RPL, PROD)


def _found(name: str) -> str | None:
    ws = routing.find_workspace(name, CONFIGURED)
    return ws.alias if ws else None


# -- find_workspace ------------------------------------------------------------------


def test_finds_a_workspace_by_alias_or_label_in_any_case():
    assert _found("dbw-ops") == "dbw-ops"
    assert _found(" DBW-OPS ") == "dbw-ops"
    assert _found("`dbw-ops`") == "dbw-ops"
    assert _found("Dev") == "dev"
    assert _found("production") == "prod"
    assert _found("prod") == "prod"


def test_finds_only_whole_names():
    for name in ("", " ", "dbw", "dbw-ops2", "use dbw-ops", "dev.sales.orders", "developer"):
        assert _found(name) is None, name


# -- thread memory -------------------------------------------------------------------


def test_thread_keeps_the_named_workspace_while_the_chat_stays():
    routing.forget_thread("t1")
    routing.remember_workspace("t1", DEV, RPL)
    assert routing.remembered_workspace("t1", DEV, CONFIGURED) is RPL
    # Naming the chat's own workspace forgets the choice.
    routing.remember_workspace("t1", DEV, DEV)
    assert routing.remembered_workspace("t1", DEV, CONFIGURED) is None


def test_thread_forgets_when_the_chat_workspace_changes_or_the_workspace_goes():
    routing.remember_workspace("t2", DEV, RPL)
    assert routing.remembered_workspace("t2", PROD, CONFIGURED) is None
    assert routing.remembered_workspace("t2", DEV, CONFIGURED) is None  # dropped for good
    routing.remember_workspace("t3", DEV, RPL)
    assert routing.remembered_workspace("t3", DEV, (DEV, PROD)) is None


def test_thread_memory_is_bounded():
    with patch.object(routing, "MAX_THREADS", 2):
        for t in ("a", "b", "c"):
            routing.remember_workspace(t, DEV, RPL)
        assert routing.remembered_workspace("a", DEV, CONFIGURED) is None
        assert routing.remembered_workspace("c", DEV, CONFIGURED) is RPL
    for t in ("b", "c"):
        routing.forget_thread(t)


# -- end to end ----------------------------------------------------------------------


@contextlib.contextmanager
def _chat(index: Any = ROUTING_INDEX, thread_id: str = "thread-1") -> Iterator[Any]:
    """A chat on Dev in thread ``thread_id``; ``run.turn(workspace=..., table=...)`` starts
    a new run, calls ``switch_workspace`` with what is given (nothing: no switch) and
    returns the workspace ``run_sql`` used."""

    routing.forget_thread(thread_id)
    with routed_run(index, run_id="r0") as run:
        config = {
            "metadata": {"run_id": "r0"},
            "configurable": {"databricks_workspace": "dev", "thread_id": thread_id},
        }
        counter = iter(range(1, 1000))

        async def turn(**switch: str) -> str:
            routing.set_routing(config["metadata"]["run_id"], None)
            config["metadata"]["run_id"] = f"r{next(counter)}"
            if switch:
                _, tool = build_workspace_tools()
                result = json.loads(await tool.ainvoke(switch))
                assert result["status"] == "ok", result
            sql = run.tools(build_sql_tools)["run_sql"]
            return json.loads(await sql.ainvoke({"query": "SELECT 1"}))["workspace"]

        config["configurable"]["langgraph_auth_user"] = run.auth_user
        with (
            patch.object(routing, "get_config", lambda: config),
            patch.object(rw, "get_config", lambda: config),
            patch.object(sql_selection, "get_config", lambda: config),
        ):
            run.turn, run.config = turn, config
            try:
                yield run
            finally:
                routing.set_routing(config["metadata"]["run_id"], None)
                routing.forget_thread(thread_id)


async def test_switch_by_name_moves_the_run_and_sticks_for_the_chat():
    with _chat() as run:
        assert await run.turn() == "Dev"
        assert await run.turn(workspace="dbw-ops") == "dbw-ops"
        assert routing.current_routing().reason == routing.BY_NAME
        # The next run, with no switch, stays on dbw-ops.
        assert await run.turn() == "dbw-ops"
        assert routing.current_routing().reason == routing.BY_THREAD
        payload = json.loads(list_workspaces_payload())
        assert payload["current"] == "dev" and payload["effective"] == "dbw-ops", payload
        # Switching to Dev goes back, and it stays back.
        assert await run.turn(workspace="Dev") == "Dev"
        assert await run.turn() == "Dev"


async def test_a_table_routes_from_the_named_workspace():
    with _chat() as run:
        assert await run.turn(workspace="dbw-ops") == "dbw-ops"
        # main is Dev's catalog: the table wins for this run...
        assert await run.turn(table="main.s.t") == "Dev"
        # ...and the chat is still on dbw-ops after it.
        assert await run.turn() == "dbw-ops"
        # A table dbw-ops has keeps the run there.
        assert await run.turn(table="ops_raw_dev.s.t") == "dbw-ops"


async def test_changing_the_chat_workspace_drops_the_named_one():
    with _chat() as run:
        assert await run.turn(workspace="dbw-ops") == "dbw-ops"
        run.config["configurable"]["databricks_workspace"] = "dbw-ops"
        assert await run.turn() == "dbw-ops"
        run.config["configurable"]["databricks_workspace"] = "dev"
        assert await run.turn() == "Dev"


async def test_without_a_thread_id_the_switch_lasts_one_run():
    with _chat() as run:
        del run.config["configurable"]["thread_id"]
        assert await run.turn(workspace="dbw-ops") == "dbw-ops"
        assert await run.turn() == "Dev"


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
