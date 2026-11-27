"""Group access control: one policy file per environment, enforced in every agent.

``ACCESS_CONTROL_CONFIG_PATH`` points at a JSON file (schema version 2, see
``config/access-control.example.json``). Each environment has its own file,
``config/access-control.<env>.json``, and ``make access-editor`` edits them. The
file holds group policy only: credentials, endpoints and resource coordinates
stay in the environment and Key Vault::

    {
      "version": 2,
      "global": {
        "subagents": {"servicenow-ticket-agent": true, "adf-agent": false},
        "blocked_tools": ["ls", "grep"]
      },
      "groups": {
        "<entra-group-object-id>": {
          "alias": "A",
          "display_name": "TEAM-A",
          "priority": 200,
          "search_index": "team-a-index",
          "starter_prompts": [{"label": "...", "message": "..."}],
          "orchestrator": {"tools": ["read_file", "ai_search_tool"]},
          "subagents": {
            "servicenow-ticket-agent": {"tools": ["read_file", "servicenow_list_tickets"]}
          }
        }
      }
    }

Nothing is given unless the file grants it:

- ``global.subagents`` turns each subagent on or off for the whole deployment;
  one the file does not list is off. One that is on runs only where its
  resource is configured (``ADF_FACTORY_MAPPING`` and the like).
- ``global.blocked_tools`` takes a tool away from every caller, in every agent.
  A blocked tool the backend registers itself (``read_url``, a subagent's
  tools) is not registered at all.
- A group grants, per agent, exactly the tools its members get there: the
  orchestrator's (``orchestrator``) and, for each subagent it lists, that
  subagent's. ``task``, the orchestrator's tool for handing work to a
  subagent, is never listed: the orchestrator has it while the caller has a
  subagent.
- A caller in no configured group gets nothing: no tools, subagents, search
  index or starter prompts. The frontend lets only the groups' members sign in,
  so such a caller reached the backend some other way, or their groups could not
  be read.

A caller in several configured groups gets the grant of the one with the
highest ``priority``, whole, and nothing from the others: not their tools,
subagents, search index or starter prompts. Priorities are unique, so there is
never a tie.

Groups are keyed by Entra object id, which is what the token and Microsoft
Graph return. ``display_name`` labels the group: the user-context block shows
it. ``alias``, optional, is a short name to know the group by (``INT``): the
editor and the startup log show it instead of the id. The auth-off dev mode
accepts either in ``x-dev-groups``. Who may sign in is the frontend's decision,
not this file's.

:class:`AccessControlMiddleware` is the one place tool and subagent grants are
enforced; ``v1.core.agent`` gives the orchestrator and each subagent their own.
Three readers outside the agent's tool calls read the file as well: auth keeps
only the groups it configures (:meth:`AccessPolicy.export_groups`), and
``/starter-prompts`` and ``ai_search_tool`` ask :func:`caller_access` for a
caller's prompts and index. A missing or invalid file, or a name the backend
does not have (:func:`check_policy_names`), fails startup: running without the
file would lift every restriction in it.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal

from deepagents.middleware.subagents import (
    _describe_subagent_for_tool,
    _is_forked_compiled_subagent,
    _is_forked_subagent,
)
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import ToolMessage
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from v1.core.config import get_settings
from v1.utils.group_routing import groups_from_config

logger = logging.getLogger(__name__)

# deepagents exposes all subagents through a single tool named "task".
TASK_TOOL_NAME = "task"
# The agent a grant's ``orchestrator`` section is for; every other agent is a subagent.
ORCHESTRATOR = "orchestrator"
# ai_search_tool's name (the tool module imports this one, so it is not imported here).
SEARCH_TOOL_NAME = "ai_search_tool"

_OBJECT_ID_RE = re.compile(
    r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z", re.IGNORECASE
)

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# A group's alias: short, so it reads well as a column head and in a log line.
Alias = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


def _listed_once(names: tuple[str, ...]) -> tuple[str, ...]:
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ValueError(f"lists {', '.join(map(repr, repeated))} more than once")
    return names


Names = Annotated[tuple[Name, ...], AfterValidator(_listed_once)]


def is_object_id(value: str) -> bool:
    """Whether ``value`` has the shape of an Entra object id (a GUID)."""

    return bool(_OBJECT_ID_RE.match(value.strip()))


class AccessControlConfigError(RuntimeError):
    """The access-control file cannot be read or is invalid."""


# -- the file ------------------------------------------------------------------


class StarterPrompt(BaseModel):
    """One starter prompt: the button ``label`` and the ``message`` it sends."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: Name
    message: Name


class ToolGrant(BaseModel):
    """The tools one agent gets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tools: Names = ()


class Grant(BaseModel):
    """What a caller gets: a search index, starter prompts, and per agent its tools.

    ``subagents`` names each subagent the caller may hand work to, with the
    tools it gets there; a subagent not named is not theirs.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # None: no index, so ai_search_tool cannot be granted.
    search_index: Name | None = None
    starter_prompts: tuple[StarterPrompt, ...] = ()
    orchestrator: ToolGrant = Field(default_factory=ToolGrant)
    subagents: dict[Name, ToolGrant] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _consistent(self) -> Grant:
        if TASK_TOOL_NAME in self.orchestrator.tools:
            raise ValueError(
                f"orchestrator.tools lists {TASK_TOOL_NAME!r}: it is never granted by name, "
                "the orchestrator has it while the caller has a subagent"
            )
        if ORCHESTRATOR in self.subagents:
            raise ValueError(f"subagents lists {ORCHESTRATOR!r}, which is not a subagent")
        if self.search_index is None and any(
            SEARCH_TOOL_NAME in grant.tools for grant in self.tool_grants().values()
        ):
            raise ValueError(
                f"grants {SEARCH_TOOL_NAME} but sets no search_index: name the index it searches"
            )
        return self

    def tool_grants(self) -> dict[str, ToolGrant]:
        """Each agent this grant names (the orchestrator first) with its tools."""

        return {ORCHESTRATOR: self.orchestrator, **self.subagents}


class GroupPolicy(Grant):
    """What members of one Entra group get."""

    # A short name to know the group by; the editor and the logs show it.
    alias: Alias | None = None
    display_name: Name
    # Decides between the configured groups a caller is in: the highest wins, whole.
    priority: int


# What a caller in no configured group gets.
_NOTHING = Grant()


class GlobalPolicy(BaseModel):
    """What holds for every caller."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Each subagent, on or off. One not listed is off.
    subagents: dict[Name, bool] = Field(default_factory=dict)
    # Taken from every caller in every agent, whatever their grant.
    blocked_tools: Names = ()


@dataclass(frozen=True)
class CallerAccess:
    """What one caller gets: their top group's grant, or nothing."""

    # Configured groups the caller is in, highest priority first. The first one's
    # grant is the caller's; with none, they get nothing.
    groups: tuple[str, ...]
    search_index: str | None
    starter_prompts: tuple[StarterPrompt, ...]
    # Subagents the caller may hand work to: granted to them, and on in ``global``.
    subagents: frozenset[str]
    # The tools the caller gets in each agent: ORCHESTRATOR and each of ``subagents``.
    tools: Mapping[str, frozenset[str]]

    @property
    def decided_by(self) -> str | None:
        """The group whose grant this is; None for a caller in none, who gets nothing."""

        return self.groups[0] if self.groups else None

    def tools_for(self, agent: str) -> frozenset[str]:
        """The tools the caller gets in ``agent``; none in an agent they lack."""

        return self.tools.get(agent, frozenset())


class AccessPolicy(BaseModel):
    """The access-control file."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    version: Literal[2]
    global_policy: GlobalPolicy = Field(default_factory=GlobalPolicy, alias="global")
    groups: dict[str, GroupPolicy] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _nothing_retired(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        if data.get("version") == 1:
            raise ValueError(
                "version 1 is no longer read: version 2 grants each group its subagents and "
                "tools instead of blocking them (config/access-control.example.json shows it)"
            )
        if "fallback" in data:
            raise ValueError(
                "fallback is no longer read: a caller in none of the groups gets nothing, "
                "as the frontend lets only the groups' members sign in. Remove it"
            )
        return data

    @field_validator("groups", mode="before")
    @classmethod
    def _keys_are_object_ids(cls, groups: Any) -> Any:
        if not isinstance(groups, Mapping):
            return groups  # the type check reports it
        keyed: dict[str, Any] = {}
        for key, group in groups.items():
            if not is_object_id(str(key)):
                raise ValueError(f"group key {key!r} is not an Entra group object id")
            canonical = str(key).strip().lower()
            if canonical in keyed:
                raise ValueError(f"group {canonical} is listed more than once")
            keyed[canonical] = group
        return keyed

    @model_validator(mode="after")
    def _unambiguous(self) -> AccessPolicy:
        # Each display name and alias names one group: either finds it in x-dev-groups.
        names: dict[str, str] = {}
        priorities: dict[int, str] = {}
        for key, group in self.groups.items():
            for field, name in (("display_name", group.display_name), ("alias", group.alias)):
                if name is None:
                    continue
                if is_object_id(name):
                    raise ValueError(f"groups.{key}.{field} {name!r} is an object id")
                other = names.setdefault(name.casefold(), key)
                if other != key:
                    raise ValueError(f"{field} {name!r} is used by groups {other} and {key}")
            if group.priority in priorities:
                raise ValueError(
                    f"groups {priorities[group.priority]} and {key} share priority "
                    f"{group.priority}: give each group its own, so a caller in both gets "
                    "one group's grant"
                )
            priorities[group.priority] = key
        return self

    @property
    def subagents_on(self) -> frozenset[str]:
        """The subagents ``global`` turns on."""

        return frozenset(name for name, on in self.global_policy.subagents.items() if on)

    def label(self, key: str) -> str:
        """How group ``key`` is named in the logs: its alias, or else its display name."""

        group = self.groups[key]
        return group.alias or group.display_name

    def grants(self) -> dict[str, Grant]:
        """Every grant the file holds, by where it is: ``groups.<id>``."""

        return {f"groups.{key}": group for key, group in self.groups.items()}

    def resolve(self, groups: Iterable[str]) -> CallerAccess:
        """What a caller in ``groups`` gets. Entries that are not configured ids are ignored."""

        matched = sorted(
            {key for group in groups if (key := group.strip().lower()) in self.groups},
            key=lambda key: -self.groups[key].priority,
        )
        grant = self.groups[matched[0]] if matched else _NOTHING
        blocked = frozenset(self.global_policy.blocked_tools)
        subagents = frozenset(name for name in grant.subagents if name in self.subagents_on)
        tools = {ORCHESTRATOR: frozenset(grant.orchestrator.tools) - blocked}
        for name in subagents:
            tools[name] = frozenset(grant.subagents[name].tools) - blocked
        return CallerAccess(
            groups=tuple(matched),
            search_index=grant.search_index,
            starter_prompts=grant.starter_prompts,
            subagents=subagents,
            tools=MappingProxyType(tools),
        )

    def export_groups(
        self, group_ids: Iterable[str], names: Mapping[str, str | None] | None = None
    ) -> tuple[str, ...]:
        """The groups auth keeps on the principal: configured ids, each with a name.

        The principal is persisted with every run and returned by the platform's
        read APIs, so the caller's other directory groups must not ride along.
        The name, which the user-context block shows, is Graph's (``names``, by
        id) or else the file's ``display_name``. A GUID-shaped name is dropped:
        downstream it would read as the id of whichever group it imitates.
        """

        names = {key.strip().lower(): name for key, name in (names or {}).items()}
        keep: set[str] = set()
        for group_id in group_ids:
            key = group_id.strip().lower()
            if key not in self.groups:
                continue
            keep.add(key)
            name = (names.get(key) or "").strip()
            if not name or is_object_id(name):
                name = self.groups[key].display_name
            keep.add(name)
        return tuple(sorted(keep))

    def dev_groups(self, values: Iterable[str]) -> tuple[str, ...]:
        """:meth:`export_groups` for the auth-off dev mode, which also takes a display
        name or an alias."""

        by_name = {
            name.casefold(): key
            for key, group in self.groups.items()
            for name in (group.display_name, group.alias)
            if name is not None
        }
        return self.export_groups(by_name.get(value.strip().casefold(), value) for value in values)


def load_access_policy(path: str | None = None) -> AccessPolicy:
    """Read the file at ``path``, by default ``ACCESS_CONTROL_CONFIG_PATH``.

    Raises :class:`AccessControlConfigError` when the path is unset or the file
    cannot be read or is invalid.
    """

    if path is None:
        path = get_settings().access_control_config_path or ""
    path = path.strip()
    if not path:
        raise AccessControlConfigError(
            "ACCESS_CONTROL_CONFIG_PATH is not set. Point it at the access-control file "
            "(config/access-control.example.json shows the format)."
        )
    try:
        policy = AccessPolicy.model_validate_json(Path(path).expanduser().read_bytes())
    except (OSError, ValueError) as exc:  # pydantic's ValidationError is a ValueError
        raise AccessControlConfigError(
            f"Cannot load the access-control file ACCESS_CONTROL_CONFIG_PATH={path}: {exc}"
        ) from exc
    ranked = sorted(policy.groups, key=lambda key: -policy.groups[key].priority)
    logger.info(
        "Access-control policy from %s: groups, highest priority first: %s; subagents on: "
        "%s; blocked for everyone: %s; a caller in none of the groups gets nothing",
        path,
        ", ".join(f"{policy.label(key)} ({key})" for key in ranked) or "none",
        sorted(policy.subagents_on),
        list(policy.global_policy.blocked_tools),
    )
    return policy


@lru_cache
def get_access_policy() -> AccessPolicy:
    """The process-wide policy, loaded once (a failed load is retried, not cached)."""

    return load_access_policy()


def caller_access(groups: Iterable[str] | None = None) -> CallerAccess:
    """What the policy gives the caller in ``groups``, by default this run's caller.

    Outside a run, or with no configured group, that is nothing.
    """

    return get_access_policy().resolve(groups_from_config() if groups is None else groups)


def policy_name_problems(policy: AccessPolicy, catalog: Mapping[str, Iterable[str]]) -> list[str]:
    """Each agent or tool ``policy`` names that this backend does not have.

    ``catalog`` maps each agent (:data:`ORCHESTRATOR` and every subagent,
    whether or not this deployment registers it) to every tool it can be given.
    """

    known = {agent: frozenset(tools) for agent, tools in catalog.items()}
    subagents = known.keys() - {ORCHESTRATOR}
    every_tool = frozenset().union(*known.values())
    problems = [
        f"global.subagents: {name!r} is not a subagent"
        for name in policy.global_policy.subagents
        if name not in subagents
    ]
    problems += [
        f"global.blocked_tools: {name!r} is not a tool"
        for name in policy.global_policy.blocked_tools
        if name not in every_tool
    ]
    for place, grant in policy.grants().items():
        for agent, tools in grant.tool_grants().items():
            section = ORCHESTRATOR if agent == ORCHESTRATOR else f"subagents.{agent}"
            if agent not in known:
                problems.append(f"{place}.subagents: {agent!r} is not a subagent")
                continue
            problems += [
                f"{place}.{section}.tools: {name!r} is not a tool of {agent}"
                for name in tools.tools
                if name not in known[agent]
            ]
    return problems


def check_policy_names(policy: AccessPolicy, catalog: Mapping[str, Iterable[str]]) -> None:
    """Fail when ``policy`` names an agent or a tool this backend does not have.

    ``catalog`` is as for :func:`policy_name_problems`. A misspelt grant would give
    nothing and a misspelt block would leave the tool open, so both fail startup.
    """

    catalog = {agent: frozenset(tools) for agent, tools in catalog.items()}
    problems = policy_name_problems(policy, catalog)
    if problems:
        subagents = sorted(catalog.keys() - {ORCHESTRATOR})
        raise AccessControlConfigError(
            f"The access-control file names what this backend does not have "
            f"({'; '.join(problems)}). Subagents: {', '.join(subagents)}. "
            "`make access-editor` lists every agent's tools."
        )


# -- the middleware ------------------------------------------------------------


def _tool_name(tool: Any) -> str | None:
    if isinstance(tool, Mapping):
        function = tool.get("function")
        if isinstance(function, Mapping):
            return function.get("name")
        return tool.get("name")
    return getattr(tool, "name", None)


def _without_line(text: str, line: str) -> str | None:
    """``text`` with ``line`` removed where it stands as whole lines; None if absent."""

    if f"\n{line}\n" in text:
        return text.replace(f"\n{line}\n", "\n", 1)
    if text.endswith(f"\n{line}"):
        return text[: -(len(line) + 1)]
    if text.startswith(f"{line}\n"):
        return text[len(line) + 1 :]
    return None


def _is_forked(spec: Mapping[str, Any]) -> bool:
    return _is_forked_subagent(spec) or _is_forked_compiled_subagent(spec)  # type: ignore[arg-type]


def _error(tool_call: Mapping[str, Any], content: str) -> ToolMessage:
    return ToolMessage(
        content=content,
        tool_call_id=tool_call.get("id") or "",
        name=tool_call.get("name"),
        status="error",
    )


class AccessControlMiddleware(AgentMiddleware):
    """Offer, and run, only what the policy grants this caller in this agent.

    One instance serves one agent: ``agent`` is :data:`ORCHESTRATOR` or a
    subagent's name, fixed when the graph is built. (Nothing on the run config
    names the agent reliably: a client can set the run's metadata.) The
    compiled agent is one graph for every caller, so this runs on each model
    call and each tool call, from the caller's groups on the run config:

    1. What the model sees. A tool the caller is not granted in this agent is
       removed from the tools it is offered. In the orchestrator, subagents are
       all reached through deepagents' one ``task`` tool, which lists them one
       line each: a subagent the caller lacks has its line cut, and ``task``
       goes when the caller has none of them.
    2. What runs. A call to a tool the caller is not granted here, or a
       ``task`` call to a subagent they lack, gets the error a tool or subagent
       that does not exist gets, as does a name the agent does not have (the
       stock errors list every registered name).

    Nothing is said to the model or the user about what is missing, and every
    grant comes from the file, so granting or taking away a tool or subagent,
    including one added later, is a configuration change. An agent the file
    does not name gets no tools at all. deepagents' ``ls`` and ``grep`` are
    tools of their own, not shell commands (its one shell tool, ``execute``,
    exists only with a sandbox backend, which this agent does not use).
    ``read_file`` also opens the skills, the history summarization offloads
    and large tool results saved to files: without it those are gone too.

    ``v1.core.agent`` puts the orchestrator's instance last in its middleware,
    and each subagent's last in that subagent's, but for the SharedContextMiddleware
    and HandoverScopeMiddleware inside it, which change no tool. So each is the last to change the model's
    tools and the last wrapper before a tool runs. A compiled subagent builds its
    own stack and has to add it there.

    ``task_subagents`` are the subagents behind the ``task`` tool, in the order
    deepagents lists them; deepagents' own helper rebuilds each one's line, so
    a line can be cut out exactly. Only the orchestrator's instance uses them.
    """

    def __init__(self, agent: str, *, task_subagents: Iterable[Mapping[str, Any]] = ()) -> None:
        super().__init__()
        self.agent = agent
        self._listing = {
            spec["name"]: _describe_subagent_for_tool(
                spec["name"], spec["description"], forked=_is_forked(spec)
            )
            for spec in task_subagents
        }

    def _delegates(self, name: str | None) -> bool:
        return self.agent == ORCHESTRATOR and name == TASK_TOOL_NAME

    def _allowed_subagents(self, access: CallerAccess) -> list[str]:
        return [name for name in self._listing if name in access.subagents]

    def _task_tool(self, tool: Any, allowed: list[str]) -> Any | None:
        """``task`` listing only the ``allowed`` subagents; None to hide it."""

        if not allowed:
            if not self._listing:
                logger.error("The task tool is offered without its subagent list, so it is hidden.")
            return None
        hidden = [name for name in self._listing if name not in allowed]
        if not hidden:
            return tool
        description = getattr(tool, "description", None)
        for name in hidden:
            trimmed = None
            if isinstance(description, str):
                trimmed = _without_line(description, self._listing[name])
            if trimmed is None:
                logger.error(
                    "The task tool's description does not list subagent %s the way "
                    "deepagents renders it, so task is hidden from a caller who lacks it "
                    "rather than shown with it.",
                    name,
                )
                return None
            description = trimmed
        return tool.model_copy(update={"description": description})

    def _restricted(self, request: ModelRequest) -> ModelRequest:
        access = caller_access()
        granted = access.tools_for(self.agent)
        tools = []
        for tool in request.tools:
            name = _tool_name(tool)
            if self._delegates(name):
                tool = self._task_tool(tool, self._allowed_subagents(access))
                if tool is None:
                    continue
            elif name not in granted:
                continue
            tools.append(tool)
        return request.override(tools=tools)

    def _refusal(self, request: Any) -> ToolMessage | None:
        """The error for a call this caller may not make here, or None to let it run."""

        access = caller_access()
        call = request.tool_call
        name = call.get("name")
        if self._delegates(name):
            allowed = self._allowed_subagents(access)
            if request.tool is None or not allowed:
                return _error(call, f"Error: {name} is not a valid tool.")
            subagent_type = (call.get("args") or {}).get("subagent_type")
            if subagent_type in allowed:
                return None
            if subagent_type in self._listing:
                logger.warning(
                    "Refused task delegation to %s, which the access-control policy does "
                    "not grant this caller.",
                    subagent_type,
                )
            # deepagents' wording for a subagent that does not exist, listing only these.
            allowed_types = ", ".join(f"`{subagent}`" for subagent in allowed)
            return _error(
                call,
                f"We cannot invoke subagent {subagent_type} because it does not exist, the "
                f"only allowed types are {allowed_types}",
            )
        if request.tool is not None and name in access.tools_for(self.agent):
            return None
        if request.tool is not None:
            logger.warning(
                "Refused a call to %s in %s, which the access-control policy does not grant "
                "this caller.",
                name,
                self.agent,
            )
        return _error(call, f"Error: {name} is not a valid tool.")

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        return handler(self._restricted(request))

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        return await handler(self._restricted(request))

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        refusal = self._refusal(request)
        return refusal if refusal is not None else handler(request)

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        refusal = self._refusal(request)
        return refusal if refusal is not None else await handler(request)


__all__ = [
    "ORCHESTRATOR",
    "SEARCH_TOOL_NAME",
    "TASK_TOOL_NAME",
    "AccessControlConfigError",
    "AccessControlMiddleware",
    "AccessPolicy",
    "CallerAccess",
    "GlobalPolicy",
    "Grant",
    "GroupPolicy",
    "StarterPrompt",
    "ToolGrant",
    "caller_access",
    "check_policy_names",
    "get_access_policy",
    "load_access_policy",
]
