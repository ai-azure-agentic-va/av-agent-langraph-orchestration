"""Routing a run to the workspace that owns a named table's catalog
(``v1.core.tools.databricks.routing``).

The run's config is replaced on both the ``routing`` and ``run_workspace`` modules; the
catalog index and the by-name fallback (``locate_catalog``) are replaced on the ``routing``
module.

Runs standalone (``python test_databricks_routing.py``) or under pytest.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

from databricks_test_support import captured_logs, databricks_session, routed_to, run_tests, valid_workspace

import v1.core.tools.databricks.catalog_index as ci
import v1.core.tools.databricks.routing as routing
import v1.core.tools.databricks.run_workspace as rw
from v1.core.tools.databricks.client import DatabricksCaller
from v1.core.tools.databricks.routing import (
    Routing,
    catalog_of,
    choose,
    current_routing,
    current_run_id,
    route_run,
    set_routing,
)
from v1.core.tools.databricks.run_workspace import WORKSPACE_KEY, chat_workspace, run_workspace
from v1.core.tools.databricks.workspace_mapping import Workspace, set_workspaces


def _workspace(alias: str, n: int) -> Workspace:
    entry = {"host": f"https://adb-{n}.azuredatabricks.net", "sql_warehouse_id": f"w{n}"}
    return valid_workspace(alias, entry)


DEV = _workspace("dev", 1)
RPL = _workspace("dbw-ops", 2)
OTHER = _workspace("other", 3)
INDEX = {"dev": frozenset({"main"}), "dbw-ops": frozenset({"ops_raw_dev"}), "other": frozenset({"other_cat"})}


@contextlib.contextmanager
def _run(
    run_id: str | None = "r1",
    alias: str | None = "dev",
    *,
    index: Mapping[str, frozenset[str]] | None = INDEX,
    configured: tuple[Workspace, ...] = (DEV, RPL, OTHER),
    probes: Mapping[str, bool | None] | None = None,
    slow: bool = False,
):
    """A run ``run_id`` whose chat is on ``alias``, over ``configured`` with ``index``.

    ``probes`` is each workspace's by-name answer for the catalog ``locate_catalog`` is
    asked for (True: found or its own refusal; False: NotFound; None: unknown); each call's
    catalog is recorded in ``seen["located"]`` and its budget in ``seen["budgets"]``. With
    ``slow`` every lookup hangs until its budget runs out."""

    seen: dict[str, Any] = {"index_calls": 0, "refresh": [], "located": [], "budgets": []}

    def fake_get_config() -> object:
        config: dict[str, Any] = {"configurable": {WORKSPACE_KEY: alias}}
        if run_id is not None:
            config["metadata"] = {"run_id": run_id}
        return config

    async def fake_index(caller, *, now=None, refresh=True):
        seen["index_calls"] += 1
        seen["caller"] = caller
        seen["refresh"].append(refresh)
        return None if index is None else dict(index)

    async def fake_locate(caller, catalog, *, now=None, budget=None):
        seen["located"].append(catalog)
        seen["budgets"].append(budget)
        if slow:
            await asyncio.sleep(budget)
        return frozenset(a for a, found in (probes or {}).items() if found is True)

    set_workspaces(configured)
    try:
        with (
            patch.object(rw, "get_config", fake_get_config),
            patch.multiple(
                routing,
                get_config=fake_get_config,
                catalog_index=fake_index,
                locate_catalog=fake_locate,
            ),
        ):
            yield seen
    finally:
        set_workspaces(())
        routing._routes.clear()


# -- catalog_of ----------------------------------------------------------------------


def test_catalog_of_variants():
    assert catalog_of("ops_raw_dev.demo_sales_synth.customerorders") == "ops_raw_dev"
    assert catalog_of("`OPS_RAW_DEV`.x.y") == "ops_raw_dev"
    assert catalog_of("schema.table") is None
    assert catalog_of("a.b.c.d") is None
    assert catalog_of("table") is None
    assert catalog_of("`unbalanced.x.y") is None
    assert catalog_of("a..c") is None


# -- choose --------------------------------------------------------------------------


def test_stays_when_chat_workspace_has_catalog():
    assert choose("shared", DEV, {"dev": {"shared"}, "dbw-ops": {"shared"}}, [DEV, RPL]) is None


def test_routes_to_only_owner():
    assert choose("ops_raw_dev", DEV, {"dev": {"main"}, "dbw-ops": {"ops_raw_dev"}}, [DEV, RPL]) is RPL


def test_tie_goes_to_mapping_order():
    index = {"dev": {"main"}, "dbw-ops": {"both"}, "other": {"both"}}
    assert choose("both", DEV, index, [DEV, RPL, OTHER]) is RPL
    assert choose("both", DEV, index, [DEV, OTHER, RPL]) is OTHER


def test_unknown_catalog_stays():
    assert choose("nowhere", DEV, {"dev": {"main"}, "dbw-ops": {"ops_raw_dev"}}, [DEV, RPL]) is None


def test_stays_when_chat_workspace_not_indexed():
    assert choose("ops_raw_dev", DEV, {"dbw-ops": {"ops_raw_dev"}}, [DEV, RPL]) is None


# -- route_run -----------------------------------------------------------------------


async def test_route_run_sets_effective_workspace():
    with _run("r1", "dev") as seen, captured_logs("v1.core.tools.databricks.routing") as logs:
        assert current_run_id() == "r1"
        assert current_routing() is None
        assert run_workspace() == (DEV, False)
        routed = await route_run(["main.s.t", "schema.table", "ops_raw_dev.s.t"])
        assert routed == Routing(workspace=RPL, routed_from=DEV, catalog="ops_raw_dev"), routed
        assert current_routing() == routed
        assert run_workspace() == (RPL, False)
        assert chat_workspace() == (DEV, False)
        assert seen["caller"] is None  # no signed-in caller outside a real run
        assert "databricks_workspace_routed from=dev to=dbw-ops reason=table" in logs.messages, logs.messages
        assert not any("ops_raw_dev" in m for m in logs.messages), logs.messages


async def test_route_run_settled_by_stored_index_does_not_refresh():
    with _run("r1", "dev") as seen:
        assert await route_run(["main.s.t", "`MAIN`.x.y"]) is None
        assert seen["refresh"] == [False]  # dev has every named catalog: no listing


async def test_route_run_refreshes_when_stored_index_cannot_settle():
    with _run("r1", "dev") as seen:
        routed = await route_run(["main.s.t", "ops_raw_dev.s.t"])
        assert routed is not None and routed.workspace is RPL
        assert seen["refresh"] == [False, True]
    with _run("r1", "dev", index={"dbw-ops": frozenset({"main"})}) as seen:
        assert await route_run(["main.s.t"]) is None  # dev not indexed yet
        assert seen["refresh"] == [False, True]


async def test_a_later_switch_replaces_the_first():
    with _run("r1", "dev"):
        first = await route_run(["ops_raw_dev.s.t"])
        assert first is not None and first.workspace is RPL
        again = await route_run(["other_cat.s.t"])
        assert again == Routing(workspace=OTHER, routed_from=DEV, catalog="other_cat"), again
        assert run_workspace() == (OTHER, False)


async def test_route_run_starts_from_the_run_workspace():
    with _run("r1", "dev") as seen:
        assert await route_run(["ops_raw_dev.s.t"]) is not None
        # dbw-ops has it: the run stays there, settled by the stored index.
        seen["refresh"].clear()
        assert await route_run(["ops_raw_dev.x.y"]) is None
        assert seen["refresh"] == [False]
        assert run_workspace() == (RPL, False)
        # A table back in dev moves the run back (the chat's own workspace).
        back = await route_run(["main.s.t"])
        assert back == Routing(workspace=DEV, routed_from=DEV, catalog="main"), back
        assert run_workspace() == (DEV, False)


async def test_route_run_without_index_does_nothing():
    with _run("r1", "dev", index=None):
        assert await route_run(["ops_raw_dev.s.t"]) is None
        assert current_routing() is None
        assert run_workspace() == (DEV, False)


UNLISTED = {"dev": frozenset({"main"}), "dbw-ops": frozenset({"ops_dev"})}


async def test_route_run_locates_a_catalog_no_listing_has():
    # dbw-ops refuses the catalog by name (PermissionDenied), dev has never heard of it.
    probes = {"dev": False, "dbw-ops": True}
    with _run("r1", "dev", index=UNLISTED, configured=(DEV, RPL), probes=probes) as seen:
        with captured_logs("v1.core.tools.databricks.routing") as logs:
            routed = await route_run(["ops_raw_dev.demo_sales_synth.customerorders"])
        assert routed == Routing(workspace=RPL, routed_from=DEV, catalog="ops_raw_dev"), routed
        assert seen["located"] == ["ops_raw_dev"]
        assert run_workspace() == (RPL, False)
        assert "databricks_workspace_routed from=dev to=dbw-ops reason=table" in logs.messages, logs.messages
        assert not any("ops_raw_dev" in m for m in logs.messages), logs.messages


async def test_route_run_stays_when_no_workspace_has_the_catalog_by_name():
    probes = {"dev": False, "dbw-ops": False}
    with _run("r1", "dev", index=UNLISTED, configured=(DEV, RPL), probes=probes) as seen:
        assert await route_run(["ops_raw_dev.s.t"]) is None
        assert seen["located"] == ["ops_raw_dev"]
        assert current_routing() is None
    with _run("r1", "dev", index=UNLISTED, configured=(DEV, RPL), probes={"dbw-ops": None}):
        assert await route_run(["ops_raw_dev.s.t"]) is None  # unknown never owns


async def test_route_run_probes_each_catalog_once():
    with _run("r1", "dev", index=UNLISTED, configured=(DEV, RPL), probes={}) as seen:
        assert await route_run(["nowhere.a.b", "`NOWHERE`.c.d", "else.e.f"]) is None
        assert seen["located"] == ["nowhere", "else"]


FOUR = ["a.s.t", "b.s.t", "c.s.t", "d.s.t"]


async def test_route_run_probes_at_most_three_catalogs():
    with _run("r1", "dev", index=UNLISTED, configured=(DEV, RPL), probes={}) as seen:
        assert await route_run(FOUR) is None
        assert seen["located"] == ["a", "b", "c"]
        budgets = seen["budgets"]
        assert all(0 < b <= ci.REFRESH_BUDGET_SECONDS for b in budgets), budgets
        assert budgets == sorted(budgets, reverse=True), budgets


async def test_route_run_probes_within_one_budget():
    with (
        patch.object(ci, "REFRESH_BUDGET_SECONDS", 0.1),
        _run("r1", "dev", index=UNLISTED, configured=(DEV, RPL), slow=True) as seen,
    ):
        started = time.monotonic()
        assert await route_run(FOUR) is None
        elapsed = time.monotonic() - started
    assert elapsed < 0.3, elapsed
    assert 1 <= len(seen["located"]) <= 3, seen["located"]
    assert sum(seen["budgets"]) <= 0.1 + 1e-6, seen["budgets"]


async def test_route_run_does_not_probe_a_catalog_the_chat_workspace_has():
    with _run("r1", "dev", probes={"dbw-ops": True}) as seen:
        assert await route_run(["main.s.t"]) is None
        assert seen["located"] == []
    # The index's owner settles it too: no probe for a listed catalog.
    with _run("r1", "dev", probes={"other": True}) as seen:
        routed = await route_run(["ops_raw_dev.s.t"])
        assert routed is not None and routed.workspace is RPL
        assert seen["located"] == []


async def test_route_run_stays_when_the_chat_workspace_has_it_by_name():
    probes = {"dev": True, "dbw-ops": True}
    with _run("r1", "dev", index=UNLISTED, configured=(DEV, RPL), probes=probes):
        assert await route_run(["ops_raw_dev.s.t"]) is None


async def test_route_run_located_tie_goes_to_mapping_order():
    probes = {"dbw-ops": True, "other": True}
    with _run("r1", "dev", index=UNLISTED, configured=(DEV, OTHER, RPL), probes=probes):
        routed = await route_run(["ops_raw_dev.s.t"])
        assert routed is not None and routed.workspace is OTHER, routed


async def test_route_run_does_not_probe_without_the_chat_workspace_indexed():
    with _run("r1", "dev", index={"dbw-ops": frozenset()}, probes={"dbw-ops": True}) as seen:
        assert await route_run(["ops_raw_dev.s.t"]) is None
        assert seen["located"] == []


async def test_route_run_stays_when_nothing_routes():
    with _run("r1", "dev"):
        assert await route_run(["main.s.t", "nowhere.s.t", "s.t"]) is None
        assert await route_run([]) is None
        assert current_routing() is None
        assert run_workspace() == (DEV, False)


async def test_route_run_outside_a_run_does_nothing():
    with _run(None, "dev") as seen:
        assert current_run_id() is None
        assert await route_run(["ops_raw_dev.s.t"]) is None
        assert current_routing() is None
        assert seen["index_calls"] == 0


async def test_route_run_refused_chat_workspace_does_nothing():
    with _run("r1", "gone") as seen:
        assert await route_run(["ops_raw_dev.s.t"]) is None
        assert current_routing() is None
        assert seen["index_calls"] == 0


async def test_routing_is_per_run():
    with _run("r1", "dev"):
        assert await route_run(["ops_raw_dev.s.t"]) is not None
        other_run = {"metadata": {"run_id": "r2"}, "configurable": {WORKSPACE_KEY: "dev"}}
        with patch.object(rw, "get_config", lambda: other_run), routed_to("r2", config=other_run):
            assert current_run_id() == "r2"
            assert current_routing() is None
            assert run_workspace() == (DEV, False)
        assert run_workspace() == (RPL, False)


def test_registry_is_lru_bounded():
    try:
        routed = Routing(workspace=RPL, routed_from=DEV, catalog="ops_raw_dev")
        for i in range(routing.MAX_RUNS + 1):
            set_routing(f"run-{i}", routed)
        assert routing.MAX_RUNS == 1024
        assert len(routing._routes) == 1024
        assert "run-0" not in routing._routes
        assert f"run-{routing.MAX_RUNS}" in routing._routes
        set_routing("run-1", None)
        assert "run-1" not in routing._routes
    finally:
        routing._routes.clear()


# -- the run's caller ------------------------------------------------------------------


async def test_route_run_lists_as_the_signed_in_caller():
    with _run("r1", "dev") as seen, databricks_session() as session:
        routed = await route_run(["ops_raw_dev.s.t"])
        assert routed is not None and routed.workspace is RPL
        assert isinstance(seen["caller"], DatabricksCaller), seen["caller"]
        assert seen["caller"].identity == "user:a"
        assert session["asked"] == ["user:a"]  # the token is looked up once


async def test_route_run_settled_by_stored_index_never_looks_up_a_token():
    with _run("r1", "dev") as seen, databricks_session() as session:
        assert await route_run(["main.s.t"]) is None
        assert session["asked"] == [] and seen["refresh"] == [False]


async def test_route_run_without_a_kept_token_uses_the_stored_index():
    with _run("r1", "dev") as seen, databricks_session(kept_token=None):
        with captured_logs("v1.core.tools.databricks.client") as logs:
            routed = await route_run(["ops_raw_dev.s.t"])
        assert routed is not None and routed.workspace is RPL  # from the stored index
        assert seen["caller"] is None and seen["refresh"] == [False, True]
        assert "databricks_token_missing tool=route_run" in logs.messages, logs.messages


async def test_route_run_token_lookup_failure_uses_the_stored_index():
    with (
        _run("r1", "dev") as seen,
        databricks_session(get_error=ConnectionError("token cache: user:a")),
        captured_logs("v1.core.tools.databricks.client") as logs,
    ):
        await route_run(["ops_raw_dev.s.t"])
        assert seen["caller"] is None
        expected = "databricks_client_unavailable tool=route_run error=ConnectionError"
        assert expected in logs.messages, logs.messages
        assert "user:a" not in logs.getvalue()


async def test_route_run_token_lookup_is_cut_off_by_the_budget():
    async def hang(identity: str) -> str:
        await asyncio.Event().wait()
        return "never"

    import v1.core.tools.databricks.client as dc

    with (
        patch.object(ci, "REFRESH_BUDGET_SECONDS", 0.05),
        _run("r1", "dev") as seen,
        databricks_session(),
        patch.object(dc.user_tokens, "get", hang),
        captured_logs("v1.core.tools.databricks.routing") as logs,
    ):
        started = time.monotonic()
        await route_run(["ops_raw_dev.s.t"])
        elapsed = time.monotonic() - started
    assert seen["caller"] is None and elapsed < 1.0, (seen["caller"], elapsed)
    assert "databricks_catalog_index_not_refreshed reason=TimeoutError" in logs.messages


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
