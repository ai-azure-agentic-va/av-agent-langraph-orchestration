from v1.core.config import get_settings
from v1.core.subagents.adf import ADF_SUBAGENT, close_adf_resources
from v1.core.subagents.adls import ADLS_SUBAGENT, close_adls_resources
from v1.core.subagents.databricks import DATABRICKS_SUBAGENT, close_databricks_resources
from v1.core.subagents.servicenow import SERVICENOW_SUBAGENT, close_servicenow_resources

_settings = get_settings()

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
    "databricks-agent": "DATABRICKS_WORKSPACE_MAPPING",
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
