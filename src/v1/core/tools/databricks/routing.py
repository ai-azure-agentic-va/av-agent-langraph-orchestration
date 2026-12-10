"""Which Databricks workspace a run uses after the databricks-agent switches it.

A chat sits on one workspace (:func:`run_workspace.chat_workspace`). The agent's
``switch_workspace`` tool (:mod:`v1.core.tools.databricks.workspaces`) moves a run off it:

- to a configured workspace by alias or label (:func:`switch_to`): the run uses it, and the
  chat's thread keeps using it (:func:`remember_workspace`) until the agent switches again
  or the chat's workspace changes;
- to the workspace that owns a table's catalog (:func:`route_run`): it finds the catalog
  (:func:`catalog_of`) in the shared catalog index (:func:`catalog_index.catalog_index`)
  and, when the run's workspace lacks it, picks the first configured workspace that has it
  (:func:`choose`). A catalog in no workspace's listing (the listings only show catalogs
  their callers may use) is asked for by name in every workspace
  (:func:`catalog_index.locate_catalog`) before the run stays. This switch lasts the run.

The tool only ever picks among the workspaces configured for the caller, so a switch never
reaches anything the user couldn't pick in the chat's workspace picker. Tools follow a
switch through :func:`run_workspace.run_workspace`. Switches are kept per run id
(``metadata.run_id``) and per thread id, each in a bounded LRU registry. Logs name aliases
only, never tokens or catalogs.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from langgraph.config import get_config

import v1.core.tools.databricks.catalog_index as _index
from v1.core.tools.databricks.catalog_index import catalog_index, locate_catalog
from v1.core.tools.databricks.client import DatabricksCaller, DatabricksUnavailable
from v1.core.tools.databricks.sql.scope import table_parts
from v1.core.tools.databricks.workspace_mapping import (
    Workspace,
    WorkspaceUnavailable,
    workspaces,
)

logger = logging.getLogger(__name__)

# How many runs' routings are kept; the least recently used drops out first.
MAX_RUNS = 1024
# How many threads' named workspaces are kept; the least recently used drops out first.
MAX_THREADS = 4096
# The most distinct catalogs one run looks up by name (all within one refresh budget).
MAX_LOCATED_CATALOGS = 3

# ``get_config``, ``catalog_index`` and ``locate_catalog`` are looked up on this module at
# call time so tests can replace them.

_routes: OrderedDict[str, Routing] = OrderedDict()
# thread id -> (the chat's workspace alias when it was named, the named workspace's alias)
_named: OrderedDict[str, tuple[str, str]] = OrderedDict()
_lock = threading.Lock()

# Why a run was routed (``Routing.reason``).
BY_TABLE = "table"  # a table's catalog is in that workspace
BY_NAME = "named"  # switched to a workspace by name in this run
BY_THREAD = "thread"  # switched to by name earlier in this chat


@dataclass(frozen=True)
class Routing:
    """The workspace a run moved to, the chat's workspace it moved from, why
    (:data:`BY_TABLE`, :data:`BY_NAME` or :data:`BY_THREAD`) and, by table, the catalog
    that moved it."""

    workspace: Workspace
    routed_from: Workspace
    catalog: str | None = None
    reason: str = BY_TABLE


def catalog_of(name: str) -> str | None:
    """The lowercased catalog of a three-part ``catalog.schema.table`` name; None for any
    other name (including a malformed one)."""

    parts = table_parts(name)
    return parts[0] if parts else None


def choose(
    catalog: str,
    chat: Workspace,
    index: Mapping[str, frozenset[str]],
    configured: Sequence[Workspace],
) -> Workspace | None:
    """The workspace to route to for ``catalog``, or None to stay on ``chat``.

    Stays when the chat's workspace isn't in ``index`` (its catalogs are unknown) or has the
    catalog. Otherwise the first workspace in ``configured`` order whose entry has it; None
    when none does.
    """

    if chat.alias not in index or catalog in index[chat.alias]:
        return None
    for ws in configured:
        if catalog in index.get(ws.alias, ()):
            return ws
    return None


def current_run_id() -> str | None:
    """The run's ``metadata.run_id``; None outside a graph run."""

    try:
        config = get_config() or {}
    except Exception:  # noqa: BLE001 - not inside a graph run
        return None
    run_id = (config.get("metadata") or {}).get("run_id")
    return str(run_id) if run_id else None


def current_thread_id() -> str | None:
    """The run's ``configurable.thread_id``; None outside a graph run or without one."""

    try:
        config = get_config() or {}
    except Exception:  # noqa: BLE001 - not inside a graph run
        return None
    thread_id = (config.get("configurable") or {}).get("thread_id")
    return str(thread_id) if thread_id else None


def find_workspace(name: str, configured: Sequence[Workspace]) -> Workspace | None:
    """The configured workspace whose alias or label is ``name`` (any case, surrounding
    spaces and backticks ignored), or None."""

    wanted = name.strip().strip("`").strip().lower()
    if not wanted:
        return None
    for ws in configured:
        if wanted in (ws.alias.lower(), ws.label.lower()):
            return ws
    return None


def remember_workspace(thread_id: str, chat: Workspace, named: Workspace) -> None:
    """Keep ``named`` as the thread's workspace while the chat stays on ``chat``; naming the
    chat's own workspace forgets it."""

    with _lock:
        if named.alias == chat.alias:
            _named.pop(thread_id, None)
            return
        _named[thread_id] = (chat.alias, named.alias)
        _named.move_to_end(thread_id)
        while len(_named) > MAX_THREADS:
            _named.popitem(last=False)


def remembered_workspace(
    thread_id: str, chat: Workspace, configured: Sequence[Workspace]
) -> Workspace | None:
    """The workspace the user named earlier in the thread, or None. A choice made while the
    chat was on another workspace (the user changed it since) or naming a workspace no
    longer configured is forgotten."""

    with _lock:
        kept = _named.get(thread_id)
        if kept is None:
            return None
        chat_alias, alias = kept
        target = next((ws for ws in configured if ws.alias == alias), None)
        if chat_alias != chat.alias or target is None:
            _named.pop(thread_id, None)
            return None
        _named.move_to_end(thread_id)
        return target


def forget_thread(thread_id: str) -> None:
    """Drop the thread's named workspace (tests)."""

    with _lock:
        _named.pop(thread_id, None)


def _chat() -> Workspace | None:
    """The chat's workspace, or None when it is refused or none is configured."""

    from v1.core.tools.databricks import run_workspace  # lazy: run_workspace imports this module

    try:
        return run_workspace.chat_workspace()[0]
    except WorkspaceUnavailable:
        return None


def _switch(run_id: str, routing: Routing) -> Routing:
    """Make ``routing`` the run's, replacing any earlier one, and log a move."""

    with _lock:
        _put(run_id, routing)
    if routing.workspace.alias != routing.routed_from.alias:
        logger.info(
            "databricks_workspace_routed from=%s to=%s reason=%s",
            routing.routed_from.alias,
            routing.workspace.alias,
            routing.reason,
        )
    return routing


def switch_to(target: Workspace) -> Routing | None:
    """Switch the current run to ``target`` (:data:`BY_NAME`) and keep it for the chat's
    thread; switching to the chat's own workspace forgets the thread's choice. None outside
    a run or when the chat's workspace is refused."""

    run_id = current_run_id()
    chat = _chat() if run_id is not None else None
    if run_id is None or chat is None:
        return None
    thread_id = current_thread_id()
    if thread_id is not None:
        remember_workspace(thread_id, chat, target)
    return _switch(run_id, Routing(workspace=target, routed_from=chat, reason=BY_NAME))


def current_routing() -> Routing | None:
    """The current run's routing: the run's own switch, else the workspace the chat's
    thread switched to earlier (:data:`BY_THREAD`). None when neither applies, outside a
    run, or when the chat's workspace is refused."""

    run_id = current_run_id()
    if run_id is None:
        return None
    with _lock:
        routed = _routes.get(run_id)
        if routed is not None:
            _routes.move_to_end(run_id)
            return routed
    thread_id = current_thread_id()
    if thread_id is None:
        return None
    chat = _chat()
    if chat is None:
        return None
    target = remembered_workspace(thread_id, chat, workspaces())
    if target is None:
        return None
    return Routing(workspace=target, routed_from=chat, reason=BY_THREAD)


def _put(run_id: str, routing: Routing) -> None:
    """Keep ``routing`` as the run's most recent entry, evicting the least recently used
    beyond :data:`MAX_RUNS` (call under ``_lock``)."""

    _routes[run_id] = routing
    _routes.move_to_end(run_id)
    while len(_routes) > MAX_RUNS:
        _routes.popitem(last=False)


def set_routing(run_id: str, routing: Routing | None) -> None:
    """Set (or with None, drop) a run's routing (tests)."""

    with _lock:
        if routing is None:
            _routes.pop(run_id, None)
        else:
            _put(run_id, routing)


def _unowned(catalog: str, chat: Workspace, index: Mapping[str, frozenset[str]]) -> bool:
    """Whether the chat's workspace is indexed and no indexed workspace has ``catalog``."""

    return chat.alias in index and not any(catalog in names for names in index.values())


async def _run_caller() -> DatabricksCaller | None:
    """The run's caller with their token, or None (logged) without one within
    :data:`catalog_index.REFRESH_BUDGET_SECONDS`."""

    try:
        return await asyncio.wait_for(
            DatabricksCaller.resolve("route_run"), _index.REFRESH_BUDGET_SECONDS
        )
    except DatabricksUnavailable:
        return None  # resolve logged why
    except Exception as exc:  # noqa: BLE001 - routing goes on with the stored index
        logger.warning("databricks_catalog_index_not_refreshed reason=%s", type(exc).__name__)
        return None


async def route_run(names: Iterable[str]) -> Routing | None:
    """Switch the current run to the workspace owning the first of ``names`` whose catalog
    the run's workspace lacks (:data:`BY_TABLE`, for this run only).

    The run's workspace is where it is now (:func:`current_routing`, else the chat's): a
    catalog it has keeps the run there. The stored index is read first, without listing:
    when it shows the run's workspace has every named catalog the run stays put at once.
    Otherwise the run's caller is resolved (within
    :data:`catalog_index.REFRESH_BUDGET_SECONDS`; without one the stored index is all
    :func:`choose` gets), the index is refreshed and :func:`choose` decides. A catalog no
    indexed workspace has, while the run's workspace is indexed, is looked up by name and
    :func:`choose` decides again with the workspaces where it exists. All of a call's
    lookups share one budget and cover at most :data:`MAX_LOCATED_CATALOGS` catalogs.

    The new routing, or None when the run stays: outside a run, when the chat's workspace
    is refused, no name has a catalog elsewhere, or there is no catalog index.
    """

    run_id = current_run_id()
    if run_id is None:
        return None
    chat = _chat()
    if chat is None:
        return None
    current = current_routing()
    start = current.workspace if current is not None else chat
    catalogs = [catalog for catalog in map(catalog_of, names) if catalog is not None]
    if not catalogs:
        return None
    # The stored index settles a run whose workspace has every named catalog: such a run
    # never waits on a token or a listing.
    stored = await catalog_index(None, refresh=False)
    if stored is not None and start.alias in stored and set(catalogs) <= stored[start.alias]:
        return None
    caller = await _run_caller()
    index = await catalog_index(caller)
    if index is None:
        return None
    configured = workspaces()
    probed: set[str] = set()
    # One budget for every by-name lookup in the call, however many catalogs it names.
    deadline = time.monotonic() + _index.REFRESH_BUDGET_SECONDS
    for catalog in catalogs:
        target = choose(catalog, start, index, configured)
        left = deadline - time.monotonic()
        if (
            target is None
            and catalog not in probed
            and len(probed) < MAX_LOCATED_CATALOGS
            and left > 0
            and _unowned(catalog, start, index)
        ):
            probed.add(catalog)
            located = await locate_catalog(caller, catalog, budget=left)
            index = {**index, **{a: index.get(a, frozenset()) | {catalog} for a in located}}
            target = choose(catalog, start, index, configured)
        if target is None:
            continue
        return _switch(
            run_id, Routing(workspace=target, routed_from=chat, catalog=catalog, reason=BY_TABLE)
        )
    return None


__all__ = [
    "BY_NAME",
    "BY_TABLE",
    "BY_THREAD",
    "MAX_LOCATED_CATALOGS",
    "MAX_RUNS",
    "MAX_THREADS",
    "Routing",
    "catalog_of",
    "choose",
    "current_routing",
    "current_run_id",
    "current_thread_id",
    "find_workspace",
    "forget_thread",
    "remember_workspace",
    "remembered_workspace",
    "route_run",
    "set_routing",
    "switch_to",
]
