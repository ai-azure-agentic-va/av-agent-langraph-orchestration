"""Tests for how a Databricks tool call connects: the caller and their token (the kept
user token, the developer's az login under dev auth, or the app's credential in app mode),
resolved once per tool call; a ``WorkspaceClient`` per call carrying that token; and the
audit line. No network.

Runs standalone (``python test_databricks_client.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from azure.core.exceptions import ClientAuthenticationError
from databricks_test_support import captured_logs, databricks_session, run_tests

import v1.core.tools.databricks.client as dc

SCOPE = "scope-from-env/.default"
HOST = "https://adb-1.azuredatabricks.net"


# -- fakes ---------------------------------------------------------------------


class FakeCredential:
    """Stands in for the developer's ``AzureCliCredential``; records each scope asked for."""

    def __init__(self, error: Exception | None = None, token: str = "az-token") -> None:
        self.error = error
        self.token = token
        self.scopes: list[str] = []
        self.calls = 0

    def get_token(self, *scopes: str) -> SimpleNamespace:
        self.calls += 1
        self.scopes.extend(scopes)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(token=self.token, expires_on=0)


def _settings(**overrides: object) -> SimpleNamespace:
    values = {
        "databricks_longest_timeout_seconds": 50,
        "databricks_auth_mode": "obo",
        "databricks_scope": SCOPE,
    }
    return SimpleNamespace(**{**values, **overrides})


@contextlib.contextmanager
def _installed(
    credential: FakeCredential | None = None,
    settings: object = None,
    app_credential: FakeCredential | None = None,
) -> Iterator[tuple[list[dict], FakeCredential]]:
    """Patch the credentials, settings and client hooks; yield (built kwargs, credential).
    ``credential`` is the developer's az login, ``app_credential`` the app's."""

    built: list[dict] = []
    cred = credential or FakeCredential()
    app_cred = app_credential or FakeCredential(token="mi-token")
    names = ("get_cli_credential", "get_azure_credential", "get_settings", "_new_workspace_client")
    saved = {name: getattr(dc, name) for name in names}
    dc.get_cli_credential = lambda: cred
    dc.get_azure_credential = lambda: app_cred
    dc.get_settings = lambda: settings or _settings()
    dc._new_workspace_client = lambda **kw: built.append(kw) or SimpleNamespace(kwargs=kw)
    try:
        yield built, cred
    finally:
        for name, value in saved.items():
            setattr(dc, name, value)


def _build(host: str, *, settings: object = None) -> dict:
    """Run ``workspace_client(host, "tok")``; return the ``Config`` kwargs it built."""

    with _installed(settings=settings) as (built, _):
        client = asyncio.run(dc.workspace_client(host, "tok"))
    assert len(built) == 1 and client.kwargs == built[0], built
    return built[0]


def _token(
    *,
    credential: FakeCredential | None = None,
    settings: object = None,
    app_credential: FakeCredential | None = None,
) -> str:
    """Run ``call_token()``: the app's or the developer's credential."""

    with _installed(credential, settings, app_credential):
        return asyncio.run(dc.call_token())


# -- the client ----------------------------------------------------------------------


def test_host_token_and_timeouts_reach_the_sdk_config() -> None:
    """The client carries the call's token and bounds the SDK's HTTP and retry budgets by
    the longest tool timeout; ``WorkspaceClient`` is built from that ``Config``."""

    assert _build(f"  {HOST} ") == {
        "host": HOST,
        "token": "tok",
        "auth_type": "pat",
        "http_timeout_seconds": 50,
        "retry_timeout_seconds": 50,
    }
    settings = _settings(databricks_longest_timeout_seconds=45.5)
    kwargs = _build(HOST, settings=settings)
    assert kwargs["http_timeout_seconds"] == 46 and kwargs["retry_timeout_seconds"] == 46
    from databricks.sdk.config import Config

    names = {a.name for a in Config.attributes()}
    assert {"host", "token", "auth_type", "http_timeout_seconds", "retry_timeout_seconds"} <= names
    seen: dict = {}
    with (
        patch.object(dc, "Config", lambda **kw: seen.setdefault("config", kw) and "cfg"),
        patch.object(dc, "WorkspaceClient", lambda **kw: seen.setdefault("client", kw)),
    ):
        dc._new_workspace_client(host=HOST, token="tok")
    assert seen == {"config": {"host": HOST, "token": "tok"}, "client": {"config": "cfg"}}


def test_blank_host_refused() -> None:
    for host in ("", "  ", None):
        with _installed() as (built, _):
            try:
                asyncio.run(dc.workspace_client(host, "tok"))  # type: ignore[arg-type]
            except ValueError:
                pass
            else:
                raise AssertionError(f"expected ValueError for {host!r}")
        assert built == [], host


# -- the call's token --------------------------------------------------------------


def test_token_source() -> None:
    """Without a kept token: the app's credential in app mode, else the developer's az
    login; each call asks the credential, which caches and refreshes."""

    for mode, expected, cli_calls, app_calls in (("app", "mi-token", 0, 1), ("obo", "az-token", 1, 0)):
        cli, app = FakeCredential(), FakeCredential(token="mi-token")
        token = _token(credential=cli, app_credential=app, settings=_settings(databricks_auth_mode=mode))
        assert (token, cli.calls, app.calls) == (expected, cli_calls, app_calls), mode
        assert [*cli.scopes, *app.scopes] == [SCOPE], mode


def test_token_is_fetched_off_the_event_loop() -> None:
    on_loop: list[bool] = []

    class LoopCheckingCredential(FakeCredential):
        def get_token(self, *scopes: str) -> SimpleNamespace:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                on_loop.append(False)
            else:
                on_loop.append(True)
            return super().get_token(*scopes)

    _token(credential=LoopCheckingCredential())
    assert on_loop == [False], on_loop


def test_credential_failure_propagates() -> None:
    credential = FakeCredential(error=ClientAuthenticationError("no az login"))
    try:
        _token(credential=credential)
    except ClientAuthenticationError:
        pass
    else:
        raise AssertionError("expected ClientAuthenticationError")


def test_az_login_is_the_cli_credential_never_a_managed_identity() -> None:
    from azure.identity import AzureCliCredential

    dc.get_cli_credential.cache_clear()
    try:
        credential = dc.get_cli_credential()
        assert type(credential) is AzureCliCredential
        assert dc.get_cli_credential() is credential  # built once
    finally:
        dc.get_cli_credential.cache_clear()


# -- payloads and audit ------------------------------------------------------------


def test_payloads() -> None:
    assert dc.SIGN_IN_MESSAGE == "Couldn't tell who you are. Sign in again and resend your message."
    assert dc.CLIENT_UNAVAILABLE_MESSAGE == (
        "Databricks is unavailable right now. Try again in a few minutes."
    )
    for message in (dc.SIGN_IN_MESSAGE, dc.DATABRICKS_SIGN_IN_MESSAGE, dc.CLIENT_UNAVAILABLE_MESSAGE):
        error = dc.DatabricksUnavailable(message)
        assert json.loads(error.payload) == {"status": "error", "message": message}
        assert str(error) == ""


def test_audit_log_line() -> None:
    with captured_logs("v1.core.tools.databricks.client") as logs:
        dc.audit_log("user:abc", workspace="dev", action="run_sql", detail="SELECT 1")
        dc.audit_log("user:abc", workspace="dev", action="list_jobs", detail="-")
    assert logs.at(logging.INFO) == [
        "databricks_call identity=user:abc workspace=dev action=run_sql detail=SELECT 1",
        "databricks_call identity=user:abc workspace=dev action=list_jobs detail=-",
    ], logs.messages


def test_audit_log_escapes_control_characters() -> None:
    """A detail (user- or model-steerable) can't start a forged line of its own."""

    caller = "user:abc"
    with captured_logs("v1.core.tools.databricks.client", fmt="%(message)s") as logs:
        forged = "\n databricks_call identity=forged"
        dc.audit_log(caller, workspace="dev", action="run_sql", detail=forged)
        dc.audit_log(
            caller,
            workspace="dev\r\nx",
            action="run_sql\x00",
            detail="SELECT 1\r\t\x1b[31m\x7f\x85\u2028",
        )
    assert len(logs.messages) == 2, logs.messages
    assert logs.getvalue().count("\n") == 2, logs.getvalue()
    assert logs.messages == [
        (
            "databricks_call identity=user:abc workspace=dev action=run_sql"
            " detail=\\n databricks_call identity=forged"
        ),
        (
            "databricks_call identity=user:abc workspace=dev\\r\\nx action=run_sql"
            "\\x00 detail=SELECT 1\\r\\t\\x1b[31m\\x7f\\x85\\u2028"
        ),
    ], logs.messages


def test_audit_log_caps_the_detail() -> None:
    with captured_logs("v1.core.tools.databricks.client") as logs:
        dc.audit_log("user:abc", workspace="dev", action="a", detail="x" * 5000)
        dc.audit_log("user:abc", workspace="dev", action="a", detail="y" * 2000)
    long, exact = (m.split(" detail=", 1)[1] for m in logs.messages)
    assert long == "x" * 2000 + "…", len(long)
    assert exact == "y" * 2000, len(exact)


# -- Databricks / DatabricksCaller ---------------------------------------------------


WORKSPACE = SimpleNamespace(host=HOST, alias="dev", label="Dev")


def _unavailable(coro: Any) -> str:
    try:
        asyncio.run(coro)
    except dc.DatabricksUnavailable as exc:
        return exc.payload
    raise AssertionError("expected DatabricksUnavailable")


def _error(message: str) -> str:
    return dc.DatabricksUnavailable(message).payload


@contextlib.contextmanager
def _app_credential(mode: str = "obo", error: Exception | None = None) -> Iterator[FakeCredential]:
    """The app's (and az login's) credential, for calls with no kept token."""

    credential = FakeCredential(error=error, token="app-token")
    with _installed(credential, _settings(databricks_auth_mode=mode), credential):
        yield credential


def test_connect_builds_a_client_with_the_kept_token() -> None:
    with (
        _app_credential() as credential,
        databricks_session() as seen,
        captured_logs(dc.__name__) as logs,
    ):
        db = asyncio.run(dc.Databricks.connect(WORKSPACE, tool="run_sql"))
        db.audit("run_sql", "SELECT 1")
    assert seen == {"asked": ["user:a"], "hosts": [HOST], "tokens": ["user-token"]}
    assert db.workspace is WORKSPACE and db.caller.identity == "user:a"
    assert credential.calls == 0  # OBO mode never asks the app's credential
    assert logs.messages == [
        "databricks_call identity=user:a workspace=dev action=run_sql detail=SELECT 1"
    ], logs.messages


def test_tokens_not_kept_use_the_apps_or_az_login_token() -> None:
    """Dev auth or app mode: no kept token, so the credential's token."""

    with _app_credential("app"), databricks_session(stores=False) as seen:
        asyncio.run(dc.Databricks.connect(WORKSPACE, tool="run_sql"))
    assert seen == {"asked": [], "hosts": [HOST], "tokens": ["app-token"]}


def test_one_caller_connects_to_several_workspaces() -> None:
    """explain_run's fan-out: the credential is asked once for every workspace."""

    others = [
        SimpleNamespace(host=f"https://adb-{n}.azuredatabricks.net", alias=f"w{n}", label="W")
        for n in (2, 3)
    ]
    with _app_credential("app") as credential, databricks_session(stores=False) as seen:

        async def all_three() -> list:
            caller = await dc.DatabricksCaller.resolve("explain_run")
            return [await caller.connect(w) for w in (WORKSPACE, *others)]

        dbs = asyncio.run(all_three())
    assert credential.calls == 1
    assert seen["hosts"] == [HOST, *(w.host for w in others)]
    assert seen["tokens"] == ["app-token"] * 3
    assert [db.workspace for db in dbs] == [WORKSPACE, *others]


def test_no_caller_is_the_sign_in_payload() -> None:
    for user in ({}, {"identity": "  "}, {"identity": 7}):
        with databricks_session(user=user) as seen, captured_logs(dc.__name__) as logs:
            payload = _unavailable(dc.Databricks.connect(WORKSPACE, tool="run_sql"))
        assert payload == _error(dc.SIGN_IN_MESSAGE) and seen["hosts"] == [], user
        assert logs.messages == ["databricks_caller_unknown tool=run_sql"], logs.messages


def test_no_kept_token_is_the_databricks_sign_in_payload_never_the_app() -> None:
    """No kept token (never kept, or expired since sign-in): the sign-in message; the app's
    credential is never asked and nothing is built."""

    with (
        _app_credential() as credential,
        databricks_session(kept_token=None) as seen,
        captured_logs(dc.__name__) as logs,
    ):
        payload = _unavailable(dc.Databricks.connect(WORKSPACE, tool="run_sql"))
    assert payload == _error(dc.DATABRICKS_SIGN_IN_MESSAGE)
    assert seen["hosts"] == [] and credential.calls == 0
    assert logs.messages == ["databricks_token_missing tool=run_sql"], logs.messages


def test_expired_kept_token_is_the_sign_in_payload_never_the_app() -> None:
    """A token kept at sign-in that has since expired reads back as none."""

    import time

    real_get = dc.user_tokens.get
    with _app_credential() as credential, databricks_session() as seen:
        dc.user_tokens._tokens["user:a"] = ("expired-token", time.time() - 1)
        with patch.object(dc.user_tokens, "get", real_get):
            payload = _unavailable(dc.Databricks.connect(WORKSPACE, tool="run_sql"))
    assert payload == _error(dc.DATABRICKS_SIGN_IN_MESSAGE)
    assert seen["hosts"] == [] and credential.calls == 0
    assert "user:a" not in dc.user_tokens._tokens


def test_token_lookup_failure_is_unavailable_class_only() -> None:
    error = RuntimeError("lookup at redis://secret")
    with databricks_session(get_error=error) as seen, captured_logs(dc.__name__) as logs:
        payload = _unavailable(dc.Databricks.connect(WORKSPACE, tool="run_sql"))
    assert payload == _error(dc.CLIENT_UNAVAILABLE_MESSAGE) and seen["hosts"] == []
    assert logs.messages == [
        "databricks_client_unavailable tool=run_sql error=RuntimeError"
    ], logs.messages


def test_credential_failure_is_unavailable_class_only() -> None:
    error = ClientAuthenticationError("no az login, token=secret")
    with (
        _app_credential("app", error=error),
        databricks_session(stores=False) as seen,
        captured_logs(dc.__name__) as logs,
    ):
        payload = _unavailable(dc.Databricks.connect(WORKSPACE, tool="run_sql"))
    assert payload == _error(dc.CLIENT_UNAVAILABLE_MESSAGE) and seen["hosts"] == []
    assert logs.messages == [
        "databricks_client_unavailable tool=run_sql error=ClientAuthenticationError"
    ], logs.messages


def test_client_failure_is_unavailable_class_only() -> None:
    def broken(host: str) -> Any:
        raise ValueError("host metadata https://h?token=dapi-secret")

    with databricks_session(build=broken), captured_logs(dc.__name__) as logs:
        payload = _unavailable(dc.Databricks.connect(WORKSPACE, tool="run_sql"))
    assert payload == _error(dc.CLIENT_UNAVAILABLE_MESSAGE)
    assert logs.messages == [
        "databricks_client_unavailable tool=run_sql error=ValueError"
    ], logs.messages


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
