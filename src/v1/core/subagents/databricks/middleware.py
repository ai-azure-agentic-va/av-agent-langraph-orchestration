"""Tell the databricks-agent which workspace and tables the chat uses.

On every model call of the databricks-agent, this middleware appends to its system message,
for the run's resolved workspace (:func:`v1.core.tools.databricks.run_workspace.run_workspace`):
the workspace's label; :data:`JOBS_OFF_NOTE` when job lookup is off there; then either
:data:`TABLES_DROPPED_NOTE` (the selection belongs to another workspace) or a note naming the
tables the web client sent as ``configurable["databricks_tables"]``. A run the
``switch_workspace`` tool moved to the workspace owning a table's catalog gets
:data:`ROUTED_NOTE` instead of the label, and one moved to a workspace by name (in this run or
earlier in the chat) gets :data:`NAMED_NOTE`; the chat's selection never applies there, so a
sent selection gets :data:`TABLES_DROPPED_NOTE`. Every model call reads the run's workspace
afresh, so the call after a switch already sees it.

The notes are hints only: the tools enforce the workspace and the selection themselves.
Nothing is added when the chat's workspace is unavailable. Appended at the end of the system
message, like ``UserContextMiddleware``, so the static prompt stays a cacheable prefix.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import SystemMessage

from v1.core.tools.databricks.routing import BY_TABLE, current_routing
from v1.core.tools.databricks.run_workspace import run_workspace
from v1.core.tools.databricks.sql.scope import format_name
from v1.core.tools.databricks.sql.selection import run_scope, selection_dropped
from v1.core.tools.databricks.workspace_mapping import WorkspaceUnavailable

# ``run_workspace`` is looked up on this module at call time so tests can replace it.

WORKSPACE_NOTE = "Databricks workspace for this chat: {label}."
# Used instead of WORKSPACE_NOTE when the run was routed to another workspace: the one
# place a routed run is announced (tool answers name only their workspace).
ROUTED_NOTE = (
    "Databricks workspace for this run: {label} (switched from the chat's {chat}: the "
    "table's catalog {catalog} is there). Say so after the bold label, e.g. "
    "\"**In {label}** (switched from {chat}, where this table isn't), ...\"."
)
# Used instead of WORKSPACE_NOTE after a switch by name, in this run or earlier in the chat.
NAMED_NOTE = (
    "Databricks workspace for this run: {label} (switched from the chat's {chat} because "
    "the user asked for {label}; it stays on {label} until switched again). "
    "Use {label} for everything in this run. Say so after the bold label, e.g. "
    "\"**In {label}** (switched from {chat}), ...\"."
)
JOBS_OFF_NOTE = "Job lookup isn't enabled in this workspace; don't offer it."
TABLES_DROPPED_NOTE = "No tables are selected for this workspace."
SELECTION_NOTE = (
    "The user limited this chat to these tables: {tables}. Use them directly: describe them "
    "and query them; do not call search_tables."
)
# Used when some selected names were not echoed: search_tables only returns the selected
# tables (the tools are narrowed), so the agent can look the rest up there.
SELECTION_NOTE_HIDDEN = (
    "The user limited this chat to these tables: {tables}. Call search_tables to find the "
    "names not listed here (it only returns the selected tables), then describe and query "
    "them."
)

# A name part safe to echo into the system prompt. A backticked part can hold any printable
# text the client sent, so any other name is counted, never echoed.
_ECHOABLE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _selection_note(workspace: Any, legacy_fallback: bool) -> str | None:
    """The note naming the selected tables, or None with no (valid) selection."""

    try:
        selected, scope = run_scope(workspace, legacy_fallback)
    except ValueError:  # SelectionInvalid: the tools reject it
        return None
    if not selected:
        return None
    plain = [
        format_name(*parts)
        for parts in scope.entries
        if all(_ECHOABLE.fullmatch(part) for part in parts)
    ]
    hidden = len(scope.entries) - len(plain)
    tables = ", ".join(plain)
    if hidden:
        noun = "selected table" + ("s" if hidden != 1 else "")
        tables = f"{tables} and {hidden} more {noun}" if plain else f"{hidden} {noun}"
    return (SELECTION_NOTE_HIDDEN if hidden else SELECTION_NOTE).format(tables=tables)


def databricks_notes() -> str | None:
    """This run's workspace and table notes, one per line, or None when there are none."""

    try:
        workspace, legacy_fallback = run_workspace()
    except WorkspaceUnavailable:
        return None
    routed = current_routing()
    if routed is not None and routed.workspace.alias == routed.routed_from.alias:
        routed = None  # switched back to the chat's own workspace
    if routed is not None and routed.reason == BY_TABLE:
        lines = [
            ROUTED_NOTE.format(
                label=workspace.label, chat=routed.routed_from.label, catalog=routed.catalog
            )
        ]
    elif routed is not None:
        lines = [NAMED_NOTE.format(label=workspace.label, chat=routed.routed_from.label)]
    else:
        lines = [WORKSPACE_NOTE.format(label=workspace.label)]
    if not workspace.jobs_enabled:
        lines.append(JOBS_OFF_NOTE)
    if selection_dropped(workspace, legacy_fallback):
        lines.append(TABLES_DROPPED_NOTE)
    elif note := _selection_note(workspace, legacy_fallback):
        lines.append(note)
    return "\n".join(lines)


class DatabricksMiddleware(AgentMiddleware):
    """Append the run's Databricks workspace and selected tables to the databricks-agent's
    system prompt."""

    def _with_notes(self, request: ModelRequest) -> ModelRequest:
        text = databricks_notes()
        if text is None:
            return request
        existing = request.system_message.text if request.system_message is not None else ""
        content = f"{existing}\n\n{text}" if existing else text
        return request.override(system_message=SystemMessage(content=content))

    def wrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]
    ) -> ModelResponse:
        return handler(self._with_notes(request))

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        return await handler(self._with_notes(request))


__all__ = [
    "JOBS_OFF_NOTE",
    "NAMED_NOTE",
    "ROUTED_NOTE",
    "SELECTION_NOTE",
    "SELECTION_NOTE_HIDDEN",
    "TABLES_DROPPED_NOTE",
    "WORKSPACE_NOTE",
    "DatabricksMiddleware",
    "databricks_notes",
]
