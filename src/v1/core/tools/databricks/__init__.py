"""Tools for the databricks-agent subagent. Every Databricks call runs as the
signed-in user, or the app with ``auth_mode: "app"`` in DATABRICKS_CONFIG (see ``client``)."""

from langchain_core.tools import BaseTool

from v1.core.config import Settings, get_settings
from v1.core.tools.databricks.jobs.tools import build_jobs_tools
from v1.core.tools.databricks.sql.tools import build_sql_tools
from v1.core.tools.databricks.workspaces import build_workspace_tools


def build_databricks_tools(settings: Settings) -> list[BaseTool]:
    """The subagent's SQL, job and workspace tools.

    Always built, so the access-control file can name them where the subagent is
    not registered. The tools never depend on the workspace list (it changes at
    runtime): each call resolves the run's workspace, and a job tool called in a
    workspace with jobs off returns ``JOBS_DISABLED_MESSAGE``.
    """

    return [*build_sql_tools(settings), *build_jobs_tools(settings), *build_workspace_tools()]


DATABRICKS_TOOLS = build_databricks_tools(get_settings())


async def close_databricks_resources() -> None:
    """App-shutdown hook for Databricks resources. Nothing is held open today: clients
    are built per call. Kept so app shutdown has one place to add any."""


__all__ = [
    "DATABRICKS_TOOLS",
    "build_databricks_tools",
    "close_databricks_resources",
]
