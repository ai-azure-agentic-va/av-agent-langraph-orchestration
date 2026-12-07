"""An overview of a complex turn, for the UI's View details panel.

A turn that used two or more agents, made three or more tool calls or ended on a
long answer gets an overview: a system map of the path the turn took through the
things it looked at (an incident, its pipeline run, the failed activity, the job
run, the notebook), the system and agent of each, and where it broke, above the
full answer.

It never holds up the answer. When the run's answer is in (``after_agent``), this
hook saves a pending entry in the store, under ``("overview", thread_id)`` keyed by
the answer's message id and tagged with the caller's identity, marks the answer
``additional_kwargs["overview"] = True`` and starts the overview call as a
background task: the run ends without waiting for it. The task saves the overview,
or that it failed, over the pending entry. The UI reads it through
``GET /overviews/{thread_id}/{message_id}`` (``v1.api.routes.overviews``), which
returns it to its owner only, and it is deleted with its thread
(``v1.api.thread_context``).

What the model may get wrong is checked here: a link the turn does not have is
dropped, an agent that did not run is not named, a stop naming a record (INC123, a
run id) the turn does not have goes, and only a failed stop keeps a detail. TURN_OVERVIEW_DEPLOYMENT blank
turns it off.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
from collections.abc import Coroutine, Mapping
from typing import Any

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.config import get_config
from langgraph.store.base import BaseStore
from langsmith import traceable
from pydantic import BaseModel, Field

from v1.core.middlewares.answer_summary import (
    _FOLLOW_UP_HEADING,
    _MIN_ANSWER_CHARS,
    _RECORD_ID,
    _links,
)
from v1.core.middlewares.azure_links import _trimmed
from v1.core.middlewares.safety import _content_to_text, _last_user_text

logger = logging.getLogger(__name__)

OVERVIEW_NAMESPACE = "overview"

PROMPT = (
    "You draw the path of one turn of IVY, an IT operations assistant, as a system map an "
    "engineer reads at a glance: two to six stops, the things the turn worked through in "
    "the order the work connected them (an incident, its pipeline run, the failed activity, "
    "the Databricks job run, the notebook; or a question, the runbook found). Each stop is "
    "the thing's name, what kind of thing it is, the system it lives in and where, the agent "
    "that handled it, and one short fact. A run is one stop, named after its pipeline or "
    "job, never a second stop beside the pipeline or job itself. A Databricks run that Data "
    "Factory started has no job name of its own: it is one stop, named after its notebook "
    "(the last part of the notebook's path), or after the activity that started it when the "
    "turn does not name the notebook; never a second stop for the notebook, and never named "
    "by its generated name (ADF_ then the factory, pipeline, activity and an ID), its job ID "
    "or its run ID. An ID or a whole path is never a name when the thing has one. Stops are "
    "things the turn found, never the searches or "
    "lookups it made: when a lookup finds nothing, the path ends at the last thing found, "
    "and nothing is marked failed for it. Mark failed only the stop where an error or "
    "failure actually happened, and give only that stop a detail: the error as the turn "
    "states it. A step in one system that starts work in another is two stops, one in "
    "each, even when both carry the same name (the ADF activity, then the Databricks run it "
    "started).\n"
    "For example, ADF run 5b0012a8-1c2d-4e5f-9a0b-123456789abc of pipeline pl_orders in "
    "factory adf-sales failing in activity CopyRaw is two stops: {label: pl_orders, type: "
    "Pipeline run, system: Data Factory, place: adf-sales, note: 02:10-02:31 UTC, url: the "
    "run's link}, then {label: CopyRaw, type: Activity, system: Data Factory, place: "
    "adf-sales, note: failed 2 of 2, failed: true, detail: the error}. Had CopyRaw been a "
    "Databricks notebook activity whose run 7741 ran notebook /Shared/etl/02_load_txn, a "
    "third stop follows: {label: 02_load_txn, type: Notebook run, system: Databricks, place: "
    "the workspace, note: run 7741}.\n"
    "Use only what the turn says. Copy names, IDs and links exactly and whole; give a url "
    "only when that link appears in the turn, else leave it empty. Name agents by the ids "
    "listed under Agents. Plain text only: no Markdown, no citation markers such as [3]."
)

# -- what the model returns ------------------------------------------------------------


class Node(BaseModel):
    label: str = Field(
        description="The thing's own name, copied whole as the turn writes it: a "
        "pipeline, activity, job, notebook or table name; a run by its pipeline's or job's "
        "name, a Databricks run Data Factory started by its notebook's; an ID only when it "
        "has no name; the last part of a path."
    )
    type: str = Field(description="What kind of thing it is, one or two words ('Pipeline run').")
    system: str = Field(
        description="The system it lives in: Data Factory, Databricks, ServiceNow, Data "
        "Lake or Knowledge base, else the system's own name."
    )
    place: str = Field(
        description="The factory, workspace, account or instance it lives in, as the turn "
        "names it; empty when the turn does not say."
    )
    agent: str = Field(description="Who handled it: one of the ids listed under Agents.")
    note: str = Field(
        description="One short fact about it from the turn, at most five words ('02:00-02:31 "
        "UTC', 'failed 3 of 3', 'terminated'); empty when there is none."
    )
    detail: str = Field(
        description="On the failed stop, the error as the turn states it, at most 20 "
        "words; empty on every other stop."
    )
    url: str = Field(
        description="This thing's own link if the turn gives one, else empty; never "
        "another stop's."
    )
    failed: bool = Field(
        description="True only on the stop where an error or failure actually happened."
    )


class TurnOverview(BaseModel):
    nodes: list[Node]


# -- which turns get one ---------------------------------------------------------------

# Bookkeeping, not work: the formatting skill read on every answer, the todo list and
# the shared-context files. They do not make a turn complex.
_BOOKKEEPING = frozenset({"write_todos", "ls", "read_file", "write_file", "edit_file", "glob", "grep"})
_MIN_AGENTS = 2
_MIN_STEPS = 3

_MAX_QUESTION_CHARS = 2000
_MAX_ASKED_CHARS = 600
_MAX_RESULT_CHARS = 2500
_MAX_ANSWER_CHARS = 10000
_MAX_DIGEST_CHARS = 30000
_TIMEOUT_SECONDS = 40.0

_MIN_NODES = 2
_MAX_NODES = 6
_MAX_TEXT_CHARS = 300

_ORCHESTRATOR = "orchestrator"
# The agent whose lookups reach each system, by the system name the overview gives a stop.
# The model credits a stop to whichever agent's text it read it in, so this sets it.
_SYSTEM_AGENTS = {
    "servicenow": "servicenow-ticket-agent",
    "data factory": "adf-agent",
    "databricks": "databricks-agent",
    "data lake": "adls-agent",
}


def _this_turn(messages: list[Any]) -> list[Any]:
    """The messages after the last person's message: this run's work."""

    for index in range(len(messages) - 1, -1, -1):
        if isinstance(messages[index], HumanMessage):
            return messages[index + 1 :]
    return messages


def _steps(turn: list[Any]) -> list[dict[str, str]]:
    """Each work tool call of the turn: who made it, what was asked, what came back."""

    results = {
        message.tool_call_id: _content_to_text(message.content)
        for message in turn
        if isinstance(message, ToolMessage)
    }
    steps: list[dict[str, str]] = []
    for message in turn:
        if not isinstance(message, AIMessage):
            continue
        for call in message.tool_calls:
            name = call.get("name") or ""
            if name in _BOOKKEEPING:
                continue
            args = call.get("args") or {}
            if name == "task":
                agent = str(args.get("subagent_type") or "subagent")
                asked = str(args.get("description") or "")
            else:
                agent = _ORCHESTRATOR
                asked = f"{name} {json.dumps(args, ensure_ascii=False, default=str)}"
            steps.append({"agent": agent, "asked": asked, "result": results.get(call.get("id"), "")})
    return steps


def _complex(steps: list[dict[str, str]], answer: str) -> bool:
    agents = {step["agent"] for step in steps}
    return len(agents) >= _MIN_AGENTS or len(steps) >= _MIN_STEPS or len(answer) >= _MIN_ANSWER_CHARS


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + " …(cut)"


def _digest(question: str, steps: list[dict[str, str]], answer: str) -> str:
    agents = [_ORCHESTRATOR, *dict.fromkeys(s["agent"] for s in steps if s["agent"] != _ORCHESTRATOR)]
    lines = [f"Question:\n{_clip(question, _MAX_QUESTION_CHARS)}", f"Agents: {', '.join(agents)}"]
    if steps:
        lines.append("Steps:")
        for number, step in enumerate(steps, 1):
            lines.append(
                f"{number}. {step['agent']} was asked: {_clip(step['asked'], _MAX_ASKED_CHARS)}\n"
                f"   It returned: {_clip(step['result'], _MAX_RESULT_CHARS)}"
            )
    lines.append(f"Answer:\n{_clip(answer, _MAX_ANSWER_CHARS)}")
    return _clip("\n\n".join(lines), _MAX_DIGEST_CHARS)


# -- what is kept ----------------------------------------------------------------------


# The name Data Factory gives a Databricks run it starts:
# ADF_<factory>_<pipeline>_<activity>_<activity run id>.
_GUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_GENERATED_RUN = re.compile(rf"^(?P<adf>ADF_)?(?P<rest>.+?)_{_GUID}$", re.IGNORECASE)


def _named(label: str, earlier: list[str]) -> str:
    """``label``, or for a Databricks run named by the name Data Factory generated for
    it, the activity that started it: the stop the name ends in, else what follows the
    pipeline's stop in it, else the name without its prefix and ID. Any other name
    ending in an ID is kept, unless what comes before the ID is a stop the map has."""

    match = _GENERATED_RUN.match(label)
    if not match:
        return label
    rest = match["rest"]
    folded = rest.casefold()
    for name in reversed(earlier):
        if folded == name.casefold() or folded.endswith("_" + name.casefold()):
            return name
    if not match["adf"]:
        return label
    for name in reversed(earlier):
        marker = "_" + name.casefold() + "_"
        if marker in folded:
            return rest[folded.rindex(marker) + len(marker) :]
    return rest


def _short(value: Any) -> str:
    return " ".join(str(value or "").split())[:_MAX_TEXT_CHARS]


def _url(value: Any, links: set[str]) -> str:
    url = _trimmed(str(value or "").strip())
    return url if url in links else ""


def _known(value: Any, records: set[str]) -> bool:
    """Every record ID ``value`` names is one the turn has."""

    text = json.dumps(value, ensure_ascii=False)
    return all(record.upper() in records for record in _RECORD_ID.findall(text))


def _system_agent(system: str) -> str | None:
    """The agent whose lookups reach ``system``, or None for one no single agent owns."""
    return _SYSTEM_AGENTS.get(system.strip().casefold())


def _checked(overview: TurnOverview, agents: set[str], turn_text: str) -> dict[str, Any] | None:
    """``overview`` as the UI gets it: links the turn has, agents that ran, stops naming
    only records the turn has, a stop in an agent's system only when that agent ran (and
    credited to it), texts short, a detail only where it failed; None when fewer than two
    stops are left."""

    links = _links(turn_text)
    records = {record.upper() for record in _RECORD_ID.findall(turn_text)}
    nodes: list[dict[str, Any]] = []
    for node in overview.nodes:
        owner = _system_agent(node.system)
        if owner is not None and owner not in agents:
            # Only another record mentions it (a ticket naming the Databricks notebook its
            # failure ran): nothing looked in that system, so it is not a stop.
            continue
        kept = {
            "label": _named(_short(node.label), [stop["label"] for stop in nodes]),
            "type": _short(node.type),
            "system": _short(node.system),
            "place": _short(node.place),
            "note": _short(node.note),
            # A system's stop is its agent's; an agent that did not run is not named.
            "agent": owner or (node.agent if node.agent in agents else ""),
            "detail": _short(node.detail) if node.failed else "",
            "url": _url(node.url, links),
            "failed": node.failed,
        }
        if not kept["label"] or not _known(kept, records):
            continue
        previous = nodes[-1] if nodes else None
        if (
            previous
            and previous["label"].casefold() == kept["label"].casefold()
            and previous["system"].casefold() == kept["system"].casefold()
        ):
            # The same thing twice in a row is one stop. A name shared across
            # systems is two: the ADF activity RawLoad and the Databricks notebook
            # run it started are where the turn crossed from one system to the next.
            previous["url"] = previous["url"] or kept["url"]
            previous["agent"] = previous["agent"] or kept["agent"]
            if kept["failed"] and not previous["failed"]:
                previous["failed"], previous["detail"] = True, kept["detail"]
            continue
        nodes.append(kept)
    if len(nodes) < _MIN_NODES:
        return None
    return {"nodes": nodes[:_MAX_NODES]}


# -- the call, in the background -------------------------------------------------------

# The tasks under way: the loop holds only a weak reference to a task.
_RUNNING: set[asyncio.Task[None]] = set()


def _start(work: Coroutine[Any, Any, None]) -> None:
    """Run ``work`` past the end of the run, in a context of its own: the run's
    callbacks and stream are closed by the time it finishes."""

    task = asyncio.get_running_loop().create_task(work, context=contextvars.Context())
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)


@traceable(name="turn_overview", run_type="chain")
async def _overview(question: str, steps: list[dict[str, str]], answer: str) -> dict[str, Any] | None:
    # Imported here: agent.py imports this module.
    from v1.core.agent import get_turn_overview_model

    model = get_turn_overview_model().with_structured_output(
        TurnOverview, method="json_schema", strict=True
    )
    reply = await model.ainvoke([SystemMessage(PROMPT), HumanMessage(_digest(question, steps, answer))])
    turn_text = "\n".join([question, answer, *(f"{s['asked']}\n{s['result']}" for s in steps)])
    agents = {_ORCHESTRATOR, *(s["agent"] for s in steps)}
    return _checked(reply, agents, turn_text)


async def _write(
    store: BaseStore,
    namespace: tuple[str, str],
    key: str,
    owner: str | None,
    question: str,
    steps: list[dict[str, str]],
    answer: str,
) -> None:
    value: dict[str, Any] = {"owner": owner, "status": "failed"}
    try:
        overview = await asyncio.wait_for(
            _overview(question, steps, answer, langsmith_extra={"metadata": {"thread_id": namespace[1]}}),
            timeout=_TIMEOUT_SECONDS,
        )
        if overview is not None:
            value = {"owner": owner, "status": "ready", "overview": overview}
    except Exception:  # incl. the timeout: the answer goes without one
        logger.warning("Turn overview failed; the answer goes without one", exc_info=True)
    try:
        await store.aput(namespace, key, value, index=False)
    except Exception:
        logger.warning("Could not save the turn overview", exc_info=True)


def _identity(user: Any) -> str | None:
    """The run's caller, as ``v1.utils.auth`` names a thread's owner."""

    value = user.get("identity") if isinstance(user, Mapping) else getattr(user, "identity", None)
    return str(value) if value else None


class TurnOverviewMiddleware(AgentMiddleware):
    """Start an overview of a complex turn when its answer is in. Orchestrator only."""

    async def aafter_agent(self, state: AgentState, runtime: Any) -> dict[str, Any] | None:
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if not isinstance(last, AIMessage) or last.tool_calls or not last.id:
            return None
        store = getattr(runtime, "store", None)
        try:
            configurable = (get_config() or {}).get("configurable") or {}
        except RuntimeError:  # outside a run
            return None
        thread_id = configurable.get("thread_id")
        if store is None or not thread_id:
            return None
        answer = _FOLLOW_UP_HEADING.split(_content_to_text(last.content), maxsplit=1)[0].strip()
        steps = _steps(_this_turn(messages))
        if not _complex(steps, answer):
            return None
        owner = _identity(configurable.get("langgraph_auth_user"))
        namespace = (OVERVIEW_NAMESPACE, str(thread_id).lower())
        try:
            await store.aput(namespace, str(last.id), {"owner": owner, "status": "pending"}, index=False)
        except Exception:
            logger.warning("Could not save the pending turn overview", exc_info=True)
            return None
        question = _last_user_text(state)
        _start(_write(store, namespace, str(last.id), owner, question, steps, answer))
        kwargs = {**last.additional_kwargs, "overview": True}
        # The same id replaces the message: the UI knows to fetch its overview.
        return {"messages": [last.model_copy(update={"additional_kwargs": kwargs})]}


async def delete_thread_overviews(store: BaseStore, thread_id: str) -> int:
    """Delete every overview of conversation ``thread_id``; how many."""

    namespace = (OVERVIEW_NAMESPACE, thread_id)
    deleted = 0
    while items := await store.asearch(namespace, limit=100):
        for item in items:
            await store.adelete(namespace, item.key)
        deleted += len(items)
    return deleted


__all__ = [
    "OVERVIEW_NAMESPACE",
    "TurnOverview",
    "TurnOverviewMiddleware",
    "delete_thread_overviews",
]
