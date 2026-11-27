"""Tests for the parts-of-a-request paragraph (``v1.core.middlewares.handover_scope``).

Seen on stage: asked for ADF run details AND a Databricks investigation, the ADF
agent did its part and ended "no Databricks tools are available in this session,
paste the run output"; the orchestrator relayed that and never called the
Databricks agent. Every subagent now hears to do only its part and say nothing of
the rest; the orchestrator, to hand each part on whatever a subagent said.

The end-to-end test builds the REAL agent (``_build_agent_sync``) around a scripted
stand-in model and reads the system message each agent's model call got.

Runs standalone (``python test_handover_scope.py``) or under pytest.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import AIMessage, SystemMessage
from langgraph.store.memory import InMemoryStore
from test_patch_tool_calls import _caller_config, _user
from test_shared_context import _agent, _model, _pointing_script

import v1.core.middlewares.handover_scope as scope_mod
from v1.core.middlewares.access_control import ORCHESTRATOR
from v1.core.middlewares.handover_scope import HANDOVER_HEADER, HandoverScopeMiddleware


class _Request(SimpleNamespace):
    def override(self, **changes: Any) -> _Request:
        return _Request(**{**vars(self), **changes})


def _system(agent: str, tools: list[str], system: str | None = "You are an agent.") -> str:
    seen: list[str] = []
    request = _Request(
        tools=[{"type": "function", "function": {"name": name}} for name in tools],
        system_message=SystemMessage(content=system) if system is not None else None,
    )
    HandoverScopeMiddleware(agent).wrap_model_call(
        request,
        lambda r: seen.append(r.system_message.text if r.system_message else "") or AIMessage(""),
    )
    return seen[0]


def test_every_subagent_does_its_part_and_says_nothing_of_the_rest() -> None:
    for tools in ([], ["get_pipeline_run_details"], ["task"]):
        text = _system("adf-agent", tools)
        assert text.startswith(f"You are an agent.\n\n{HANDOVER_HEADER}\n"), text
        assert scope_mod._SUBAGENT_SCOPE in text
    assert _system("adf-agent", [], system=None).startswith(HANDOVER_HEADER)
    # The paragraph names no capability: it holds for every subagent and request.
    for word in ("ADF", "Databricks", "ServiceNow", "pipeline", "ticket"):
        assert word not in scope_mod._SUBAGENT_SCOPE and word not in scope_mod._ORCHESTRATOR_SCOPE


def test_the_orchestrator_sees_a_request_through_when_it_can_hand_work_over() -> None:
    text = _system(ORCHESTRATOR, ["task", "ai_search_tool"])
    assert text.endswith(f"\n\n{HANDOVER_HEADER}\n{scope_mod._ORCHESTRATOR_SCOPE}"), text
    # Without task (a caller with no subagent) there is nothing to hand on.
    assert _system(ORCHESTRATOR, ["ai_search_tool"]) == "You are an agent."


def test_the_real_agent_gives_each_agent_its_paragraph() -> None:
    model = _model(_pointing_script)
    with _agent(model, InMemoryStore()) as graph:
        asyncio.run(graph.ainvoke(_user("Look both up."), _caller_config(thread_id="scope")))
    systems: dict[str, list[str]] = {"orchestrator": [], "subagent": []}
    for who, system, _ in model.calls:
        systems[who].append(system)
    assert systems["orchestrator"] and systems["subagent"], systems.keys()
    assert all(scope_mod._ORCHESTRATOR_SCOPE in s for s in systems["orchestrator"])
    assert all(scope_mod._SUBAGENT_SCOPE in s for s in systems["subagent"])
    assert not any(scope_mod._SUBAGENT_SCOPE in s for s in systems["orchestrator"])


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
