"""Settings for the databricks-agent: DATABRICKS_CONFIG and when it is configured.

``DATABRICKS_CONFIG`` (one JSON object) must hold at least one workspace; the
access-control file then turns the subagent on and grants it. The first tests cover the
model on its own; then Settings. What OBO mode needs at startup is tested in
``test_databricks_user_tokens``; the entry rules in ``test_databricks_workspaces``.

Runs standalone (``python test_databricks_config.py``) or under pytest.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from databricks_test_support import OBO_ENV, databricks_config, run_tests
from pydantic import ValidationError

from v1.core.config import (
    DatabricksConfig,
    DatabricksConfigError,
    Settings,
    parse_databricks_config,
)

# -- the model, without Settings -----------------------------------------------------

HOST = "https://adb-1.azuredatabricks.net"


def _parse(data: Any) -> DatabricksConfig | None:
    """``data`` parsed as a DATABRICKS_CONFIG value (JSON-encoded unless already a str)."""

    return parse_databricks_config(data if isinstance(data, str) else json.dumps(data))


def _raises(data: Any) -> str:
    """The error text ``parse_databricks_config`` raises for ``data``; fails if it parses."""

    try:
        _parse(data)
    except DatabricksConfigError as exc:
        text = str(exc)
        assert text.startswith("DATABRICKS_CONFIG: "), text
        return text
    raise AssertionError(f"parsed without error: {data!r}")


def test_limits_precedence() -> None:
    """Code default, then the top level, then the workspace's block; the longest
    timeout is taken across every level."""

    config = DatabricksConfig.model_validate(
        {
            "scope": "s/.default",
            "sql": {"timeout_seconds": 60},
            "workspaces": {
                "dev": {"host": HOST, "sql": {"timeout_seconds": 120}},
                "qa": {"host": HOST, "jobs": {"timeout_seconds": 90}},
            },
        }
    )
    assert config.limits_for("dev").sql_timeout_seconds == 120
    qa = config.limits_for("qa")
    assert (qa.sql_timeout_seconds, qa.jobs_timeout_seconds) == (60, 90)
    assert (qa.sql_max_rows_to_model, qa.sql_poll_interval_seconds) == (50, 1.0)
    assert config.longest_timeout_seconds == 120.0
    assert DatabricksConfig().longest_timeout_seconds == 50.0


def test_bad_values_refused() -> None:
    """Each refusal names the var and, where there is one, the bad key."""

    cases = [
        ("{not json", None),
        ({"scope": " ", "workspaces": {"dev": {"host": HOST}}}, "scope"),
        ({"sql_timeout": 5}, "sql_timeout"),
        ({"scope": "s", "workspaces": {"dev": {"sql": {"timeout": 120}}}}, "workspaces.dev.sql.timeout"),
        ({"sql": {"max_rows_to_model": 0}}, "sql.max_rows_to_model"),
        ({"jobs": {"timeout_seconds": -1}}, "jobs.timeout_seconds"),
        ({"sql": {"poll_interval_seconds": 0}}, "sql.poll_interval_seconds"),
        # Python's json reads Infinity; a limit must still be finite.
        ('{"scope": "s", "workspaces": {"dev": {"sql": {"timeout_seconds": Infinity}}}}', "timeout_seconds"),
        ({"auth_mode": "user"}, "auth_mode"),
        ({"auth_mode": True}, "auth_mode"),
    ]
    for data, key in cases:
        text = _raises(data)
        assert key is None or key in text, (key, text)


def test_good_values_parse() -> None:
    empty = _parse({})
    assert (empty.workspaces, empty.auth_mode, empty.scope) == ({}, "obo", "")
    # No workspace: no scope needed (the subagent is just off).
    assert _parse({"workspaces": {}}).workspaces == {}
    assert _parse({"auth_mode": " App "}).auth_mode == "app"
    assert _parse({"auth_mode": "  "}).auth_mode == "obo"
    # Unset or blank: no config.
    assert parse_databricks_config(None) is None
    assert parse_databricks_config("  ") is None


# -- Settings ------------------------------------------------------------------------

ONE_WORKSPACE = {
    "scope": "s/.default",
    "workspaces": {"dev": {"host": "https://adb-1.azuredatabricks.net", "sql_warehouse_id": "w"}},
}

_ENV_KEYS = (
    "AGENT_AUTH_MODE",
    "APP_ENV",
    "AZURE_KEY_VAULT_URI",
    "DATABRICKS_AGENT_ENABLED",
    # The vars DATABRICKS_CONFIG replaced: set or not, they are not read.
    "DATABRICKS_WORKSPACE_MAPPING",
    "DATABRICKS_AUTH_MODE",
    "DATABRICKS_SCOPE",
    "DATABRICKS_SQL_MAX_ROWS_TO_MODEL",
    # The OBO credentials Databricks needs with JWT auth (and the Graph flag it ignores).
    "AGENT_AUTH_GROUPS_OBO",
    "AGENT_AUTH_TENANT",
    "AGENT_AUTH_CLIENT_ID",
    "ENTRA_TENANT_ID",
    "ENTRA_CLIENT_ID",
    "ENTRA_CLIENT_SECRET",
)

LOCAL = {"AGENT_AUTH_MODE": "local", "APP_ENV": "local"}
JWT = {"AGENT_AUTH_MODE": "jwt", "APP_ENV": "dev"}


def _settings(data: dict | None, **env: str) -> Any:
    """Settings from the config ``data`` and exactly ``env`` for the Databricks-related keys,
    with the Databricks properties evaluated while that env is still in place."""

    with databricks_config(data, {**dict.fromkeys(_ENV_KEYS), **env}):
        s = Settings(_env_file=None)
        return SimpleNamespace(
            databricks_config=s.databricks_config,
            databricks_configured=s.databricks_configured,
            databricks_auth_missing=s.databricks_auth_missing,
            databricks_auth_mode=s.databricks_auth_mode,
            databricks_scope=s.databricks_scope,
            databricks_longest_timeout_seconds=s.databricks_longest_timeout_seconds,
        )


def _refused(data: dict | None, **env: str) -> str:
    """The message ``Settings()`` fails with; fails the test if it doesn't."""

    try:
        _settings(data, **env)
    except ValidationError as exc:  # wraps the DatabricksConfigError
        return str(exc)
    raise AssertionError(f"Settings accepted {data} with {env}")


def test_defaults():
    s = _settings(None)
    assert s.databricks_config is None
    assert s.databricks_configured is False
    assert s.databricks_auth_mode == "obo"
    assert s.databricks_scope == ""  # no built-in scope: it comes from the config
    assert s.databricks_longest_timeout_seconds == 50.0
    assert "databricks_agent_enabled" not in Settings.model_fields


def test_config_values_reach_settings():
    data = {
        **ONE_WORKSPACE,
        "auth_mode": "app",
        "jobs": {"timeout_seconds": 90},
    }
    s = _settings(data, **LOCAL)
    assert (s.databricks_auth_mode, s.databricks_scope) == ("app", "s/.default")
    assert s.databricks_longest_timeout_seconds == 90.0
    assert list(s.databricks_config.workspaces) == ["dev"]


def test_configured_and_what_auth_is_missing():
    """Configured: a workspace in the config and, in OBO mode with JWT auth, the OBO
    credentials. Dev auth (the developer's az login) needs only the workspace."""

    cases = [
        (LOCAL, ONE_WORKSPACE, True, []),
        (LOCAL, {"workspaces": {}}, False, []),
        (LOCAL, None, False, []),
        ({**JWT, **OBO_ENV}, ONE_WORKSPACE, True, []),
        ({**JWT, **OBO_ENV, "ENTRA_CLIENT_SECRET": ""}, ONE_WORKSPACE, False, ["ENTRA_CLIENT_SECRET"]),
        # The Graph group feature flag doesn't matter to Databricks.
        ({**JWT, **OBO_ENV, "AGENT_AUTH_GROUPS_OBO": "false"}, ONE_WORKSPACE, True, []),
        # App mode: the app's managed identity needs no OBO credentials.
        (JWT, {**ONE_WORKSPACE, "auth_mode": "app"}, True, []),
        # No workspace: nothing is missing, it just isn't configured.
        (JWT, {"workspaces": {}}, False, []),
    ]
    for env, data, configured, missing in cases:
        s = _settings(data, **env)
        names = [m.split(" ")[0] for m in s.databricks_auth_missing]
        assert (s.databricks_configured, names) == (configured, missing), (env, data, names)


def test_bad_config_fails_settings():
    """A value the model refuses fails Settings, naming the var and the bad key (the
    model's rules are tested above)."""

    bad_key = {**ONE_WORKSPACE, "sql": {"max_rows_to_model": 0}}
    message = _refused(bad_key, **LOCAL)
    assert "DATABRICKS_CONFIG" in message and "sql.max_rows_to_model" in message, message


def test_legacy_vars_are_ignored():
    """The vars DATABRICKS_CONFIG replaced, and the former on/off switch, change nothing."""

    legacy = {
        "DATABRICKS_AGENT_ENABLED": "true",
        "DATABRICKS_SCOPE": "x",
        "DATABRICKS_AUTH_MODE": "app",
        "DATABRICKS_WORKSPACE_MAPPING": '{"dev": {"host": "https://adb-1.azuredatabricks.net", "sql_warehouse_id": "w"}}',
    }
    s = _settings(None, **LOCAL, **legacy)
    assert (s.databricks_scope, s.databricks_auth_mode, s.databricks_configured) == ("", "obo", False)
    s = _settings(ONE_WORKSPACE, **LOCAL, DATABRICKS_AGENT_ENABLED="false")
    assert s.databricks_configured is True


def test_no_config_ignores_the_dotenv_value():
    """``databricks_config(None)`` keeps the subagent off even when a ``.env`` in the
    working directory sets a valid DATABRICKS_CONFIG: an env value (blank) beats ``.env``."""

    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, ".env").write_text(
            f"DATABRICKS_CONFIG={json.dumps(ONE_WORKSPACE)}\n", encoding="utf-8"
        )
        os.chdir(tmp)
        try:
            with databricks_config(None, {**dict.fromkeys(_ENV_KEYS), **LOCAL}):
                s = Settings()  # reads the .env in the working directory
                assert s.databricks_config is None, s.databricks_config_json
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
