"""Running a statement on an all-purpose cluster, through the Command Execution API.

The counterpart of :class:`~v1.core.tools.databricks.sql.statements.StatementClient` for a
workspace configured with ``sql_cluster_id``: same ``execute`` contract, same
:class:`StatementResult` statuses, same handling of refused callers (``permission_denied``,
Databricks' text dropped) and transport failures.

Per statement it checks the cluster, opens a SQL execution context on it, runs the command,
polls until it finishes (reporting queued/running as the warehouse's PENDING/RUNNING) and
always destroys the context. A timeout or a client disconnect cancels the command.

A stopped cluster does not start itself the way a warehouse does: it is started as the caller
(which needs CAN RESTART) and the result is ``cluster_starting`` straight away, since a start
takes minutes, longer than the SQL timeout.

Spark rewrites ``${...}`` in the SQL text before parsing it (even inside string literals), after
the guard checked the text; that could read Spark conf or environment values or change the
query. So a statement containing ``${`` is refused before anything is sent.

The API has no parameter binding, so ``parameters`` are inlined as escaped string literals by
:func:`inline_parameters`; only the tools' own search/describe queries pass any. It has no
query tags either: the app's audit line records every call.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from databricks.sdk.errors import DatabricksError
from databricks.sdk.service.compute import (
    CommandStatus,
    ContextStatus,
    Language,
    Results,
    ResultType,
    State,
)
from databricks.sdk.service.sql import StatementState

from v1.core.tools.databricks.sql.statements import (
    _ACCESS_ERRORS,
    _NOT_FOUND_OR_DENIED,
    StatementResult,
    _access_denied,
    _message,
    _unreachable,
)

_READY = (State.RUNNING, State.RESIZING)
_STARTING = (State.PENDING, State.RESTARTING)
_STOPPED = (State.TERMINATED, State.TERMINATING)
_SUBSTITUTION = "${"
SUBSTITUTION_REFUSED = (
    "queries on this workspace's cluster can't contain '${' (Spark would substitute it); "
    "rewrite the query without it"
)
_REPORTED = {
    CommandStatus.QUEUED: StatementState.PENDING,
    CommandStatus.RUNNING: StatementState.RUNNING,
}


def inline_parameters(sql: str, parameters: Mapping[str, str]) -> str:
    """``sql`` with each ``:name`` of ``parameters`` replaced by its value as a Spark SQL
    string literal. One pass, so an inserted value is never scanned again."""

    if not parameters:
        return sql
    names = "|".join(sorted(map(re.escape, parameters), key=len, reverse=True))

    def literal(match: re.Match[str]) -> str:
        value = parameters[match.group(1)].replace("\\", "\\\\").replace("'", "\\'")
        return f"'{value}'"

    return re.sub(rf":({names})\b", literal, sql)


def _error_result(exc: Exception, step: str) -> StatementResult:
    if isinstance(exc, _ACCESS_ERRORS):
        return _access_denied(exc)
    if isinstance(exc, DatabricksError):
        return StatementResult("failed", message=_message(str(exc)))
    return _unreachable(exc, step)


def _to_result(results: Results | None, max_rows: int) -> StatementResult:
    if results is None:
        return StatementResult("completed")
    if results.result_type == ResultType.ERROR:
        message = _message(results.summary or results.cause or "the query failed")
        if any(marker in message for marker in _NOT_FOUND_OR_DENIED):
            return StatementResult("permission_or_not_found", message=message)
        return StatementResult("failed", message=message)
    if results.result_type != ResultType.TABLE:  # e.g. text: nothing tabular came back
        return StatementResult("completed")
    data = results.data or []
    return StatementResult(
        "completed",
        columns=[column.get("name") for column in results.schema or []],
        rows=data[:max_rows],
        truncated=bool(results.truncated) or len(data) > max_rows,
    )


class ClusterStatementClient:
    def __init__(
        self,
        workspace_client: Any,
        cluster_id: str,
        *,
        timeout_s: float,
        poll_interval_s: float,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._clusters = workspace_client.clusters
        self._api = workspace_client.command_execution
        self._cluster_id = cluster_id
        self._timeout_s = timeout_s
        self._poll_interval_s = poll_interval_s
        self._sleep = sleep
        self._clock = clock

    async def execute(
        self,
        sql: str,
        *,
        parameters: dict[str, str] | None = None,
        max_rows: int,
        on_state: Callable[[StatementState], None] | None = None,
    ) -> StatementResult:
        query = inline_parameters(sql, parameters or {})
        if _SUBSTITUTION in query:
            return StatementResult("failed", message=SUBSTITUTION_REFUSED)
        deadline = self._clock() + self._timeout_s
        try:
            stopped = await self._cluster_not_ready()
            if stopped is not None:
                return stopped
            created = await self._create_context()
        except Exception as exc:  # noqa: BLE001 - transport errors must not end the chat turn
            return _error_result(exc, "connect")

        context_id = created.context_id
        command: list[str | None] = [None]  # set once the command is submitted, for cancelling
        try:
            result = await self._run(context_id, query, deadline, max_rows, on_state, command)
        except asyncio.CancelledError:
            # The client went away: stop the query and free the context, off the event loop
            # (the SDK call can block for its whole retry window).
            asyncio.get_running_loop().run_in_executor(None, self._abandon, context_id, command[0])
            raise
        except Exception as exc:  # noqa: BLE001 - transport errors must not end the chat turn
            await asyncio.to_thread(self._abandon, context_id, command[0])
            return _error_result(exc, "poll")
        running = command[0] if result.status == "timeout" else None
        await asyncio.to_thread(self._abandon, context_id, running)
        return result

    async def _create_context(self) -> Any:
        """Open a SQL context. If the caller goes away meanwhile, the worker thread still
        finishes creating it: destroy it then, so contexts never pile up on the cluster."""

        loop = asyncio.get_running_loop()
        creating = asyncio.ensure_future(
            asyncio.to_thread(self._api.create, cluster_id=self._cluster_id, language=Language.SQL)
        )
        try:
            return await asyncio.shield(creating)
        except asyncio.CancelledError:

            def destroy_when_created(done: asyncio.Future) -> None:
                if not done.cancelled() and done.exception() is None:
                    loop.run_in_executor(None, self._abandon, done.result().context_id, None)

            creating.add_done_callback(destroy_when_created)
            raise

    async def _cluster_not_ready(self) -> StatementResult | None:
        """None when the cluster can take a command; else what to return instead. A stopped
        cluster is started as the caller first."""

        state = (await asyncio.to_thread(self._clusters.get, self._cluster_id)).state
        if state in _READY:
            return None
        if state in _STOPPED:
            await asyncio.to_thread(self._clusters.start, self._cluster_id)
            return StatementResult("cluster_starting")
        if state in _STARTING:
            return StatementResult("cluster_starting")
        shown = state.value if state else "unavailable"
        return StatementResult("failed", message=f"the cluster is {shown}")

    async def _run(
        self,
        context_id: str,
        query: str,
        deadline: float,
        max_rows: int,
        on_state: Callable[[StatementState], None] | None,
        command: list[str | None],
    ) -> StatementResult:
        while True:
            context = await asyncio.to_thread(
                self._api.context_status, self._cluster_id, context_id
            )
            if context.status == ContextStatus.RUNNING:
                break
            if context.status == ContextStatus.ERROR:
                return StatementResult("failed", message="the cluster could not open a SQL session")
            if self._clock() >= deadline:
                return self._timed_out()
            await self._sleep(self._poll_interval_s)

        submitted = await asyncio.to_thread(
            self._api.execute,
            cluster_id=self._cluster_id,
            context_id=context_id,
            command=query,
            language=Language.SQL,
        )
        command[0] = submitted.command_id
        last_state = None
        while True:
            response = await asyncio.to_thread(
                self._api.command_status, self._cluster_id, context_id, command[0]
            )
            reported = _REPORTED.get(response.status)
            if reported is None:
                break
            if reported != last_state and on_state:
                on_state(reported)
            last_state = reported
            if self._clock() >= deadline:
                return self._timed_out()
            await self._sleep(self._poll_interval_s)
        if response.status != CommandStatus.FINISHED:
            state = response.status.value.lower() if response.status else "lost"
            return StatementResult("failed", message=f"the query was {state}")
        return _to_result(response.results, max_rows)

    def _timed_out(self) -> StatementResult:
        return StatementResult("timeout", message=f"no result after {self._timeout_s:g} seconds")

    def _abandon(self, context_id: str, command_id: str | None) -> None:
        """Cancel ``command_id`` (when given) and destroy the context; best effort, since the
        cluster drops idle contexts on its own."""

        if command_id is not None:
            try:
                self._api.cancel(
                    cluster_id=self._cluster_id, context_id=context_id, command_id=command_id
                )
            except Exception:  # noqa: BLE001, S110 - best effort
                pass
        try:
            self._api.destroy(self._cluster_id, context_id)
        except Exception:  # noqa: BLE001, S110 - best effort
            pass
