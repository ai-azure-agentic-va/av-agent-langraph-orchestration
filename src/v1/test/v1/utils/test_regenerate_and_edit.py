"""Regenerating an answer and editing a message, as the UI does them.

The thread's messages are rebuilt on read by replaying the writes along a
checkpoint's parents (deepagents' ``DeltaChannel``). A fork therefore replays the
fork point's own write, the message being replaced, and a removal written later in
a run is lost when the thread is forked again from before it. So the UI puts the
removal in the run's input, where the run's first step writes it:

- regenerate runs on the thread's head with ``{"type": "remove", "id": <answer>}``,
  and the model writes the answer again after the turn's last tool result;
- edit runs from the checkpoint before the question with the old question's
  removal and the new question.

Run as a script (like the other suites here).
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Iterator
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.store.memory import InMemoryStore
from test_patch_tool_calls import _caller_config
from test_shared_context import _agent, _call, _model


def _removal(message_id: str) -> dict[str, str]:
    """The removal as the UI sends it."""

    return {"type": "remove", "id": message_id, "content": ""}


def _answers() -> Iterator[str]:
    yield from ("First answer.", "Second answer.", "Third answer.")


def _script() -> Any:
    """A tool call after the question, then an answer after the tool's result."""

    answers = _answers()

    def script(who: str, messages: list[BaseMessage]) -> AIMessage:
        if who == "subagent":
            return AIMessage(content="Report.")
        last = messages[-1]
        if isinstance(last, HumanMessage):
            return _call("ls", {"path": "/context/"}, f"call_ls_{len(messages)}")
        # Never written after an answer: the model does not see the one it replaces.
        assert isinstance(last, ToolMessage), last
        return AIMessage(content=next(answers))

    return script


def _finished(messages: list[BaseMessage]) -> list[str]:
    return [str(m.content) for m in messages if isinstance(m, AIMessage) and not m.tool_calls]


def test_regenerating_in_place_leaves_one_answer_each_time() -> None:
    async def main() -> list[list[BaseMessage]]:
        with _agent(_model(_script()), InMemoryStore()) as graph:
            config = _caller_config(thread_id="regenerate")
            await graph.ainvoke({"messages": [HumanMessage("Why did the run fail?", id="h1")]}, config)
            reads = []
            for _ in range(2):
                answer = (await graph.aget_state(config)).values["messages"][-1]
                await graph.ainvoke({"messages": [_removal(answer.id)]}, config)
                reads.append((await graph.aget_state(config)).values["messages"])
            return reads

    first, second = asyncio.run(main())
    assert _finished(first) == ["Second answer."], _finished(first)
    assert _finished(second) == ["Third answer."], _finished(second)
    # The turn's work stays: the question, the tool call and its result.
    assert [type(m).__name__ for m in second] == ["HumanMessage", "AIMessage", "ToolMessage", "AIMessage"]


async def _first_seen_parent(graph: Any, config: dict[str, Any], message_id: str) -> dict[str, Any]:
    """As the UI picks it: the parent of the checkpoint ``message_id`` was first seen in."""

    history = [state async for state in graph.aget_state_history(config)]
    first_seen = [
        state for state in history if any(m.id == message_id for m in state.values.get("messages") or [])
    ][-1]
    return first_seen.parent_config["configurable"]


def test_an_edit_with_its_removal_leaves_one_question_each_time() -> None:
    def script(who: str, messages: list[BaseMessage]) -> AIMessage:
        return AIMessage(content="Re: " + str(messages[-1].content))

    async def main() -> list[list[str]]:
        with _agent(_model(script), InMemoryStore()) as graph:
            config = _caller_config(thread_id="edit")
            await graph.ainvoke({"messages": [HumanMessage("Turn one", id="h1")]}, config)
            await graph.ainvoke({"messages": [HumanMessage("Turn two", id="h2")]}, config)
            reads = []
            for old, new in (("h2", "Turn two, edited"), ("h2b", "Turn two, edited again")):
                fork = await _first_seen_parent(graph, config, old)
                await graph.ainvoke(
                    {"messages": [_removal(old), HumanMessage(new, id=old + "b")]},
                    {**config, "configurable": {**config["configurable"], **fork}},
                )
                messages = (await graph.aget_state(config)).values["messages"]
                reads.append([str(m.content) for m in messages])
            return reads

    first, second = asyncio.run(main())
    assert first == ["Turn one", "Re: Turn one", "Turn two, edited", "Re: Turn two, edited"], first
    assert second == ["Turn one", "Re: Turn one", "Turn two, edited again", "Re: Turn two, edited again"], second


def test_a_fork_without_the_removal_reads_back_both() -> None:
    # Why the removal goes in the input. If this starts failing, langgraph rebuilds a
    # fork's messages without the fork point's own write, and the removal is no
    # longer needed (it stays harmless: an unknown id is ignored).
    async def main() -> list[BaseMessage]:
        with _agent(_model(_script()), InMemoryStore()) as graph:
            config = _caller_config(thread_id="fork")
            await graph.ainvoke({"messages": [HumanMessage("Why did the run fail?", id="h1")]}, config)
            answer = (await graph.aget_state(config)).values["messages"][-1]
            fork = await _first_seen_parent(graph, config, answer.id)
            await graph.ainvoke(None, {**config, "configurable": {**config["configurable"], **fork}})
            return (await graph.aget_state(config)).values["messages"]

    assert _finished(asyncio.run(main())) == ["First answer.", "Second answer."]


def main() -> int:
    checks = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    failed = 0
    for check in checks:
        try:
            check()
            print(f"ok   {check.__name__}")
        except Exception as error:  # noqa: BLE001 - report every failing check
            failed += 1
            print(f"FAIL {check.__name__}: {type(error).__name__}: {error}")
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
