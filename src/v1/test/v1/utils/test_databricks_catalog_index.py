"""The catalog-to-workspace index (``v1.core.tools.databricks.catalog_index``).

``list_catalogs`` is replaced on the module with a fake that answers per workspace alias;
the store is a ``MemoryCatalogStore`` set with ``set_catalog_store``. Workspace clients
come from the client module's ``workspace_client``, replaced where a test needs one.

Runs standalone (``python test_databricks_catalog_index.py``) or under pytest.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

from databricks_test_support import captured_logs, run_async, run_tests, valid_workspace

import v1.core.tools.databricks.catalog_index as ci
from v1.core.tools.databricks.catalog_index import (
    EXPIRE_SECONDS,
    REFRESH_SECONDS,
    MemoryCatalogStore,
    catalog_index,
    locate_catalog,
    probe_catalog,
    set_catalog_store,
)
from databricks.sdk.errors import (
    BadRequest,
    DeadlineExceeded,
    InternalError,
    NotFound,
    PermissionDenied,
    TemporarilyUnavailable,
    TooManyRequests,
    Unauthenticated,
)

import v1.core.tools.databricks.client as dc
from v1.core.tools.databricks.client import DatabricksCaller
from v1.core.tools.databricks.workspace_mapping import Workspace, set_workspaces

# Each caller's token is its identity, so a fake records whose call it was.
CALLER = DatabricksCaller("user-a", "user-a", "test")
OTHER = DatabricksCaller("user-b", "user-b", "test")
LOGGER = "v1.core.tools.databricks.catalog_index"

ENTRIES = {
    "dev": {"host": "https://adb-dev.azuredatabricks.net", "sql_warehouse_id": "w1"},
    "dbw-ops": {"host": "https://adb-rpl.azuredatabricks.net", "sql_warehouse_id": "w2"},
}


HANG = object()


class FakeLister:
    """Answers ``list_catalogs`` from ``answers[alias]`` (a set, an exception to raise, or
    ``HANG`` to never answer)."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, workspace: Workspace, caller: DatabricksCaller) -> frozenset[str]:
        self.calls.append((workspace.alias, caller.identity))
        answer = self.answers[workspace.alias]
        if answer is HANG:
            await asyncio.Event().wait()
        if isinstance(answer, BaseException):
            raise answer
        return frozenset(name.lower() for name in answer)


LISTED = {"dev": {"main"}, "dbw-ops": {"ops_dev"}}


@contextlib.contextmanager
def _setup(answers: dict[str, Any] | None = None, store: Any = None) -> Iterator[FakeLister]:
    """Fakes ``list_catalogs``, answering ``answers`` (default :data:`LISTED`)."""

    lister = FakeLister(dict(LISTED if answers is None else answers))
    set_workspaces(tuple(valid_workspace(a, e) for a, e in ENTRIES.items()))
    set_catalog_store(store)
    try:
        with patch.object(ci, "list_catalogs", lister):
            yield lister
    finally:
        set_catalog_store(None)
        set_workspaces(None)


def test_refreshes_stale_workspaces_and_returns_index() -> None:
    with _setup({"dev": {"main"}, "dbw-ops": {"ops_raw_dev", "ops_dev"}}) as lister:
        assert run_async(catalog_index(CALLER, now=1000)) == {
            "dev": frozenset({"main"}),
            "dbw-ops": frozenset({"ops_raw_dev", "ops_dev"}),
        }
        assert sorted(lister.calls) == [("dbw-ops", "user-a"), ("dev", "user-a")]


def test_fresh_index_is_not_relisted() -> None:
    with _setup() as lister:
        run_async(catalog_index(CALLER, now=1000))
        lister.calls.clear()
        assert run_async(catalog_index(CALLER, now=1000 + 899)) == {
            "dev": frozenset({"main"}),
            "dbw-ops": frozenset({"ops_dev"}),
        }
        assert lister.calls == []


def test_stale_after_refresh_seconds_relists() -> None:
    with _setup() as lister:
        run_async(catalog_index(CALLER, now=1000))
        lister.calls.clear()
        lister.answers["dev"] = {"main", "extra"}
        index = run_async(catalog_index(CALLER, now=1000 + 900))
        assert sorted(lister.calls) == [("dbw-ops", "user-a"), ("dev", "user-a")]
        assert index["dev"] == frozenset({"main", "extra"})


def test_merge_keeps_catalogs_another_user_listed() -> None:
    with _setup({"dev": {"a"}, "dbw-ops": {"ops_dev"}}) as lister:
        run_async(catalog_index(CALLER, now=1000))
        lister.answers["dev"] = {"b"}
        index = run_async(catalog_index(OTHER, now=1000 + 900))
        assert index["dev"] == frozenset({"a", "b"})


def test_catalog_expires_after_24h_unseen() -> None:
    with _setup({"dev": {"a"}, "dbw-ops": {"ops_dev"}}) as lister:
        run_async(catalog_index(CALLER, now=1000))
        lister.answers["dev"] = {"b"}
        index = run_async(catalog_index(CALLER, now=1000 + 86401))
        assert index["dev"] == frozenset({"b"})


def test_failed_workspace_keeps_old_entries_and_logs_partial() -> None:
    with _setup() as lister:
        run_async(catalog_index(CALLER, now=1000))
        lister.answers["dbw-ops"] = PermissionError("denied: secret detail")
        lister.answers["dev"] = {"main", "new"}
        with captured_logs(LOGGER) as logs:
            index = run_async(catalog_index(CALLER, now=1000 + 900))
        assert index == {"dev": frozenset({"main", "new"}), "dbw-ops": frozenset({"ops_dev"})}
        assert "databricks_catalog_index_partial alias=dbw-ops reason=PermissionError" in logs.messages
        assert "secret detail" not in logs.getvalue()
        assert "main" not in logs.getvalue()


def test_failed_first_refresh_leaves_workspace_out() -> None:
    with _setup({"dev": {"main"}, "dbw-ops": PermissionError()}), captured_logs(LOGGER) as logs:
        assert run_async(catalog_index(CALLER, now=1000)) == {"dev": frozenset({"main"})}
    assert "databricks_catalog_index_partial alias=dbw-ops reason=PermissionError" in logs.messages


def test_hanging_listing_is_cut_off_by_the_budget() -> None:
    with (
        patch.object(ci, "REFRESH_BUDGET_SECONDS", 0.05),
        _setup({"dev": {"main"}, "dbw-ops": HANG}),
        captured_logs(LOGGER) as logs,
    ):
        started = time.monotonic()
        index = run_async(catalog_index(CALLER, now=1000))
        elapsed = time.monotonic() - started
    assert index == {"dev": frozenset({"main"})}, index
    assert elapsed < 1.0, elapsed
    assert "databricks_catalog_index_partial alias=dbw-ops reason=TimeoutError" in logs.messages


def test_failed_workspace_is_not_relisted_within_refresh_seconds() -> None:
    # Locks lapse at once here, so only the failure keeps a workspace off.
    with (
        patch.multiple(ci, REFRESH_BUDGET_SECONDS=0.05, LOCK_SECONDS=0),
        _setup({"dev": {"main"}, "dbw-ops": ConnectionError()}) as lister,
    ):
        run_async(catalog_index(CALLER, now=1000))
        lister.answers["dbw-ops"] = HANG
        lister.calls.clear()
        run_async(catalog_index(CALLER, now=1000 + REFRESH_SECONDS - 1))
        assert lister.calls == [], lister.calls
        index = run_async(catalog_index(CALLER, now=1000 + REFRESH_SECONDS))
        assert sorted(lister.calls) == [("dbw-ops", "user-a"), ("dev", "user-a")]
        assert index == {"dev": frozenset({"main"})}, index
        lister.calls.clear()
        run_async(catalog_index(CALLER, now=1000 + REFRESH_SECONDS + 60))
        assert lister.calls == [], lister.calls  # a timeout backs off too


def test_caller_failure_does_not_block_other_users() -> None:
    """A user who can't list a workspace (403, 401, ...) must not hold it off for others."""
    errors = (
        PermissionDenied("no"),
        Unauthenticated("no"),
        PermissionError(),
        NotFound("no"),
        BadRequest("no"),
        TooManyRequests("no"),
        ValueError(),
    )
    for error in errors:
        with _setup({"dev": {"main"}, "dbw-ops": error}) as lister:
            with captured_logs(LOGGER) as logs:
                run_async(catalog_index(CALLER, now=1000))
            reason = type(error).__name__
            assert f"databricks_catalog_index_partial alias=dbw-ops reason={reason}" in (
                logs.messages
            )
            lister.answers["dbw-ops"] = {"ops_dev"}
            lister.calls.clear()
            index = run_async(catalog_index(OTHER, now=1001))
            assert lister.calls == [("dbw-ops", "user-b")], (reason, lister.calls)
            assert index["dbw-ops"] == frozenset({"ops_dev"}), reason


def test_workspace_failure_backs_off_for_everyone() -> None:
    errors = (
        ConnectionError(),
        TimeoutError(),
        OSError(),
        InternalError("down"),
        TemporarilyUnavailable("down"),
        DeadlineExceeded("slow"),
    )
    for error in errors:
        with _setup({"dev": {"main"}, "dbw-ops": error}) as lister:
            run_async(catalog_index(CALLER, now=1000))
            lister.answers["dbw-ops"] = {"ops_dev"}
            lister.calls.clear()
            run_async(catalog_index(OTHER, now=1001))
            assert lister.calls == [], (type(error).__name__, lister.calls)


def test_refresh_false_reads_without_listing() -> None:
    with _setup() as lister:
        run_async(catalog_index(CALLER, now=1000))
        lister.calls.clear()
        index = run_async(catalog_index(CALLER, now=1000 + 5000, refresh=False))
        assert index == {"dev": frozenset({"main"}), "dbw-ops": frozenset({"ops_dev"})}
        assert lister.calls == []


def test_no_caller_reads_without_refresh() -> None:
    with _setup() as lister:
        assert run_async(catalog_index(None, now=1000)) == {}
        assert lister.calls == []
        run_async(catalog_index(CALLER, now=1000))
        lister.calls.clear()
        assert run_async(catalog_index(None, now=1000 + 5000)) == {
            "dev": frozenset({"main"}),
            "dbw-ops": frozenset({"ops_dev"}),
        }
        assert lister.calls == []


def test_lock_held_skips_refresh() -> None:
    store = MemoryCatalogStore()
    with _setup(store=store) as lister:
        assert run_async(store.try_lock("dev")) is True
        assert run_async(catalog_index(CALLER, now=1000)) == {"dbw-ops": frozenset({"ops_dev"})}
        assert lister.calls == [("dbw-ops", "user-a")]


class BrokenStore(MemoryCatalogStore):
    async def refreshed_at(self, alias: str) -> float | None:
        raise ConnectionError("store down")


def test_store_error_returns_none() -> None:
    with _setup(store=BrokenStore()):
        with captured_logs(LOGGER) as logs:
            assert run_async(catalog_index(CALLER, now=1000)) is None
            assert run_async(catalog_index(None, now=1000)) is None
        assert "databricks_catalog_index_unavailable reason=ConnectionError" in logs.messages


class FakeCatalog:
    def __init__(self, name: str | None) -> None:
        self.name = name


def test_lowercases_names() -> None:
    seen: dict[str, Any] = {}

    class Catalogs:
        def list(self, **kwargs: Any) -> Iterator[FakeCatalog]:
            seen["kwargs"] = kwargs
            return iter([FakeCatalog("OPS_RAW_DEV"), FakeCatalog(None)])

    class Client:
        catalogs = Catalogs()

    async def fake_client(host: str, token: str) -> Client:
        seen["host"] = host
        seen["token"] = token
        return Client()

    rpl = valid_workspace("dbw-ops", ENTRIES["dbw-ops"])
    with patch.object(dc, "workspace_client", fake_client):
        names = run_async(ci.list_catalogs(rpl, DatabricksCaller("u", "t", "test")))
    assert names == frozenset({"ops_raw_dev"})
    assert seen == {
        "host": "https://adb-rpl.azuredatabricks.net",
        "token": "t",
        "kwargs": {"include_browse": True},
    }


REFUSED = "User does not have USE CATALOG on Catalog '{}'."


class ProbeClient:
    """A workspace client whose ``catalogs.get`` raises ``answer``, returns it (a
    ``FakeCatalog``) or, for None, returns the catalog asked for."""

    def __init__(self, answer: Any, seen: list[str]) -> None:
        self.answer, self.seen = answer, seen
        self.catalogs = self

    def get(self, name: str) -> FakeCatalog:
        self.seen.append(name)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return FakeCatalog(name) if self.answer is None else self.answer


@contextlib.contextmanager
def _probe_clients(answers: dict[str, Any], made: dict[str, Any] | None = None) -> Iterator[list[str]]:
    """``workspace_client`` answers from ``answers[host]``, recording the last client's
    ``host`` and ``token`` in ``made``; yields each ``get``'s name."""

    seen: list[str] = []

    async def fake_client(host: str, token: str) -> ProbeClient:
        if made is not None:
            made["host"], made["token"] = host, token
        return ProbeClient(answers[host], seen)

    with patch.object(dc, "workspace_client", fake_client):
        yield seen


def _probe(
    answer: Any, catalog: str = "ops_raw_dev"
) -> tuple[bool | None, list[str], dict[str, Any]]:
    made: dict[str, Any] = {}
    rpl = valid_workspace("dbw-ops", ENTRIES["dbw-ops"])
    with _probe_clients({rpl.host: answer}, made) as seen:
        result = run_async(probe_catalog(rpl, DatabricksCaller("u", "t", "test"), catalog))
    return result, seen, made


def test_probe_catalog_found_is_true() -> None:
    result, seen, made = _probe(None)
    assert result is True
    assert seen == ["ops_raw_dev"]
    assert made == {"host": "https://adb-rpl.azuredatabricks.net", "token": "t"}


def test_probe_catalog_permission_denied_is_true() -> None:
    message = "User does not have USE CATALOG on Catalog 'ops_raw_dev'."
    assert _probe(PermissionDenied(message))[0] is True


def test_probe_catalog_found_under_another_name_is_unknown() -> None:
    assert _probe(FakeCatalog("other"))[0] is None
    assert _probe(FakeCatalog(None))[0] is None
    assert _probe(FakeCatalog("OPS_RAW_DEV"))[0] is True


def test_probe_catalog_only_the_catalogs_own_refusal_is_true() -> None:
    assert _probe(PermissionDenied(REFUSED.format("ops_raw_dev")))[0] is True
    assert _probe(PermissionDenied(REFUSED.format("OPS_RAW_DEV")))[0] is True
    # A refusal that isn't about this catalog says nothing about where it lives.
    assert _probe(PermissionDenied("User does not have access to workspace"))[0] is None
    assert _probe(PermissionDenied(REFUSED.format("other")))[0] is None
    assert _probe(PermissionDenied(REFUSED.format("ops_raw_dev_x")))[0] is None
    assert _probe(PermissionDenied())[0] is None


def test_probe_catalog_rejects_names_that_are_not_identifiers() -> None:
    for name in ("../x", "a/b", "a b", "", "-a", "a?b", "a%2fb", "x" * 256, "A"):
        result, seen, made = _probe(None, name)
        assert result is None and seen == [] and made == {}, name
    assert _probe(None, "a-b_9")[0] is True
    assert _probe(None, "x" * 255)[0] is True


def test_locate_catalog_never_probes_or_stores_an_odd_name() -> None:
    store = MemoryCatalogStore()
    hosts = {e["host"]: None for e in ENTRIES.values()}
    with _setup(store=store):
        with _probe_clients(hosts) as seen, captured_logs(LOGGER) as logs:
            for name in ("../x", "a/b", "a b"):
                assert run_async(locate_catalog(CALLER, name, now=1000)) == frozenset()
        assert seen == []
        assert run_async(store.catalogs("dev", 1000)) == frozenset()
        assert logs.messages == ["databricks_catalog_probe_skipped reason=InvalidName"] * 3
        assert "../x" not in logs.getvalue()


def test_locate_catalog_stores_nothing_on_a_generic_refusal() -> None:
    store = MemoryCatalogStore()
    refusal = PermissionDenied("User does not have access to workspace")
    hosts = {e["host"]: refusal for e in ENTRIES.values()}
    with _setup(store=store):
        with _probe_clients(hosts) as seen:
            assert run_async(locate_catalog(CALLER, "ops_raw_dev", now=1000)) == frozenset()
        assert seen == ["ops_raw_dev", "ops_raw_dev"]
        assert run_async(store.catalogs("dev", 1000)) == frozenset()
        assert run_async(store.catalogs("dbw-ops", 1000)) == frozenset()


def test_locate_catalog_stores_the_catalogs_own_refusal() -> None:
    store = MemoryCatalogStore()
    hosts = {
        ENTRIES["dev"]["host"]: NotFound("Catalog 'ops_raw_dev' does not exist."),
        ENTRIES["dbw-ops"]["host"]: PermissionDenied(REFUSED.format("ops_raw_dev")),
    }
    with _setup(store=store), _probe_clients(hosts):
        assert run_async(locate_catalog(CALLER, "ops_raw_dev", now=1000)) == {"dbw-ops"}
    assert run_async(store.catalogs("dbw-ops", 1000)) == frozenset({"ops_raw_dev"})


def test_locate_catalog_keeps_within_the_budget_it_is_given() -> None:
    with _setup():
        with _probing({"dev": HANG, "dbw-ops": HANG}) as prober:
            started = time.monotonic()
            assert run_async(locate_catalog(CALLER, "c", now=1000, budget=0.05)) == frozenset()
            assert time.monotonic() - started < 1.0
            assert len(prober.calls) == 2
            prober.calls.clear()
            with captured_logs(LOGGER) as logs:
                assert run_async(locate_catalog(CALLER, "c", now=1000, budget=0)) == frozenset()
            assert prober.calls == []
            assert logs.messages == ["databricks_catalog_probe_skipped reason=TimeoutError"]


def test_probe_catalog_not_found_is_false() -> None:
    assert _probe(NotFound("Catalog 'ops_raw_dev' does not exist."))[0] is False


def test_probe_catalog_other_error_is_unknown() -> None:
    for error in (Unauthenticated("no"), InternalError("down"), ConnectionError(), ValueError()):
        assert _probe(error)[0] is None, type(error).__name__


class FakeProber:
    """Answers ``probe_catalog`` from ``answers[alias]`` (True, False, None or ``HANG``)."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(
        self, workspace: Workspace, caller: DatabricksCaller, catalog: str
    ) -> bool | None:
        self.calls.append((workspace.alias, caller.identity, catalog))
        answer = self.answers[workspace.alias]
        if answer is HANG:
            await asyncio.Event().wait()
        return answer


def _probing(answers: dict[str, Any]) -> Any:
    return patch.object(ci, "probe_catalog", FakeProber(answers))


def test_locate_catalog_merges_only_owning_workspaces() -> None:
    store = MemoryCatalogStore()
    with _setup(store=store):
        run_async(catalog_index(CALLER, now=1000))
        with _probing({"dev": False, "dbw-ops": True}) as prober:
            with captured_logs(LOGGER) as logs:
                located = run_async(locate_catalog(CALLER, "ops_raw_dev", now=1100))
        assert located == frozenset({"dbw-ops"}), located
        assert sorted(prober.calls) == [
            ("dbw-ops", "user-a", "ops_raw_dev"),
            ("dev", "user-a", "ops_raw_dev"),
        ]
        assert run_async(store.catalogs("dbw-ops", 1100)) == frozenset({"ops_dev", "ops_raw_dev"})
        assert run_async(store.catalogs("dev", 1100)) == frozenset({"main"})
        # A probe is not a listing: the refreshed markers stay as the listing left them.
        assert run_async(store.refreshed_at("dbw-ops")) == 1000
        assert run_async(store.failed_at("dbw-ops")) is None
        assert "ops_raw_dev" not in logs.getvalue()
        assert "user-a" not in logs.getvalue()


def test_located_catalog_serves_later_runs_and_other_users() -> None:
    with _setup() as lister:
        run_async(catalog_index(CALLER, now=1000))
        with _probing({"dev": False, "dbw-ops": True}):
            run_async(locate_catalog(CALLER, "ops_raw_dev", now=1100))
        lister.calls.clear()
        with _probing({"dev": False, "dbw-ops": True}) as prober:
            index = run_async(catalog_index(OTHER, now=1200))
        assert index == {
            "dev": frozenset({"main"}),
            "dbw-ops": frozenset({"ops_dev", "ops_raw_dev"}),
        }, index
        assert lister.calls == [] and prober.calls == []


def test_located_catalog_expires_like_a_listed_one() -> None:
    with _setup() as lister:
        run_async(catalog_index(CALLER, now=1000))
        with _probing({"dev": False, "dbw-ops": True}):
            run_async(locate_catalog(CALLER, "ops_raw_dev", now=1000))
        lister.answers["dbw-ops"] = {"ops_dev"}
        index = run_async(catalog_index(CALLER, now=1001 + EXPIRE_SECONDS))
        assert index["dbw-ops"] == frozenset({"ops_dev"}), index


def test_locate_catalog_unknown_or_missing_owns_nothing() -> None:
    store = MemoryCatalogStore()
    with _setup(store=store):
        with _probing({"dev": False, "dbw-ops": None}):
            assert run_async(locate_catalog(CALLER, "nowhere", now=1000)) == frozenset()
        assert run_async(store.catalogs("dbw-ops", 1000)) == frozenset()
        assert run_async(store.refreshed_at("dbw-ops")) is None


def test_locate_catalog_budget_cuts_off_a_hanging_probe() -> None:
    with (
        patch.object(ci, "REFRESH_BUDGET_SECONDS", 0.05),
        _setup(),
        _probing({"dev": True, "dbw-ops": HANG}),
        captured_logs(LOGGER) as logs,
    ):
        started = time.monotonic()
        located = run_async(locate_catalog(CALLER, "shared", now=1000))
        elapsed = time.monotonic() - started
    assert located == frozenset({"dev"}), located
    assert elapsed < 1.0, elapsed
    assert logs.messages == ["databricks_catalog_probe_partial alias=dbw-ops reason=TimeoutError"]


def test_locate_catalog_without_caller_probes_nothing() -> None:
    with _setup({"dev": {"x"}, "dbw-ops": {"y"}}):
        with _probing({"dev": True, "dbw-ops": True}) as prober:
            with captured_logs(LOGGER) as logs:
                assert run_async(locate_catalog(None, "c", now=1000)) == frozenset()
        assert prober.calls == []
        assert logs.messages == ["databricks_catalog_probe_skipped reason=NoCaller"]


class AddFailsStore(MemoryCatalogStore):
    async def add(self, alias: str, names: Any, now: float) -> None:
        raise ConnectionError("store down")


def test_locate_catalog_store_failure_still_answers() -> None:
    with _setup(store=AddFailsStore()):
        with _probing({"dev": False, "dbw-ops": True}), captured_logs(LOGGER) as logs:
            assert run_async(locate_catalog(CALLER, "c", now=1000)) == frozenset({"dbw-ops"})
        assert "databricks_catalog_index_unavailable reason=ConnectionError" in logs.messages


def test_store_add_keeps_markers() -> None:
    store = MemoryCatalogStore()

    async def scenario() -> None:
        await store.merge("dev", ["a"], 1000)
        await store.add("dev", ["b"], 1100)
        assert await store.catalogs("dev", 1100) == frozenset({"a", "b"})
        assert await store.refreshed_at("dev") == 1000.0
        await store.add("dbw-ops", ["c"], 1100)
        assert await store.refreshed_at("dbw-ops") is None
        assert await store.catalogs("dbw-ops", 1100) == frozenset({"c"})

    run_async(scenario())


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
