"""Which catalogs each configured Databricks workspace has, kept in this process.

A run that names a table needs the workspace that owns the table's catalog. Listing every
workspace's catalogs on each run would cost a round trip per workspace, so the answer is kept
in a :class:`MemoryCatalogStore` (one per process, like the users' tokens: Databricks OBO
mode runs one replica): per workspace alias, each catalog name with when it was last seen,
and when the workspace was last listed.

:func:`catalog_index` lists (as the run's caller) every workspace not listed in the last
:data:`REFRESH_SECONDS`, one run at a time per workspace, and merges what it saw: a catalog
another user saw stays, so the index is the union of what the users who ran lately can see.
A catalog nobody has seen for :data:`EXPIRE_SECONDS` drops out. A refresh never takes longer
than :data:`REFRESH_BUDGET_SECONDS`: a workspace not listed by then counts as failed (logged
``reason=TimeoutError``). A workspace that fails to list keeps its entries. When the
workspace itself is down (:func:`_workspace_down`) it is marked failed so no run lists it
again for :data:`REFRESH_SECONDS`; any other failure is the caller's alone: the lock is
released and the next caller may list the workspace at once.

The catalogs LIST API returns only catalogs the caller can see, so a catalog nobody who ran
lately may use (no USE CATALOG or BROWSE) is in no listing. :func:`locate_catalog` is the
by-name fallback the router uses for such a catalog: it asks every workspace for the catalog
by name (:func:`probe_catalog`) within the same budget. Only a strict, lowercased Unity
Catalog identifier (:data:`CATALOG_NAME`) is ever asked for or stored: the name comes from
user text and goes into the API's path. Only a catalog-specific answer means the catalog
exists there; ``NotFound`` means it doesn't (workspaces on different metastores tell the two
apart); anything else is unknown and never counts. Each workspace where it exists gets the
catalog added to its entries (scored and expiring like a listing), so later runs find it
without probing. A probe is not a listing: it leaves the refreshed and failed markers alone.

Nothing here logs a token or a catalog name: only aliases, counts and error classes.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Iterable

from databricks.sdk.errors import (
    DatabricksError,
    DeadlineExceeded,
    InternalError,
    NotFound,
    PermissionDenied,
    TemporarilyUnavailable,
)

from databricks.sdk import WorkspaceClient

from v1.core.tools.databricks.client import DatabricksCaller, DatabricksUnavailable
from v1.core.tools.databricks.workspace_mapping import Workspace, workspaces

logger = logging.getLogger(__name__)

# A workspace listed longer ago than this is listed again by the next run with a caller.
REFRESH_SECONDS = 900
# A catalog no listing has seen for this long drops out of the index.
EXPIRE_SECONDS = 86400
# The most one refresh (every listing) may take before the run goes on.
REFRESH_BUDGET_SECONDS = 8
# How long one run holds a workspace's refresh before another may try; at least the
# budget, so a lock can't lapse while its refresh is still listing.
LOCK_SECONDS = 30
# The only catalog names probed by name or stored from a probe: a lowercased Unity Catalog
# identifier, so nothing from user text reaches an API path but a plain name.
CATALOG_NAME = re.compile(r"[a-z0-9_][a-z0-9_-]{0,254}")

# ``list_catalogs`` and ``probe_catalog`` are looked up on this module at call time so tests
# can replace them.


class MemoryCatalogStore:
    """Per workspace alias: catalog names with when each was last seen, when the workspace
    was last listed or last failed, and its refresh lock (held :data:`LOCK_SECONDS`)."""

    def __init__(self) -> None:
        self._seen: dict[str, dict[str, float]] = {}
        self._refreshed: dict[str, float] = {}
        self._failed: dict[str, float] = {}
        # alias -> time.monotonic() when the lock lapses
        self._locks: dict[str, float] = {}

    async def catalogs(self, alias: str, now: float) -> frozenset[str]:
        cutoff = now - EXPIRE_SECONDS
        return frozenset(n for n, seen in self._seen.get(alias, {}).items() if seen >= cutoff)

    async def refreshed_at(self, alias: str) -> float | None:
        return self._refreshed.get(alias)

    async def merge(self, alias: str, names: Iterable[str], now: float) -> None:
        seen = self._seen.setdefault(alias, {})
        for name in names:
            seen[name] = now
        cutoff = now - EXPIRE_SECONDS
        for name in [n for n, at in seen.items() if at < cutoff]:
            del seen[name]
        self._refreshed[alias] = now
        # The refresh is done: release its lock (the fresh refreshed_at keeps others off).
        self._locks.pop(alias, None)

    async def add(self, alias: str, names: Iterable[str], now: float) -> None:
        seen = self._seen.setdefault(alias, {})
        for name in names:
            seen[name] = now

    async def try_lock(self, alias: str) -> bool:
        clock = time.monotonic()
        if self._locks.get(alias, 0.0) > clock:
            return False
        self._locks[alias] = clock + LOCK_SECONDS
        return True

    async def unlock(self, alias: str) -> None:
        self._locks.pop(alias, None)

    async def mark_failed(self, alias: str, now: float) -> None:
        self._failed[alias] = now
        self._locks.pop(alias, None)

    async def failed_at(self, alias: str) -> float | None:
        return self._failed.get(alias)


_store = MemoryCatalogStore()


def catalog_store() -> MemoryCatalogStore:
    """This process's store."""

    return _store


def set_catalog_store(store: MemoryCatalogStore | None) -> None:
    """Replace the store (tests); ``None`` sets a fresh, empty one."""

    global _store
    _store = MemoryCatalogStore() if store is None else store


async def _client(caller: DatabricksCaller, workspace: Workspace) -> WorkspaceClient:
    """``caller``'s client on ``workspace``. A failure raises what caused it (the SDK's
    config resolution), so :func:`_workspace_down` can classify it."""

    try:
        return (await caller.connect(workspace)).client
    except DatabricksUnavailable as exc:
        raise (exc.__cause__ or exc) from None


async def list_catalogs(workspace: Workspace, caller: DatabricksCaller) -> frozenset[str]:
    """The catalogs ``caller`` can see (or browse) in ``workspace``, lowercased."""

    client = await _client(caller, workspace)
    items = await asyncio.to_thread(lambda: list(client.catalogs.list(include_browse=True)))
    return frozenset(item.name.lower() for item in items if item.name)


async def probe_catalog(workspace: Workspace, caller: DatabricksCaller, catalog: str) -> bool | None:
    """Whether ``catalog`` exists in ``workspace``, asked by name as ``caller``: True on the
    catalog itself or Unity Catalog's refusal of it (``PermissionDenied`` naming ``on Catalog
    '<catalog>'``), False on ``NotFound``, None (unknown) on anything else, including a
    ``catalog`` that isn't :data:`CATALOG_NAME` (never sent)."""

    if not CATALOG_NAME.fullmatch(catalog):
        return None
    alias = workspace.alias
    try:
        client = await _client(caller, workspace)
        info = await asyncio.to_thread(client.catalogs.get, catalog)
    except PermissionDenied as exc:
        if f"on catalog '{catalog}'" in str(exc).lower():
            return True
        reason = "PermissionDenied"
    except NotFound:
        return False
    except Exception as exc:  # noqa: BLE001 - unknown: never counts as owning
        reason = type(exc).__name__
    else:
        name = getattr(info, "name", None)
        if isinstance(name, str) and name.lower() == catalog:
            return True
        reason = "UnexpectedCatalog"
    logger.warning("databricks_catalog_probe_partial alias=%s reason=%s", alias, reason)
    return None


def _workspace_down(error: BaseException) -> bool:
    """Whether a listing failure is the workspace's (so every caller would hit it), not the
    caller's: a timeout, a connection error or a Databricks server error. A refusal (401,
    403, ``PermissionError``) or anything unclassified is the caller's."""

    if isinstance(error, DatabricksError):  # an OSError, but most are about the request
        return isinstance(error, (InternalError, TemporarilyUnavailable, DeadlineExceeded))
    if isinstance(error, PermissionError):
        return False
    return isinstance(error, (TimeoutError, OSError))  # ConnectionError, requests' errors


def _due(at: float | None, now: float) -> bool:
    return at is None or now - at >= REFRESH_SECONDS


async def _in_parallel(items: list[Workspace], start, deadline: float):
    """Run ``start(ws)`` for every workspace in parallel until ``deadline`` (loop time).

    Yields ``(ws, result, error)`` in order: ``error`` is the run's ``Exception``, or a
    :class:`TimeoutError` when it wasn't done by then. Late (or abandoned) runs are dropped;
    their worker threads finish unheard. Any other ``BaseException`` is raised."""

    if not items:
        return iter(())
    loop = asyncio.get_running_loop()
    tasks = [asyncio.ensure_future(start(ws)) for ws in items]
    try:
        _, late = await asyncio.wait(tasks, timeout=max(deadline - loop.time(), 0))
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()

    def outcomes():
        for ws, task in zip(items, tasks):
            if task in late or task.cancelled():
                yield ws, None, TimeoutError()
            elif (error := task.exception()) is not None:
                if not isinstance(error, Exception):
                    raise error
                yield ws, None, error
            else:
                yield ws, task.result(), None

    return outcomes()


async def _refresh(store: MemoryCatalogStore, caller: DatabricksCaller, now: float) -> None:
    """List, in parallel, each workspace that is stale, hasn't failed lately and whose lock
    this run gets; all within :data:`REFRESH_BUDGET_SECONDS`."""

    deadline = asyncio.get_running_loop().time() + REFRESH_BUDGET_SECONDS
    stale: list[Workspace] = []
    for ws in workspaces():
        refreshed, failed = await store.refreshed_at(ws.alias), await store.failed_at(ws.alias)
        if _due(refreshed, now) and _due(failed, now):
            stale.append(ws)
    due = [ws for ws in stale if await store.try_lock(ws.alias)]
    listed = await _in_parallel(due, lambda ws: list_catalogs(ws, caller), deadline)
    for ws, result, error in listed:
        if error is None:
            await store.merge(ws.alias, result, now)
            logger.info(
                "databricks_catalog_index_refreshed alias=%s catalogs=%d", ws.alias, len(result)
            )
            continue
        reason = type(error).__name__
        logger.warning("databricks_catalog_index_partial alias=%s reason=%s", ws.alias, reason)
        if _workspace_down(error):
            await store.mark_failed(ws.alias, now)
        else:
            await store.unlock(ws.alias)


async def locate_catalog(
    caller: DatabricksCaller | None,
    catalog: str,
    *,
    now: float | None = None,
    budget: float | None = None,
) -> frozenset[str]:
    """The aliases of the workspaces where ``catalog`` exists, asked by name as ``caller``.

    Every configured workspace is probed in parallel within :data:`REFRESH_BUDGET_SECONDS`,
    or ``budget`` seconds when less (what the run has left). Empty, with nothing probed and
    one line logged, without a caller or budget left, or for a ``catalog`` that isn't
    :data:`CATALOG_NAME`. Never raises an ``Exception``."""

    now = time.time() if now is None else now
    if not CATALOG_NAME.fullmatch(catalog):
        logger.warning("databricks_catalog_probe_skipped reason=InvalidName")
        return frozenset()
    if caller is None:
        logger.info("databricks_catalog_probe_skipped reason=NoCaller")
        return frozenset()
    seconds = REFRESH_BUDGET_SECONDS if budget is None else min(budget, REFRESH_BUDGET_SECONDS)
    if seconds <= 0:
        logger.info("databricks_catalog_probe_skipped reason=TimeoutError")
        return frozenset()
    deadline = asyncio.get_running_loop().time() + seconds
    probed = await _in_parallel(
        workspaces(), lambda ws: probe_catalog(ws, caller, catalog), deadline
    )
    found: list[str] = []
    for ws, result, error in probed:
        if error is None:
            if result is True:
                found.append(ws.alias)
            continue
        reason = type(error).__name__
        logger.warning("databricks_catalog_probe_partial alias=%s reason=%s", ws.alias, reason)
    store = catalog_store()
    for alias in found:
        try:
            await store.add(alias, [catalog], now)
        except Exception as exc:  # noqa: BLE001 - this run still routes; the next probes again
            logger.warning("databricks_catalog_index_unavailable reason=%s", type(exc).__name__)
    return frozenset(found)


async def catalog_index(
    caller: DatabricksCaller | None, *, now: float | None = None, refresh: bool = True
) -> dict[str, frozenset[str]] | None:
    """``{alias: catalogs}`` for every configured workspace listed at least once.

    With a ``caller`` and ``refresh``, stale workspaces are listed first as that caller,
    within :data:`REFRESH_BUDGET_SECONDS` (see the module docstring); ``refresh=False``
    reads the store as it is. None when the store fails (logged)."""

    now = time.time() if now is None else now
    store = catalog_store()
    try:
        if caller is not None and refresh:
            await _refresh(store, caller, now)
        index: dict[str, frozenset[str]] = {}
        for ws in workspaces():
            if await store.refreshed_at(ws.alias) is not None:
                index[ws.alias] = await store.catalogs(ws.alias, now)
    except Exception as exc:  # noqa: BLE001 - routing falls back without the index
        logger.warning("databricks_catalog_index_unavailable reason=%s", type(exc).__name__)
        return None
    return index


__all__ = [
    "CATALOG_NAME",
    "EXPIRE_SECONDS",
    "LOCK_SECONDS",
    "REFRESH_BUDGET_SECONDS",
    "REFRESH_SECONDS",
    "MemoryCatalogStore",
    "catalog_index",
    "catalog_store",
    "list_catalogs",
    "locate_catalog",
    "probe_catalog",
    "set_catalog_store",
]
