"""The ``list_workspaces`` and ``switch_workspace`` tools.

``list_workspaces`` reads only the configured workspaces (no Databricks call, no audit
line): the workspaces in config order, which one is the chat's and which one this run uses,
whether job lookup is on and whether its data is open or limited to an allowlist. Hosts and
warehouses are never shown.

``switch_workspace`` moves the run to another configured workspace, named by alias or label
(kept for the rest of the chat) or found as the owner of a ``catalog.schema.table``'s
catalog (this run only); see :mod:`v1.core.tools.databricks.routing`. It only picks among
the workspaces configured for the caller.
"""

import json

from langchain_core.tools import BaseTool, tool

import v1.core.tools.databricks.routing as routing
from v1.core.tools.databricks.workspace_mapping import WorkspaceUnavailable, workspaces
from v1.core.tools.databricks.run_workspace import (
    chat_workspace,
    run_workspace,
    workspace_unavailable_payload,
)

# ``workspaces``, ``chat_workspace`` and ``run_workspace`` are looked up on this module at
# call time so tests can replace them.

LIST_WORKSPACES = "list_workspaces"
SWITCH_WORKSPACE = "switch_workspace"
SWITCH_HINT = (
    "To use another workspace, ask for it by name (for example \"use dbw-ops\"); "
    "the chat keeps using it until you switch again."
)

LIST_DESCRIPTION = (
    "Lists the Databricks workspaces the user can use in this chat, marks the chat's current "
    "one, and says whether each has job lookup and open or limited data. `effective` is the "
    "workspace this run uses (it differs from `current` after `switch_workspace`)."
)

SWITCH_DESCRIPTION = (
    "Switches this chat's Databricks work to another workspace. Pass exactly one of: "
    "`workspace`, a workspace alias or label the user asked for (the chat keeps using it "
    "until switched again); or `table`, a catalog.schema.table the user named, to move "
    "this run to the workspace that owns its catalog when the current one doesn't. Call it "
    "before the data or job tools whenever the user asks to use, switch to or look in a "
    "workspace, or names a three-part table, and only then. Returns the workspace the run "
    "now uses (`workspace`), the chat's own (`switched_from`) and whether it moved "
    "(`switched`)."
)
NAME_UNKNOWN_MESSAGE = (
    "No Databricks workspace here is called that. Use one of `workspaces`, or ask the user "
    "which one they mean."
)
ONE_ARGUMENT_MESSAGE = "Pass exactly one of `workspace` or `table`."
TABLE_NAME_MESSAGE = "`table` must be a three-part catalog.schema.table name."


def list_workspaces_payload() -> str:
    """The tool's JSON result: the configured workspaces, in config order.

    ``current`` is the chat's workspace alias, or None when the chat's saved workspace is
    unknown. ``effective`` is the alias this run uses: the workspace it was routed to
    (:mod:`v1.core.tools.databricks.routing`), else the same as ``current``. With no
    workspace configured, the :func:`workspace_unavailable_payload` error.
    """

    configured = workspaces()
    if not configured:
        return workspace_unavailable_payload()
    try:
        current: str | None = chat_workspace()[0].alias
    except WorkspaceUnavailable:
        current = None
    try:
        effective: str | None = run_workspace()[0].alias
    except WorkspaceUnavailable:
        effective = None
    return json.dumps(
        {
            "status": "ok",
            "current": current,
            "effective": effective,
            "workspaces": [
                {
                    "label": ws.label,
                    "alias": ws.alias,
                    "current": ws.alias == current,
                    "jobs_enabled": ws.jobs_enabled,
                    "data": "open" if ws.scope.is_open else "limited",
                }
                for ws in configured
            ],
            "switch_hint": SWITCH_HINT,
        }
    )


def _rejected(message: str, **extra: object) -> str:
    return json.dumps({"status": "rejected", "message": message, **extra})


def _switched(routed: routing.Routing | None) -> str:
    """The tool's ``ok`` result for the run's workspace after a switch (or none)."""

    try:
        chat = chat_workspace()[0]
        now = routed.workspace if routed is not None else run_workspace()[0]
    except WorkspaceUnavailable:
        return workspace_unavailable_payload()
    return json.dumps(
        {
            "status": "ok",
            "workspace": now.label,
            "alias": now.alias,
            "switched_from": chat.label,
            "switched": now.alias != chat.alias,
            "jobs_enabled": now.jobs_enabled,
        }
    )


async def switch_workspace_payload(workspace: str | None = None, table: str | None = None) -> str:
    """The ``switch_workspace`` result: switch by ``workspace`` name or by ``table``.

    ``rejected`` for anything but exactly one argument, an unknown workspace name (with the
    configured aliases) or a ``table`` that isn't three-part; the workspace-unavailable error
    when the chat's workspace is refused. A ``table`` whose catalog the run's workspace has,
    or no other workspace has, leaves the run where it is.
    """

    workspace = (workspace or "").strip() or None
    table = (table or "").strip() or None
    if table is not None and table.count("`") == 2 and table[0] == table[-1] == "`":
        table = table[1:-1].strip() or None  # inline code: `catalog.schema.table`
    if (workspace is None) == (table is None):
        return _rejected(ONE_ARGUMENT_MESSAGE)
    try:
        chat_workspace()
    except WorkspaceUnavailable:
        return workspace_unavailable_payload()
    if workspace is not None:
        configured = workspaces()
        target = routing.find_workspace(workspace, configured)
        if target is None:
            return _rejected(NAME_UNKNOWN_MESSAGE, workspaces=[ws.alias for ws in configured])
        return _switched(routing.switch_to(target))
    if routing.catalog_of(table) is None:
        return _rejected(TABLE_NAME_MESSAGE)
    return _switched(await routing.route_run([table]))


def build_workspace_tools() -> list[BaseTool]:
    """``[list_workspaces, switch_workspace]``."""

    @tool(LIST_WORKSPACES, description=LIST_DESCRIPTION)
    def list_workspaces_tool() -> str:
        return list_workspaces_payload()

    @tool(SWITCH_WORKSPACE, description=SWITCH_DESCRIPTION)
    async def switch_workspace_tool(workspace: str | None = None, table: str | None = None) -> str:
        return await switch_workspace_payload(workspace, table)

    return [list_workspaces_tool, switch_workspace_tool]


__all__ = [
    "LIST_WORKSPACES",
    "NAME_UNKNOWN_MESSAGE",
    "ONE_ARGUMENT_MESSAGE",
    "SWITCH_HINT",
    "SWITCH_WORKSPACE",
    "TABLE_NAME_MESSAGE",
    "build_workspace_tools",
    "list_workspaces_payload",
    "switch_workspace_payload",
]
