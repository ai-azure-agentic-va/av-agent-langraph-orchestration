"""Settings for the databricks-agent: when it is configured.

``DATABRICKS_WORKSPACE_MAPPING`` must map at least one workspace; the access-control
file then turns the subagent on and grants it. It authenticates as the app (the shared
Azure credential), so nothing else is required. The mapping's entry rules are tested in
``test_databricks_workspaces``.

Runs standalone (``python test_databricks_config.py``) or under pytest.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from databricks_test_support import patched_env, run_tests
from pydantic import ValidationError

from v1.core.config import Settings

# The former on/off switch: the access-control file has the say now, so it is not read.
FORMER_SWITCH = "DATABRICKS_AGENT_ENABLED"
MAPPING = "DATABRICKS_WORKSPACE_MAPPING"
ONE_WORKSPACE = '{"dev": {"host": "https://adb-1.azuredatabricks.net", "sql_warehouse_id": "w"}}'

_ENV_KEYS = (
    "AGENT_AUTH_MODE",
    "APP_ENV",
    "AZURE_KEY_VAULT_URI",
    "DATABRICKS_AGENT_ENABLED",
    "DATABRICKS_WORKSPACE_MAPPING",
    "DATABRICKS_SQL_MAX_ROWS_TO_MODEL",
    # Former OBO prerequisites: Databricks no longer reads them.
    "AGENT_AUTH_GROUPS_OBO",
    "AGENT_AUTH_TENANT",
    "AGENT_AUTH_CLIENT_ID",
    "ENTRA_TENANT_ID",
    "ENTRA_CLIENT_ID",
    "ENTRA_CLIENT_SECRET",
)


def _with_env(env: dict[str, str], build: Any) -> Any:
    """Run ``build()`` with exactly ``env`` set for the Databricks-related keys."""

    with patched_env({**dict.fromkeys(_ENV_KEYS), **env}):
        return build()


def _plain(**env: str) -> Settings:
    return _with_env(env, lambda: Settings(_env_file=None))


def _settings(**env: str) -> Any:
    """Settings built from ``env`` (local dev auth unless overridden), with the
    Databricks properties evaluated while that env is still in place."""

    def build() -> SimpleNamespace:
        s = Settings(_env_file=None)
        return SimpleNamespace(databricks_configured=s.databricks_configured)

    return _with_env({"AGENT_AUTH_MODE": "local", "APP_ENV": "local", **env}, build)


def test_defaults():
    s = _plain()
    assert s.databricks_workspace_mapping == {}
    assert s.databricks_configured is False
    assert not hasattr(s, "databricks_agent_enabled")
    assert s.databricks_sql_timeout_seconds == 50
    assert s.databricks_sql_poll_interval_seconds == 1
    assert s.databricks_sql_max_rows_to_model == 50
    assert s.databricks_jobs_timeout_seconds == 30


def test_configured_needs_a_mapped_workspace():
    cases = [
        ({MAPPING: ONE_WORKSPACE}, True),
        ({"AGENT_AUTH_MODE": "jwt", "APP_ENV": "dev", MAPPING: ONE_WORKSPACE}, True),
        (
            {"AGENT_AUTH_MODE": "jwt", "APP_ENV": "dev", MAPPING: ONE_WORKSPACE,
             "AGENT_AUTH_GROUPS_OBO": "false", "ENTRA_CLIENT_SECRET": ""},
            True,
        ),
        ({}, False),
        ({MAPPING: "{}"}, False),
        ({"AGENT_AUTH_MODE": "jwt"}, False),
        # The former switch changes nothing either way.
        ({FORMER_SWITCH: "true"}, False),
        ({FORMER_SWITCH: "false", MAPPING: ONE_WORKSPACE}, True),
    ]
    for env, configured in cases:
        assert _settings(**env).databricks_configured is configured, env


def test_mapping_parses_from_json_env():
    s = _plain(**{MAPPING: ONE_WORKSPACE})
    assert s.databricks_workspace_mapping == {
        "dev": {"host": "https://adb-1.azuredatabricks.net", "sql_warehouse_id": "w"}
    }
    assert s.databricks_configured is True
    # As a Settings kwarg it is a dict.
    with patched_env(dict.fromkeys(_ENV_KEYS)):
        kw = Settings(
            _env_file=None,
            DATABRICKS_WORKSPACE_MAPPING={"dev": {"host": "https://adb-1.azuredatabricks.net"}},
        )
    assert kw.databricks_configured is True
    assert list(kw.databricks_workspace_mapping) == ["dev"]
    # Not JSON (or not an object of objects): refused at startup.
    for bad in ("not json", '["dev"]', '{"dev": "https://adb-1.azuredatabricks.net"}'):
        try:
            _plain(**{MAPPING: bad})
        except Exception as exc:  # SettingsError for bad JSON, ValidationError for bad shape
            assert MAPPING in str(exc) or "databricks_workspace_mapping" in str(exc), exc
        else:
            raise AssertionError(f"{MAPPING}={bad} was accepted")


def test_row_bounds():
    key = "DATABRICKS_SQL_MAX_ROWS_TO_MODEL"
    for bad in ("0", "-1"):
        try:
            _plain(**{key: bad})
        except ValidationError as exc:
            assert key in str(exc), exc
        else:
            raise AssertionError(f"{key}={bad} was accepted")
    assert _plain(**{key: "1"}) is not None


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
