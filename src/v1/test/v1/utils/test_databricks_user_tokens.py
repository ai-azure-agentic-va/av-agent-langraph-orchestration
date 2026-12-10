"""Users' Databricks tokens (every call runs as the signed-in user): expiry, the bound,
sign-in refresh, backoff and pruning.

Runs standalone (``python test_databricks_user_tokens.py``) or under pytest.
"""

from __future__ import annotations

import asyncio
import time
import urllib.error
from typing import Any
from unittest.mock import patch

from databricks_test_support import OBO_ENV, captured_logs, databricks_config, patched_env, run_tests

import v1.core.tools.databricks.user_tokens as ut
from v1.core.config import Settings
from v1.utils.graph_groups import OboToken

LOGGER = "v1.core.tools.databricks.user_tokens"
MAPPING = {"dev": {"host": "https://adb-1.azuredatabricks.net", "sql_warehouse_id": "w"}}
SCOPE = "test-databricks-scope/.default"


def _settings(
    *, configured: bool = True, auth_mode: str = "obo", sql_timeout: float = 50
) -> Settings:
    """Real settings (no .env) from DATABRICKS_CONFIG: a workspace unless ``configured`` is False."""

    data = {
        "auth_mode": auth_mode,
        "scope": SCOPE,
        "sql": {"timeout_seconds": sql_timeout},
        "jobs": {"timeout_seconds": 30},
        "workspaces": MAPPING if configured else {},
    }
    with databricks_config(data):
        return Settings(_env_file=None)


def _reset() -> None:
    ut._tokens.clear()
    ut._failed_until.clear()
    ut._last_prune = 0.0


def _obo(*results: Any) -> Any:
    """``acquire_obo_token`` patched to return (or raise) each of ``results`` in turn."""

    return patch.object(ut, "acquire_obo_token", side_effect=list(results))


def _fresh(token: str = "dbx-token") -> OboToken:
    return OboToken(token, time.time() + 3600)


async def test_absent_expired_and_near_expiry_are_none():
    _reset()
    with patch.object(ut, "get_settings", _settings):
        assert await ut.get("nobody") is None
        await ut.put("old", "t", time.time() - 1)
        assert await ut.get("old") is None
        # The margin covers the longest tool timeout (50 s here) plus a minute.
        assert ut.expiry_margin_seconds() == 120
        await ut.put("soon", "t", time.time() + 115)
        assert await ut.get("soon") is None
        assert "soon" not in ut._tokens  # dropped when read, not kept until evicted
        await ut.put("ok", "t", time.time() + 125)
        assert await ut.get("ok") == "t"
    assert ut.expiry_margin_seconds(_settings(sql_timeout=300)) == 360


async def test_sign_in_exchanges_once_while_fresh():
    _reset()
    with _obo(_fresh(), _fresh("second")) as obo, patch.object(ut, "get_settings", _settings):
        await ut.refresh_on_sign_in("id-1", "assertion")
        await ut.refresh_on_sign_in("id-1", "assertion")
    assert obo.call_count == 1
    # The scope comes from DATABRICKS_CONFIG.
    assert obo.call_args.args == ("assertion", SCOPE, 5.0)
    assert await ut.get("id-1") == "dbx-token"


async def test_sign_in_refreshes_a_token_close_to_expiry():
    _reset()
    await ut.put("id-1", "old", time.time() + ut.REFRESH_BEFORE_SECONDS - 10)
    with _obo(_fresh("new")):
        await ut.refresh_on_sign_in("id-1", "assertion")
    assert await ut.get("id-1") == "new"


async def test_sign_in_failure_is_logged_and_swallowed():
    _reset()
    http_error = urllib.error.HTTPError("https://login", 400, "Bad Request", None, None)
    with _obo(http_error, RuntimeError("AADSTS65001: consent required")), captured_logs(
        LOGGER
    ) as logs:
        await ut.refresh_on_sign_in("id-1", "secret-assertion")
        ut._failed_until.clear()  # past the backoff
        await ut.refresh_on_sign_in("id-1", "secret-assertion")
    lines = logs.at(30)
    assert "databricks_obo_failed identity=id-1 error=HTTPError" in lines
    assert "databricks_obo_failed identity=id-1 error=RuntimeError" in lines
    assert not any("secret-assertion" in m for m in logs.messages)
    assert await ut.get("id-1") is None


async def test_short_lived_token_is_not_stored_and_backs_off():
    _reset()
    with _obo(OboToken("short-token", time.time() + 10), _fresh()) as obo, captured_logs(
        LOGGER
    ) as logs:
        await ut.refresh_on_sign_in("id-1", "assertion")
        await ut.refresh_on_sign_in("id-1", "assertion")
    assert await ut.get("id-1") is None
    assert obo.call_count == 1  # the second sign-in is backing off
    assert logs.at(30) == ["databricks_obo_failed identity=id-1 error=short_lived_token"]
    assert not any("short-token" in m for m in logs.messages)


async def test_a_failed_exchange_backs_off_for_that_user():
    _reset()
    with _obo(*[RuntimeError("AADSTS50076: MFA required")] * 3) as obo:
        for _ in range(3):
            await ut.refresh_on_sign_in("id-1", "a")
        assert obo.call_count == 1
        ut._failed_until["id-1"] = time.time() - 1  # backoff over
        await ut.refresh_on_sign_in("id-1", "a")
        assert obo.call_count == 2
        await ut.refresh_on_sign_in("id-2", "b")  # other users unaffected
        assert obo.call_count == 3


async def test_concurrent_sign_ins_exchange_once():
    _reset()
    calls: list[str] = []

    def slow(assertion: str, scope: str, timeout: float) -> OboToken:
        calls.append(assertion)
        time.sleep(0.05)
        return _fresh("dbx")

    with patch.object(ut, "acquire_obo_token", slow):
        await asyncio.gather(*(ut.refresh_on_sign_in("id-1", "a") for _ in range(5)))
    assert calls == ["a"]
    assert await ut.get("id-1") == "dbx"


async def test_tokens_are_bounded():
    _reset()
    with patch.object(ut, "_CACHE_MAX", 2):
        for name in ("a", "b", "c"):
            await ut.put(name, name, time.time() + 3600)
    assert list(ut._tokens) == ["b", "c"]
    assert await ut.get("a") is None


async def test_sign_in_prunes_expired_entries_at_most_once_a_minute():
    _reset()
    now = time.time()
    await ut.put("gone", "t", now + 60)
    await ut.put("kept", "t", now + 3600)
    ut._failed_until["over"] = now - 1
    ut._failed_until["waiting"] = now + 100
    with _obo(_fresh("new"), _fresh("new")):
        await ut.refresh_on_sign_in("someone", "a")
        assert set(ut._tokens) == {"kept", "someone"}
        assert "over" not in ut._failed_until and "waiting" in ut._failed_until
        # Within the minute, sign-in doesn't sweep again.
        await ut.put("gone-2", "t", time.time() + 60)
        await ut.refresh_on_sign_in("other", "a")
    assert "gone-2" in ut._tokens


def test_stores_tokens_only_in_obo_mode_with_jwt_auth_and_a_mapping():
    with patched_env({"AGENT_AUTH_MODE": "jwt"}):
        assert ut.stores_tokens(_settings()) is True
        assert ut.stores_tokens(_settings(configured=False)) is False
        assert ut.stores_tokens(_settings(auth_mode="app")) is False
    for dev in ("dev", "local", "mock"):
        with patched_env({"AGENT_AUTH_MODE": dev}):
            assert ut.stores_tokens(_settings()) is False


def test_app_mode_keeps_no_tokens_and_needs_no_obo():
    with patched_env({"AGENT_AUTH_MODE": "jwt", "ENTRA_CLIENT_SECRET": None}):
        settings = _settings(auth_mode="app")
        assert ut.stores_tokens(settings) is False
        assert settings.databricks_auth_missing == []
        assert settings.databricks_configured is True
    with patched_env({**OBO_ENV, "AGENT_AUTH_MODE": "jwt"}):
        assert _settings().databricks_auth_missing == []


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
