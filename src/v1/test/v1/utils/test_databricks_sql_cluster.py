"""Tests for running SQL on an all-purpose cluster (Command Execution API).

Fake ``clusters`` and ``command_execution`` APIs stand in for Databricks. No network.
Runs standalone (``python test_databricks_sql_cluster.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

from databricks.sdk.errors import PermissionDenied
from databricks.sdk.service.compute import (
    CommandStatus,
    CommandStatusResponse,
    ContextStatus,
    ContextStatusResponse,
    Language,
    Results,
    ResultType,
    State,
)
from databricks.sdk.service.sql import StatementState
from databricks_test_support import run_tests

from v1.core.tools.databricks.sql.cluster import ClusterStatementClient, inline_parameters
from v1.core.tools.databricks.sql.statements import UNREACHABLE_MESSAGE

CLUSTER = "0123-456789-abcdefgh"


def table(rows, columns=("n",), truncated=False):
    return CommandStatusResponse(
        id="cmd1",
        status=CommandStatus.FINISHED,
        results=Results(
            result_type=ResultType.TABLE,
            data=rows,
            schema=[{"name": c, "type": "string"} for c in columns],
            truncated=truncated,
        ),
    )


def error(summary, cause=None):
    return CommandStatusResponse(
        id="cmd1",
        status=CommandStatus.FINISHED,
        results=Results(result_type=ResultType.ERROR, summary=summary, cause=cause),
    )


def status(state):
    return CommandStatusResponse(id="cmd1", status=state)


class FakeClusters:
    def __init__(self, state=State.RUNNING, *, start_error=None, get_error=None):
        self.state = state
        self.start_error = start_error
        self.get_error = get_error
        self.started = []

    def get(self, cluster_id):
        if self.get_error:
            raise self.get_error
        return SimpleNamespace(cluster_id=cluster_id, state=self.state)

    def start(self, cluster_id):
        if self.start_error:
            raise self.start_error
        self.started.append(cluster_id)
        return SimpleNamespace(cluster_id=cluster_id)


class FakeCommands:
    def __init__(self, *command_polls, context_polls=(ContextStatus.RUNNING,)):
        self.context_polls = list(context_polls)
        self.command_polls = list(command_polls)
        self.created = []
        self.executed = []
        self.cancelled = []
        self.destroyed = []

    def create(self, *, cluster_id=None, language=None):
        self.created.append((cluster_id, language))
        return SimpleNamespace(context_id="ctx1", cluster_id=cluster_id)

    def context_status(self, cluster_id, context_id):
        state = self.context_polls.pop(0) if len(self.context_polls) > 1 else self.context_polls[0]
        return ContextStatusResponse(id=context_id, status=state)

    def execute(self, *, cluster_id=None, command=None, context_id=None, language=None):
        self.executed.append(
            {"cluster_id": cluster_id, "command": command, "context_id": context_id, "language": language}
        )
        return SimpleNamespace(command_id="cmd1", context_id=context_id, cluster_id=cluster_id)

    def command_status(self, cluster_id, context_id, command_id):
        return self.command_polls.pop(0) if len(self.command_polls) > 1 else self.command_polls[0]

    def cancel(self, *, cluster_id=None, command_id=None, context_id=None):
        self.cancelled.append(command_id)

    def destroy(self, cluster_id, context_id):
        self.destroyed.append(context_id)


async def no_sleep(_seconds):
    return None


def ticking_clock(step=1.0):
    now = [0.0]

    def clock():
        now[0] += step
        return now[0]

    return clock


def run(commands, clusters=None, sql="SELECT 1", *, max_rows=5, clock=lambda: 0.0, sleep=no_sleep, **kwargs):
    workspace = SimpleNamespace(clusters=clusters or FakeClusters(), command_execution=commands)
    client = ClusterStatementClient(
        workspace, CLUSTER, timeout_s=10, poll_interval_s=0, sleep=sleep, clock=clock
    )
    return asyncio.run(client.execute(sql, max_rows=max_rows, **kwargs))


def test_running_cluster_returns_rows_and_destroys_context() -> None:
    commands = FakeCommands(table([["1"]]))
    result = run(commands, sql="SELECT 1 AS n")
    assert (result.status, result.columns, result.rows, result.truncated) == ("completed", ["n"], [["1"]], False)
    assert commands.created == [(CLUSTER, Language.SQL)]
    assert commands.executed == [
        {"cluster_id": CLUSTER, "command": "SELECT 1 AS n", "context_id": "ctx1", "language": Language.SQL}
    ]
    assert commands.destroyed == ["ctx1"]


def test_rows_beyond_max_rows_are_truncated() -> None:
    result = run(FakeCommands(table([["1"], ["2"], ["3"]])), max_rows=2)
    assert (result.rows, result.truncated) == ([["1"], ["2"]], True)


def test_cluster_truncated_flag_is_kept() -> None:
    assert run(FakeCommands(table([["1"]], truncated=True))).truncated is True


def test_text_result_is_completed_without_rows() -> None:
    commands = FakeCommands(
        CommandStatusResponse(
            id="cmd1", status=CommandStatus.FINISHED, results=Results(result_type=ResultType.TEXT, data="OK")
        )
    )
    result = run(commands)
    assert (result.status, result.columns, result.rows) == ("completed", [], [])


def test_queued_then_running_reports_pending_then_running() -> None:
    seen = []
    commands = FakeCommands(
        status(CommandStatus.QUEUED),
        status(CommandStatus.QUEUED),
        status(CommandStatus.RUNNING),
        table([["1"]]),
    )
    result = run(commands, on_state=seen.append)
    assert result.status == "completed"
    assert seen == [StatementState.PENDING, StatementState.RUNNING]


def test_terminated_cluster_is_started_and_reports_starting() -> None:
    clusters, commands = FakeClusters(State.TERMINATED), FakeCommands(table([["1"]]))
    result = run(commands, clusters)
    assert result.status == "cluster_starting"
    assert clusters.started == [CLUSTER]
    assert commands.created == [] and commands.executed == []


def test_pending_cluster_reports_starting_without_start() -> None:
    for state in (State.PENDING, State.RESTARTING):
        clusters = FakeClusters(state)
        assert run(FakeCommands(table([["1"]])), clusters).status == "cluster_starting", state
        assert clusters.started == []


def test_resizing_cluster_runs_the_query() -> None:
    assert run(FakeCommands(table([["1"]])), FakeClusters(State.RESIZING)).status == "completed"


def test_terminated_cluster_start_refused_is_permission_denied() -> None:
    clusters = FakeClusters(State.TERMINATED, start_error=PermissionDenied("no CAN RESTART on x"))
    result = run(FakeCommands(table([["1"]])), clusters)
    assert (result.status, result.message) == ("permission_denied", None)


def test_cluster_get_refused_is_permission_denied() -> None:
    clusters = FakeClusters(get_error=PermissionDenied("no CAN ATTACH TO"))
    result = run(FakeCommands(table([["1"]])), clusters)
    assert (result.status, result.message) == ("permission_denied", None)


def test_error_result_not_found_is_permission_or_not_found() -> None:
    commands = FakeCommands(error("[TABLE_OR_VIEW_NOT_FOUND] The table `a`.`b`.`c` cannot be found."))
    result = run(commands)
    assert result.status == "permission_or_not_found"
    assert "TABLE_OR_VIEW_NOT_FOUND" in result.message
    assert commands.destroyed == ["ctx1"]


def test_error_result_other_is_failed_with_trimmed_message() -> None:
    result = run(FakeCommands(error("x" * 2000)))
    assert result.status == "failed" and len(result.message) == 1000


def test_error_result_falls_back_to_cause() -> None:
    result = run(FakeCommands(error(None, cause="ParseException: bad syntax")))
    assert (result.status, result.message) == ("failed", "ParseException: bad syntax")


def test_cancelled_or_errored_command_is_failed() -> None:
    for state in (CommandStatus.CANCELLED, CommandStatus.ERROR):
        assert run(FakeCommands(status(state))).status == "failed", state


def test_timeout_cancels_command_and_destroys_context() -> None:
    commands = FakeCommands(status(CommandStatus.RUNNING))
    result = run(commands, clock=ticking_clock(3.0))
    assert result.status == "timeout" and result.message == "no result after 10 seconds"
    assert commands.cancelled == ["cmd1"]
    assert commands.destroyed == ["ctx1"]


def test_context_never_running_times_out() -> None:
    commands = FakeCommands(table([["1"]]), context_polls=(ContextStatus.PENDING,))
    result = run(commands, clock=ticking_clock(3.0))
    assert result.status == "timeout"
    assert commands.executed == []
    assert commands.destroyed == ["ctx1"]


def test_context_error_is_failed() -> None:
    commands = FakeCommands(table([["1"]]), context_polls=(ContextStatus.ERROR,))
    result = run(commands)
    assert result.status == "failed" and commands.executed == []
    assert commands.destroyed == ["ctx1"]


def test_cancelled_task_cancels_command_and_destroys_context() -> None:
    async def disconnected(_seconds):
        raise asyncio.CancelledError

    commands = FakeCommands(status(CommandStatus.RUNNING))
    with contextlib.suppress(asyncio.CancelledError):
        run(commands, sleep=disconnected)
        raise AssertionError("execute did not propagate CancelledError")
    # asyncio.run waits for the default executor before returning.
    assert commands.cancelled == ["cmd1"]
    assert commands.destroyed == ["ctx1"]


def test_spark_variable_substitution_is_refused_before_anything_runs() -> None:
    """Spark rewrites ${...} in the SQL text after the guard checked it (even inside
    literals), so it could read Spark conf or environment values. Never sent."""
    for sql, parameters in (
        ("SELECT '${env:SECRET}'", None),
        ("SELECT * FROM t WHERE c LIKE :k0", {"k0": "%${spark.app.name}%"}),
    ):
        clusters, commands = FakeClusters(), FakeCommands(table([["1"]]))
        result = run(commands, clusters, sql=sql, parameters=parameters)
        assert result.status == "failed" and "${" in result.message, result
        assert commands.created == [] and commands.executed == [], sql


def test_cancelled_while_opening_context_still_destroys_it() -> None:
    """A disconnect while the context is being created must not leak it on the cluster."""
    import threading

    gate = threading.Event()

    class SlowCreate(FakeCommands):
        def create(self, **kwargs):
            gate.wait(5)
            return super().create(**kwargs)

    commands = SlowCreate(table([["1"]]))
    workspace = SimpleNamespace(clusters=FakeClusters(), command_execution=commands)
    client = ClusterStatementClient(workspace, CLUSTER, timeout_s=10, poll_interval_s=0)

    async def main():
        task = asyncio.create_task(client.execute("SELECT 1", max_rows=5))
        await asyncio.sleep(0.05)
        task.cancel()
        gate.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        for _ in range(100):  # the destroy runs off the loop once create returns
            if commands.destroyed:
                break
            await asyncio.sleep(0.01)

    asyncio.run(main())
    assert commands.destroyed == ["ctx1"] and commands.executed == []


def test_transport_error_is_unreachable() -> None:
    clusters = FakeClusters(get_error=ConnectionError("https://adb-1/?token=dapi-secret"))
    result = run(FakeCommands(table([["1"]])), clusters)
    assert (result.status, result.message) == ("failed", UNREACHABLE_MESSAGE)


def test_inline_parameters_escapes_and_is_single_pass() -> None:
    sql = "WHERE a = :catalog AND b LIKE :k0 AND c LIKE :k1"
    out = inline_parameters(sql, {"catalog": "x'y", "k0": "%a\\b%", "k1": "%:k0%"})
    assert out == "WHERE a = 'x\\'y' AND b LIKE '%a\\\\b%' AND c LIKE '%:k0%'"
    assert inline_parameters("SELECT 1", {}) == "SELECT 1"


def test_inline_parameters_matches_whole_names_only() -> None:
    out = inline_parameters("SELECT :k1, :k10, :k", {"k1": "a", "k10": "b", "k": "c"})
    assert out == "SELECT 'a', 'b', 'c'"


def test_parameters_are_inlined_into_the_executed_command() -> None:
    commands = FakeCommands(table([["1"]]))
    run(commands, sql="SELECT * FROM t WHERE x = :schema", parameters={"schema": "o'k"})
    assert commands.executed[0]["command"] == "SELECT * FROM t WHERE x = 'o\\'k'"


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
