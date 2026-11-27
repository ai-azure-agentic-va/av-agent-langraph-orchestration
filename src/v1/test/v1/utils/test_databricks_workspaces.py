"""The Databricks workspace mapping, the workspace validator and the chat-workspace resolver.

Workspaces are built from ``DATABRICKS_WORKSPACE_MAPPING``. Every entry goes through
``validate_entry``: a bad field is named, never widened (a malformed allowlist is refused,
not read as open). Like ADF factories and ADLS accounts, every configured workspace is
available to every caller the access-control file lets use the databricks-agent; there is
no per-workspace group list. A chat's alias resolves to a configured workspace, or is
refused. A missing alias (or ``default``) resolves to the default (first) workspace,
flagged so callers drop the saved tables. Never another workspace.

Runs standalone (``python test_databricks_workspaces.py``) or under pytest.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

from databricks_test_support import captured_logs, patched_env, run_tests

import v1.core.tools.databricks.workspace_mapping as dw
from v1.core.config import Settings, get_settings
from v1.core.tools.databricks.workspace_mapping import (
    ALIAS_PATTERN,
    WORKSPACE_UNAVAILABLE_MESSAGE,
    Workspace,
    WorkspaceUnavailable,
    check_warehouse_id,
    set_workspaces,
    validate_entry,
)


def _ws(host: str = "https://adb-h.azuredatabricks.net", warehouse: str = "w", **extra: Any) -> dict[str, Any]:
    return {"host": host, "sql_warehouse_id": warehouse, **extra}


def _valid(alias: str, entry: dict[str, Any]) -> Workspace:
    result = validate_entry(alias, entry)
    assert isinstance(result, Workspace), (alias, result)
    return result


@contextmanager
def _registry(entries: dict[str, dict[str, Any]]) -> Iterator[None]:
    """Point the process's workspaces at ``entries`` (in order)."""

    set_workspaces(tuple(_valid(alias, entry) for alias, entry in entries.items()))
    try:
        yield
    finally:
        set_workspaces(())


THREE = {
    "claims": _ws(label="Invoices · prod"),
    "shared": _ws(),
    "eng": _ws(jobs_enabled=False),
}


def _raises_unavailable(fn: Any, *args: Any) -> None:
    try:
        result = fn(*args)
    except WorkspaceUnavailable as exc:
        assert str(exc) == WORKSPACE_UNAVAILABLE_MESSAGE, str(exc)
    else:
        raise AssertionError(f"{fn.__name__}{args!r} returned {result!r}")


def test_message_and_legacy_alias():
    assert WORKSPACE_UNAVAILABLE_MESSAGE == (
        "This chat's Databricks workspace isn't available to you. Pick another in the workspace menu."
    )
    assert dw.LEGACY_ALIAS == "default"


def test_alias_rule():
    for bad in ("Invoices", "a_b", "default", "", "a" * 65, " claims", "claims ", "a.b", 7, None):
        assert validate_entry(bad, _ws()) == "alias", bad
    for good in ("claims-prod", "a", "a" * 64, "0-9", "-"):
        assert isinstance(validate_entry(good, _ws()), Workspace), good
    assert ALIAS_PATTERN.fullmatch("claims-prod") and not ALIAS_PATTERN.fullmatch("Invoices")


def test_validate_entry_fields():
    zeta = _valid("zeta", _ws(host="https://adb-z.azuredatabricks.net", warehouse=" wz ", label=" Zeta ", data_allowlist="main.sales"))
    assert (zeta.alias, zeta.label, zeta.host, zeta.sql_warehouse_id) == ("zeta", "Zeta", "https://adb-z.azuredatabricks.net", "wz")
    assert zeta.data_allowlist == "main.sales" and zeta.scope.entries == (("main", "sales"),)
    assert zeta.jobs_enabled is True
    alpha = _valid("alpha", _ws(jobs_enabled=False))
    assert alpha.label == "alpha"
    assert alpha.data_allowlist is None and alpha.scope.entries == ()  # no allowlist = open scope
    assert alpha.jobs_enabled is False
    # null is the default, as for the other optional fields.
    assert _valid("nulled", _ws(jobs_enabled=None)).jobs_enabled is True


def test_validate_entry_names_the_first_bad_field():
    cases = {
        "entry": ("x", [1], None),
        "host": ({"sql_warehouse_id": "w"}, {"host": "http://adb-1.azuredatabricks.net"}),
        "sql_warehouse_id": ({"host": "https://adb-h.azuredatabricks.net"}, _ws(warehouse="  "), _ws(warehouse=7)),
        "data_allowlist": (_ws(data_allowlist="a.b.c.d"), _ws(data_allowlist=" , "), _ws(data_allowlist=""), _ws(data_allowlist=["a"])),
        "label": (_ws(label="  "), _ws(label=7)),
        "jobs_enabled": (_ws(jobs_enabled="true"), _ws(jobs_enabled=1)),
    }
    for field, entries in cases.items():
        for entry in entries:
            assert validate_entry("a", entry) == field, (field, entry)
    assert validate_entry("Bad", "not an object") == "alias"  # the alias is checked first


def test_warehouse_id_is_a_url_safe_token():
    # It goes into the warehouses API path: no slash, dot, space or other character.
    for bad in ("../x", "a/b", "", "a b", "wh.1", "wh?x=1", "wh%2F", "x" * 65):
        assert validate_entry("a", _ws(warehouse=bad)) == "sql_warehouse_id", bad
        assert check_warehouse_id(bad) is None, bad
    for good in ("0123456789abcdef", "wh-1", "A" * 64, " 1a2b3c4d5e6f7a8b "):
        assert _valid("a", _ws(warehouse=good)).sql_warehouse_id == good.strip(), good
        assert check_warehouse_id(good) == good.strip(), good


def test_host_must_be_an_azure_databricks_https_url():
    good = (
        "https://adb-1.2.azuredatabricks.net",
        "https://adb-1.2.azuredatabricks.net/",
        "HTTPS://ADB-1.2.AzureDatabricks.NET",
        " https://adb-1.2.azuredatabricks.net ",
    )
    bad = (
        "http://adb-1.2.azuredatabricks.net",
        "adb-1.2.azuredatabricks.net",
        "https://example.com",
        "https://azuredatabricks.net",
        "https://adb-1.azuredatabricks.net.evil.com",
        "https://x.azuredatabricks.net.evil.com",
        "https://evil.com/adb-1.azuredatabricks.net",
        "https://adb-1.azuredatabricks.net/api",
        "https://adb-1.azuredatabricks.net?x=1",
        "https://adb-1.azuredatabricks.net#x",
        "https://user@adb-1.azuredatabricks.net",
        "https://adb-1.azuredatabricks.net:8443",
        "https://",
        7,
    )
    for host in good:
        assert isinstance(validate_entry("a", _ws(host=host)), Workspace), host
    assert _valid("a", _ws(host=good[3])).host == "https://adb-1.2.azuredatabricks.net"  # stripped
    for host in bad:
        assert validate_entry("a", _ws(host=host)) == "host", host
        assert dw.check_host(host) is None, host


def _settings(mapping: dict[str, Any]) -> Settings:
    """Real Settings holding ``mapping`` (the env's Databricks keys cleared)."""

    with patched_env({"DATABRICKS_WORKSPACE_MAPPING": None}):
        return Settings(_env_file=None, DATABRICKS_WORKSPACE_MAPPING=mapping)


@contextmanager
def _from_settings(settings: Any) -> Iterator[None]:
    """``dw.get_settings`` returns ``settings`` and the workspaces follow it; restored after."""

    dw.get_settings = lambda: settings
    set_workspaces(None)
    try:
        yield
    finally:
        dw.get_settings = get_settings
        set_workspaces(())


GOOD_MAPPING = {
    "claims": {
        "label": "Invoices",
        "host": "https://adb-1.azuredatabricks.net",
        "sql_warehouse_id": "w1",
    },
    "shared": {
        "host": "https://adb-2.azuredatabricks.net/",
        "sql_warehouse_id": "w2",
        "data_allowlist": "main.sales",
        "jobs_enabled": False,
    },
}


def test_mapping_builds_valid_entries_in_order():
    with _from_settings(_settings(GOOD_MAPPING)):
        loaded = dw.workspaces()
    assert [w.alias for w in loaded] == ["claims", "shared"]
    claims, shared = loaded
    assert (claims.label, claims.jobs_enabled) == ("Invoices", True)
    assert (shared.label, shared.jobs_enabled) == ("shared", False)
    assert not shared.scope.is_open


def test_mapping_skips_bad_entries_and_names_the_field():
    mapping = {
        **GOOD_MAPPING,
        "bad-host": {"host": "http://evil.example.com", "sql_warehouse_id": "w3"},
        "typo": {"host": "https://adb-3.azuredatabricks.net", "sql_warehouse_id": "w3", "grups": ["X"]},
        # A per-workspace group list is no longer a field: refused like any unknown key.
        "old-groups": {"host": "https://adb-5.azuredatabricks.net", "sql_warehouse_id": "w5", "groups": ["X"]},
        "Upper": {"host": "https://adb-4.azuredatabricks.net", "sql_warehouse_id": "w4"},
        "not-a-mapping": "hello",
    }
    # Settings refuses a non-object entry itself, so the workspaces read a stand-in here.
    settings = SimpleNamespace(databricks_workspace_mapping=mapping)
    with _from_settings(settings), captured_logs("v1.core.tools.databricks.workspace_mapping") as logs:
        loaded = dw.workspaces()
    assert [w.alias for w in loaded] == ["claims", "shared"]
    out = logs.getvalue()
    for alias, field in (("bad-host", "host"), ("typo", "grups"), ("old-groups", "groups"), ("Upper", "alias"), ("not-a-mapping", "entry")):
        assert f"databricks workspace {alias} skipped: {field} is invalid or missing" in out, (alias, out)


def test_empty_mapping_builds_nothing():
    with _from_settings(_settings({})):
        assert dw.workspaces() == ()


def test_workspaces_follow_the_settings_object():
    with _from_settings(_settings(GOOD_MAPPING)):
        assert [w.alias for w in dw.workspaces()] == ["claims", "shared"]
        assert dw.workspaces() is dw.workspaces()  # built once per settings object
        second = _settings({"eng": _ws()})
        dw.get_settings = lambda: second
        assert [w.alias for w in dw.workspaces()] == ["eng"]


def test_set_workspaces_none_returns_to_the_settings():
    with _from_settings(_settings(GOOD_MAPPING)):
        set_workspaces((_valid("eng", _ws()),))
        assert [w.alias for w in dw.workspaces()] == ["eng"]
        set_workspaces(())
        assert dw.workspaces() == ()  # an empty override is still an override
        set_workspaces(None)
        assert [w.alias for w in dw.workspaces()] == ["claims", "shared"]


def test_resolve_workspace():
    # alias -> (workspace, legacy_fallback); None: WorkspaceUnavailable.
    cases = [
        ("eng", ("eng", False)),
        ("shared", ("shared", False)),
        ("claims", ("claims", False)),  # every configured workspace is usable
        (" eng ", ("eng", False)),  # stripped
        ("nope", None),  # unknown
        ("Eng", None),  # aliases are exact
        # A missing alias (or "default") is the default (first) workspace, flagged.
        (None, ("claims", True)),
        ("default", ("claims", True)),
        (" default ", ("claims", True)),
        # A blank or malformed alias was sent: refused, never read as missing.
        *((bad, None) for bad in ("", " 	", 7)),
    ]
    with _registry(THREE):
        for alias, expected in cases:
            if expected is None:
                _raises_unavailable(dw.resolve_workspace, alias)
            else:
                ws, fallback = dw.resolve_workspace(alias)
                assert (ws.alias, fallback) == expected, (alias, ws.alias, fallback)
    with _registry({}):
        for alias in (None, "default", "eng"):
            _raises_unavailable(dw.resolve_workspace, alias)


def test_canonical_alias_one_rule_for_chat_and_tables():
    assert dw.canonical_alias(None) is None
    assert dw.canonical_alias("default") is None
    assert dw.canonical_alias(" default ") is None
    assert dw.canonical_alias(" claims ") == "claims"
    assert dw.canonical_alias("anything") == "anything"  # whether it is configured is checked later
    for bad in ("", "  ", 7, ["eng"], {"alias": "eng"}):
        _raises_unavailable(dw.canonical_alias, bad)


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
