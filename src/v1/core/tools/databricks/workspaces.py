"""The ``list_workspaces`` tool: which Databricks workspaces can be used here.

It reads only the configured workspaces (no Databricks call, no audit line): the
workspaces in config order, which one is the chat's, whether job lookup
is on and whether its data is open or limited to an allowlist. Hosts and warehouses are
never shown. The tool can't change the chat's workspace; ``switch_hint`` points the user
to the chat's workspace picker.
"""

import json

from langchain_core.tools import BaseTool, tool

from v1.core.tools.databricks.workspace_mapping import WorkspaceUnavailable, workspaces
from v1.core.tools.databricks.run_workspace import run_workspace, workspace_unavailable_payload

# ``workspaces`` and ``run_workspace`` are looked up on this module at call time so tests
# can replace them.

LIST_WORKSPACES = "list_workspaces"
SWITCH_HINT = "To use another workspace, choose it in the chat's workspace picker."

LIST_DESCRIPTION = (
    "Lists the Databricks workspaces the user can use in this chat, marks the chat's current "
    "one, and says whether each has job lookup and open or limited data. It can't switch the "
    "chat's workspace."
)


def list_workspaces_payload() -> str:
    """The tool's JSON result: the configured workspaces, in config order.

    ``current`` is the chat's workspace alias, or None when the chat's saved workspace is
    unknown. With no workspace configured, the
    :func:`workspace_unavailable_payload` error.
    """

    configured = workspaces()
    if not configured:
        return workspace_unavailable_payload()
    try:
        current: str | None = run_workspace()[0].alias
    except WorkspaceUnavailable:
        current = None
    return json.dumps(
        {
            "status": "ok",
            "current": current,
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


def build_workspace_tools() -> list[BaseTool]:
    """``[list_workspaces]``; it takes no arguments."""

    @tool(LIST_WORKSPACES, description=LIST_DESCRIPTION)
    def list_workspaces_tool() -> str:
        return list_workspaces_payload()

    return [list_workspaces_tool]


__all__ = [
    "LIST_WORKSPACES",
    "SWITCH_HINT",
    "build_workspace_tools",
    "list_workspaces_payload",
]
