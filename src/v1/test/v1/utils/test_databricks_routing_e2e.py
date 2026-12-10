"""Use case 1 end to end: ``switch_workspace(table=...)`` moves the run to the workspace
owning the table's catalog, and ``run_sql`` then queries it there.

The real switch tool, router, catalog index (over a ``MemoryCatalogStore``), resolver and
SQL tools run together. Only the edges are fakes: ``get_config`` (one run's config for
every module), ``list_catalogs``, the caller's kept token (``databricks_session``), the
workspace clients (which answer catalogs by name with real ``databricks.sdk.errors``) and the
statement client run.
Runs standalone (``python test_databricks_routing_e2e.py``) or under pytest.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

from databricks.sdk.errors import NotFound, PermissionDenied
from databricks_test_support import routed_run, run_tests

import v1.core.tools.databricks.catalog_index as ci
import v1.core.tools.databricks.routing as routing
from v1.core.tools.databricks.catalog_index import REFRESH_SECONDS, MemoryCatalogStore, catalog_store
from v1.core.tools.databricks.client import DatabricksCaller
from v1.core.tools.databricks.sql.statements import StatementResult
from v1.core.tools.databricks.sql.tools import build_sql_tools
from v1.core.tools.databricks.workspace_mapping import Workspace
from v1.core.tools.databricks.workspaces import build_workspace_tools

RUN_ID = "r-uc1"
# The table in "Why didn't ops_raw_dev.demo_sales_synth.customerorders load on 03/02/2026?"
USE_CASE_1 = "ops_raw_dev.demo_sales_synth.customerorders"
CATALOGS = {"dev": {"main"}, "dbw-ops": {"ops_raw_dev", "ops_dev"}}
# The caller may not use ops_raw_dev: dbw-ops's listing lacks it, but asked by name dbw-ops
# refuses it (it exists there) while dev has never heard of it.
UNLISTED = {"dev": {"main"}, "dbw-ops": {"ops_dev"}}
DEV_HOST, RPL_HOST = "https://adb-1.azuredatabricks.net", "https://adb-2.azuredatabricks.net"
REFUSED_IN_RPL = {RPL_HOST: PermissionDenied}
# Unity Catalog's answers to a by-name lookup, as seen live.
MESSAGES = {
    PermissionDenied: "User does not have USE CATALOG on Catalog '{}'.",
    NotFound: "Catalog '{}' does not exist.",
}
COLUMNS = StatementResult(
    "completed",
    ["table_name", "table_type", "table_comment", "column_name", "data_type", "column_comment"],
    [["feed_config", "MANAGED", None, "feed_id", "string", None]],
)


class ProbeClient:
    """A workspace client whose ``catalogs.get`` raises ``probes[host]`` (default NotFound)."""

    def __init__(self, host: str, probes: dict[str, type[Exception]], seen: list[str]) -> None:
        self.host, self.probes, self.seen = host, probes, seen
        self.catalogs = self

    def get(self, name: str) -> object:
        self.seen.append(self.host)
        error = self.probes.get(self.host, NotFound)
        raise error(MESSAGES[error].format(name))


@contextlib.contextmanager
def _run(
    *results: object,
    catalogs: dict[str, set[str]] = CATALOGS,
    probes: dict[str, type[Exception]] | None = None,
) -> Iterator[Any]:
    """One graph run ``r-uc1`` on chat workspace ``dev`` by a granted, signed-in caller over the real catalog index;
    the workspaces list ``catalogs`` (``listed``: each listing's alias) and answer by-name
    lookups from ``probes`` (``probed``: each lookup's host)."""

    listed: list[str] = []
    probed: list[str] = []

    async def fake_list_catalogs(workspace: Workspace, caller: DatabricksCaller) -> frozenset:
        listed.append(workspace.alias)
        return frozenset(catalogs[workspace.alias])

    # Every workspace client (the by-name lookups', the SQL's) answers catalogs by name.
    build = lambda host: ProbeClient(host, probes or {}, probed)
    with (
        patch.object(ci, "_store", MemoryCatalogStore()),
        routed_run(..., run_id=RUN_ID, results=results, dev_metadata=False, build=build) as run,
        patch.object(ci, "list_catalogs", fake_list_catalogs),
    ):
        run.listed, run.probed = listed, probed
        yield run


async def _describe_after(table: str, run: Any) -> dict:
    """The agent calls ``switch_workspace(table=table)``, then the run's run_sql."""

    _, switch = build_workspace_tools()
    switched = json.loads(await switch.ainvoke({"table": table}))
    assert switched["status"] in ("ok", "rejected"), switched
    return json.loads(await run.tools(build_sql_tools)["run_sql"].ainvoke({"query": "SELECT 1"}))


async def test_use_case_1_queries_dbw_ops():
    with _run(COLUMNS) as run:
        payload = await _describe_after(USE_CASE_1, run)
        assert sorted(run.listed) == ["dbw-ops", "dev"], run.listed
        assert payload["status"] == "completed", payload
        assert payload["workspace"] == "dbw-ops" and "routed_from" not in payload, payload
        assert routing._routes[RUN_ID].routed_from.label == "Dev", routing._routes
        assert run.warehouses == ["wh-rpl"], run.warehouses


async def test_use_case_1_in_inline_code_routes_to_dbw_ops():
    with _run(COLUMNS) as run:
        payload = await _describe_after(f"`{USE_CASE_1}`", run)
        assert payload["workspace"] == "dbw-ops" and "routed_from" not in payload, payload
        assert routing._routes[RUN_ID].routed_from.label == "Dev", routing._routes
        assert run.warehouses == ["wh-rpl"], run.warehouses


async def test_use_case_1_routes_by_name_when_no_listing_shows_the_catalog():
    with _run(COLUMNS, COLUMNS, catalogs=UNLISTED, probes=REFUSED_IN_RPL) as run:
        payload = await _describe_after(USE_CASE_1, run)
        assert sorted(run.listed) == ["dbw-ops", "dev"], run.listed
        assert sorted(run.probed) == [DEV_HOST, RPL_HOST], run.probed
        assert payload["status"] == "completed", payload
        assert payload["workspace"] == "dbw-ops" and "routed_from" not in payload, payload
        assert routing._routes[RUN_ID].routed_from.label == "Dev", routing._routes
        assert run.warehouses == ["wh-rpl"], run.warehouses
        # The located catalog is in the index now: the next run routes without a probe.
        assert "ops_raw_dev" in await catalog_store().catalogs("dbw-ops", time.time())
        routing.set_routing(RUN_ID, None)
        run.probed.clear()
        payload = await _describe_after(USE_CASE_1, run)
        assert payload["workspace"] == "dbw-ops" and run.probed == [], run.probed


async def test_use_case_1_stays_when_no_workspace_has_the_catalog_by_name():
    with _run(COLUMNS, catalogs=UNLISTED) as run:
        payload = await _describe_after(USE_CASE_1, run)
        assert len(run.probed) == 2, run.probed
        assert routing._routes.get(RUN_ID) is None
        # Unrouted: the chat's own workspace answers.
        assert payload["workspace"] == "Dev" and "routed_from" not in payload, payload


async def test_odd_catalog_names_are_never_looked_up():
    for name in ("`../x`.s.t", "`a/b`.s.t", "`a b`.s.t"):
        with _run(COLUMNS, catalogs=UNLISTED, probes=REFUSED_IN_RPL) as run:
            payload = await _describe_after(name, run)
            assert run.probed == [], (name, run.probed)
            assert routing._routes.get(RUN_ID) is None
            assert payload["workspace"] == "Dev" and "routed_from" not in payload, payload


async def test_use_case_1_unrouted_when_catalog_in_dev():
    with _run(COLUMNS) as run:
        payload = await _describe_after("main.s.t", run)
        # The router ran: with no stored index it listed both workspaces, then chose to stay.
        assert sorted(run.listed) == ["dbw-ops", "dev"], run.listed
        assert routing._routes.get(RUN_ID) is None
        assert payload["status"] == "completed", payload
        assert payload["workspace"] == "Dev" and "routed_from" not in payload, payload
        assert run.warehouses == ["wh-dev"], run.warehouses


async def test_stale_index_with_catalog_in_dev_does_not_list():
    with _run(COLUMNS, COLUMNS) as run:
        stale = time.time() - REFRESH_SECONDS - 60
        await catalog_store().merge("dev", ["main"], stale)
        await catalog_store().merge("dbw-ops", ["ops_raw_dev"], stale)
        payload = await _describe_after("main.s.t", run)
        assert run.listed == [], run.listed
        assert routing._routes.get(RUN_ID) is None
        assert payload["workspace"] == "Dev" and "routed_from" not in payload, payload
        # A catalog dev's stored entry lacks still refreshes, then routes.
        payload = await _describe_after(USE_CASE_1, run)
        assert sorted(run.listed) == ["dbw-ops", "dev"], run.listed
        assert payload["workspace"] == "dbw-ops" and "routed_from" not in payload, payload
        assert routing._routes[RUN_ID].routed_from.label == "Dev", routing._routes


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
