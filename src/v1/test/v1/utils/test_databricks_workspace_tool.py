"""The ``list_workspaces`` and ``switch_workspace`` tools
(``v1.core.tools.databricks.workspaces``).

The registry is set through the process's snapshot; the run's config is replaced on the
``run_workspace`` (and, for switching, ``routing``) module. Every configured workspace is
listed (access is the access-control file's, not the mapping's), the chat's own is marked,
and nothing calls Databricks. A switch by name lasts for the chat's thread; one by table
asks the router (``route_run``, faked here; its own tests cover the catalog index).

Runs standalone (``python test_databricks_workspace_tool.py``).
"""

from __future__ import annotations

import contextlib
import json
from unittest.mock import patch

from databricks_test_support import routed_to, run_async, run_tests, valid_workspace

import v1.core.tools.databricks.routing as routing
import v1.core.tools.databricks.run_workspace as rw
import v1.core.tools.databricks.workspaces as wt
from v1.core.tools.databricks.workspace_mapping import WORKSPACE_UNAVAILABLE_MESSAGE
from v1.core.tools.databricks.workspaces import (
    LIST_WORKSPACES,
    NAME_UNKNOWN_MESSAGE,
    ONE_ARGUMENT_MESSAGE,
    SWITCH_HINT,
    SWITCH_WORKSPACE,
    TABLE_NAME_MESSAGE,
    build_workspace_tools,
    list_workspaces_payload,
    switch_workspace_payload,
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


@contextlib.contextmanager
def _run(configurable: dict | None, registry=REGISTRY):
    """A run with ``configurable`` over ``registry`` (in order)."""

    saved = rw.get_config
    set_workspaces(tuple(valid_workspace(a, e) for a, e in registry.items()))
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
    only = (valid_workspace("solo", REGISTRY["shared"]),)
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

    saved = databricks_client.workspace_client
    databricks_client.workspace_client = refuse
    try:
        with _run({"databricks_workspace": "dev"}):
            listing, _ = build_workspace_tools()
            p = json.loads(listing.invoke({}))
    finally:
        databricks_client.workspace_client = saved
    assert p["status"] == "ok" and p["current"] == "dev", p


def test_switch_hint_text() -> None:
    assert SWITCH_HINT == (
        'To use another workspace, ask for it by name (for example "use dbw-ops"); '
        "the chat keeps using it until you switch again."
    )
    with _run({"databricks_workspace": "dev"}):
        p = json.loads(list_workspaces_payload())
    assert p["switch_hint"] == SWITCH_HINT


def test_tool_names_and_arguments() -> None:
    listing, switch = build_workspace_tools()
    assert LIST_WORKSPACES == "list_workspaces" and listing.name == LIST_WORKSPACES
    assert not listing.args, listing.args
    assert SWITCH_WORKSPACE == "switch_workspace" and switch.name == SWITCH_WORKSPACE
    assert set(switch.args) == {"workspace", "table"}, switch.args



def test_list_workspaces_effective() -> None:
    """``current`` is always the chat's workspace; ``effective`` is the one the run uses."""

    import v1.core.tools.databricks.routing as routing

    dev = valid_workspace("dev", REGISTRY["dev"])
    shared = valid_workspace("shared", REGISTRY["shared"])
    with _run({"databricks_workspace": "dev"}), routed_to("r-list"):
        p = json.loads(list_workspaces_payload())
        assert p["current"] == "dev" and p["effective"] == "dev", p
        routing.set_routing(
            "r-list", routing.Routing(workspace=shared, routed_from=dev, catalog="main")
        )
        p = json.loads(list_workspaces_payload())
    assert p["current"] == "dev" and p["effective"] == "shared", p
    assert [w["current"] for w in p["workspaces"]] == [True, False], p


def test_description_mentions_effective() -> None:
    assert "`effective`" in wt.LIST_DESCRIPTION
    assert "differs from `current`" in wt.LIST_DESCRIPTION


# -- switch_workspace ------------------------------------------------------------------


@contextlib.contextmanager
def _chat(alias: str = "dev", *, thread_id: str | None = "t-switch", run_id: str = "r-s1"):
    """A run ``run_id`` in thread ``thread_id`` whose chat is on ``alias``; yields the run's
    config (change ``metadata.run_id`` to start the next run)."""

    config = {
        "metadata": {"run_id": run_id},
        "configurable": {"databricks_workspace": alias, "thread_id": thread_id},
    }
    if thread_id is not None:
        routing.forget_thread(thread_id)
    set_workspaces(tuple(valid_workspace(a, e) for a, e in REGISTRY.items()))
    try:
        with (
            patch.object(rw, "get_config", lambda: config),
            patch.object(routing, "get_config", lambda: config),
        ):
            yield config
    finally:
        set_workspaces(())
        routing._routes.clear()
        if thread_id is not None:
            routing.forget_thread(thread_id)


def _switch(**kwargs: str | None) -> dict:
    return json.loads(run_async(switch_workspace_payload(**kwargs)))


def test_switch_by_alias_or_label_moves_the_run() -> None:
    for name in ("shared", "Shared", " SHARED ", "`shared`"):
        with _chat():
            p = _switch(workspace=name)
            assert p == {
                "status": "ok",
                "workspace": "Shared",
                "alias": "shared",
                "switched_from": "Dev",
                "switched": True,
                "jobs_enabled": False,
            }, (name, p)
            assert rw.run_workspace()[0].alias == "shared"
            assert rw.chat_workspace()[0].alias == "dev"


def test_switch_by_name_is_kept_for_the_chat() -> None:
    with _chat() as config:
        _switch(workspace="shared")
        config["metadata"]["run_id"] = "r-s2"  # the user's next message
        routed = routing.current_routing()
        assert routed is not None and routed.reason == routing.BY_THREAD, routed
        assert rw.run_workspace()[0].alias == "shared"
        assert json.loads(list_workspaces_payload())["effective"] == "shared"
        # Switching back to the chat's own workspace forgets the choice.
        p = _switch(workspace="dev")
        assert p["alias"] == "dev" and p["switched"] is False, p
        assert rw.run_workspace()[0].alias == "dev"
        config["metadata"]["run_id"] = "r-s3"
        assert routing.current_routing() is None
        assert rw.run_workspace()[0].alias == "dev"


def test_switch_without_a_thread_lasts_the_run() -> None:
    with _chat(thread_id=None) as config:
        assert _switch(workspace="shared")["switched"] is True
        assert rw.run_workspace()[0].alias == "shared"
        config["metadata"]["run_id"] = "r-s2"
        assert rw.run_workspace()[0].alias == "dev"


def test_thread_choice_drops_when_the_chat_workspace_changes() -> None:
    with _chat() as config:
        _switch(workspace="shared")
        config["metadata"]["run_id"] = "r-s2"
        config["configurable"]["databricks_workspace"] = "shared"  # picked in the picker
        assert routing.current_routing() is None
        config["configurable"]["databricks_workspace"] = "dev"
        assert routing.current_routing() is None  # forgotten for good


def test_switch_unknown_name_is_rejected_with_the_aliases() -> None:
    with _chat():
        p = _switch(workspace="prod")
        assert p == {
            "status": "rejected",
            "message": NAME_UNKNOWN_MESSAGE,
            "workspaces": ["dev", "shared"],
        }, p
        assert rw.run_workspace()[0].alias == "dev"


def test_switch_needs_exactly_one_argument() -> None:
    with _chat():
        for kwargs in ({}, {"workspace": " ", "table": ""}, {"workspace": "shared", "table": "a.b.c"}):
            p = _switch(**kwargs)
            assert p == {"status": "rejected", "message": ONE_ARGUMENT_MESSAGE}, (kwargs, p)
        assert routing.current_routing() is None


def test_switch_by_table_asks_the_router() -> None:
    dev = valid_workspace("dev", REGISTRY["dev"])
    shared = valid_workspace("shared", REGISTRY["shared"])
    asked: list[list[str]] = []

    async def fake_route_run(names):
        asked.append(list(names))
        if names[0].startswith("main."):
            return None  # the run's workspace has it
        routed = routing.Routing(workspace=shared, routed_from=dev, catalog="cat")
        routing.set_routing("r-s1", routed)
        return routed

    with _chat(), patch.object(routing, "route_run", fake_route_run):
        p = _switch(table="main.sales.orders")
        assert p["alias"] == "dev" and p["switched"] is False, p
        p = _switch(table="cat.s.t")
        assert p["alias"] == "shared" and p["switched"] is True, p
        assert _switch(table="s.t") == {"status": "rejected", "message": TABLE_NAME_MESSAGE}
    assert asked == [["main.sales.orders"], ["cat.s.t"]], asked


def test_switch_with_a_refused_chat_workspace_is_unavailable() -> None:
    with _chat("gone"):
        p = _switch(workspace="shared")
    assert p == {"status": "error", "message": WORKSPACE_UNAVAILABLE_MESSAGE}, p


def test_switch_tool_invokes_async() -> None:
    with _chat():
        _, switch = build_workspace_tools()
        p = json.loads(run_async(switch.ainvoke({"workspace": "Shared"})))
    assert p["alias"] == "shared", p


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
