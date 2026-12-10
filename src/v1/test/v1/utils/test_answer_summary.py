"""Tests for AnswerSummaryMiddleware: a short summary of a long final answer.

Once the run's answer is in, a small model summarizes it onto the SAME message
(``additional_kwargs["answer_summary"]``) and the content stays the full answer.
The hook is called directly on a dict state with a fake summary model, as
test_citations calls CitationsMiddleware's; the wiring tests capture what
``_build_agent_sync`` hands ``create_deep_agent``, as test_azure_links does; and
one test runs the REAL agent around the scripted stand-in model from
test_patch_tool_calls.py.

Runs standalone (``python test_answer_summary.py``) or under pytest.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from test_patch_tool_calls import _caller_config, _stand_in_model, _user

import v1.core.agent as agent_mod
from v1.core.config import Settings
from v1.core.middlewares import answer_summary
from v1.core.middlewares.answer_summary import PROMPT, AnswerSummaryMiddleware

QUESTION = "Which pipelines failed this week?"
RUNBOOK = "https://kb.example.test/runbooks/orders"
# Past the 2,000-character threshold; it cites [1] and links the runbook.
ROWS = "\n".join(f"- pl_orders_{n:02d} failed with error 2200 [1]." for n in range(50))
LONG = f"{ROWS}\n\nSee the [runbook]({RUNBOOK})."
FOLLOW_UPS = "\n\n## Want to explore further?\n- Show the error of pl_orders_00\n- Rerun it"
SUMMARY = "Fifty order pipelines failed with error 2200 [1]."


class _FakeModel:
    """The summary deployment: records the call and replies ``reply``, or raises ``error``."""

    def __init__(
        self,
        reply: str = SUMMARY,
        error: type[BaseException] | None = None,
        delay: float = 0.0,
    ):
        self.reply, self.error, self.delay = reply, error, delay
        self.calls = 0
        self.messages: list[Any] = []
        self.config: dict[str, Any] = {}

    async def astream(
        self, messages: list[Any], config: dict[str, Any] | None = None
    ) -> AsyncIterator[AIMessageChunk]:
        """The reply in pieces of up to 16 characters, as the deployment streams it."""

        self.calls += 1
        self.messages, self.config = messages, config or {}
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error("the summary call did not finish")
        for start in range(0, len(self.reply), 16):
            yield AIMessageChunk(self.reply[start : start + 16])


@contextmanager
def _summary_model(model: Any) -> Iterator[None]:
    saved = agent_mod.get_answer_summary_model
    agent_mod.get_answer_summary_model = lambda: model
    try:
        yield
    finally:
        agent_mod.get_answer_summary_model = saved


def _turn(answer: str, **message: Any) -> list[Any]:
    return [HumanMessage(QUESTION), AIMessage(answer, id="a1", **message)]


def _after_agent(messages: list[Any], model: _FakeModel) -> dict[str, Any] | None:
    with _summary_model(model):
        return asyncio.run(AnswerSummaryMiddleware().aafter_agent({"messages": messages}, None))


def _summary(update: dict[str, Any] | None) -> str:
    assert update is not None
    (message,) = update["messages"]
    return message.additional_kwargs["answer_summary"]


def test_a_long_answer_gets_a_summary_on_the_same_message() -> None:
    assert len(LONG) >= answer_summary._MIN_ANSWER_CHARS
    model = _FakeModel()
    update = _after_agent(_turn(LONG + FOLLOW_UPS, additional_kwargs={"refusal": None}), model)

    (message,) = update["messages"]
    assert message.id == "a1"
    assert message.content == LONG + FOLLOW_UPS
    assert message.additional_kwargs == {"refusal": None, "answer_summary": SUMMARY}
    # Off the graph's messages stream: no second answer streams to the UI.
    assert "nostream" in model.config["tags"]
    # The question and the answer, less its follow-up block.
    system, human = model.messages
    assert system.content == PROMPT
    assert human.content == f"Question:\n{QUESTION}\n\nAnswer:\n{LONG}"
    # A long question goes in cut to its first 2,000 characters.
    _after_agent([HumanMessage("q" * 3000), AIMessage(LONG)], model)
    assert model.messages[1].content == "Question:\n" + "q" * 2000 + "\n\nAnswer:\n" + LONG


def test_the_prompt_is_four_lines() -> None:
    lines = PROMPT.splitlines()
    assert len(lines) == 4
    assert lines[0].startswith("Summarize the answer below in at most 120 words of Markdown")
    assert "one plain sentence that answers the question" in lines[0]
    assert "never invent or renumber them" in lines[2]
    # On stage, incident IDs came back as '[INC0003402]' beside the link; asking for
    # links instead made gpt-5-mini paste 7-14 full URLs into a summary.
    assert "name a record by its bare ID (INC123), never in brackets of your own" in lines[2]
    assert lines[3].startswith("Reply with the summary only, written to stand alone")
    # "record IDs" made gpt-5-mini copy a whole incident list (355-377 words for a
    # 353-word answer, 3 of 3 on dev); with this line, 82-139 words.
    assert "a list becomes its count and at most three items that matter most" in lines[1]
    assert "record IDs" not in PROMPT
    assert "no restated question" in lines[3]
    # Stage summaries opened bullets with 'Answer:' / 'Key counts:' and ended on
    # '[links above]', pointing at an answer the UI keeps behind View details.
    assert "no 'Label:' openings such as 'Answer:' or 'Key counts:'" in lines[3]
    assert "no pointers to the full answer" in lines[3]


def test_a_summary_that_points_at_the_full_answer_is_dropped() -> None:
    """The full answer sits behind View details, so 'see above' points at nothing."""

    for reply in (
        "28 incidents [1]; most are P1 [links above].",
        "28 incidents [1]; triage per incident (see each incident link above).",
        "Large record gaps [1] — see list.",
        "Details are listed below [1].",
        "Fifty failed [1]; see the full answer.",
    ):
        assert _after_agent(_turn(LONG), _FakeModel(reply)) is None, reply
    # A link the answer has, or plain words near 'see', still pass.
    for reply in (f"Fifty failed [1]; see the [runbook]({RUNBOOK}).", "Fifty failed [1]; see the logs."):
        assert _summary(_after_agent(_turn(LONG), _FakeModel(reply))) == reply


def test_a_summary_longer_than_half_the_answer_is_dropped() -> None:
    """A near-copy of the answer saves the reader nothing: the full answer shows."""

    half = len(answer_summary._visible(LONG)) // 2
    assert _after_agent(_turn(LONG), _FakeModel("x" * (half + 1))) is None
    assert _summary(_after_agent(_turn(LONG), _FakeModel("x" * half))) == "x" * half


def test_a_summary_naming_more_than_six_records_is_dropped() -> None:
    """'At most three items': one summary on stage named all 28 incidents instead."""

    many = ", ".join(f"INC00034{n:02d}" for n in range(7))
    assert _after_agent(_turn(LONG), _FakeModel(f"Seven failed [1]: {many}.")) is None
    six = ", ".join(f"INC00034{n:02d}" for n in range(6))
    assert _summary(_after_agent(_turn(LONG), _FakeModel(f"Six failed [1]: {six}."))) == (
        f"Six failed [1]: {six}."
    )
    # A run id inside a link's URL is not a second mention of the run.
    run = "3f2a9c10-4b7d-4e21-9a0b-0123456789ab"
    answer = f"{LONG}\n\nrunId={run} [open run](https://adf.azure.com/en/monitoring/pipelineruns/{run})"
    reply = f"Run {run} failed [1] ([open run](https://adf.azure.com/en/monitoring/pipelineruns/{run}))."
    assert _summary(_after_agent(_turn(answer), _FakeModel(reply))) == reply


def test_a_link_counts_by_its_label_against_the_length_cap() -> None:
    """The cap is about reading length: a URL takes no room on screen."""

    half = len(answer_summary._visible(LONG)) // 2
    reply = "x" * (half - 20) + f" [runbook]({RUNBOOK})"
    assert len(reply) > len(LONG) / 2  # dropped when the raw markdown was measured
    assert _summary(_after_agent(_turn(LONG), _FakeModel(reply))) == reply


def test_a_marker_the_answer_does_not_have_is_dropped() -> None:
    update = _after_agent(_turn(LONG), _FakeModel("Fifty failed [1] [7]; see the logs [12]."))
    assert _summary(update) == "Fifty failed [1]; see the logs."
    # Nothing left once they are gone: no summary.
    assert _after_agent(_turn(LONG), _FakeModel(" [7] ")) is None


def test_a_link_the_answer_does_not_have_drops_the_summary() -> None:
    # Another link, and the runbook's cut short.
    for link in ("https://kb.example.test/other", "https://kb.example.test/runbooks"):
        reply = f"Fifty failed [1]; see the [runbook]({link})."
        assert _after_agent(_turn(LONG), _FakeModel(reply)) is None, link
    # The answer's own link is kept, the ')' and '.' after it read as text.
    reply = f"Fifty failed [1]; see the [runbook]({RUNBOOK})."
    assert _summary(_after_agent(_turn(LONG), _FakeModel(reply))) == reply


def test_a_bare_link_goes_back_on_the_answers_label() -> None:
    """Seen on stage: 'INC0007071 is New (P4): https://…' showed a raw URL."""

    url = "https://mock.service-now.com/nav_to.do?uri=incident.do?sys_id=43b3"
    adf = "https://adf.azure.com/en/monitoring/pipelineruns/3f6d?factory=/x/y"
    answer = f"1. [INC0007071]({url}) — New\n2. pl_a failed: [open run](<{adf}>)"
    relinked = answer_summary._relinked
    # On the label's last mention before it, the introducing ': ' / ' (' / ' — ' gone.
    assert relinked(f"- INC0007071 is New (P4): {url}  ", answer) == (
        f"- [INC0007071]({url}) is New (P4)  "
    )
    assert relinked(f"INC0007071 is New ({url}).", answer) == f"[INC0007071]({url}) is New."
    # No mention: the link takes the URL's place; a list marker stays.
    assert relinked(f"- pl_a failed — {adf}", answer) == f"- pl_a failed [open run]({adf})"
    assert relinked(f"- {adf}", answer) == f"- [open run]({adf})"
    # A link already written, and a URL the answer shows bare, stay as they are.
    for kept in (f"[INC0007071]({url}) is New.", "See https://kb.example.test/x."):
        assert relinked(kept, answer + "\nhttps://kb.example.test/x") == kept


def test_an_autolinked_url_goes_back_on_its_label_without_its_brackets() -> None:
    """'<https://…>' came back '< [open run](…)>' and showed
    as '< open run>'."""

    run = "https://adf.azure.com/en/monitoring/pipelineruns/fc69?factory=/x/y"
    monitor = "https://adf.azure.com/en/monitoring/pipelineruns?factory=/x/y"
    answer = (
        f"- runId=fc69 | pl_a | Failed | [open run](<{run}>)\n"
        f"- in ADF Studio: [open Monitor](<{monitor}>)"
    )
    relinked = answer_summary._relinked
    assert relinked(f"- pl_a failed (see run links such as <{run}>).", answer) == (
        f"- pl_a failed (see run links such as [open run]({run}))."
    )
    assert relinked(f"- ADF Studio Monitor link: <{monitor}>.", answer) == (
        f"- ADF Studio Monitor link [open Monitor]({monitor})."
    )
    # A URL the answer shows with no label stays an autolink.
    assert relinked("See <https://kb.example.test/x>.", "https://kb.example.test/x") == (
        "See <https://kb.example.test/x>."
    )


# Over 800 tokens: it opens on a sentence, then 120 rows.
OPENING = "120 order pipelines failed this week with error 2200 [1]."
VERY_LONG = (
    OPENING
    + "\n\n"
    + "\n".join(f"- pl_orders_{n:03d} failed with error 2200 [1]." for n in range(120))
    + f"\n\nSee the [runbook]({RUNBOOK})."
)


def test_an_answer_over_800_tokens_always_gets_a_summary() -> None:
    """On top of the other rules: past 800 tokens the
    answer is never shown whole. What the checks object to goes, and the rest of
    the summary stays."""

    assert answer_summary._tokens(VERY_LONG) > answer_summary._ALWAYS_SUMMARIZED_TOKENS
    assert answer_summary._tokens(LONG) <= answer_summary._ALWAYS_SUMMARIZED_TOKENS
    seven = "Seven: " + ", ".join(f"INC00034{n:02d}" for n in range(7)) + "."
    kept = {
        # A pointer: its sentence goes, or the parenthesis that holds it.
        "120 failed [1]. Details are listed below.": "120 failed [1].",
        "120 failed [1] (see the list above).": "120 failed [1].",
        "- 120 failed [1].\n- See the full answer.\n- Most are pl_orders.": (
            "- 120 failed [1].\n- Most are pl_orders."
        ),
        # A link the answer does not have keeps its label; a bare one goes.
        "120 failed [1]; see the [runbook](https://evil.example/x).": "120 failed [1]; see the runbook.",
        "120 failed [1]: https://evil.example/x": "120 failed [1]:",
        # A marker the answer does not have goes, as always.
        "120 failed [1] [9].": "120 failed [1].",
        # Seven records are kept as written.
        seven: seven,
    }
    for reply, expected in kept.items():
        assert _summary(_after_agent(_turn(VERY_LONG), _FakeModel(reply))) == expected, reply
    # A summary that passes the checks is kept as it is.
    assert _summary(_after_agent(_turn(VERY_LONG), _FakeModel(SUMMARY))) == SUMMARY
    # The same reply still drops the summary of a shorter answer.
    assert (
        _after_agent(_turn(LONG), _FakeModel("Fifty failed [1]. Details are listed below.")) is None
    )


def test_with_no_summary_written_an_over_800_token_answer_opens_with_its_first_paragraph() -> None:
    saved = answer_summary._TIMEOUT_SECONDS
    answer_summary._TIMEOUT_SECONDS = 0.05
    try:
        for model in (
            _FakeModel(error=RuntimeError),  # the call fails
            _FakeModel(delay=0.5),  # or times out
            _FakeModel("See the full answer."),  # or nothing is left of it
            _FakeModel(" [7] "),
        ):
            sent: list[Any] = []
            with _summary_model(model):
                update = asyncio.run(
                    AnswerSummaryMiddleware().aafter_agent(
                        {"messages": _turn(VERY_LONG)}, SimpleNamespace(stream_writer=sent.append)
                    )
                )
            assert _summary(update) == OPENING, model.reply
            # The UI's last event carries it: View details shows, as for any summary.
            assert sent[-1] == {"type": "summary", "text": OPENING, "done": True}
    finally:
        answer_summary._TIMEOUT_SECONDS = saved


def test_the_opening_that_stands_in_is_the_first_paragraph_cut_to_its_sentences() -> None:
    lead = answer_summary._lead
    assert lead("12 Failed run(s) in factory 'adf'\n\n| a | b |\n| --- | --- |") == (
        "12 Failed run(s) in factory 'adf'"
    )
    # A heading, a table or a code block above it is skipped; a list gives its first item.
    assert lead("## Runs\n\n| a |\n| --- |\n\n- 3 runs failed.\n- 2 recovered.") == "3 runs failed."
    # Lines of one paragraph read as one; past 60 words it ends on its last full sentence.
    words = " ".join(["word"] * 50)
    assert (
        lead(f"First line\nsecond line. {words} more.") == f"First line second line. {words} more."
    )
    long_sentence = "Pipelines " + " ".join(["failed"] * 70)
    assert lead(f"One sentence. {long_sentence}.") == "One sentence."
    assert lead(long_sentence) == " ".join(long_sentence.split()[:60]) + " …"
    assert lead("| a |\n| --- |") is None


def _streamed(pieces: int = 4) -> list[dict[str, Any]]:
    """The events for SUMMARY written in ``pieces`` pieces of 16 characters, then done."""

    return [
        {"type": "summary", "text": SUMMARY[: min(16 * n, len(SUMMARY))]}
        for n in range(1, pieces + 1)
    ] + [{"type": "summary", "text": SUMMARY, "done": True}]


def test_the_ui_is_told_before_the_summary_is_written_and_gets_it_as_it_is_written() -> None:
    """The answer is done and nothing on screen moves while the summary is written:
    a 'summarizing' event goes out first, and only when a summary is attempted. Then
    the summary goes out as it is written, the text so far each time, and last the
    checked summary."""

    events: list[tuple[str, Any]] = []
    model = _FakeModel()
    saved = answer_summary.get_stream_writer
    answer_summary.get_stream_writer = lambda: lambda event: events.append(
        ("event", event, model.calls)
    )
    try:
        assert _summary(_after_agent(_turn(LONG), model)) == SUMMARY
        assert events[0] == ("event", {"type": "summarizing"}, 0), events  # before the call
        assert [event for _, event, _ in events[1:]] == _streamed()
        events.clear()
        assert _after_agent(_turn("Short."), _FakeModel()) is None
        assert events == []
    finally:
        answer_summary.get_stream_writer = saved
    # Outside a run there is no stream: the summary is still written.
    assert _summary(_after_agent(_turn(LONG), _FakeModel())) == SUMMARY
    # The hook's own runtime writer comes first, as on the deployed server.
    sent: list[Any] = []
    runtime = SimpleNamespace(stream_writer=sent.append)
    with _summary_model(_FakeModel()):
        update = asyncio.run(
            AnswerSummaryMiddleware().aafter_agent({"messages": _turn(LONG)}, runtime)
        )
    assert _summary(update) == SUMMARY
    assert sent == [{"type": "summarizing"}, *_streamed()], sent


def test_the_ui_is_told_when_the_written_summary_is_not_kept() -> None:
    # A link the answer does not have drops the summary: the UI's last event is
    # empty, so it shows the full answer, as it is stored.
    made_up = "Fifty failed; see https://evil.example/x for more."
    for model in (_FakeModel(reply=made_up), _FakeModel(error=RuntimeError)):
        sent: list[Any] = []
        with _summary_model(model):
            update = asyncio.run(
                AnswerSummaryMiddleware().aafter_agent(
                    {"messages": _turn(LONG)}, SimpleNamespace(stream_writer=sent.append)
                )
            )
        assert update is None
        assert sent[0] == {"type": "summarizing"}
        assert sent[-1] == {"type": "summary", "text": "", "done": True}, sent


def test_short_answers_tool_calls_and_non_ai_endings_make_no_call() -> None:
    call = {"name": "task", "args": {}, "id": "call_1"}
    endings = [
        _turn("x" * 1999),
        # Long only with its follow-up block, which is not counted.
        _turn(LONG[:1500] + FOLLOW_UPS + "\n- Another follow-up" * 100),
        _turn(LONG, tool_calls=[call]),
        [HumanMessage(QUESTION), ToolMessage(LONG, tool_call_id="call_1")],
        # Only the last message counts: the previous turn's answer is not summarized again.
        [HumanMessage(QUESTION), AIMessage(LONG, id="old"), HumanMessage("next")],
        [HumanMessage(LONG)],
        [],
    ]
    model = _FakeModel()
    for messages in endings:
        assert _after_agent(messages, model) is None
    assert model.calls == 0
    # 2,000 characters is long enough.
    _after_agent(_turn("x" * 2000), model)
    assert model.calls == 1


def test_errors_and_timeouts_fail_open() -> None:
    assert _after_agent(_turn(LONG), _FakeModel(error=RuntimeError)) is None
    saved = answer_summary._TIMEOUT_SECONDS
    answer_summary._TIMEOUT_SECONDS = 0.01
    try:
        slow = _FakeModel(delay=0.5)
        assert _after_agent(_turn(LONG), slow) is None
        assert slow.calls == 1
    finally:
        answer_summary._TIMEOUT_SECONDS = saved
    # A Stop cancels the run: that goes through.
    try:
        _after_agent(_turn(LONG), _FakeModel(error=asyncio.CancelledError))
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("the cancellation was swallowed")


def _built(deployment: str | None) -> dict[str, Any]:
    """The kwargs ``_build_agent_sync`` hands ``create_deep_agent`` with
    ANSWER_SUMMARY_DEPLOYMENT set to ``deployment``."""

    captured: dict[str, Any] = {}
    names = (
        "create_deep_agent",
        "get_azure_chat_model",
        "build_backend",
        "_ensure_harness_profiles_registered",
    )
    saved = {name: getattr(agent_mod, name) for name in names}
    saved_deployment = agent_mod.settings.answer_summary_deployment
    try:
        agent_mod.create_deep_agent = lambda **kwargs: (
            captured.update(kwargs) or SimpleNamespace(with_config=lambda config: config)
        )
        agent_mod.get_azure_chat_model = lambda: None
        agent_mod.build_backend = lambda: None
        agent_mod._ensure_harness_profiles_registered = lambda: None
        agent_mod.settings.answer_summary_deployment = deployment
        agent_mod._build_agent_sync(checkpointer=None)
    finally:
        for name, value in saved.items():
            setattr(agent_mod, name, value)
        agent_mod.settings.answer_summary_deployment = saved_deployment
    return captured


def test_wired_on_the_orchestrator_only_when_a_deployment_is_set() -> None:
    for off in (None, "", "  "):
        kinds = [type(m).__name__ for m in _built(off)["middleware"]]
        assert "AnswerSummaryMiddleware" not in kinds, repr(off)
    built = _built("gpt-5-mini")
    kinds = [type(m).__name__ for m in built["middleware"]]
    assert kinds.count("AnswerSummaryMiddleware") == 1
    # Listed just before Citations, whose after_agent then runs first.
    assert kinds.index("AnswerSummaryMiddleware") == kinds.index("CitationsMiddleware") - 1
    for spec in built["subagents"]:
        assert not any(isinstance(m, AnswerSummaryMiddleware) for m in spec["middleware"])


def test_the_summary_model_sends_no_temperature() -> None:
    assert Settings.model_fields["answer_summary_reasoning_effort"].default == "none"
    settings = agent_mod.settings
    names = ("answer_summary_deployment", "answer_summary_reasoning_effort", "use_managed_identity")
    saved = {name: getattr(settings, name) for name in names}
    saved_model = agent_mod._answer_summary_model
    try:
        settings.answer_summary_deployment = "gpt-5-mini"
        settings.use_managed_identity = False
        # Blank omits the param.
        for effort, sent in (("none", "none"), ("minimal", "minimal"), (" ", None)):
            settings.answer_summary_reasoning_effort = effort
            agent_mod._answer_summary_model = None
            model = agent_mod.get_answer_summary_model()
            assert agent_mod.get_answer_summary_model() is model
            assert model.deployment_name == "gpt-5-mini"
            assert model.azure_endpoint == settings.endpoint
            assert model.openai_api_version == settings.api_version
            payload = model._get_request_payload([HumanMessage(QUESTION)])
            assert "temperature" not in payload
            assert payload.get("reasoning_effort") == sent
            assert payload["max_completion_tokens"] == 2000
        # The managed identity: both providers, so the async client never blocks the loop.
        settings.use_managed_identity = True
        agent_mod._answer_summary_model = None
        model = agent_mod.get_answer_summary_model()
        assert model.azure_ad_token_provider and model.azure_ad_async_token_provider
    finally:
        for name, value in saved.items():
            setattr(settings, name, value)
        agent_mod._answer_summary_model = saved_model


def test_the_summary_never_goes_back_to_the_model() -> None:
    # The next turn sends the answer back with its summary on it: langchain-openai
    # sends no key of additional_kwargs it does not know, so it costs no tokens.
    answer = AIMessage(LONG, id="a1", additional_kwargs={"answer_summary": SUMMARY})
    payload = _stand_in_model([])._get_request_payload([HumanMessage(QUESTION), answer])
    assert SUMMARY not in str(payload)


def test_in_the_agent_the_summary_rides_on_the_streamed_answer() -> None:
    model = _stand_in_model([AIMessage(LONG + FOLLOW_UPS)])
    summarizer = _stand_in_model([AIMessage(SUMMARY)])
    config = _caller_config(thread_id="answer-summary")
    saved = (agent_mod.get_azure_chat_model, agent_mod.settings.answer_summary_deployment)
    agent_mod.get_azure_chat_model = lambda: model
    agent_mod.settings.answer_summary_deployment = "gpt-5-mini"

    async def _scenario() -> tuple[Any, list[Any], list[Any]]:
        graph = agent_mod._build_agent_sync(InMemorySaver())
        streamed = [
            chunk[0]
            async for mode, chunk in graph.astream(
                _user(QUESTION), config, stream_mode=["messages", "values"]
            )
            if mode == "messages"
        ]
        return graph, streamed, (await graph.aget_state(config)).values["messages"]

    try:
        with _summary_model(summarizer):
            graph, streamed, messages = asyncio.run(_scenario())
    finally:
        agent_mod.get_azure_chat_model, agent_mod.settings.answer_summary_deployment = saved

    assert "AnswerSummaryMiddleware.after_agent" in graph.nodes
    assert summarizer.replies == []
    # The answer is replaced, not followed by a second message.
    _, answer = messages
    assert answer.content == LONG + FOLLOW_UPS
    assert answer.additional_kwargs["answer_summary"] == SUMMARY
    # Only the answer streamed: the summary call is off the stream.
    assert [message.id for message in streamed] == [answer.id]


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
