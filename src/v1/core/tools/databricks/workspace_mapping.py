"""Which Databricks workspaces this deployment knows, and which one a chat uses.

A workspace is an alias with ``{label, host, sql_warehouse_id, data_allowlist,
jobs_enabled}``. :func:`workspaces` builds them from
``DATABRICKS_WORKSPACE_MAPPING`` (alias -> entry), in mapping order. Each entry is checked
by :func:`validate_entry`, which names the first bad field (a host must be an
``https://`` URL on ``*.azuredatabricks.net``); a bad entry is logged and skipped, never
stopping the others.

Like ADF factories and ADLS accounts, every workspace is available to every caller the
access-control file lets use the databricks-agent. A chat's alias resolves to a configured
workspace, or is refused with
:data:`WORKSPACE_UNAVAILABLE_MESSAGE`. Only a *missing* alias (or ``default``) falls back,
to the default (first) workspace. A blank alias that was sent is refused. Never another
workspace.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from v1.core.config import get_settings

if TYPE_CHECKING:
    from v1.core.config import Settings
    from v1.core.tools.databricks.sql.scope import DataScope

logger = logging.getLogger(__name__)

LEGACY_ALIAS = "default"

# The databricks-agent's name: its ``task`` ``subagent_type`` and its name in the
# access-control file.
DATABRICKS_SUBAGENT_NAME = "databricks-agent"
# A workspace alias (used with ``fullmatch``); ``default`` is refused separately.
ALIAS_PATTERN = re.compile(r"[a-z0-9-]{1,64}")
WORKSPACE_UNAVAILABLE_MESSAGE = (
    "This chat's Databricks workspace isn't available to you. Pick another in the workspace menu."
)
# The keys a workspace entry may carry; any other key refuses the entry.
ENTRY_FIELDS = ("label", "host", "sql_warehouse_id", "data_allowlist", "jobs_enabled")
# A SQL warehouse ID (used with ``fullmatch``): it is put into the warehouses API path.
_WAREHOUSE_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
# An Azure Databricks workspace hostname (urlsplit lowercases it).
_AZURE_DATABRICKS_HOST = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+azuredatabricks\.net"
)


class WorkspaceUnavailable(Exception):
    """The requested workspace is unknown, or none is configured."""

    def __init__(self, message: str = WORKSPACE_UNAVAILABLE_MESSAGE) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class Workspace:
    alias: str
    label: str
    host: str
    sql_warehouse_id: str
    data_allowlist: str | None  # as written; ``scope`` is what it allows
    scope: DataScope
    jobs_enabled: bool


def _text(value: Any) -> str | None:
    """A stripped non-empty string, or None."""

    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def check_host(value: Any) -> str | None:
    """The workspace URL, stripped, when it is ``https://`` on an Azure Databricks host
    (``*.azuredatabricks.net``, any case, with at most a trailing ``/``); else None.

    No other path, port, user, query or fragment: the host is where the app's token goes.
    """

    text = _text(value)
    if text is None:
        return None
    try:
        url = urlsplit(text)
        port = url.port
    except ValueError:
        return None
    if (
        url.scheme.lower() != "https"
        or port is not None
        or url.username is not None
        or url.password is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or not _AZURE_DATABRICKS_HOST.fullmatch(url.hostname or "")
    ):
        return None
    return text


def check_warehouse_id(value: Any) -> str | None:
    """``value`` stripped when it is a SQL warehouse ID :func:`validate_entry` accepts
    (letters, digits and ``-``, at most 64), else None. It goes into an API path."""

    text = _text(value)
    return text if text is not None and _WAREHOUSE_ID.fullmatch(text) else None


def _scope(raw: Any) -> DataScope | None:
    """The allowlist's scope; None when set but blank or malformed (never open scope)."""

    # Imported here: importing it loads v1.core.tools, whose tools import this module.
    from v1.core.tools.databricks.sql.scope import DataScope

    if raw is None:
        return DataScope()
    if not isinstance(raw, str) or not any(entry.strip() for entry in raw.split(",")):
        return None
    try:
        return DataScope.parse(raw)
    except ValueError:
        return None


def validate_entry(alias: str, entry: Mapping[str, Any]) -> Workspace | str:
    """The workspace ``entry`` describes under ``alias``, or the first bad field's name
    (``alias``, ``entry``, ``host``, ``sql_warehouse_id``, ``data_allowlist``, ``label``,
    ``jobs_enabled``). Every workspace entry goes through here."""

    if not isinstance(alias, str) or not ALIAS_PATTERN.fullmatch(alias) or alias == LEGACY_ALIAS:
        return "alias"
    if not isinstance(entry, Mapping):
        return "entry"
    host = check_host(entry.get("host"))
    if host is None:
        return "host"
    warehouse = check_warehouse_id(entry.get("sql_warehouse_id"))
    if warehouse is None:
        return "sql_warehouse_id"
    allowlist = entry.get("data_allowlist")
    scope = _scope(allowlist)
    if scope is None:
        return "data_allowlist"
    label = entry.get("label")
    if label is None:
        label = alias
    elif _text(label) is None:
        return "label"
    jobs_enabled = entry.get("jobs_enabled")
    if jobs_enabled is None:  # absent or null: the default, as for the other optional fields
        jobs_enabled = True
    if not isinstance(jobs_enabled, bool):
        return "jobs_enabled"
    return Workspace(
        alias=alias,
        label=label.strip(),
        host=host,
        sql_warehouse_id=warehouse,
        data_allowlist=allowlist,
        scope=scope,
        jobs_enabled=jobs_enabled,
    )


def _unknown_field(entry: Any) -> str | None:
    """The first key of ``entry`` outside :data:`ENTRY_FIELDS` (a typo would otherwise
    be ignored silently); None for a non-mapping, which ``validate_entry`` refuses."""

    if not isinstance(entry, Mapping):
        return None
    return next((str(k) for k in entry if k not in ENTRY_FIELDS), None)


def _from_mapping(mapping: Mapping[str, Any]) -> tuple[Workspace, ...]:
    """The mapping's valid workspaces, in order; each bad entry is logged and left out."""

    loaded: list[Workspace] = []
    for alias, entry in mapping.items():
        result = _unknown_field(entry) or validate_entry(alias, entry)
        if isinstance(result, str):
            logger.error("databricks workspace %s skipped: %s is invalid or missing", alias, result)
            continue
        loaded.append(result)
    return tuple(loaded)


# The settings object the workspaces were built from, and them; rebuilt when it changes.
_built: tuple[Settings, tuple[Workspace, ...]] | None = None
_override: tuple[Workspace, ...] | None = None


def workspaces() -> tuple[Workspace, ...]:
    """The configured workspaces, in ``DATABRICKS_WORKSPACE_MAPPING`` order."""

    global _built
    if _override is not None:
        return _override
    settings = get_settings()
    if _built is None or _built[0] is not settings:
        _built = (settings, _from_mapping(settings.databricks_workspace_mapping))
    return _built[1]


def set_workspaces(items: Iterable[Workspace] | None) -> None:
    """Replace this process's workspaces (tests); ``None`` goes back to the settings."""

    global _override
    _override = None if items is None else tuple(items)


def canonical_alias(raw: object) -> str | None:
    """The workspace alias a chat's saved value names: one rule for the chat's workspace
    (``databricks_workspace``) and the workspace its tables were picked in
    (``databricks_tables_workspace``), so the two always compare alike.

    Missing (None) or ``default`` (what chats saved before workspaces existed send) is None:
    the default workspace stands in. Any other string names itself, stripped. A blank string
    or a non-string was sent malformed: raises :class:`WorkspaceUnavailable`, never read as
    missing (which would fall back to another workspace).
    """

    if raw is None:
        return None
    alias = _text(raw)
    if alias is None:
        raise WorkspaceUnavailable()
    return None if alias == LEGACY_ALIAS else alias


def resolve_workspace(alias: object) -> tuple[Workspace, bool]:
    """The chat's workspace and whether the default (first) one stood in for a missing alias.

    ``alias`` is read by :func:`canonical_alias`. ``legacy_fallback`` is True when the alias
    was missing (or ``default``); callers then drop the chat's saved tables. Raises
    :class:`WorkspaceUnavailable` for an unknown, blank or malformed alias or when no
    workspace is configured. Never substitutes.
    """

    configured = workspaces()
    if not configured:
        raise WorkspaceUnavailable()
    wanted = canonical_alias(alias)
    if wanted is None:
        return configured[0], True
    for ws in configured:
        if ws.alias == wanted:
            return ws, False
    raise WorkspaceUnavailable()


__all__ = [
    "ALIAS_PATTERN",
    "LEGACY_ALIAS",
    "ENTRY_FIELDS",
    "WORKSPACE_UNAVAILABLE_MESSAGE",
    "Workspace",
    "WorkspaceUnavailable",
    "canonical_alias",
    "check_host",
    "check_warehouse_id",
    "resolve_workspace",
    "set_workspaces",
    "validate_entry",
    "workspaces",
]
