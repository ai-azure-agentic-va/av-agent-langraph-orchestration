"""Sign-in keeps a Databricks token for callers allowed the databricks-agent
(every Databricks call runs as the signed-in user), and never fails sign-in because of it.

Runs standalone (``python test_databricks_sign_in.py``) or under pytest.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from databricks_test_support import captured_logs, run_tests

import v1.core.config as config_mod
import v1.core.tools.databricks.user_tokens as ut
import v1.utils.auth as auth_mod
from v1.utils.auth import AuthenticatedPrincipal

GRANTED = "11111111-1111-1111-1111-111111111111"
NOT_GRANTED = "22222222-2222-2222-2222-222222222222"
BEARER = "Bearer header.payload.signature"


class _Policy:
    def resolve(self, groups: Any) -> Any:
        allowed = GRANTED in groups
        return SimpleNamespace(subagents=frozenset({"databricks-agent"} if allowed else ()))


def _principal(groups: tuple[str, ...] = (GRANTED,), mode: str = "jwt") -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(subject="oid-1", auth_mode=mode, groups=groups)


@contextmanager
def _patched(
    *, stores: bool = True, configured: bool = True, settled: bool = False, policy: Any = _Policy()
) -> Iterator[dict[str, Any]]:
    """Record refreshes and policy reads; nothing touches Entra."""

    seen: dict[str, Any] = {"refresh": [], "policy": 0}

    async def fake_refresh(identity: str, assertion: str) -> None:
        seen["refresh"].append((identity, assertion))

    def fake_policy() -> Any:
        seen["policy"] += 1
        return policy

    settings = SimpleNamespace(databricks_configured=configured)
    with (
        patch.object(ut, "stores_tokens", lambda settings=None: stores),
        patch.object(ut, "settled", lambda identity: settled),
        patch.object(ut, "refresh_on_sign_in", fake_refresh),
        patch.object(config_mod, "get_settings", lambda: settings),
        patch.object(auth_mod, "_access_policy", fake_policy),
    ):
        yield seen


async def test_granted_caller_gets_a_databricks_token():
    principal = _principal()
    with _patched() as seen:
        await auth_mod._keep_databricks_token(principal, BEARER)
    assert seen["refresh"] == [(principal.identity, "header.payload.signature")]


async def test_nothing_for_callers_without_the_grant_dev_auth_or_app_mode():
    cases = [
        ({}, _principal(groups=(NOT_GRANTED,))),
        ({}, _principal(groups=())),
        ({}, _principal(mode="dev")),
        # App mode or dev auth (stores_tokens is False), or the subagent not configured.
        ({"stores": False}, _principal()),
        ({"configured": False}, _principal()),
        ({"policy": None}, _principal()),
    ]
    for kwargs, principal in cases:
        with _patched(**kwargs) as seen:
            await auth_mod._keep_databricks_token(principal, BEARER)
        assert seen["refresh"] == [], (kwargs, principal)


async def test_a_settled_caller_skips_the_policy():
    with _patched(settled=True) as seen:
        await auth_mod._keep_databricks_token(_principal(), BEARER)
    assert seen == {"refresh": [], "policy": 0}


async def test_a_failure_never_fails_sign_in():
    class Broken:
        def resolve(self, groups: Any) -> Any:
            raise RuntimeError("policy exploded")

    with _patched(policy=Broken()) as seen:
        with captured_logs("v1.utils.auth") as logs:
            await auth_mod._keep_databricks_token(_principal(), BEARER)
    assert seen["refresh"] == []
    assert "databricks_obo_skipped error=RuntimeError" in logs.messages


def test_principal_carries_no_token():
    user = _principal().to_langgraph_user()
    assert "dbx-token" not in str(user)
    assert "databricks" not in str(user).lower()


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
