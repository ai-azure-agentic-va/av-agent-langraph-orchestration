"""Tests for the access-control editor (``tools/access_editor/server.py``).

- The files: each ``config/access-control.<env>.json`` is listed, dev, stage and
  prod first and the example last; an environment name never reaches outside the
  folder; a file reads as its data, or as why it is not JSON.
- The checks: what startup would refuse comes back one error at a time, with
  where it is (a fallback, or an alias another group goes by, among them); what
  it would allow but is likely a mistake comes back as warnings; the diff is
  against the file on disk.
- Saving writes the whole file in one step, keeps its permissions, and refuses
  a file the backend would refuse or one that changed since the page read it
  (unless forced).
- Over HTTP: only this machine's host names are answered, and every POST (a
  check or a save) must come from the editor's own page: same origin, JSON, and
  the page's token.

Runs standalone (``python test_server.py``) or under pytest.
"""

from __future__ import annotations

import http.client
import json
import stat
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

import server

_TEAM_A = "11111111-1111-1111-1111-111111111111"
_TEAM_B = "22222222-2222-2222-2222-222222222222"
_SNOW = "servicenow-ticket-agent"
_ADF = "adf-agent"
_ADLS = "adls-agent"
_DATABRICKS = "databricks-agent"

_POLICY: dict[str, Any] = {
    "version": 2,
    "global": {
        "subagents": {_SNOW: True, _ADF: True, _ADLS: False, _DATABRICKS: False},
        "blocked_tools": ["ls", "write_file", "edit_file", "delete", "glob", "grep"],
    },
    "groups": {
        _TEAM_A: {
            "alias": "A",
            "display_name": "TEAM-A",
            "priority": 200,
            "search_index": "index-a",
            "starter_prompts": [{"label": "A", "message": "Hello from A"}],
            "orchestrator": {"tools": ["read_file", "ai_search_tool", "read_url"]},
            "subagents": {
                _SNOW: {"tools": ["read_file", "servicenow_list_tickets"]},
                _ADF: {"tools": ["read_file", "list_pipelines"]},
            },
        },
        _TEAM_B: {
            "display_name": "TEAM-B",
            "priority": 100,
            "search_index": "index-b",
            "orchestrator": {"tools": ["read_file", "ai_search_tool"]},
            "subagents": {_SNOW: {"tools": ["read_file", "servicenow_get_ticket_detail"]}},
        },
    },
}


def _policy() -> dict[str, Any]:
    return deepcopy(_POLICY)


@contextmanager
def _config(*envs: str) -> Iterator[tuple[server.Editor, Path]]:
    """An editor on a folder holding a file per env, each with :data:`_POLICY`."""

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        for env in envs:
            (root / f"access-control.{env}.json").write_text(server.dump(_POLICY), encoding="utf-8")
        yield server.Editor(root), root


def _refused(call: Any, *args: Any) -> server.ApiError:
    try:
        call(*args)
    except server.ApiError as exc:
        return exc
    raise AssertionError(f"{call.__name__}{args!r} was not refused")


# -- the files -------------------------------------------------------------------


def test_envs_come_dev_stage_prod_first_then_by_name_and_the_example_last() -> None:
    with _config("example", "qa", "stage", "dev", "prod", "alpha") as (editor, root):
        for name in ("access-control.json", "access-control.QA2.json", "notes.json"):
            (root / name).write_text("{}", encoding="utf-8")
        envs = editor.envs()
    assert [env["env"] for env in envs] == ["dev", "stage", "prod", "alpha", "qa", "example"]
    assert envs[0]["file"] == "config/access-control.dev.json"


def test_an_env_name_never_reaches_outside_the_config_folder() -> None:
    with _config("dev") as (editor, _):
        for env in ("../dev", "dev/..", "dev/../dev", "", None, 3, "Dev", ".dev"):
            assert _refused(editor.policy, env).status == 400, env
        missing = _refused(editor.policy, "prod")
    assert missing.status == 404
    assert missing.body == {"error": "config/access-control.prod.json does not exist."}


def test_a_file_reads_as_its_data_or_as_why_it_is_not_json() -> None:
    with _config("dev", "stage", "qa") as (editor, root):
        (root / "access-control.stage.json").write_text(json.dumps(_POLICY), encoding="utf-8")
        (root / "access-control.qa.json").write_text('{"version": 2,', encoding="utf-8")
        dev, stage, qa = (editor.policy(env) for env in ("dev", "stage", "qa"))
    assert dev["data"] == _POLICY and dev["canonical"] and dev["parse_error"] is None
    assert stage["data"] == _POLICY and not stage["canonical"]
    assert qa["data"] is None and qa["text"] == '{"version": 2,' and qa["parse_error"]
    assert dev["file"] == "config/access-control.dev.json"
    assert dev["etag"] != stage["etag"]


# -- the checks ------------------------------------------------------------------


def _check(data: dict[str, Any]) -> dict[str, Any]:
    with _config() as (editor, _):
        return editor.check(None, data)


def test_a_file_startup_would_take_has_no_errors_and_no_warnings() -> None:
    assert _check(_policy()) == {"errors": [], "warnings": []}


def test_a_fallback_or_a_clashing_alias_is_an_error() -> None:
    data = {**_policy(), "fallback": {"same_as": _TEAM_B}}
    [error] = _check(data)["errors"]
    assert error["where"] == "" and error["msg"].startswith("fallback is no longer read"), error

    data = _policy()
    data["groups"][_TEAM_B]["alias"] = "a"
    [error] = _check(data)["errors"]
    assert error["msg"] == f"alias 'a' is used by groups {_TEAM_A} and {_TEAM_B}", error


def test_what_startup_would_refuse_comes_back_one_error_at_a_time() -> None:
    data = _policy()
    data["groups"][_TEAM_A]["priority"] = "high"
    del data["groups"][_TEAM_B]["search_index"]
    errors = _check(data)["errors"]
    assert {error["where"] for error in errors} == {
        f"groups.{_TEAM_A}.priority",
        f"groups.{_TEAM_B}",
    }
    assert any("sets no search_index" in error["msg"] for error in errors), errors
    assert not any(error["msg"].startswith("Value error") for error in errors), errors

    data = _policy()
    data["groups"][_TEAM_B]["priority"] = 200
    [error] = _check(data)["errors"]
    assert error["where"] == "" and "share priority 200" in error["msg"], error


def test_a_name_the_backend_does_not_have_is_an_error_where_it_is() -> None:
    data = _policy()
    data["global"]["blocked_tools"].append("grepp")
    data["groups"][_TEAM_A]["orchestrator"]["tools"].append("lss")
    data["groups"][_TEAM_B]["subagents"]["adf"] = {"tools": []}
    result = _check(data)
    assert result["errors"] == [
        {"where": "global.blocked_tools", "msg": "'grepp' is not a tool"},
        {
            "where": f"groups.{_TEAM_A}.orchestrator.tools",
            "msg": "'lss' is not a tool of orchestrator",
        },
        {"where": f"groups.{_TEAM_B}.subagents", "msg": "'adf' is not a subagent"},
    ]
    assert result["warnings"] == []  # only once the file would load


def test_what_is_likely_a_mistake_comes_back_as_a_warning() -> None:
    data = _policy()
    data["global"]["subagents"][_DATABRICKS] = True  # on, but granted to nobody
    data["groups"][_TEAM_B]["subagents"][_SNOW]["tools"] = []  # granted, without tools
    data["groups"][_TEAM_A]["subagents"][_ADF]["tools"].remove("read_file")
    assert _check(data)["warnings"] == [
        {
            "where": f"global.subagents.{_DATABRICKS}",
            "msg": f"{_DATABRICKS} is on, but no group grants it",
        },
        {
            "where": f"groups.{_TEAM_A}.subagents.{_ADF}",
            "msg": f"{_ADF} lacks read_file: it cannot open a large tool result saved to a file",
        },
        {
            "where": f"groups.{_TEAM_B}.subagents.{_SNOW}",
            "msg": f"grants {_SNOW} without any of its tools",
        },
    ]

    data = _policy()
    data["global"]["blocked_tools"].append("read_file")
    [warning] = _check(data)["warnings"]
    assert (
        warning["where"] == "global.blocked_tools"
        and "no agent can open its skills" in warning["msg"]
    )


def test_switching_off_what_the_groups_keep_is_not_a_mistake() -> None:
    """One environment switches a subagent or tool off and keeps the grants."""

    data = _policy()
    data["global"]["subagents"][_ADF] = False
    data["global"]["blocked_tools"].append("read_url")
    assert _check(data) == {"errors": [], "warnings": []}


def test_the_diff_is_against_the_file_on_disk() -> None:
    with _config("dev") as (editor, _):
        assert editor.check("dev", _policy())["diff"] == ""
        data = _policy()
        data["groups"][_TEAM_B]["priority"] = 150
        diff = editor.check("dev", data)["diff"]
    assert diff.startswith(
        "--- a/config/access-control.dev.json\n+++ b/config/access-control.dev.json\n"
    )
    assert '\n-      "priority": 100,\n+      "priority": 150,\n' in diff, diff


# -- saving ----------------------------------------------------------------------


def test_save_writes_the_whole_file_and_keeps_its_permissions() -> None:
    with _config("dev") as (editor, root):
        path = root / "access-control.dev.json"
        path.chmod(0o640)
        loaded = editor.policy("dev")
        data = loaded["data"]
        data["groups"][_TEAM_B]["priority"] = 150
        saved = editor.save("dev", data, loaded["etag"], False)
        assert path.read_text(encoding="utf-8") == server.dump(data)
        assert saved["etag"] == server.etag(path.read_bytes()) != loaded["etag"]
        assert saved["data"] == data and saved["canonical"]
        assert stat.S_IMODE(path.stat().st_mode) == 0o640
        assert sorted(item.name for item in root.iterdir()) == ["access-control.dev.json"]


def test_save_refuses_a_file_that_changed_since_the_page_read_it_unless_forced() -> None:
    with _config("dev") as (editor, root):
        path = root / "access-control.dev.json"
        loaded = editor.policy("dev")
        path.write_text(server.dump({**_POLICY, "groups": {}}), encoding="utf-8")
        on_disk = path.read_bytes()
        conflict = _refused(editor.save, "dev", _policy(), loaded["etag"], False)
        assert conflict.status == 409 and conflict.body["etag"] == server.etag(on_disk)
        assert path.read_bytes() == on_disk
        editor.save("dev", _policy(), loaded["etag"], True)
        assert path.read_text(encoding="utf-8") == server.dump(_POLICY)


def test_save_refuses_a_file_the_backend_would_refuse() -> None:
    with _config("dev") as (editor, root):
        path = root / "access-control.dev.json"
        before = path.read_bytes()
        data = _policy()
        data["groups"][_TEAM_A]["orchestrator"]["tools"].append("task")
        refused = _refused(editor.save, "dev", data, editor.policy("dev")["etag"], True)
        assert refused.status == 422 and refused.body["errors"], refused.body
        assert path.read_bytes() == before


# -- over HTTP -------------------------------------------------------------------


@contextmanager
def _serving() -> Iterator[tuple[server.EditorServer, Path]]:
    with _config("dev") as (editor, root):
        httpd = server.EditorServer(0, editor)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield httpd, root
        finally:
            httpd.shutdown()
            httpd.server_close()


def _ask(
    httpd: server.EditorServer,
    method: str,
    path: str,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, http.client.HTTPMessage, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    raw = body if body is None or isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    try:
        connection.request(method, path, body=raw, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.headers, response.read()
    finally:
        connection.close()


def _from_the_page(httpd: server.EditorServer, **changes: str | None) -> dict[str, str]:
    headers = {
        "Origin": f"http://127.0.0.1:{httpd.server_address[1]}",
        "Content-Type": "application/json",
        "X-Editor-Token": httpd.editor.token,
        **changes,
    }
    return {name: value for name, value in headers.items() if value is not None}


def test_the_page_carries_its_token_and_locks_itself_down() -> None:
    with _serving() as (httpd, _):
        status, headers, page = _ask(httpd, "GET", "/")
        assert status == 200 and httpd.editor.token.encode() in page
        assert b"__EDITOR_TOKEN__" not in page
        assert "script-src 'self'" in headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert headers["X-Frame-Options"] == "DENY" and headers["Cache-Control"] == "no-store"
        for path, kind in (("/app.js", "text/javascript"), ("/app.css", "text/css")):
            status, headers, _ = _ask(httpd, "GET", path)
            assert status == 200 and headers["Content-Type"].startswith(kind), path


def test_only_this_machines_host_names_are_answered() -> None:
    with _serving() as (httpd, _):
        port = httpd.server_address[1]
        assert _ask(httpd, "GET", "/api/envs", headers={"Host": f"localhost:{port}"})[0] == 200
        for host in ("attacker.example", f"attacker.example:{port}", f"127.0.0.1:{port + 1}"):
            status, _, body = _ask(httpd, "GET", "/api/envs", headers={"Host": host})
            assert status == 403 and b"127.0.0.1" in body, host
        status, _, _ = _ask(
            httpd,
            "POST",
            "/api/check",
            {"data": _policy()},
            _from_the_page(httpd, Host="attacker.example"),
        )
        assert status == 403


def test_a_change_must_come_from_the_editors_page() -> None:
    with _serving() as (httpd, root):
        body = {"env": "dev", "data": _policy(), "etag": "", "force": True}
        refused = (
            _from_the_page(httpd, **{"X-Editor-Token": None}),
            _from_the_page(httpd, **{"X-Editor-Token": "guess"}),
            _from_the_page(httpd, **{"Content-Type": "text/plain"}),
            _from_the_page(httpd, Origin="http://attacker.example"),
            _from_the_page(httpd, Origin="null"),
        )
        before = (root / "access-control.dev.json").read_bytes()
        for headers in refused:
            for route in ("/api/save", "/api/check"):
                status, _, _ = _ask(httpd, "POST", route, body, headers)
                assert status == 403, (route, headers)
        assert (root / "access-control.dev.json").read_bytes() == before
        for headers in (_from_the_page(httpd), _from_the_page(httpd, Origin=None)):
            status, _, raw = _ask(httpd, "POST", "/api/check", body, headers)
            assert status == 200 and set(json.loads(raw)) == {"errors", "warnings", "diff"}


def test_a_bad_request_is_refused_plainly() -> None:
    with _serving() as (httpd, _):
        headers = _from_the_page(httpd)
        assert _ask(httpd, "POST", "/api/check", b"{not json", headers)[0] == 400
        assert _ask(httpd, "POST", "/api/check", [1, 2], headers)[0] == 400
        too_big = {**headers, "Content-Length": str(server.MAX_BODY + 1)}
        assert _ask(httpd, "POST", "/api/check", b"{}", too_big)[0] == 413
        assert _ask(httpd, "POST", "/api/nothing", {}, headers)[0] == 404
        assert _ask(httpd, "GET", "/api/nothing")[0] == 404
        assert _ask(httpd, "GET", "/server.py")[0] == 404
        status, _, raw = _ask(httpd, "GET", "/api/policy?env=../../etc/passwd")
        assert status == 400 and json.loads(raw)["error"].endswith("is not an environment name.")


def test_a_save_over_http_round_trips_and_detects_a_stale_page() -> None:
    with _serving() as (httpd, root):
        status, _, raw = _ask(httpd, "GET", "/api/policy?env=dev")
        loaded = json.loads(raw)
        assert status == 200 and loaded["data"] == _POLICY
        data = _policy()
        data["groups"][_TEAM_B]["priority"] = 150
        body = {"env": "dev", "data": data, "etag": loaded["etag"]}
        status, _, raw = _ask(httpd, "POST", "/api/save", body, _from_the_page(httpd))
        assert status == 200 and json.loads(raw)["data"] == data
        assert (root / "access-control.dev.json").read_text(encoding="utf-8") == server.dump(data)
        status, _, raw = _ask(httpd, "POST", "/api/save", body, _from_the_page(httpd))
        assert status == 409 and json.loads(raw)["etag"] != loaded["etag"]


# -- the editor's own files --------------------------------------------------------


def test_the_shipped_files_open_and_save_unchanged() -> None:
    """Opening a file and saving it as it is changes nothing: no reformatting."""

    editor = server.Editor()
    envs = [env["env"] for env in editor.envs()]
    assert "example" in envs
    for env in envs:
        loaded = editor.policy(env)
        assert loaded["canonical"], loaded["file"]
        result = editor.check(env, loaded["data"])
        assert result["errors"] == [] and result["diff"] == "", (loaded["file"], result)


def _main() -> int:
    checks = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    failures = 0
    for check in checks:
        try:
            check()
        except Exception as exc:  # noqa: BLE001 - standalone runner reports all
            failures += 1
            print(f"FAIL {check.__name__}: {type(exc).__name__}: {exc}")
        else:
            print(f"ok   {check.__name__}")
    print(f"\n{len(checks) - failures}/{len(checks)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_main())
