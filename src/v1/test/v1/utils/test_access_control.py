"""Tests for group access control (``v1.core.middlewares.access_control``).

- The file: schema version 2 (version 1 is refused with a pointer to it), no
  unknown keys, no ``fallback`` (refused with a pointer to why), groups keyed by
  Entra object id (any case), each with a display name and, optionally, an alias,
  each its own and not GUID-shaped, and a priority of its own. A grant never
  names ``task``, never takes the orchestrator for a subagent, and grants
  ``ai_search_tool`` only with a search index. An unset path, or a missing or
  invalid file, fails the load.
- A caller's grant: the highest-priority configured group's, whole, with
  nothing from the others; nothing for a caller in none. ``global`` turns
  subagents off and takes its blocked tools from every agent on top.
- The groups auth keeps: configured ids only, each with a name; a group named
  after another group, or after its id, is never taken for it.
- The readers outside the agent: ``ai_search_tool`` searches the index of the
  caller's grant (and nothing without one) and ``/starter-prompts`` returns the
  grant's prompts.
- AccessControlMiddleware, driven with stand-in requests: each agent is offered
  only the tools the caller is granted in it; in the orchestrator a subagent
  the caller lacks has its line cut from the ``task`` description, which goes
  when no subagent is left (or when the line cannot be cut). A call to a tool
  or subagent not granted is refused in the words used for one that does not
  exist, and so is an unknown name.
- ``check_policy_names`` rejects a name the backend does not have, checked
  against ``access_catalog()``, which lists each agent's tools.

The end-to-end tests build the REAL agent (``_build_agent_sync``) around the
stand-in model from ``test_patch_tool_calls``: the grant holds in the
orchestrator and in a subagent, a caller in no group is offered nothing, each
stack is built with exactly the tools the catalog lists for it, and the agent
has no general-purpose subagent.

Runs standalone (``python test_access_control.py``) or under pytest.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import PropertyMock, patch

from deepagents.middleware.filesystem import FsToolName
from deepagents.middleware.subagents import (
    GENERAL_PURPOSE_SUBAGENT,
    TASK_TOOL_DESCRIPTION,
    _describe_subagent_for_tool,
    _is_forked_compiled_subagent,
    _is_forked_subagent,
)
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool, tool
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field, ValidationError
from test_patch_tool_calls import _AzureStandIn, _user

import v1.api.routes.starter_prompts as starter_prompts_module
import v1.core.agent as agent_mod
import v1.core.middlewares.access_control as ac
import v1.core.tools.ai_search.ai_search as ais
from v1.core.access_catalog import FILE_TOOLS, access_catalog
from v1.core.config import Settings, get_settings
from v1.core.middlewares.access_control import (
    ORCHESTRATOR,
    TASK_TOOL_NAME,
    AccessControlConfigError,
    AccessControlMiddleware,
    AccessPolicy,
    check_policy_names,
    get_access_policy,
    load_access_policy,
    policy_name_problems,
)
from v1.core.middlewares.handover_scope import HandoverScopeMiddleware
from v1.core.middlewares.safety import SAFETY_CLASSIFIER_SYSTEM_PROMPT
from v1.core.middlewares.shared_context import SharedContextMiddleware
from v1.core.subagents import (
    ADF_SUBAGENT,
    ADLS_SUBAGENT,
    ALL_SUBAGENTS,
    DATABRICKS_SUBAGENT,
    SERVICENOW_SUBAGENT,
)

_REPO_ROOT = Path(__file__).resolve().parents[5]
# The file `make test` runs with (TEST_ENV's ACCESS_CONTROL_CONFIG_PATH).
_TEST_FILE = Path(__file__).with_name("access-control.test.json")

# Hex letters in every id, so the case-insensitivity checks mean something.
_TEAM_A = "a1b2c3d4-1111-4111-8111-11111111111a"
_TEAM_B = "b2c3d4e5-2222-4222-8222-22222222222b"
_TEAM_C = "c3d4e5f6-3333-4333-8333-33333333333c"
_STRANGER = "f9e8d7c6-9999-4999-8999-99999999999f"

_PROMPT_A = {"label": "A", "message": "Prompt for team A"}
_PROMPT_B = {"label": "B", "message": "Prompt for team B"}

_GP = GENERAL_PURPOSE_SUBAGENT["name"]
_SERVICENOW = SERVICENOW_SUBAGENT["name"]
_ADF = ADF_SUBAGENT["name"]
_ADLS = ADLS_SUBAGENT["name"]
_DATABRICKS = DATABRICKS_SUBAGENT["name"]
_SUBAGENTS = [spec["name"] for spec in ALL_SUBAGENTS]


# -- helpers ---------------------------------------------------------------------


def _grant(
    orchestrator: Iterable[str] = (), subagents: Mapping[str, Iterable[str]] | None = None
) -> dict:
    """A grant: the orchestrator's tools and, for each subagent named, its tools."""

    return {
        "orchestrator": {"tools": list(orchestrator)},
        "subagents": {name: {"tools": list(tools)} for name, tools in (subagents or {}).items()},
    }


def _group(
    name: str,
    priority: int,
    orchestrator: Iterable[str] = (),
    subagents: Mapping[str, Iterable[str]] | None = None,
    **fields: Any,
) -> dict:
    """A group: its name and priority, its grant, and any other field it sets."""

    return {"display_name": name, "priority": priority, **_grant(orchestrator, subagents), **fields}


def _global(*, off: Iterable[str] = (), blocked: Iterable[str] = ()) -> dict:
    """``global``: every subagent on but those ``off``, and ``blocked`` taken from everyone."""

    off = set(off)
    return {
        "subagents": {name: name not in off for name in _SUBAGENTS},
        "blocked_tools": list(blocked),
    }


def _data(groups: dict | None = None, global_policy: dict | None = None) -> dict:
    """A file's content; ``global`` turns every subagent on unless given."""

    return {
        "version": 2,
        "global": _global() if global_policy is None else global_policy,
        "groups": groups or {},
    }


def _policy(groups: dict | None = None, global_policy: dict | None = None) -> AccessPolicy:
    return AccessPolicy.model_validate(_data(groups, global_policy))


def _invalid(data: dict, *substrings: str) -> None:
    try:
        AccessPolicy.model_validate(data)
    except ValidationError as exc:
        for substring in substrings:
            assert substring in str(exc), f"expected {substring!r} in {exc}"
        return
    raise AssertionError(f"expected a validation error containing {substrings!r}")


def _config_error(fn: Callable[[], Any]) -> str:
    try:
        fn()
    except AccessControlConfigError as exc:
        return str(exc)
    raise AssertionError("expected AccessControlConfigError")


def _exported(*groups: str) -> tuple[str, ...]:
    """An export as auth produces it (sorted)."""

    return tuple(sorted(groups))


@contextmanager
def _config_file(content: str | dict) -> Iterator[str]:
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "access-control.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content if isinstance(content, str) else json.dumps(content))
        yield path


@contextmanager
def _configured_path(value: str) -> Iterator[None]:
    """Run with ACCESS_CONTROL_CONFIG_PATH set to ``value`` and nothing cached."""

    saved = os.environ.get("ACCESS_CONTROL_CONFIG_PATH")
    os.environ["ACCESS_CONTROL_CONFIG_PATH"] = value
    get_settings.cache_clear()
    get_access_policy.cache_clear()
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("ACCESS_CONTROL_CONFIG_PATH", None)
        else:
            os.environ["ACCESS_CONTROL_CONFIG_PATH"] = saved
        get_settings.cache_clear()
        get_access_policy.cache_clear()


@contextmanager
def _caller(policy: AccessPolicy, *groups: str) -> Iterator[None]:
    """Run with ``policy`` in force for a caller in ``groups``."""

    saved = (ac.get_access_policy, ac.groups_from_config)
    ac.get_access_policy = lambda: policy
    ac.groups_from_config = lambda: groups
    try:
        yield
    finally:
        ac.get_access_policy, ac.groups_from_config = saved


@contextmanager
def _logged(level: int = logging.WARNING, logger: logging.Logger = ac.logger) -> Iterator[list[str]]:
    messages: list[str] = []

    class _Sink(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    sink = _Sink(level=level)
    logger.addHandler(sink)
    try:
        yield messages
    finally:
        logger.removeHandler(sink)


# -- the file --------------------------------------------------------------------


def test_the_file_needs_schema_version_2() -> None:
    _invalid({"groups": {}}, "version")
    _invalid({"version": 1, "groups": {}}, "version 1 is no longer read")
    _invalid({"version": 3}, "version")
    empty = AccessPolicy.model_validate({"version": 2})
    assert empty.groups == {} and empty.subagents_on == frozenset()


def test_the_file_rejects_unknown_keys() -> None:
    extra = "Extra inputs are not permitted"
    # A misspelt grant must not be silently ignored.
    _invalid({"version": 2, "group": {}}, "\ngroup\n", extra)
    _invalid(
        _data({_TEAM_A: {**_group("TEAM-A", 100), "orchestrator": {"tool": []}}}),
        "orchestrator.tool\n",
        extra,
    )
    # Version 1's block lists are not read: a group grants instead.
    _invalid(_data({_TEAM_A: _group("TEAM-A", 100, blocked_tools=["ls"])}), "blocked_tools", extra)
    _invalid({"version": 2, "global": {"blocked_subagents": [_ADF]}}, "blocked_subagents", extra)
    # Login is the frontend's decision; the backend file has no such field.
    _invalid(_data({_TEAM_A: _group("TEAM-A", 100, login_allowed=True)}), "login_allowed", extra)
    _invalid({"version": 2, "global": {"search_index": "x"}}, "search_index", extra)


def test_the_file_rejects_empty_and_repeated_names() -> None:
    _invalid({"version": 2, "global": {"blocked_tools": [" "]}}, "blocked_tools")
    _invalid({"version": 2, "global": {"blocked_tools": ["ls", "ls"]}}, "lists 'ls' more than once")
    _invalid(
        _data({_TEAM_A: _group("TEAM-A", 100, ["read_file", "read_file"])}),
        "lists 'read_file' more than once",
    )
    _invalid(_data({_TEAM_A: _group("TEAM-A", 100, subagents={" ": []})}), "subagents")
    _invalid(_data({_TEAM_A: _group(" ", 100)}), "display_name")
    _invalid(
        _data({_TEAM_A: _group("TEAM-A", 100, starter_prompts=[{"label": "x", "message": ""}])}),
        "message",
    )


def test_a_group_has_a_display_name_and_a_priority() -> None:
    _invalid(_data({_TEAM_A: {"priority": 100}}), "display_name")
    _invalid(_data({_TEAM_A: {"display_name": "TEAM-A"}}), "priority")


def test_groups_are_keyed_by_object_id_in_any_case() -> None:
    policy = _policy({_TEAM_A.upper(): _group("TEAM-A", 100)})
    assert list(policy.groups) == [_TEAM_A]
    _invalid(_data({"TEAM-A": _group("TEAM-A", 100)}), "is not an Entra group object id")
    _invalid(_data({" ": _group("TEAM-A", 100)}), "is not an Entra group object id")
    _invalid(
        _data({_TEAM_A.upper(): _group("TEAM-A", 100), _TEAM_A: _group("TEAM-B", 200)}),
        "listed more than once",
    )


def test_a_display_name_names_one_group_and_is_not_an_id() -> None:
    _invalid(_data({_TEAM_A: _group(_TEAM_B, 100)}), "is an object id")
    _invalid(
        _data({_TEAM_A: _group("TEAM-A", 100), _TEAM_B: _group("team-a", 200)}),
        f"is used by groups {_TEAM_A} and {_TEAM_B}",
    )


def test_each_group_has_a_priority_of_its_own() -> None:
    """Otherwise a caller in both would get whichever group happened to come first."""

    _invalid(
        _data({_TEAM_A: _group("TEAM-A", 100), _TEAM_B: _group("TEAM-B", 100)}),
        f"groups {_TEAM_A} and {_TEAM_B} share priority 100",
    )


def test_a_grant_never_names_task_or_the_orchestrator_as_a_subagent() -> None:
    _invalid(_data({_TEAM_A: _group("TEAM-A", 100, [TASK_TOOL_NAME])}), "never granted by name")
    _invalid(
        _data({_TEAM_A: _group("TEAM-A", 100, subagents={ORCHESTRATOR: []})}),
        "subagents lists 'orchestrator', which is not a subagent",
    )


def test_ai_search_is_granted_only_with_an_index() -> None:
    """Without an index there is nothing to search, in any agent."""

    for grant in (_grant(["ai_search_tool"]), _grant(subagents={_ADF: ["ai_search_tool"]})):
        group = {"display_name": "TEAM-A", "priority": 100, **grant}
        _invalid(_data({_TEAM_A: group}), "grants ai_search_tool but sets no search_index")
    _policy({_TEAM_A: _group("TEAM-A", 100, ["ai_search_tool"], search_index="index-a")})


def test_the_file_has_no_fallback() -> None:
    """A caller in none of the groups gets nothing; a file that still says otherwise is
    refused, not read as if it granted them something."""

    team_a = {_TEAM_A: _group("TEAM-A", 100, ["read_file"])}
    for fallback in ({"same_as": _TEAM_A}, _grant(["read_file"]), {}):
        _invalid({**_data(team_a), "fallback": fallback}, "fallback is no longer read")
    assert list(_policy(team_a).grants()) == [f"groups.{_TEAM_A}"]


def test_a_group_may_have_an_alias_of_its_own() -> None:
    """A short name to know the group by; it names one group, as a display name does."""

    policy = _policy({_TEAM_A: _group("TEAM-A", 200, alias=" A "), _TEAM_B: _group("TEAM-B", 100)})
    assert policy.groups[_TEAM_A].alias == "A" and policy.groups[_TEAM_B].alias is None
    assert (policy.label(_TEAM_A), policy.label(_TEAM_B)) == ("A", "TEAM-B")
    # Its own display name is no clash.
    _policy({_TEAM_A: _group("TEAM-A", 100, alias="team-a")})
    _invalid(
        _data(
            {_TEAM_A: _group("TEAM-A", 200, alias="A"), _TEAM_B: _group("TEAM-B", 100, alias="a")}
        ),
        f"alias 'a' is used by groups {_TEAM_A} and {_TEAM_B}",
    )
    # Nor may it be another group's display name, or the other way round.
    _invalid(
        _data({_TEAM_A: _group("TEAM-A", 200), _TEAM_B: _group("TEAM-B", 100, alias="Team-A")}),
        f"alias 'Team-A' is used by groups {_TEAM_A} and {_TEAM_B}",
    )
    _invalid(
        _data({_TEAM_A: _group("TEAM-A", 200, alias="B"), _TEAM_B: _group("b", 100)}),
        f"display_name 'b' is used by groups {_TEAM_A} and {_TEAM_B}",
    )
    _invalid(_data({_TEAM_A: _group("TEAM-A", 100, alias=_TEAM_B)}), "alias", "is an object id")
    _invalid(_data({_TEAM_A: _group("TEAM-A", 100, alias=" ")}), "alias")
    _invalid(_data({_TEAM_A: _group("TEAM-A", 100, alias="x" * 41)}), "alias", "40 characters")


# -- loading ---------------------------------------------------------------------


def test_load_reads_the_file() -> None:
    with _config_file(_data({_TEAM_A: _group("TEAM-A", 100, search_index="index-a")})) as path:
        assert load_access_policy(path).resolve([_TEAM_A]).search_index == "index-a"


def test_load_fails_when_the_path_is_unset() -> None:
    """Running without the file would lift every restriction in it."""

    assert "ACCESS_CONTROL_CONFIG_PATH is not set" in _config_error(lambda: load_access_policy(" "))
    with _configured_path(""):
        assert "ACCESS_CONTROL_CONFIG_PATH is not set" in _config_error(get_access_policy)


def test_load_fails_when_the_file_is_missing_or_invalid() -> None:
    missing = os.path.join(tempfile.gettempdir(), "no-such-dir", "access-control.json")
    assert "Cannot load the access-control file" in _config_error(
        lambda: load_access_policy(missing)
    )
    invalid = _data({_TEAM_A: _group("TEAM-A", 100, blocked_tools=[])})
    for content in ("{not json", invalid, {"version": 1, "groups": {}}):
        with _config_file(content) as path:
            message = _config_error(lambda path=path: load_access_policy(path))
        assert "Cannot load the access-control file" in message, message


def test_a_failed_load_is_not_cached() -> None:
    """Fixing a broken file needs no restart: the next caller loads it."""

    with _config_file(_data(global_policy=_global(blocked=["ls"]))) as path:
        with _configured_path(path + ".missing"):
            assert "Cannot load the access-control file" in _config_error(get_access_policy)
            os.environ["ACCESS_CONTROL_CONFIG_PATH"] = path
            get_settings.cache_clear()  # the policy's cache is left alone
            assert get_access_policy().global_policy.blocked_tools == ("ls",)


# -- a caller's grant ------------------------------------------------------------


def test_the_top_group_decides_everything_and_the_others_add_nothing() -> None:
    """Winner takes all: the grants are neither combined nor merged field by field."""

    policy = _policy(
        {
            _TEAM_A: _group(
                "TEAM-A",
                200,
                ["read_file"],
                {_SERVICENOW: ["read_file"]},
                search_index="index-a",
                starter_prompts=[_PROMPT_A],
            ),
            _TEAM_B: _group(
                "TEAM-B",
                100,
                ["read_file", "ai_search_tool", "read_url"],
                {_SERVICENOW: ["read_file", "servicenow_list_tickets"], _ADF: ["find_pipelines"]},
                search_index="index-b",
                starter_prompts=[_PROMPT_B],
            ),
            _TEAM_C: _group("TEAM-C", 300, search_index="index-c"),
        }
    )
    access = policy.resolve([_TEAM_B, _TEAM_A])
    assert access.groups == (_TEAM_A, _TEAM_B) and access.decided_by == _TEAM_A
    assert access.search_index == "index-a"
    assert [prompt.label for prompt in access.starter_prompts] == ["A"]
    assert access.subagents == {_SERVICENOW}
    assert dict(access.tools) == {ORCHESTRATOR: {"read_file"}, _SERVICENOW: {"read_file"}}
    assert access.tools_for(_ADF) == frozenset()
    # A top group that grants nothing takes everything away, prompts included.
    bare = policy.resolve([_TEAM_A, _TEAM_C])
    assert bare.decided_by == _TEAM_C and bare.search_index == "index-c"
    assert bare.subagents == frozenset() and dict(bare.tools) == {ORCHESTRATOR: set()}
    assert bare.starter_prompts == ()


def test_priority_not_file_order_decides() -> None:
    policy = _policy(
        {
            _TEAM_B: _group("TEAM-B", 100, search_index="index-b"),
            _TEAM_A: _group("TEAM-A", 200, search_index="index-a"),
        }
    )
    assert policy.resolve([_TEAM_B, _TEAM_A]).search_index == "index-a"
    assert policy.resolve([_TEAM_B]).search_index == "index-b"
    # Configured ids only, in any case (a display name is not one).
    assert policy.resolve([_TEAM_B.upper(), "TEAM-A", _STRANGER]).groups == (_TEAM_B,)


def test_a_subagent_is_the_callers_only_while_global_turns_it_on() -> None:
    group = _group(
        "TEAM-A",
        100,
        subagents={_SERVICENOW: ["read_file"], _ADF: ["find_pipelines"], _ADLS: ["read_file"]},
    )
    # Off, or not listed at all.
    for global_policy in (_global(off=[_ADF, _ADLS]), {"subagents": {_SERVICENOW: True}}):
        access = _policy({_TEAM_A: group}, global_policy).resolve([_TEAM_A])
        assert access.subagents == {_SERVICENOW}, global_policy
        assert set(access.tools) == {ORCHESTRATOR, _SERVICENOW}, global_policy


def test_a_globally_blocked_tool_is_taken_from_every_agent() -> None:
    policy = _policy(
        {
            _TEAM_A: _group(
                "TEAM-A",
                100,
                ["read_file", "ai_search_tool"],
                {_SERVICENOW: ["read_file", "ai_search_tool"], _ADF: ["ai_search_tool"]},
                search_index="index-a",
            )
        },
        _global(blocked=["ai_search_tool"]),
    )
    assert dict(policy.resolve([_TEAM_A]).tools) == {
        ORCHESTRATOR: {"read_file"},
        _SERVICENOW: {"read_file"},
        _ADF: set(),
    }


def test_a_caller_in_no_configured_group_gets_nothing() -> None:
    policy = _policy(
        {
            _TEAM_A: _group("TEAM-A", 200, ["ai_search_tool"], search_index="index-a", alias="A"),
            _TEAM_B: _group(
                "TEAM-B",
                100,
                ["read_file"],
                {_SERVICENOW: ["read_file"]},
                search_index="index-b",
                starter_prompts=[_PROMPT_B],
            ),
        }
    )
    # No group, a group the file does not configure, or a configured group's name or alias.
    for callers in ([], [_STRANGER], ["TEAM-A"], ["A"]):
        access = policy.resolve(callers)
        assert access.groups == () and access.decided_by is None, callers
        assert access.search_index is None and access.starter_prompts == (), callers
        assert access.subagents == frozenset(), callers
        assert dict(access.tools) == {ORCHESTRATOR: set()}, callers


# -- the groups auth keeps -------------------------------------------------------


def test_export_keeps_configured_ids_each_with_a_name() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 200), _TEAM_B: _group("TEAM-B", 100)})
    # The file's name, or Graph's when it has one; ids in lower case.
    assert policy.export_groups([_TEAM_A.upper(), _STRANGER]) == _exported(_TEAM_A, "TEAM-A")
    assert policy.export_groups([_TEAM_A], {_TEAM_A.upper(): "Team A (renamed)"}) == _exported(
        _TEAM_A, "Team A (renamed)"
    )
    assert policy.export_groups([_TEAM_B]) == _exported(_TEAM_B, "TEAM-B")


def test_a_group_named_after_a_configured_group_or_its_id_gets_nothing() -> None:
    """Anyone can create a group: only the configured object id matches."""

    policy = _policy({_TEAM_A: _group("TEAM-A", 100, search_index="index-a")})
    impostors = {_STRANGER: "TEAM-A", _TEAM_C: _TEAM_A, _TEAM_B: _TEAM_A.upper()}
    assert policy.export_groups(list(impostors), impostors) == ()
    assert policy.resolve(["TEAM-A"]).groups == ()


def test_a_guid_shaped_name_is_replaced_by_the_files_name() -> None:
    """A member of team A whose group is named after team B's id must not read as team B."""

    policy = _policy(
        {
            _TEAM_A: _group("TEAM-A", 100, search_index="index-a"),
            _TEAM_B: _group("TEAM-B", 200, search_index="index-b"),
        }
    )
    exported = policy.export_groups([_TEAM_A], {_TEAM_A: _TEAM_B})
    assert exported == _exported(_TEAM_A, "TEAM-A")
    assert policy.resolve(exported).search_index == "index-a"


def test_dev_groups_take_object_ids_or_configured_display_names_or_aliases() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 200), _TEAM_B: _group("TEAM-B", 100, alias="B")})
    assert policy.dev_groups(["team-a", "UNKNOWN"]) == _exported(_TEAM_A, "TEAM-A")
    assert policy.dev_groups([_TEAM_B.upper()]) == _exported(_TEAM_B, "TEAM-B")
    # The export carries the display name, as Graph would give it, not the alias.
    assert policy.dev_groups(["b"]) == _exported(_TEAM_B, "TEAM-B")


# -- the readers outside the agent: ai_search_tool and /starter-prompts -----------


def _searched(policy: AccessPolicy, *caller_groups: str) -> tuple[Any, list[dict]]:
    """What ai_search_tool returns for a caller in ``caller_groups``, and the Azure
    Search calls it makes."""

    calls: list[dict] = []

    def fake_run_search(query, top_k, index_name, semantic_configuration, documents, section=None):
        calls.append({"index": index_name, "semantic_configuration": semantic_configuration})
        return "grounding"

    settings = ais.settings
    saved = (
        ac.get_access_policy,
        ais.groups_from_config,
        ais._run_search,
        settings.ai_search_index_semantic_config_mapping,
        settings.ai_search_semantic_configuration,
    )
    ac.get_access_policy = lambda: policy
    ais.groups_from_config = lambda: caller_groups
    ais._run_search = fake_run_search
    settings.ai_search_index_semantic_config_mapping = {"index-a": "semantic-a"}
    settings.ai_search_semantic_configuration = "semantic-default"
    try:
        result = asyncio.run(ais.ai_search_tool.coroutine(query="vpn"))
    finally:
        (
            ac.get_access_policy,
            ais.groups_from_config,
            ais._run_search,
            settings.ai_search_index_semantic_config_mapping,
            settings.ai_search_semantic_configuration,
        ) = saved
    return result, calls


def test_ai_search_searches_the_index_of_the_callers_grant() -> None:
    policy = _policy(
        {
            _TEAM_A: _group("TEAM-A", 200, ["ai_search_tool"], search_index="index-a"),
            _TEAM_B: _group("TEAM-B", 100, ["ai_search_tool"], search_index="index-b"),
        },
    )
    assert _searched(policy, _TEAM_A)[1] == [
        {"index": "index-a", "semantic_configuration": "semantic-a"}
    ]
    assert _searched(policy, _TEAM_B)[1] == [
        {"index": "index-b", "semantic_configuration": "semantic-default"}
    ]
    assert _searched(policy, _TEAM_A, _TEAM_B)[1][0]["index"] == "index-a"


def test_ai_search_searches_nothing_for_a_grant_with_no_index() -> None:
    """There is no default index: a caller whose grant names none was not granted
    search, and a caller in no group has no grant."""

    policy = _policy(
        {_TEAM_A: _group("TEAM-A", 100, search_index="index-a"), _TEAM_B: _group("TEAM-B", 200)}
    )
    for groups in ((), (_STRANGER,), (_TEAM_B, _TEAM_A)):
        with _logged(logger=ais.logger) as warnings:
            result, calls = _searched(policy, *groups)
        assert result == ("Knowledge base search is not available.", []), groups
        assert calls == [] and len(warnings) == 1, (groups, warnings)


def _starter_prompts(policy: AccessPolicy, *caller_groups: str) -> list[dict]:
    router = starter_prompts_module.create_starter_prompts_router()
    endpoint = next(route.endpoint for route in router.routes)
    request = SimpleNamespace(user=SimpleNamespace(groups=list(caller_groups)))
    with _caller(policy):
        response = asyncio.run(endpoint(request))
    return [prompt.model_dump() for prompt in response.prompts]


def test_the_starter_prompts_route_returns_the_prompts_of_the_callers_grant() -> None:
    groups = {
        _TEAM_A: _group("TEAM-A", 200, starter_prompts=[_PROMPT_A]),
        _TEAM_B: _group("TEAM-B", 100, starter_prompts=[_PROMPT_B]),
    }
    policy = _policy(groups)
    assert _starter_prompts(policy, _TEAM_B, _TEAM_A) == [_PROMPT_A]
    assert _starter_prompts(policy, _TEAM_B) == [_PROMPT_B]
    assert _starter_prompts(policy) == [] and _starter_prompts(policy, _STRANGER) == []


# -- stand-ins for the middleware --------------------------------------------------


@tool("ls")
def _ls(path: str) -> str:
    """List files."""

    return "a.md"


@tool("grep")
def _grep(pattern: str) -> str:
    """Search files."""

    return "a.md:1"


@tool("read_file")
def _read_file(file_path: str) -> str:
    """Read a file."""

    return "contents"


@tool("ai_search_tool")
def _search(query: str) -> str:
    """Search the knowledge base."""

    return "[1] Doc"


def _task_tool(specs: list[dict]) -> StructuredTool:
    """A ``task`` tool described the way deepagents describes its subagents (a forked
    one's line ends with deepagents' note on it)."""

    listing = "\n".join(
        _describe_subagent_for_tool(
            spec["name"],
            spec["description"],
            forked=_is_forked_subagent(spec) or _is_forked_compiled_subagent(spec),
        )
        for spec in specs
    )
    return StructuredTool.from_function(
        name=TASK_TOOL_NAME,
        func=lambda description, subagent_type: "delegated",
        description=TASK_TOOL_DESCRIPTION.format(available_agents=listing),
    )


_ROSTER = [SERVICENOW_SUBAGENT, ADF_SUBAGENT]


@dataclass
class _ModelRequest:
    tools: list

    def override(self, **overrides: Any) -> _ModelRequest:
        return replace(self, **overrides)


@dataclass
class _ToolCallRequest:
    tool_call: dict
    tool: Any


def _model_request(roster: list[dict] = _ROSTER) -> _ModelRequest:
    return _ModelRequest(tools=[_ls, _grep, _read_file, _search, _task_tool(roster)])


def _offered(
    request: _ModelRequest, roster: list[dict] = _ROSTER, agent: str = ORCHESTRATOR
) -> _ModelRequest:
    """The request ``agent``'s AccessControlMiddleware passes on to the model."""

    seen: dict[str, _ModelRequest] = {}

    def handler(forwarded: _ModelRequest) -> str:
        seen["request"] = forwarded
        return "answered"

    middleware = AccessControlMiddleware(agent, task_subagents=roster)
    assert middleware.wrap_model_call(request, handler) == "answered"
    return seen["request"]


def _names(request: _ModelRequest) -> list[str]:
    return [tool.name for tool in request.tools]


def _task_description(request: _ModelRequest) -> str:
    (task,) = [tool for tool in request.tools if tool.name == TASK_TOOL_NAME]
    return task.description


def _call(name: str, call_id: str = "call_1", **args: Any) -> _ToolCallRequest:
    known = {tool.name: tool for tool in (_ls, _grep, _read_file, _search)}
    known[TASK_TOOL_NAME] = _task_tool(_ROSTER)
    return _ToolCallRequest(
        tool_call={"name": name, "args": args, "id": call_id}, tool=known.get(name)
    )


def _delegation(subagent_type: str, call_id: str = "call_1") -> _ToolCallRequest:
    return _call(TASK_TOOL_NAME, call_id, description="Do the work", subagent_type=subagent_type)


def _run(
    request: _ToolCallRequest, roster: list[dict] = _ROSTER, agent: str = ORCHESTRATOR
) -> Any:
    middleware = AccessControlMiddleware(agent, task_subagents=roster)
    return middleware.wrap_tool_call(request, lambda _request: "ran")


def _arun(
    request: _ToolCallRequest, roster: list[dict] = _ROSTER, agent: str = ORCHESTRATOR
) -> Any:
    async def handler(_request: _ToolCallRequest) -> str:
        return "ran"

    middleware = AccessControlMiddleware(agent, task_subagents=roster)
    return asyncio.run(middleware.awrap_tool_call(request, handler))


def _assert_refused(result: Any, content: str, call_id: str = "call_1") -> None:
    assert isinstance(result, ToolMessage), result
    assert result.status == "error"
    assert result.tool_call_id == call_id
    assert result.content == content, result.content


# -- what the model is offered --------------------------------------------------


def test_each_agent_is_offered_only_the_tools_granted_to_it() -> None:
    policy = _policy(
        {
            _TEAM_A: _group(
                "TEAM-A",
                100,
                ["read_file", "ai_search_tool"],
                {_SERVICENOW: ["ls", "read_file"], _ADF: []},
                search_index="index-a",
            )
        }
    )
    expected = {
        ORCHESTRATOR: ["read_file", "ai_search_tool", TASK_TOOL_NAME],
        _SERVICENOW: ["ls", "read_file"],
        _ADF: [],  # granted, with no tools
        _ADLS: [],  # not granted
        "made-up-agent": [],  # an agent the file does not name
    }
    with _caller(policy, _TEAM_A):
        offered = {agent: _names(_offered(_model_request(), agent=agent)) for agent in expected}
    assert offered == expected


def test_the_top_groups_grant_is_the_whole_grant_in_every_agent() -> None:
    """A tool the top group does not grant is gone from every agent, whatever the others grant."""

    everything = ["ls", "grep", "read_file", "ai_search_tool"]
    policy = _policy(
        {
            _TEAM_A: _group("TEAM-A", 200, ["read_file"], {_SERVICENOW: ["read_file"]}),
            _TEAM_B: _group(
                "TEAM-B",
                100,
                everything,
                {_SERVICENOW: everything, _ADF: everything},
                search_index="index-b",
            ),
        }
    )
    with _caller(policy, _TEAM_B, _TEAM_A):
        orchestrator = _offered(_model_request())
        servicenow = _offered(_model_request(), agent=_SERVICENOW)
        adf = _offered(_model_request(), agent=_ADF)
    assert _names(orchestrator) == ["read_file", TASK_TOOL_NAME]
    assert _task_description(orchestrator) == _task_tool([SERVICENOW_SUBAGENT]).description
    assert _names(servicenow) == ["read_file"] and _names(adf) == []


def test_a_globally_blocked_tool_is_offered_in_no_agent_whatever_the_grant() -> None:
    policy = _policy(
        {_TEAM_A: _group("TEAM-A", 100, ["ls", "read_file"], {_SERVICENOW: ["ls", "read_file"]})},
        _global(blocked=["ls"]),
    )
    with _caller(policy, _TEAM_A):
        assert _names(_offered(_model_request())) == ["read_file", TASK_TOOL_NAME]
        assert _names(_offered(_model_request(), agent=_SERVICENOW)) == ["read_file"]


def test_outside_a_run_nothing_is_offered() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 100, ["ls", "read_file"], {_SERVICENOW: []})})
    saved = ac.get_access_policy
    ac.get_access_policy = lambda: policy
    try:
        names = _names(_offered(_model_request()))  # the real groups_from_config: ()
    finally:
        ac.get_access_policy = saved
    assert names == []


def test_a_subagent_the_caller_lacks_has_its_line_cut_from_task() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 100, subagents={_SERVICENOW: []})})
    with _caller(policy, _TEAM_A):
        request = _offered(_model_request())
    # Exactly what deepagents would have written without adf-agent.
    assert _task_description(request) == _task_tool([SERVICENOW_SUBAGENT]).description
    assert _names(request) == [TASK_TOOL_NAME]


def test_the_first_listed_subagent_can_be_cut_too() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 100, subagents={_ADF: []})})
    with _caller(policy, _TEAM_A):
        request = _offered(_model_request())
    assert _task_description(request) == _task_tool([ADF_SUBAGENT]).description


def test_a_subagent_global_turns_off_is_cut_though_granted() -> None:
    policy = _policy(
        {_TEAM_A: _group("TEAM-A", 100, subagents={_SERVICENOW: [], _ADF: []})},
        _global(off=[_ADF]),
    )
    with _caller(policy, _TEAM_A):
        request = _offered(_model_request())
    assert _task_description(request) == _task_tool([SERVICENOW_SUBAGENT]).description


def test_task_is_unchanged_when_the_caller_has_every_listed_subagent() -> None:
    """A granted subagent this deployment does not register costs nothing."""

    policy = _policy(
        {_TEAM_A: _group("TEAM-A", 100, subagents={_SERVICENOW: [], _ADF: [], _ADLS: []})}
    )
    with _caller(policy, _TEAM_A):
        original = _model_request()
        (task,) = [tool for tool in original.tools if tool.name == TASK_TOOL_NAME]
        assert _offered(original).tools == [task]


def test_task_is_hidden_when_the_caller_has_no_subagent() -> None:
    for policy in (
        _policy({_TEAM_A: _group("TEAM-A", 100, ["read_file"])}),
        _policy({_TEAM_A: _group("TEAM-A", 100, ["read_file"], {_ADF: []})}, _global(off=[_ADF])),
    ):
        with _caller(policy, _TEAM_A), _logged(logging.ERROR) as errors:
            assert _names(_offered(_model_request())) == ["read_file"]
        assert errors == []


def test_task_is_hidden_when_its_description_does_not_list_a_subagent_the_caller_lacks() -> None:
    """Fail closed: a subagent that cannot be cut from the listing is not offered."""

    policy = _policy({_TEAM_A: _group("TEAM-A", 100, ["read_file"], {_SERVICENOW: []})})
    request = _model_request()
    request.tools[-1] = request.tools[-1].model_copy(update={"description": "Delegate work."})
    with _caller(policy, _TEAM_A), _logged(logging.ERROR) as errors:
        names = _names(_offered(request))
    assert names == ["read_file"]
    assert len(errors) == 1 and _ADF in errors[0], errors


def test_task_offered_without_a_roster_is_hidden() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 100, ["read_file"], {_SERVICENOW: []})})
    with _caller(policy, _TEAM_A), _logged(logging.ERROR) as errors:
        names = _names(_offered(_model_request(), roster=[]))
    assert names == ["read_file"]
    assert len(errors) == 1, errors


def test_tools_given_as_dicts_are_filtered_too() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 100, ["grep", "read_file"])})
    request = _ModelRequest(
        tools=[
            {"type": "function", "function": {"name": "ls", "description": "List."}},
            {"name": "grep", "description": "Search."},
            _read_file,
        ]
    )
    with _caller(policy, _TEAM_A):
        tools = _offered(request).tools
    assert tools == request.tools[1:]


# -- what runs ------------------------------------------------------------------


def test_a_call_to_a_tool_not_granted_in_that_agent_is_refused_and_never_runs() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 100, ["read_file"], {_SERVICENOW: ["ls"]})})
    with _caller(policy, _TEAM_A), _logged() as warnings:
        for run in (_run, _arun):
            _assert_refused(run(_call("ls", path="/")), "Error: ls is not a valid tool.")
            assert run(_call("read_file", file_path="/a.md")) == "ran"
            assert run(_call("ls", path="/"), agent=_SERVICENOW) == "ran"
            _assert_refused(
                run(_call("read_file", "call_2", file_path="/a.md"), agent=_SERVICENOW),
                "Error: read_file is not a valid tool.",
                "call_2",
            )
    refused = [
        (
            "Refused a call to ls in orchestrator, which the access-control policy does not "
            "grant this caller."
        ),
        (
            f"Refused a call to read_file in {_SERVICENOW}, which the access-control policy "
            "does not grant this caller."
        ),
    ]
    assert warnings == refused * 2, warnings


def test_a_call_to_a_globally_blocked_tool_is_refused_though_granted() -> None:
    policy = _policy(
        {_TEAM_A: _group("TEAM-A", 100, ["ls", "read_file"])}, _global(blocked=["ls"])
    )
    with _caller(policy, _TEAM_A):
        for run in (_run, _arun):
            _assert_refused(run(_call("ls", path="/")), "Error: ls is not a valid tool.")
            assert run(_call("read_file", file_path="/a.md")) == "ran"


def test_a_task_call_to_a_subagent_the_caller_lacks_is_refused_and_never_runs() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 100, subagents={_SERVICENOW: []})})
    refusal = (
        "We cannot invoke subagent adf-agent because it does not exist, the only "
        f"allowed types are `{_SERVICENOW}`"
    )
    with _caller(policy, _TEAM_A), _logged() as warnings:
        for run in (_run, _arun):
            _assert_refused(run(_delegation(_ADF)), refusal)
            assert run(_delegation(_SERVICENOW)) == "ran"
    warning = (
        "Refused task delegation to adf-agent, which the access-control policy does not "
        "grant this caller."
    )
    assert warnings == [warning, warning], warnings


def test_the_same_calls_run_for_a_caller_granted_them() -> None:
    policy = _policy(
        {
            _TEAM_A: _group("TEAM-A", 200, ["read_file"], {_SERVICENOW: []}),
            _TEAM_B: _group("TEAM-B", 100, ["ls"], {_ADF: []}),
        }
    )
    with _caller(policy, _TEAM_B):
        for run in (_run, _arun):
            assert run(_call("ls", path="/")) == "ran"
            assert run(_delegation(_ADF)) == "ran"


def test_an_unknown_tool_is_refused_without_listing_the_registered_tools() -> None:
    """The stock error lists every registered tool, those not granted included."""

    policy = _policy({_TEAM_A: _group("TEAM-A", 100, ["read_file"], {_SERVICENOW: ["ls"]})})
    with _caller(policy, _TEAM_A), _logged() as warnings:
        for run in (_run, _arun):
            for agent in (ORCHESTRATOR, _SERVICENOW):
                _assert_refused(
                    run(_call("made_up"), agent=agent), "Error: made_up is not a valid tool."
                )
    assert warnings == []


def test_an_unknown_subagent_type_lists_only_the_allowed_types() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 100, subagents={_SERVICENOW: []})})
    with _caller(policy, _TEAM_A), _logged() as warnings:
        _assert_refused(
            _run(_delegation("made-up-agent")),
            "We cannot invoke subagent made-up-agent because it does not exist, the "
            f"only allowed types are `{_SERVICENOW}`",
        )
    assert warnings == []


def test_a_task_call_is_refused_when_the_caller_has_no_subagent() -> None:
    policy = _policy({_TEAM_A: _group("TEAM-A", 100, ["read_file"])})
    with _caller(policy, _TEAM_A):
        _assert_refused(_run(_delegation(_SERVICENOW)), "Error: task is not a valid tool.")


def test_a_granted_subagent_this_deployment_lacks_is_refused_as_unknown() -> None:
    policy = _policy(
        {_TEAM_A: _group("TEAM-A", 100, subagents={_SERVICENOW: [], _ADF: [], _ADLS: []})}
    )
    with _caller(policy, _TEAM_A), _logged() as warnings:
        _assert_refused(
            _run(_delegation(_ADLS)),
            "We cannot invoke subagent adls-agent because it does not exist, the only "
            f"allowed types are `{_SERVICENOW}`, `{_ADF}`",
        )
    assert warnings == []


# -- the startup check ----------------------------------------------------------


def _catalog() -> dict[str, frozenset[str]]:
    return {agent: frozenset(entry.tools) for agent, entry in access_catalog().items()}


def _check(policy: AccessPolicy) -> None:
    check_policy_names(policy, _catalog())


def _rejected(policy: AccessPolicy) -> str:
    return _config_error(lambda: _check(policy))


def test_the_catalog_lists_every_agent_and_what_each_can_be_given() -> None:
    catalog = access_catalog()
    assert list(catalog) == [ORCHESTRATOR, *_SUBAGENTS]
    assert _SUBAGENTS == [_SERVICENOW, _ADF, _ADLS, _DATABRICKS]
    tools = {agent: set(entry.tools) for agent, entry in catalog.items()}
    assert {"read_file", "ai_search_tool", "read_url"} <= tools[ORCHESTRATOR]
    assert TASK_TOOL_NAME not in tools[ORCHESTRATOR]
    assert {"servicenow_list_tickets", "servicenow_search_knowledge"} <= tools[_SERVICENOW]
    assert {"find_pipelines", "manage_trigger_states", "rerun_failed_pipeline"} <= tools[_ADF]
    assert "check_file_arrival" in tools[_ADLS]
    assert {"search_tables", "run_sql", "find_failed_runs"} <= tools[_DATABRICKS]
    for agent, entry in catalog.items():
        assert set(FILE_TOOLS) <= tools[agent], agent
        assert entry.description, agent
        for name, summary in entry.tools.items():
            assert summary and "\n" not in summary, (agent, name, summary)


def test_the_catalogs_file_tools_are_deepagents_file_tools() -> None:
    """A file tool deepagents adds would be offered to no one until the catalog lists it."""

    assert set(FILE_TOOLS) == set(get_args(FsToolName)) - {"execute"}


def test_a_tool_granted_to_an_agent_that_lacks_it_is_rejected() -> None:
    message = _rejected(
        _policy({_TEAM_A: _group("TEAM-A", 100, subagents={_SERVICENOW: ["find_pipelines"]})})
    )
    assert (
        f"groups.{_TEAM_A}.subagents.{_SERVICENOW}.tools: 'find_pipelines' is not a tool of "
        f"{_SERVICENOW}"
    ) in message
    assert "`make access-editor` lists every agent's tools" in message


def test_an_orchestrator_tool_the_backend_lacks_is_rejected() -> None:
    # A subagent's tool is not the orchestrator's either.
    for name in ("read_url_tool", "find_pipelines"):
        message = _rejected(_policy({_TEAM_A: _group("TEAM-A", 100, [name])}))
        assert f"groups.{_TEAM_A}.orchestrator.tools: {name!r} is not a tool of orchestrator" in (
            message
        )


def test_a_subagent_the_backend_lacks_is_rejected() -> None:
    message = _rejected(_policy({_TEAM_A: _group("TEAM-A", 100, subagents={"adf": []})}))
    assert f"groups.{_TEAM_A}.subagents: 'adf' is not a subagent" in message
    assert f"Subagents: {', '.join(sorted(_SUBAGENTS))}." in message
    message = _rejected(_policy(global_policy={"subagents": {"adf": True}}))
    assert "global.subagents: 'adf' is not a subagent" in message


def test_a_blocked_tool_the_backend_lacks_is_rejected() -> None:
    message = _rejected(_policy(global_policy=_global(blocked=["lss"])))
    assert "global.blocked_tools: 'lss' is not a tool" in message
    # Any agent's tool can be blocked for everyone.
    _check(_policy(global_policy=_global(blocked=["run_sql", "read_url", "ls"])))


def test_every_problem_is_listed_at_once() -> None:
    message = _rejected(
        _policy(
            {_TEAM_A: _group("TEAM-A", 100, ["lss"], {"adf": []})},
            _global(blocked=["grepp"]),
        )
    )
    for problem in ("'grepp' is not a tool", "'lss' is not a tool", "'adf' is not a subagent"):
        assert problem in message, (problem, message)


def test_the_problems_come_one_by_one_for_the_editor() -> None:
    """``make access-editor`` shows each problem on its own; startup joins them."""

    policy = _policy(
        {_TEAM_A: _group("TEAM-A", 100, ["lss"], {"adf": []})},
        _global(blocked=["grepp"]),
    )
    assert policy_name_problems(policy, _catalog()) == [
        "global.blocked_tools: 'grepp' is not a tool",
        f"groups.{_TEAM_A}.orchestrator.tools: 'lss' is not a tool of orchestrator",
        f"groups.{_TEAM_A}.subagents: 'adf' is not a subagent",
    ]
    assert policy_name_problems(_policy(global_policy=_global()), _catalog()) == []


def test_subagents_this_deployment_does_not_register_can_be_granted() -> None:
    """Each environment's file may grant a subagent another environment leaves out."""

    _check(
        _policy(
            {
                _TEAM_A: _group(
                    "TEAM-A",
                    100,
                    subagents={_ADLS: ["check_file_arrival"], _DATABRICKS: ["run_sql"]},
                )
            }
        )
    )


def _shipped() -> Iterator[tuple[str, AccessPolicy]]:
    """The example, each environment's file where present (the public mirror has only
    the example), and the file the tests run with."""

    for name in ("access-control.example.json", "access-control.dev.json", "access-control.stage.json"):
        path = _REPO_ROOT / "config" / name
        if not path.exists():
            print(f"     (skipped: no config/{name})")
            continue
        yield f"config/{name}", load_access_policy(str(path))
    yield _TEST_FILE.name, load_access_policy(str(_TEST_FILE))


def test_the_shipped_files_load_and_name_only_what_the_backend_has() -> None:
    for name, policy in _shipped():
        _check(policy)
        assert set(policy.global_policy.subagents) == set(_SUBAGENTS), name
        assert policy.groups, name


def test_the_shipped_files_keep_the_shared_context_from_being_deleted() -> None:
    """The file tools write only to the shared context (/context/); delete stays
    blocked for everyone, so a file an agent wrote is never lost."""

    for name, policy in _shipped():
        blocked = set(policy.global_policy.blocked_tools)
        assert set(FILE_TOOLS) & blocked == {"delete"}, (name, sorted(set(FILE_TOOLS) & blocked))


def test_the_build_fails_on_a_name_the_backend_does_not_have() -> None:
    saved = agent_mod.get_access_policy
    agent_mod.get_access_policy = lambda: _policy(global_policy=_global(blocked=["lss"]))
    try:
        agent_mod._build_agent_sync(InMemorySaver())
    except AccessControlConfigError as exc:
        assert "global.blocked_tools: 'lss' is not a tool" in str(exc)
    else:
        raise AssertionError("the build accepted a name the backend does not have")
    finally:
        agent_mod.get_access_policy = saved


def _registered(
    policy: AccessPolicy, configured: list[dict], *, auth_missing: Iterable[str] = ()
) -> tuple[list[dict], list[str]]:
    """The subagents the build registers where ``configured`` are configured and the
    Databricks auth settings ``auth_missing`` are missing, and the warnings it logs."""

    saved = agent_mod.CONFIGURED_SUBAGENTS
    agent_mod.CONFIGURED_SUBAGENTS = configured
    try:
        with (
            patch.object(
                Settings, "databricks_auth_missing", new_callable=PropertyMock,
                return_value=list(auth_missing),
            ),
            _logged(logger=agent_mod.logger) as warnings,
        ):
            registered = agent_mod._registered_subagents(policy)
    finally:
        agent_mod.CONFIGURED_SUBAGENTS = saved
    return registered, warnings


def test_a_subagent_is_registered_where_it_is_configured_and_on() -> None:
    policy = _policy(
        {_TEAM_A: _group("TEAM-A", 100, subagents={_SERVICENOW: [], _ADF: []})},
        _global(off=[_ADF]),
    )
    registered, warnings = _registered(
        policy, [SERVICENOW_SUBAGENT, ADF_SUBAGENT, ADLS_SUBAGENT]
    )
    assert [spec["name"] for spec in registered] == [_SERVICENOW, _ADLS]
    assert warnings == [
        (
            f"Subagent {_DATABRICKS!r} is on in the access-control file but NOT registered: "
            "set a workspace in DATABRICKS_CONFIG to enable it. Its questions will fall "
            "through to the orchestrator's tools."
        ),
        f"Subagent {_ADLS!r} is registered but the access-control file grants it to no one.",
    ]


def test_the_databricks_warning_names_the_auth_settings_missing() -> None:
    """With a workspace in DATABRICKS_CONFIG, it is the missing OBO credentials that leave
    it out."""

    policy = _policy({_TEAM_A: _group("TEAM-A", 100, subagents={_DATABRICKS: []})}, _global())
    _, warnings = _registered(
        policy,
        [SERVICENOW_SUBAGENT],
        auth_missing=["ENTRA_TENANT_ID", "ENTRA_CLIENT_SECRET"],
    )
    assert (
        f"Subagent {_DATABRICKS!r} is on in the access-control file but NOT registered: "
        "set ENTRA_TENANT_ID, ENTRA_CLIENT_SECRET to enable it. Its questions will fall through to the orchestrator's "
        "tools."
    ) in warnings


def test_a_registered_subagent_enforces_the_grant_itself() -> None:
    """Its own AccessControlMiddleware, innermost but for the SharedContextMiddleware,
    which changes no tool; no tool blocked for everyone."""

    policy = _policy(
        {_TEAM_A: _group("TEAM-A", 100, subagents={_SERVICENOW: []})},
        _global(blocked=["ai_search_tool"]),
    )
    (servicenow,), _ = _registered(policy, [SERVICENOW_SUBAGENT])
    spec_tools = [tool.name for tool in SERVICENOW_SUBAGENT["tools"]]
    assert "ai_search_tool" in spec_tools  # the spec itself is left alone
    assert [tool.name for tool in servicenow["tools"]] == [
        name for name in spec_tools if name != "ai_search_tool"
    ]
    *spec_middleware, access, context, scope = servicenow["middleware"]
    assert isinstance(access, AccessControlMiddleware) and access.agent == _SERVICENOW
    assert isinstance(context, SharedContextMiddleware) and context.agent == _SERVICENOW
    assert isinstance(scope, HandoverScopeMiddleware) and scope.agent == _SERVICENOW
    assert spec_middleware == list(SERVICENOW_SUBAGENT.get("middleware", ()))


def test_a_caller_without_databricks_never_builds_its_client() -> None:
    """A group not granted databricks-agent never reaches the app's Databricks client,
    though the same delegation does for a caller granted it."""

    from databricks_test_support import databricks_session

    import v1.core.tools.databricks.sql.tools as sql_tools
    from v1.core.tools.databricks.sql.scope import DataScope
    from v1.core.config import Limits
    from v1.core.tools.databricks.workspace_mapping import Workspace

    def stop(host: str) -> object:
        raise RuntimeError("stop here")

    workspace = Workspace(alias="main", label="Databricks", host="https://ws",
                          sql_warehouse_id="wh", data_allowlist=None, scope=DataScope(),
                          jobs_enabled=True,
                          limits=Limits(sql_timeout_seconds=5, sql_max_rows_to_model=5))
    settings = SimpleNamespace()
    [run_sql] = [t for t in sql_tools.build_sql_tools(settings) if t.name == "run_sql"]
    user = {"identity": "user:a"}

    async def delegate(_request: _ToolCallRequest) -> str:
        # Stands in for the databricks-agent running its first tool.
        return await run_sql.ainvoke({"query": "SELECT 1"})

    roster = [SERVICENOW_SUBAGENT, DATABRICKS_SUBAGENT]
    policy = _policy(
        {
            _TEAM_A: _group("TEAM-A", 200, subagents={_SERVICENOW: []}),
            _TEAM_B: _group("TEAM-B", 100, subagents={_SERVICENOW: [], _DATABRICKS: ["run_sql"]}),
        }
    )

    with (
        databricks_session(user=user, build=stop) as seen,
        patch.object(sql_tools, "run_workspace", lambda: (workspace, False)),
    ):
        for group, reached in ((_TEAM_A, False), (_TEAM_B, True)):
            seen["hosts"].clear()
            with _caller(policy, group):
                out = asyncio.run(
                    AccessControlMiddleware(ORCHESTRATOR, task_subagents=roster).awrap_tool_call(
                        _delegation(_DATABRICKS, "call_30"), delegate
                    )
                )
            assert (seen["hosts"] == ["https://ws"]) is reached, (group, seen["hosts"])
            assert isinstance(out, ToolMessage) is not reached, (group, out)


# -- the real agent -------------------------------------------------------------


class _RecordingStandIn(_AzureStandIn):
    """The stand-in model, noting each call's tools as {name: description}."""

    offered: list[dict[str, str]] = Field(default_factory=list)

    def _note(self, messages: list, tools: list | None) -> None:
        first = messages[0] if messages else None
        if isinstance(first, SystemMessage) and first.content == SAFETY_CLASSIFIER_SYSTEM_PROMPT:
            return
        functions = [entry["function"] for entry in tools or ()]
        self.offered.append({fn["name"]: fn.get("description", "") for fn in functions})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._note(messages, kwargs.get("tools"))
        return super()._generate(messages, stop, run_manager, **kwargs)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self._note(messages, kwargs.get("tools"))
        return await super()._agenerate(messages, stop, run_manager, **kwargs)


def _recording_model(replies: list[AIMessage]) -> _RecordingStandIn:
    return _RecordingStandIn(
        azure_endpoint="https://dummy.openai.azure.com",
        azure_deployment="gpt-test",
        api_version="2024-10-21",
        api_key="dummy-key",
        disable_streaming=True,
        replies=replies,
    )


@contextmanager
def _agent(
    model: _RecordingStandIn, policy: AccessPolicy, configured: list[dict] | None = None
) -> Iterator[Any]:
    """The real agent where ``configured`` are configured (by default ServiceNow and ADF)."""

    # The model stays patched for the whole test: the safety classifier fetches
    # it on every turn.
    saved = (
        agent_mod.get_azure_chat_model,
        agent_mod.get_access_policy,
        agent_mod.CONFIGURED_SUBAGENTS,
        ac.get_access_policy,
    )
    agent_mod.get_azure_chat_model = lambda: model
    agent_mod.get_access_policy = lambda: policy
    agent_mod.CONFIGURED_SUBAGENTS = _ROSTER if configured is None else configured
    ac.get_access_policy = lambda: policy
    try:
        yield agent_mod._build_agent_sync(InMemorySaver())
    finally:
        (
            agent_mod.get_azure_chat_model,
            agent_mod.get_access_policy,
            agent_mod.CONFIGURED_SUBAGENTS,
            ac.get_access_policy,
        ) = saved


def _calls(*calls: tuple[str, dict, str]) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id} for name, args, call_id in calls],
    )


def _delegate(subagent_type: str, call_id: str) -> tuple[str, dict, str]:
    return (TASK_TOOL_NAME, {"description": "Do the work", "subagent_type": subagent_type}, call_id)


def _run_turn(graph: Any, groups: list[str]) -> list[Any]:
    config = {
        "configurable": {
            "thread_id": "access-control",
            "langgraph_auth_user": {"identity": "caller", "groups": groups},
        }
    }
    result = asyncio.run(graph.ainvoke(_user("Help me with my work."), config))
    return result["messages"]


def _split(offered: list[dict[str, str]]) -> tuple[list[dict], list[dict]]:
    """The model calls of the orchestrator (offered ``task``) and of subagents."""

    orchestrator = [tools for tools in offered if TASK_TOOL_NAME in tools]
    return orchestrator, [tools for tools in offered if TASK_TOOL_NAME not in tools]


def _results(messages: list[Any]) -> dict[str, str]:
    return {m.tool_call_id: m.content for m in messages if isinstance(m, ToolMessage)}


_E2E_POLICY = _policy(
    {
        _TEAM_A: _group(
            "TEAM-A",
            200,
            ["read_file", "write_file", "ls", "ai_search_tool", "read_url"],
            {
                _SERVICENOW: ["read_file", "servicenow_list_tickets", "servicenow_get_ticket_detail"],
                _ADF: ["read_file", "find_pipelines"],
            },
            search_index="index-a",
        ),
        _TEAM_B: _group(
            "TEAM-B",
            100,
            ["read_file", "ai_search_tool"],
            {_SERVICENOW: ["read_file", "servicenow_list_tickets"]},
            search_index="index-b",
        ),
    },
    _global(blocked=["ls", "grep"]),
)


def test_the_grant_holds_in_every_stack_of_the_real_agent() -> None:
    """TEAM-B: the orchestrator and the ServiceNow subagent are each offered exactly
    what TEAM-B is granted there, adf-agent is not listed, and the stray calls the
    model makes anyway, in either stack, are refused before they run."""

    model = _recording_model(
        [
            _calls(
                _delegate(_ADF, "call_adf"),
                ("ls", {"path": "/"}, "call_ls"),
                ("write_file", {"file_path": "/a.md", "content": "x"}, "call_write"),
                ("made_up", {}, "call_made_up"),
            ),
            _calls(_delegate(_SERVICENOW, "call_servicenow")),
            _calls(("servicenow_get_ticket_detail", {"number": "INC0000001"}, "call_detail")),
            AIMessage(content="ServiceNow report."),
            AIMessage(content="All done."),
        ]
    )
    with _agent(model, _E2E_POLICY) as graph, _logged() as warnings:
        messages = _run_turn(graph, [_TEAM_B])

    assert messages[-1].content == "All done."
    assert model.replies == []
    orchestrator, subagents = _split(model.offered)
    assert len(orchestrator) == 3 and len(subagents) == 2, model.offered
    for offered in orchestrator:
        assert set(offered) == {"read_file", "ai_search_tool", TASK_TOOL_NAME}, sorted(offered)
        assert offered[TASK_TOOL_NAME] == _task_tool([SERVICENOW_SUBAGENT]).description
    for offered in subagents:
        assert set(offered) == {"read_file", "servicenow_list_tickets"}, sorted(offered)

    results = _results(messages)
    assert results["call_adf"] == (
        "We cannot invoke subagent adf-agent because it does not exist, the only "
        f"allowed types are `{_SERVICENOW}`"
    )
    assert results["call_ls"] == "Error: ls is not a valid tool."
    assert results["call_write"] == "Error: write_file is not a valid tool."
    assert results["call_made_up"] == "Error: made_up is not a valid tool."
    assert results["call_servicenow"] == "ServiceNow report."
    refused = sorted(m.split(",")[0] for m in warnings if m.startswith("Refused"))
    assert refused == [
        "Refused a call to ls in orchestrator",
        f"Refused a call to servicenow_get_ticket_detail in {_SERVICENOW}",
        "Refused a call to write_file in orchestrator",
        "Refused task delegation to adf-agent",
    ], warnings


def test_a_caller_in_no_configured_group_is_offered_nothing_in_the_real_agent() -> None:
    for groups in ([], [_STRANGER]):
        model = _recording_model(
            [
                _calls(
                    _delegate(_SERVICENOW, "call_servicenow"),
                    ("read_file", {"file_path": "/a"}, "call_read"),
                ),
                AIMessage(content="Done."),
            ]
        )
        with _agent(model, _E2E_POLICY) as graph:
            messages = _run_turn(graph, groups)

        assert model.offered == [{}, {}], model.offered  # the orchestrator's two calls
        results = _results(messages)
        assert results["call_servicenow"] == "Error: task is not a valid tool.", groups
        assert results["call_read"] == "Error: read_file is not a valid tool.", groups


def test_a_caller_in_two_groups_gets_only_the_top_groups_grant_in_the_real_agent() -> None:
    model = _recording_model([AIMessage(content="Hello.")])
    with _agent(model, _E2E_POLICY) as graph:
        _run_turn(graph, [_TEAM_B, _TEAM_A])

    (offered,) = model.offered
    # TEAM-A's grant, less ls, which global blocks.
    assert set(offered) == {
        "read_file",
        "write_file",
        "ai_search_tool",
        "read_url",
        TASK_TOOL_NAME,
    }, sorted(offered)
    assert offered[TASK_TOOL_NAME] == _task_tool([SERVICENOW_SUBAGENT, ADF_SUBAGENT]).description


def test_a_subagent_global_turns_off_is_not_in_the_real_agent() -> None:
    policy = _policy(
        {_TEAM_A: _group("TEAM-A", 100, ["read_file"], {_SERVICENOW: [], _ADF: []})},
        _global(off=[_ADF]),
    )
    model = _recording_model([_calls(_delegate(_ADF, "call_adf")), AIMessage(content="Done.")])
    with _agent(model, policy) as graph:
        messages = _run_turn(graph, [_TEAM_A])

    for offered in model.offered:
        assert offered[TASK_TOOL_NAME] == _task_tool([SERVICENOW_SUBAGENT]).description
    assert _results(messages)["call_adf"] == (
        "We cannot invoke subagent adf-agent because it does not exist, the only "
        f"allowed types are `{_SERVICENOW}`"
    )


def test_the_agent_has_no_general_purpose_subagent() -> None:
    """Every delegation goes to a subagent this backend defines: deepagents' own
    is not listed, and a call to it runs nothing."""

    model = _recording_model([_calls(_delegate(_GP, "call_gp")), AIMessage(content="Done.")])
    with _agent(model, _E2E_POLICY) as graph:
        messages = _run_turn(graph, [_TEAM_A])

    assert len(model.offered) == 2, model.offered  # the orchestrator's two calls
    assert f"- {_GP}:" not in model.offered[0][TASK_TOOL_NAME]
    assert _results(messages)["call_gp"] == (
        f"We cannot invoke subagent {_GP} because it does not exist, the only "
        f"allowed types are `{_SERVICENOW}`, `{_ADF}`"
    )


def _built_tools(policy: AccessPolicy) -> dict[str, set[str]]:
    """Each stack's tools in the real agent, every subagent configured, before the
    grant is applied. TEAM-A hands work to every subagent once."""

    seen: dict[str, set[str]] = {}
    restricted = AccessControlMiddleware._restricted

    def recording(self: AccessControlMiddleware, request: Any) -> Any:
        seen.setdefault(self.agent, set()).update(ac._tool_name(t) for t in request.tools)
        return restricted(self, request)

    model = _recording_model(
        [
            _calls(*(_delegate(name, f"call_{name}") for name in _SUBAGENTS)),
            *(AIMessage(content="Report.") for _ in _SUBAGENTS),
            AIMessage(content="All done."),
        ]
    )
    AccessControlMiddleware._restricted = recording
    try:
        with _agent(model, policy, configured=list(ALL_SUBAGENTS)) as graph:
            messages = _run_turn(graph, [_TEAM_A])
    finally:
        AccessControlMiddleware._restricted = restricted
    assert messages[-1].content == "All done." and model.replies == [], messages[-1]
    return seen


def test_each_stack_is_built_with_exactly_the_tools_the_catalog_lists() -> None:
    """What the editor offers is what the agent has, and global's blocks are not built."""

    grant = {name: ["read_file"] for name in _SUBAGENTS}
    built = _built_tools(_policy({_TEAM_A: _group("TEAM-A", 100, ["read_file"], grant)}))
    catalog = _catalog()
    assert set(built) == set(catalog), sorted(built)
    for agent, tools in built.items():
        tools -= {TASK_TOOL_NAME}
        assert tools == catalog[agent], (agent, sorted(tools ^ catalog[agent]))

    blocked = ["read_url", "ai_search_tool", "run_sql"]
    built = _built_tools(
        _policy({_TEAM_A: _group("TEAM-A", 100, ["read_file"], grant)}, _global(blocked=blocked))
    )
    for agent, tools in built.items():
        assert not tools & set(blocked), (agent, sorted(tools & set(blocked)))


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
