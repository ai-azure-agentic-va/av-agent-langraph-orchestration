"""Shared runner and helpers for the Databricks and workspace-registry test scripts.

Not a test file: the ``test_databricks_*.py`` files
import it from their own folder, which Python puts on ``sys.path`` when a test file runs
as a script.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import sys
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from types import EllipsisType, SimpleNamespace
from typing import Any
from unittest.mock import patch

Check = tuple[str, Callable[[], object]]

# The OBO credentials Databricks needs with JWT auth.
OBO_ENV = {
    "ENTRA_TENANT_ID": "tenant-1",
    "ENTRA_CLIENT_ID": "client-1",
    "ENTRA_CLIENT_SECRET": "secret-1",
    "AZURE_KEY_VAULT_URI": "",
}


# -- runner --------------------------------------------------------------------------


def collect_tests(namespace: Mapping[str, Any]) -> list[Check]:
    """Every ``test_*`` function in ``namespace`` (a test module's globals), by name."""

    return [(name, value) for name, value in sorted(namespace.items()) if name.startswith("test_")]


def run_checks(checks: Iterable[Check]) -> int:
    """Runs every named check (awaiting async ones), reporting all; 1 if any failed."""

    checks = list(checks)
    failures = 0
    for name, check in checks:
        try:
            result = check()
            if inspect.iscoroutine(result):
                run_async(result)
        except Exception as exc:  # noqa: BLE001 - standalone runner reports all
            failures += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
        else:
            print(f"ok   {name}")
    print(f"\n{len(checks) - failures}/{len(checks)} passed")
    return 1 if failures else 0


def json_result(coro: Coroutine[Any, Any, str]) -> Any:
    """``coro``'s JSON text, run on a fresh loop and parsed."""

    return json.loads(asyncio.run(coro))


def run_tests(namespace: Mapping[str, Any]) -> int:
    """Runs every ``test_*`` function in ``namespace``; use as ``run_tests(globals())``."""

    return run_checks(collect_tests(namespace))


def run_async(coro: Coroutine[Any, Any, Any]) -> Any:
    """Runs ``coro`` to completion on a fresh loop.

    psycopg's async connections cannot run on Windows' default Proactor loop, so this uses
    a selector loop there; harmless elsewhere.
    """

    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        return runner.run(coro)


# -- logs ----------------------------------------------------------------------------


class LogCapture(logging.Handler):
    """Keeps every record it sees.

    ``records`` and ``messages`` grow as records arrive; ``getvalue()`` is what a
    ``StreamHandler`` with this handler's formatter would have written.
    """

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.messages.append(record.getMessage())

    def at(self, level: int) -> list[str]:
        return [r.getMessage() for r in self.records if r.levelno == level]

    def getvalue(self) -> str:
        return "".join(self.format(record) + "\n" for record in self.records)


@contextmanager
def captured_logs(*names: str, fmt: str | None = None) -> Iterator[LogCapture]:
    """Captures, at DEBUG, what the named loggers emit inside the ``with`` body."""

    capture = LogCapture()
    if fmt is not None:
        capture.setFormatter(logging.Formatter(fmt))
    loggers = [logging.getLogger(name) for name in names]
    saved = [(log, log.level, log.propagate) for log in loggers]
    for log in loggers:
        log.addHandler(capture)
        log.setLevel(logging.DEBUG)
    try:
        yield capture
    finally:
        for log, level, propagate in saved:
            log.removeHandler(capture)
            log.setLevel(level)
            log.propagate = propagate


# -- environment ---------------------------------------------------------------------


def set_env(values: Mapping[str, str | None]) -> None:
    """Sets each variable, or unsets it for None."""

    for key, value in values.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@contextmanager
def patched_env(values: Mapping[str, str | None]) -> Iterator[None]:
    """Set (or, for None, unset) environment variables for the ``with`` body."""

    saved = {key: os.environ.get(key) for key in values}
    set_env(values)
    try:
        yield
    finally:
        set_env(saved)


@contextmanager
def databricks_config(
    data: dict | None, env: Mapping[str, str | None] | None = None
) -> Iterator[None]:
    """Inside the block, ``DATABRICKS_CONFIG`` holds ``data`` as JSON (blank for None, so
    a developer's ``.env`` value can't win: an env value beats ``.env``) and ``env`` is
    applied on top."""

    values = {"DATABRICKS_CONFIG": "" if data is None else json.dumps(data), **(env or {})}
    with patched_env(values):
        yield


# -- platform user -------------------------------------------------------------------


class _ProxyUser:
    """Offline copy of langgraph_api's ProxyUser over a dict user (not a Mapping)."""

    def __init__(self, user: dict[str, Any]) -> None:
        self._user = user

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name not in self._user:
            raise AttributeError(name)
        return self._user[name]

    def get(self, key: str, default: Any = None) -> Any:
        return self.model_dump().get(key, default)

    def model_dump(self) -> dict[str, Any]:
        identity = self._user["identity"]
        return {
            "identity": identity,
            "is_authenticated": True,
            "display_name": identity,
            **self._user,
        }


def platform_user(
    user: dict[str, Any] | None = None,
    *,
    identity: str | None = None,
) -> Any:
    """``user`` wrapped as the platform does; a stand-in when langgraph_api isn't installed.

    Without ``user``, wraps ``{"identity": identity}``.
    """

    if user is None:
        if not identity:
            raise ValueError("platform_user needs a user dict or an identity")
        user = {"identity": identity}
    elif identity is not None:
        raise ValueError("pass either a user dict or an identity, not both")

    # langgraph_api.config reads these at import; any value will do for normalize_user.
    defaults = {"REDIS_URI": "redis://localhost:6379/0", "DATABASE_URI": "postgres://localhost/x"}
    try:
        with patched_env({key: os.environ.get(key, value) for key, value in defaults.items()}):
            from langgraph_api.auth.custom import normalize_user
    except ModuleNotFoundError as exc:
        if exc.name != "langgraph_api":
            raise
        # CI installs no langgraph_api; the image supplies it.
        return _ProxyUser(user)
    return normalize_user(user)


# -- SQL -----------------------------------------------------------------------------


class FakeStatementClient:
    """Stands in for StatementClient: records calls and returns queued results in order.

    Once the queue is empty it returns ``default`` (one row by default). Each call reports
    ``states`` to ``on_state`` first. ``warehouses`` and ``hosts`` are for tests to record
    the warehouse it was made for and the host each workspace client was built for.
    """

    def __init__(
        self, *results: object, default: object = None, states: tuple | None = None
    ) -> None:
        # Imported here so the registry tests don't load the SQL tool modules.
        from databricks.sdk.service.sql import StatementState

        from v1.core.tools.databricks.sql.statements import StatementResult

        self.results = list(results)
        if default is None:
            default = StatementResult("completed", ["n"], [["1"]])
        self.default = default
        self.states = (StatementState.RUNNING,) if states is None else states
        self.calls: list[dict] = []
        self.warehouses: list[str] = []
        self.hosts: list[str] = []

    async def execute(self, sql, *, parameters=None, max_rows, on_state=None):
        self.calls.append({"sql": sql, "parameters": parameters, "max_rows": max_rows})
        for state in self.states:
            if on_state:
                on_state(state)
        if self.results:
            return self.results.pop(0)
        return self.default


# -- a Databricks tool call's session ------------------------------------------------


@contextmanager
def databricks_session(
    *,
    kept_token: str | None = "user-token",
    stores: bool = True,
    user: Mapping[str, Any] | None = None,
    build: Callable[[str], Any] | None = None,
    get_error: Exception | None = None,
) -> Iterator[dict[str, list]]:
    """Run as ``user`` (default identity ``user:a``; ``{}`` for no caller) with the kept
    token ``kept_token`` (``stores``: OBO mode with JWT auth) and ``workspace_client``
    replaced by ``build(host)`` (may raise; default a bare object). Yields what was asked:
    ``asked`` (identities looked up), ``hosts`` and ``tokens`` (each client built)."""

    import v1.core.tools.databricks.client as dc

    user = {"identity": "user:a"} if user is None else user
    seen: dict[str, list] = {"asked": [], "hosts": [], "tokens": []}

    async def get(identity: str) -> str | None:
        seen["asked"].append(identity)
        if get_error is not None:
            raise get_error
        return kept_token

    async def workspace_client(host: str, token: str) -> Any:
        seen["hosts"].append(host)
        seen["tokens"].append(token)
        return build(host) if build is not None else object()

    with (
        patch.object(dc.user_tokens, "get", get),
        patch.object(dc.user_tokens, "stores_tokens", lambda settings=None: stores),
        patch.object(dc, "workspace_client", workspace_client),
        patch.object(dc, "caller_field", lambda key: user.get(key)),
    ):
        yield seen


# -- routing -------------------------------------------------------------------------

# Dev (the chat's) holds ``main``; dbw-ops holds ``ops_raw_dev``.
ROUTING_INDEX = {"dev": {"main"}, "dbw-ops": {"ops_raw_dev"}}




def __getattr__(name: str) -> Any:
    """``NO_ROWS``, a completed result without rows, made on first use so importing this
    module doesn't load the SQL tool modules."""

    if name != "NO_ROWS":
        raise AttributeError(name)
    from v1.core.tools.databricks.sql.statements import StatementResult

    return StatementResult("completed", [], [])


def valid_workspace(alias: str, entry: dict[str, Any]) -> Any:
    """``entry`` validated as workspace ``alias`` (asserted valid)."""

    from v1.core.tools.databricks.workspace_mapping import Workspace, validate_entry

    ws = validate_entry(alias, entry)
    assert isinstance(ws, Workspace), (alias, ws)
    return ws


@contextmanager
def routed_to(
    run_id: str,
    workspace: Any = None,
    routed_from: Any = None,
    catalog: str = "ops_raw_dev",
    *,
    config: Mapping[str, Any] | None = None,
) -> Iterator[None]:
    """Inside the block the router sees run ``run_id`` (its ``get_config`` returns ``config``,
    default just the run id) and, given ``workspace``, the run is routed there from
    ``routed_from`` by ``catalog``. The run's routing is dropped after."""

    import v1.core.tools.databricks.routing as routing

    config = {"metadata": {"run_id": run_id}} if config is None else config
    with patch.object(routing, "get_config", lambda: config):
        if workspace is not None:
            routing.set_routing(run_id, routing.Routing(workspace, routed_from, catalog))
        try:
            yield
        finally:
            routing.set_routing(run_id, None)


@contextmanager
def routed_run(
    index: Mapping[str, Iterable[str]] | EllipsisType | None,
    *,
    chat: str = "dev",
    run_id: str = "r1",
    results: Iterable[object] = (),
    default: object = None,
    routed: bool = False,
    dev_metadata: bool = True,
    build: Callable[[str], Any] | None = None,
) -> Iterator[Any]:
    """A graph run ``run_id`` on chat workspace ``chat``, for tools resolving through the
    real resolver and router.

    Two workspaces are configured: ``dev`` (label ``Dev``, metadata ``dev_meta.etl``) and
    ``dbw-ops`` (metadata ``ops_dev.etl_metadata_util``); ``index`` is the catalog index
    (None: none; ``...``: the real one). With ``routed``, the run starts routed from ``dev``
    to ``dbw-ops``, as ``switch_workspace`` would. Without
    ``dev_metadata``, ``dev`` has no metadata schema (only ``dbw-ops`` does). The
    caller is signed in (:func:`databricks_session`); workspace clients are ``build(host)``
    (default bare fakes). Yields a namespace: ``dev``, ``rpl``, ``factory`` (pass it to a
    ``build_*_tools``, or call ``tools(build_*_tools)``), ``fake`` (the statement client,
    answering ``results`` then ``default``), ``warehouses`` (one per client made), ``hosts``
    (one per workspace client) and ``index_calls``.
    """

    import v1.core.tools.databricks.routing as routing
    import v1.core.tools.databricks.run_workspace as rw
    import v1.core.tools.databricks.sql.selection as sql_selection
    from v1.core.tools.databricks.workspace_mapping import set_workspaces

    dev = valid_workspace(
        "dev",
        {
            "host": "https://adb-1.azuredatabricks.net",
            "sql_warehouse_id": "wh-dev",
            "label": "Dev",
            **({"metadata_schema": "dev_meta.etl", "metadata_env": "dev"} if dev_metadata else {}),
        },
    )
    rpl = valid_workspace(
        "dbw-ops",
        {
            "host": "https://adb-2.azuredatabricks.net",
            "sql_warehouse_id": "wh-rpl",
            "metadata_schema": "ops_dev.etl_metadata_util",
            "metadata_env": "dev",
        },
    )
    auth_user = platform_user(identity="user:a")
    config = {
        "metadata": {"run_id": run_id},
        "configurable": {"databricks_workspace": chat, "langgraph_auth_user": auth_user},
    }
    run = SimpleNamespace(
        dev=dev,
        rpl=rpl,
        fake=FakeStatementClient(*results, default=default),
        warehouses=[],
        hosts=[],
        index_calls=0,
        auth_user=auth_user,
    )

    async def fake_index(caller, *, now=None, refresh=True):
        run.index_calls += 1
        if index is None:
            return None
        return {alias: frozenset(names) for alias, names in index.items()}

    def factory(workspace_client: object, workspace: Any, query_tags: object = None) -> Any:
        run.warehouses.append(workspace.sql_warehouse_id)
        return run.fake

    def tools(make: Callable[..., Iterable[Any]], settings: Any = None) -> dict[str, Any]:
        if settings is None:
            from v1.core.config import Settings

            settings = Settings.model_construct()
        return {t.name: t for t in make(settings, factory)}

    run.factory, run.tools = factory, tools
    real_index = index is ...
    set_workspaces((dev, rpl))
    try:
        with (
            patch.object(rw, "get_config", lambda: config),
            patch.object(sql_selection, "get_config", lambda: config),
            nullcontext() if real_index else patch.object(routing, "catalog_index", fake_index),
            routed_to(run_id, rpl if routed else None, dev, config=config),
            databricks_session(user={"identity": "user:a"}, build=build) as seen,
        ):
            run.hosts = seen["hosts"]
            yield run
    finally:
        set_workspaces(())
