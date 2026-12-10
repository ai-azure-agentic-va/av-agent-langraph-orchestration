"""The Databricks workspace mapping, the workspace validator and the chat-workspace resolver.

Workspaces are built from DATABRICKS_CONFIG's ``workspaces``. Every entry goes through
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
from typing import Any

from databricks_test_support import databricks_config, run_tests

import v1.core.tools.databricks.workspace_mapping as dw
from v1.core.config import Settings, get_settings
from v1.core.config import DatabricksConfigError, Limits
from v1.core.tools.databricks.workspace_mapping import (
    ALIAS_PATTERN,
    WORKSPACE_UNAVAILABLE_MESSAGE,
    Workspace,
    COMPUTE_FIELD,
    WorkspaceUnavailable,
    check_cluster_id,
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
        "sql_warehouse_id": (_ws(warehouse="  "), _ws(warehouse=7)),
        COMPUTE_FIELD: ({"host": "https://adb-h.azuredatabricks.net"},),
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


def test_compute_is_exactly_one_of_warehouse_or_cluster():
    cluster = _valid("c", {"host": "https://adb-h.azuredatabricks.net", "sql_cluster_id": "0123-456789-abcdefgh"})
    assert (cluster.sql_cluster_id, cluster.sql_warehouse_id) == ("0123-456789-abcdefgh", None)
    assert _valid("w", _ws()).sql_cluster_id is None
    assert validate_entry("a", _ws(sql_cluster_id="0123-456789-abcdefgh")) == COMPUTE_FIELD  # both
    assert validate_entry("a", {"host": "https://adb-h.azuredatabricks.net"}) == COMPUTE_FIELD  # neither
    assert validate_entry("a", _ws(warehouse=None, sql_cluster_id=None)) == COMPUTE_FIELD


def test_cluster_id_is_a_url_safe_token():
    for bad in ("../x", "a/b", "", "a b", "c.1", 7, "x" * 65):
        assert validate_entry("a", _ws(warehouse=None, sql_cluster_id=bad)) == "sql_cluster_id", bad
        assert check_cluster_id(bad) is None, bad
    assert check_cluster_id(" 0123-456789-abcdefgh ") == "0123-456789-abcdefgh"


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


def _settings(mapping: dict[str, Any] | None) -> Settings:
    """Real Settings from a DATABRICKS_CONFIG whose ``workspaces`` are ``mapping``
    (unset for None)."""

    data = None if mapping is None else {"scope": "s/.default", "workspaces": mapping}
    with databricks_config(data):
        return Settings(_env_file=None)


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


def test_file_builds_valid_entries_in_order():
    with _from_settings(_settings(GOOD_MAPPING)):
        loaded = dw.workspaces()
    assert [w.alias for w in loaded] == ["claims", "shared"]
    claims, shared = loaded
    assert (claims.label, claims.jobs_enabled) == ("Invoices", True)
    assert (shared.label, shared.jobs_enabled) == ("shared", False)
    assert not shared.scope.is_open
    # Given order, not alphabetical: the first is the default.
    with _from_settings(_settings({"b": _ws(), "a": _ws()})):
        assert [w.alias for w in dw.workspaces()] == ["b", "a"]


def _raises_config_error(settings: Settings, *needles: str) -> None:
    with _from_settings(settings):
        try:
            result = dw.workspaces()
        except DatabricksConfigError as exc:
            for needle in needles:
                assert needle in str(exc), (needle, str(exc))
        else:
            raise AssertionError(f"workspaces() returned {result!r}")


def test_bad_entry_raises_naming_alias_and_field():
    # One bad entry stops them all: never a partial set of workspaces.
    cases = [
        ({**GOOD_MAPPING, "dev": _ws(host="http://x")}, "workspaces.dev: host is invalid or missing"),
        ({"Upper": _ws()}, "workspaces.Upper: alias is invalid or missing"),
        # A typo, or a per-workspace group list (no longer a field): unknown keys.
        ({"dev": _ws(groups=["X"])}, "workspaces.dev: groups is not a known field"),
    ]
    for mapping, message in cases:
        _raises_config_error(_settings(mapping), message)


def test_workspace_limits_attached():
    with _from_settings(_settings({"dev": _ws(sql={"timeout_seconds": 120}), "prod": _ws()})):
        dev, prod = dw.workspaces()
    assert dev.limits == Limits(sql_timeout_seconds=120)
    assert prod.limits == Limits()
    assert _valid("a", _ws()).limits == Limits()  # the default, before the config's are attached


def test_no_file_builds_nothing():
    no_file = _settings(None)
    assert no_file.databricks_config is None
    with _from_settings(no_file):
        assert dw.workspaces() == ()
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


def test_an_entry_with_etl_metadata_fields_is_kept():
    """The mapping a workspace entry carries (``metadata_schema`` / ``metadata_env``) must
    not drop the workspace here: a dropped workspace is never searched, so a run in it
    reads as "not found" in the others."""

    import v1.core.tools.databricks.workspace_mapping as wm

    entry = _ws(metadata_schema=" OPS_dev.etl_metadata_util ", metadata_env="Dev")
    with _from_settings(_settings({"dbw-ops": entry})):
        [ws] = wm.workspaces()
    assert (ws.alias, ws.metadata_schema, ws.metadata_env) == (
        "dbw-ops",
        "ops_dev.etl_metadata_util",
        "dev",
    )
    with _from_settings(_settings({"a": _ws()})):
        [plain] = wm.workspaces()
    assert (plain.metadata_schema, plain.metadata_env) == (None, None)
    for bad, field in (
        (_ws(metadata_schema="a.b.c", metadata_env="dev"), "metadata_schema"),
        (_ws(metadata_schema="a;b.c", metadata_env="dev"), "metadata_schema"),
        (_ws(metadata_schema="a.b"), "metadata_env"),  # both or neither
        (_ws(metadata_env="dev"), "metadata_schema"),
        (_ws(metadata_schema="a.b", metadata_env="d-v"), "metadata_env"),
    ):
        assert validate_entry("a", bad) == field, (bad, field)

if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
