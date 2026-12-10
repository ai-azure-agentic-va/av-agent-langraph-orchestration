"""The Databricks workspace this run uses.

The web client sends the chat's workspace alias as ``configurable["databricks_workspace"]``.
:func:`run_workspace` resolves it for the run's caller with
:func:`v1.core.tools.databricks.workspace_mapping.resolve_workspace`: a configured alias is used, an
unknown one is refused (:class:`WorkspaceUnavailable`), and only a missing alias falls back to
the default (first) workspace; a refused alias is never substituted. That is
:func:`chat_workspace`. Once the ``switch_workspace`` tool has switched the run, or the chat's
thread switched earlier (:mod:`v1.core.tools.databricks.routing`), :func:`run_workspace` returns
that workspace instead.

Tools catch the refusal and return :func:`workspace_unavailable_payload`.
"""

import json

from langgraph.config import get_config

from v1.core.tools.databricks.routing import current_routing
from v1.core.tools.databricks.workspace_mapping import (
    WORKSPACE_UNAVAILABLE_MESSAGE,
    Workspace,
    WorkspaceUnavailable,
    resolve_workspace,
)

# ``get_config`` is looked up on this module at call time so tests can replace it.

WORKSPACE_KEY = "databricks_workspace"


def _requested_alias() -> str | None:
    """The run's ``databricks_workspace``; None outside a run or when it was not sent.

    Raises :class:`WorkspaceUnavailable` when it was sent but isn't a string: a malformed
    alias is refused, never read as missing (which would fall back to another workspace).
    """

    try:
        config = get_config()
    except RuntimeError:  # not inside a graph run
        return None
    configurable = (config or {}).get("configurable") or {}
    alias = configurable.get(WORKSPACE_KEY)
    if alias is None or isinstance(alias, str):
        return alias
    raise WorkspaceUnavailable()


def chat_workspace() -> tuple[Workspace, bool]:
    """The chat's workspace and whether the default one stood in for a missing alias.

    Raises :class:`WorkspaceUnavailable` when the alias is unknown or malformed, or no
    workspace is configured.
    """

    return resolve_workspace(_requested_alias())


def run_workspace() -> tuple[Workspace, bool]:
    """The workspace this run uses: the one it was switched to
    (:func:`v1.core.tools.databricks.routing.current_routing`), never flagged as a fallback,
    else :func:`chat_workspace`.

    Raises :class:`WorkspaceUnavailable` as :func:`chat_workspace` does when not routed.
    """

    routed = current_routing()
    if routed is not None:
        return routed.workspace, False
    return chat_workspace()


def workspace_unavailable_payload() -> str:
    """Tool result when :func:`run_workspace` raises :class:`WorkspaceUnavailable`."""

    return json.dumps({"status": "error", "message": WORKSPACE_UNAVAILABLE_MESSAGE})
