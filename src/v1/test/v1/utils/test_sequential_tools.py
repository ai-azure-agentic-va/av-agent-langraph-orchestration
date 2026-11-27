"""Tests for one tool call per orchestrator step (``v1.core.middlewares.sequential_tools``).

The orchestrator prompt asks for one capability at a time. Seen on stage and
locally, the model still handed the ADF and Databricks agents their tasks in one
step, so the Databricks agent started before ADF had looked the run up and saved
it. The middleware asks the model API for one tool call per response on every
orchestrator call that offers tools; subagents keep batching.

The end-to-end test builds the REAL agent (``_build_agent_sync``) around a
scripted stand-in model that records what each model call was bound with.

Runs standalone (``python test_sequential_tools.py``) or under pytest.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage
from langgraph.store.memory import InMemoryStore
from pydantic import Field
from test_patch_tool_calls import _caller_config, _user
from test_shared_context import _agent, _pointing_script, _ScriptedStandIn

from v1.core.middlewares.sequential_tools import SequentialToolCallsMiddleware


class _Recording(_ScriptedStandIn):
    """The scripted stand-in, noting each agent call's ``parallel_tool_calls`` binding
    (absent: None) as (who, value). The safety classifier's calls are not agent calls."""

    bindings: list[tuple[str, Any]] = Field(default_factory=list)

    def _noted(self, messages: list[BaseMessage], kwargs: dict[str, Any]) -> Any:
        before = len(self.calls)
        result = self._reply(messages)
        if len(self.calls) > before:
            self.bindings.append((self.calls[-1][0], kwargs.get("parallel_tool_calls")))
        return result

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> Any:
        return self._noted(messages, kwargs)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> Any:
        return self._noted(messages, kwargs)


def test_the_orchestrator_asks_for_one_tool_call_per_step_and_subagents_do_not() -> None:
    model = _Recording(
        azure_endpoint="https://dummy.openai.azure.com",
        azure_deployment="gpt-test",
        api_version="2024-10-21",
        api_key="dummy-key",
        disable_streaming=True,
        script=_pointing_script,
    )
    with _agent(model, InMemoryStore()) as graph:
        asyncio.run(graph.ainvoke(_user("Look both up."), _caller_config(thread_id="seq")))
    orchestrator = [value for who, value in model.bindings if who == "orchestrator"]
    subagent = [value for who, value in model.bindings if who == "subagent"]
    assert orchestrator and set(orchestrator) == {False}, model.bindings
    assert subagent and set(subagent) == {None}, model.bindings


def test_a_call_that_offers_no_tools_is_left_alone() -> None:
    """The API refuses parallel_tool_calls on a request with no tools."""

    class _Request(SimpleNamespace):
        def override(self, **changes: Any) -> _Request:
            return _Request(**{**vars(self), **changes})

    seen: list[Any] = []
    middleware = SequentialToolCallsMiddleware()
    for tools in ([], ["a tool"]):
        request = _Request(tools=tools, model_settings={"temperature": 0})
        middleware.wrap_model_call(
            request, lambda r: seen.append(r.model_settings) or AIMessage("")
        )
    assert seen == [{"temperature": 0}, {"temperature": 0, "parallel_tool_calls": False}], seen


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
