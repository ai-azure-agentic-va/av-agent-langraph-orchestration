"""Everything the access-control file can grant: each agent, and each tool it can be given.

Startup checks the file against this (:func:`~v1.core.middlewares.access_control.check_policy_names`),
and ``make access-editor`` shows it. Every subagent is in it, registered in this
deployment or not, because one environment's file may grant a subagent another
leaves out.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from v1.core.middlewares.access_control import ORCHESTRATOR
from v1.core.subagents import ALL_SUBAGENTS
from v1.core.tools import ai_search_tool
from v1.core.tools.url_reader import read_url_tool

# deepagents' file tools, which the orchestrator and every subagent have. They work
# on the conversation's own files, not on any server or share. deepagents' shell
# tool, ``execute``, exists only with a sandbox backend, which this agent does not use.
FILE_TOOLS: Mapping[str, str] = MappingProxyType(
    {
        "ls": "List the conversation's files: the skills, the shared context in "
        "/context/, and saved history and tool results.",
        "read_file": "Read one of the conversation's files. Without it the agent cannot "
        "open the skills, the shared context, the earlier part of a long conversation, or "
        "a large tool result saved to a file.",
        "write_file": "Write a file in /context/, the files the agents of a "
        "conversation share; a write anywhere else is refused.",
        "edit_file": "Change a file in /context/; a change anywhere else is refused.",
        "delete": "Delete a file in /context/, which would then be lost; a "
        "delete anywhere else is refused.",
        "glob": "Find the conversation's files by name pattern.",
        "grep": "Search the text of the conversation's files.",
    }
)

# The orchestrator's own tools, besides the file tools and ``task``. The agent
# registers exactly these, so a new orchestrator tool is added here.
ORCHESTRATOR_TOOLS = (ai_search_tool, read_url_tool)

_DESCRIPTIONS = {
    ORCHESTRATOR: "The assistant the user talks to. It answers from the knowledge base "
    "and hands work to the subagents the caller has.",
    "servicenow-ticket-agent": "ServiceNow: incidents, knowledge articles and change requests.",
    "adf-agent": "Azure Data Factory: pipelines, runs, failures, runtimes and triggers, "
    "including trigger changes and reruns.",
    "adls-agent": "Azure Data Lake Storage: whether expected files have landed.",
    "databricks-agent": "Databricks: tables, read-only SQL and job runs.",
}


@dataclass(frozen=True)
class AgentCatalog:
    """One agent: what it is, and every tool it can be given (name -> what it does)."""

    description: str
    tools: Mapping[str, str]


def _summary(text: str) -> str:
    """The first sentence of a tool's or subagent's description."""

    paragraph = " ".join(re.split(r"\n\s*\n", text.strip(), maxsplit=1)[0].split())
    sentence = re.match(r"(.+?[.!?])(?:\s|$)", paragraph)
    return sentence.group(1) if sentence else paragraph


def _agent(description: str, tools: Iterable[Any]) -> AgentCatalog:
    return AgentCatalog(
        description,
        MappingProxyType(
            {**FILE_TOOLS, **{tool.name: _summary(tool.description) for tool in tools}}
        ),
    )


def access_catalog() -> dict[str, AgentCatalog]:
    """Every agent, the orchestrator first, with every tool it can be given.

    ``task`` is not among the orchestrator's: it is never granted by name, the
    orchestrator has it while the caller has a subagent.
    """

    catalog = {ORCHESTRATOR: _agent(_DESCRIPTIONS[ORCHESTRATOR], ORCHESTRATOR_TOOLS)}
    for spec in ALL_SUBAGENTS:
        name = spec["name"]
        catalog[name] = _agent(
            _DESCRIPTIONS.get(name) or _summary(spec["description"]), spec.get("tools", ())
        )
    return catalog


__all__ = ["FILE_TOOLS", "ORCHESTRATOR_TOOLS", "AgentCatalog", "access_catalog"]
