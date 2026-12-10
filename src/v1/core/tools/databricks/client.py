"""How a Databricks tool call connects, its audit line, and the Jobs API over that connection.

A tool connects with :meth:`Databricks.connect`, or :meth:`DatabricksCaller.resolve` once
and :meth:`DatabricksCaller.connect` per workspace; either raises
:class:`DatabricksUnavailable` carrying the tool result to return. The caller's token is
resolved once per tool call (DATABRICKS_CONFIG's ``auth_mode``): in OBO mode with JWT
auth the token sign-in kept for them (``user_tokens``), never falling back to the app; under
dev auth the developer's ``az login``; in app mode the app's ``DefaultAzureCredential``. Each connect
builds a ``WorkspaceClient`` carrying that token.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import re
from collections.abc import Callable, Iterable
from itertools import islice
from typing import Any, TypeVar

from azure.identity import AzureCliCredential
from databricks.sdk import WorkspaceClient
from databricks.sdk.config import Config
from databricks.sdk.errors import (
    BadRequest,
    DatabricksError,
    InvalidParameterValue,
    NotFound,
    PermissionDenied,
    ResourceDoesNotExist,
    Unauthenticated,
)
from databricks.sdk.service.jobs import BaseRun, Run, RunOutput, RunType

from v1.core.config import get_settings
from v1.core.middlewares.user_context import caller_field
from v1.core.tools.databricks import user_tokens
from v1.core.tools.databricks.workspace_mapping import Workspace
from v1.utils.azure_credentials import get_azure_credential

# ``caller_field``, ``get_settings``, ``get_cli_credential``, ``get_azure_credential``,
# ``user_tokens``, ``_new_workspace_client`` and ``workspace_client`` are looked up on this
# module at call time so tests can replace them.

logger = logging.getLogger(__name__)

CLIENT_UNAVAILABLE_MESSAGE = "Databricks is unavailable right now. Try again in a few minutes."
SIGN_IN_MESSAGE = "Couldn't tell who you are. Sign in again and resend your message."
DATABRICKS_SIGN_IN_MESSAGE = (
    "Couldn't connect you to Databricks. Resend your message; if this keeps happening, "
    "ask a Databricks admin to check your access to the workspace."
)


@functools.cache
def get_cli_credential() -> AzureCliCredential:
    """The developer's ``az login`` (dev auth only), built once; it does not cache tokens."""

    return AzureCliCredential()


def _new_workspace_client(**kwargs: Any) -> WorkspaceClient:
    # The timeouts are ``Config`` fields, and the ``Config`` constructor already does
    # HTTP (host metadata discovery), so they must be set here to bound it too.
    return WorkspaceClient(config=Config(**kwargs))


async def workspace_client(host: str, token: str) -> WorkspaceClient:
    """A ``WorkspaceClient`` for ``host`` that sends ``token``. The SDK's HTTP and retry
    budgets are the longest tool timeout, not its 300 s default, so an unreachable
    workspace can't hold a worker thread. Raises ``ValueError`` for a blank host."""

    host = host.strip() if isinstance(host, str) else ""
    if not host:
        raise ValueError("Databricks workspace host is blank")
    settings = get_settings()
    seconds = max(1, math.ceil(settings.databricks_longest_timeout_seconds))
    kwargs = {
        "host": host,
        "token": token,
        "auth_type": "pat",
        "http_timeout_seconds": seconds,
        "retry_timeout_seconds": seconds,
    }
    # The constructor resolves config and may do I/O: keep it off the event loop.
    return await asyncio.to_thread(lambda: _new_workspace_client(**kwargs))


async def call_token() -> str:
    """A token from the app's credential in app mode, else the developer's ``az login``.
    Credential errors propagate."""

    settings = get_settings()
    source = get_azure_credential if settings.databricks_auth_mode == "app" else get_cli_credential
    # Building the credential and acquiring the token are blocking I/O.
    return (await asyncio.to_thread(lambda: source().get_token(settings.databricks_scope))).token


# The longest ``detail`` an audit line keeps; a longer one is cut and ends in "…".
MAX_AUDIT_DETAIL_CHARS = 2000
# C0 controls, DEL, C1 controls and the Unicode line/paragraph separators: anything that
# could end the line or rewrite the terminal. Each is written as a backslash escape.
_UNSAFE_CHARS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _log_safe(text: str) -> str:
    """``text`` with every control character escaped, so it stays on one log line."""

    return _UNSAFE_CHARS.sub(lambda m: m.group().encode("unicode_escape").decode(), str(text))


def audit_log(identity: str, *, workspace: str, action: str, detail: str) -> None:
    """The one app log line per Databricks call: who, where, what. Never a token.

    ``workspace``, ``action`` and ``detail`` can be steered by the user or the model, so
    control characters are escaped (nothing can forge a second line) and ``detail`` is
    cut to :data:`MAX_AUDIT_DETAIL_CHARS` (escapes counted), ending in "…" when cut.
    """

    detail = _log_safe(detail)
    if len(detail) > MAX_AUDIT_DETAIL_CHARS:
        detail = detail[:MAX_AUDIT_DETAIL_CHARS] + "…"
    logger.info(
        "databricks_call identity=%s workspace=%s action=%s detail=%s",
        identity,
        _log_safe(workspace),
        _log_safe(action),
        detail,
    )


# -- Jobs API ------------------------------------------------------------------------
# Read-only, as the caller: a run or job they can't view is ``_ABSENT``, like a missing
# one. The SDK is synchronous, so each call runs in a worker thread with a timeout.

T = TypeVar("T")

# "Doesn't exist" and "can't see it" look the same to the caller.
# InvalidParameterValue is what the API returns for a run ID that was never issued.
_ABSENT = (NotFound, PermissionDenied, ResourceDoesNotExist, InvalidParameterValue)


# The SDK's message when an error response isn't the API's JSON: a workspace that rejects a
# credential minted for another workspace answers 400 with a non-JSON body.
_UNPARSEABLE = "unable to parse response"


class JobsApiError(Exception):
    """A Jobs call failed or timed out. The message is detail for debugging only, never logged."""


class JobsClient:
    def __init__(self, workspace_client: Any, *, timeout_s: float):
        self._jobs = workspace_client.jobs
        self._timeout_s = timeout_s

    async def _call(self, fn: Callable[[], T]) -> T:
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn), self._timeout_s)
        except TimeoutError as exc:
            raise JobsApiError(f"no response after {self._timeout_s:g} seconds") from exc
        except DatabricksError as exc:
            raise JobsApiError(str(exc)) from exc

    async def _call_or_none(self, fn: Callable[[], T]) -> T | None:
        try:
            return await self._call(fn)
        except JobsApiError as exc:
            if isinstance(exc.__cause__, _ABSENT):
                return None
            raise

    async def get_run(self, run_id: int) -> Run | None:
        # The SDK's jobs mixin pages through and merges `tasks` and `iterations`.
        return await self._call_or_none(lambda: self._jobs.get_run(run_id, include_history=True))

    async def get_run_output(self, run_id: int) -> RunOutput:
        return await self._call(lambda: self._jobs.get_run_output(run_id))

    async def list_runs(self, job_id: int, *, limit: int) -> list[BaseRun]:
        return await self._call(
            lambda: _first(
                self._jobs.list_runs(job_id=job_id, completed_only=True, expand_tasks=True), limit
            )
        )

    async def list_workflow_runs(self, start_ms: int, end_ms: int, *, limit: int) -> list[BaseRun]:
        # Notebooks started with dbutils.notebook.run are separate WORKFLOW_RUNs, not tasks.
        return await self._call(
            lambda: _first(
                self._jobs.list_runs(
                    run_type=RunType.WORKFLOW_RUN,
                    start_time_from=start_ms,
                    start_time_to=end_ms,
                    completed_only=True,
                    expand_tasks=True,
                ),
                limit,
            )
        )

    async def list_submit_runs(self, start_ms: int, end_ms: int, *, limit: int) -> list[BaseRun]:
        # An Azure Data Factory Databricks activity submits a one-time run (SUBMIT_RUN), which
        # no saved job lists. Asked for explicitly: a listing without run_type returned none
        # of the ADF-submitted runs the app could read by ID in that window.
        return await self._call(
            lambda: _first(
                self._jobs.list_runs(
                    run_type=RunType.SUBMIT_RUN,
                    start_time_from=start_ms,
                    start_time_to=end_ms,
                    completed_only=True,
                    expand_tasks=True,
                ),
                limit,
            )
        )

    async def job_name(self, job_id: int) -> str | None:
        job = await self._call_or_none(lambda: self._jobs.get(job_id))
        return job.settings.name if job and job.settings else None

    async def find_jobs(self, name: str, *, limit: int) -> list[tuple[int, str]]:
        # `name` is the API's exact, case-insensitive filter.
        jobs = await self._call(lambda: _first(self._jobs.list(name=name), limit))
        return [(j.job_id, j.settings.name if j.settings else name) for j in jobs]


def _first(items: Iterable[T], limit: int) -> list[T]:
    # The SDK iterators page lazily, so stopping early also stops the API calls.
    return list(islice(items, limit))


def failure_fields(exc: BaseException) -> str:
    """``error=<type> cause=<type>`` for a log line: class names only, never the error text,
    which can hold job output or request detail."""
    cause = exc.__cause__
    return f"error={type(exc).__name__} cause={type(cause).__name__ if cause else '-'}"


def is_access_refused(exc: BaseException) -> bool:
    """Whether ``exc`` (or the SDK error it wraps) is the workspace refusing the caller outright,
    which no retry fixes: a 401, a 403, or the SDK's unparseable 400.

    A 403 for one run or job never gets here: ``_call_or_none`` reads it as absent first.
    """
    for error in (exc, exc.__cause__):
        if isinstance(error, (Unauthenticated, PermissionDenied)):
            return True
        if isinstance(error, BadRequest) and str(error).startswith(_UNPARSEABLE):
            return True
    return False


# -- connecting ------------------------------------------------------------------------


class DatabricksUnavailable(Exception):
    """A tool can't reach Databricks for the caller. ``payload`` is the tool result to
    return (an error naming ``message``); the warning is already logged."""

    def __init__(self, message: str) -> None:
        super().__init__()
        self.payload = json.dumps({"status": "error", "message": message})


class DatabricksCaller:
    """The run's caller and their token, resolved once per tool call, then used to connect
    to one or more workspaces."""

    def __init__(self, identity: str, token: str, tool: str) -> None:
        self.identity = identity
        self._token = token
        self._tool = tool

    @classmethod
    async def resolve(cls, tool: str) -> DatabricksCaller:
        """The run's caller and their token. Raises :class:`DatabricksUnavailable`:
        :data:`SIGN_IN_MESSAGE` without a caller, :data:`DATABRICKS_SIGN_IN_MESSAGE` without
        a kept token, :data:`CLIENT_UNAVAILABLE_MESSAGE` when the token can't be had."""

        try:
            identity = caller_field("identity")
        except Exception:  # noqa: BLE001 - no auth backend, or a field the user lacks
            identity = None
        if not (isinstance(identity, str) and identity.strip()):
            logger.warning("databricks_caller_unknown tool=%s", tool)
            raise DatabricksUnavailable(SIGN_IN_MESSAGE)
        try:
            if user_tokens.stores_tokens():
                token = await user_tokens.get(identity)
            else:
                token = await call_token()
        except Exception as exc:  # the token lookup or the credential
            _log_unavailable(tool, exc)
            raise DatabricksUnavailable(CLIENT_UNAVAILABLE_MESSAGE) from exc
        if token is None:
            logger.warning("databricks_token_missing tool=%s", tool)
            raise DatabricksUnavailable(DATABRICKS_SIGN_IN_MESSAGE)
        return cls(identity, token, tool)

    async def connect(self, workspace: Workspace) -> Databricks:
        """A :class:`Databricks` on ``workspace``. Raises :class:`DatabricksUnavailable`
        (:data:`CLIENT_UNAVAILABLE_MESSAGE`) when the client can't be built."""

        try:
            client = await workspace_client(workspace.host, self._token)
        except Exception as exc:  # the SDK's config resolution
            _log_unavailable(self._tool, exc)
            # The cause stays: the explain_run search reads it to tell a refusal apart.
            raise DatabricksUnavailable(CLIENT_UNAVAILABLE_MESSAGE) from exc
        return Databricks(self, workspace, client)


class Databricks:
    """One tool call on one workspace, acting as the caller (or the app in app mode)."""

    def __init__(self, caller: DatabricksCaller, workspace: Workspace, client: WorkspaceClient) -> None:
        self.caller = caller
        self.workspace = workspace
        self.client = client

    @classmethod
    async def connect(cls, workspace: Workspace, *, tool: str) -> Databricks:
        """Resolve the caller and connect to ``workspace`` in one step. Raises
        :class:`DatabricksUnavailable`."""

        return await (await DatabricksCaller.resolve(tool)).connect(workspace)

    def audit(self, action: str, detail: str) -> None:
        """This call's audit line (:func:`audit_log`) for the caller on this workspace."""

        audit_log(
            self.caller.identity, workspace=self.workspace.alias, action=action, detail=detail
        )


def _log_unavailable(tool: str, exc: BaseException) -> None:
    # Class only: the message can carry the host URL, request or credential detail.
    logger.warning("databricks_client_unavailable tool=%s error=%s", tool, type(exc).__name__)
