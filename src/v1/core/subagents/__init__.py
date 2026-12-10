import logging

from v1.core.config import get_settings
from v1.core.subagents.adf import ADF_SUBAGENT, close_adf_resources
from v1.core.subagents.adls import ADLS_SUBAGENT, close_adls_resources
from v1.core.subagents.databricks import DATABRICKS_SUBAGENT, close_databricks_resources
from v1.core.subagents.servicenow import SERVICENOW_SUBAGENT, close_servicenow_resources

_settings = get_settings()

# Build the workspaces now, so a bad entry in DATABRICKS_CONFIG stops startup
# (DatabricksConfigError names it) instead of surfacing on a chat. Checked whenever the
# config names a workspace, whether or not the auth the subagent needs is set. Imported
# only where it is used; the module is already loaded by the Databricks subagent above.
if _settings.databricks_config is not None and _settings.databricks_config.workspaces:
    from v1.core.tools.databricks import workspace_mapping

    workspace_mapping.workspaces()

# Users' Databricks tokens are kept in this process (user_tokens), so another replica
# never finds them. Until a shared store exists, OBO mode needs one replica.
if _settings.databricks_obo_mode and _settings.databricks_configured:
    logging.getLogger(__name__).warning(
        "databricks-agent runs as the signed-in user with tokens kept in this process: "
        "run one replica, or users on another replica are asked to resend"
    )

# Every subagent the backend has, registered here or not. The access-control file
# turns each one on or off and grants each group the ones it may use, with their
# tools; one file per environment, so it may name a subagent this one leaves out.
ALL_SUBAGENTS = [
    SERVICENOW_SUBAGENT,
    ADF_SUBAGENT,
    ADLS_SUBAGENT,
    DATABRICKS_SUBAGENT,
]

# The setting that gives each subagent its resource. ServiceNow needs none here.
RESOURCE_SETTINGS = {
    "adf-agent": "ADF_FACTORY_MAPPING",
    "adls-agent": "ADLS_ACCOUNT_MAPPING",
    "databricks-agent": "a workspace in DATABRICKS_CONFIG",
}

# The subagents whose resource is configured here. ``v1.core.agent`` registers
# those the access-control file turns on. Each one's description is all the
# orchestrator learns of it, so one left out is never mentioned.
CONFIGURED_SUBAGENTS = [
    SERVICENOW_SUBAGENT,
    *([ADF_SUBAGENT] if _settings.adf_configured else []),
    *([ADLS_SUBAGENT] if _settings.adls_configured else []),
    *([DATABRICKS_SUBAGENT] if _settings.databricks_configured else []),
]

__all__ = [
    "ADF_SUBAGENT",
    "ADLS_SUBAGENT",
    "ALL_SUBAGENTS",
    "CONFIGURED_SUBAGENTS",
    "DATABRICKS_SUBAGENT",
    "RESOURCE_SETTINGS",
    "SERVICENOW_SUBAGENT",
    "close_adf_resources",
    "close_adls_resources",
    "close_databricks_resources",
    "close_servicenow_resources",
]
