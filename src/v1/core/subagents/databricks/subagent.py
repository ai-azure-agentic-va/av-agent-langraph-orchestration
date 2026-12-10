from __future__ import annotations

from v1.core.subagents.databricks.middleware import DatabricksMiddleware
from v1.core.middlewares.user_context import SUBAGENT_GUIDANCE, UserContextMiddleware
from v1.core.prompts import DATABRICKS_SUBAGENT_DESCRIPTION, DATABRICKS_SUBAGENT_PROMPT
from v1.core.tools import DATABRICKS_TOOLS

# Every tool runs as the signed-in user (or the app in app mode), narrowed by the
# workspace's allowlist. Grants are not ownership, so Databricks does not scope "my tables"
# or "my job"; the signed-in-user block tells the subagent who "my" is in the delegated
# task text. The selection note names the tables the user picked for this chat, so the
# subagent queries them instead of searching.
DATABRICKS_SUBAGENT = {
    "name": "databricks-agent",
    "description": DATABRICKS_SUBAGENT_DESCRIPTION,
    "system_prompt": DATABRICKS_SUBAGENT_PROMPT,
    "tools": DATABRICKS_TOOLS,
    "middleware": [
        UserContextMiddleware(guidance=SUBAGENT_GUIDANCE),
        DatabricksMiddleware(),
    ],
}
