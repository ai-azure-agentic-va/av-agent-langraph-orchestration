"""Tests for TurnOverviewMiddleware, the /overviews route and their clean-up.

A complex turn's answer is flagged (``additional_kwargs["overview"]``) and its
overview drawn in the background into the store, under ("overview", thread_id) keyed
by the message id. The hook is called directly with a fake model and an in-memory
store; the route's endpoint is called directly with a stand-in request; one test runs
the REAL agent around the scripted stand-in model from test_patch_tool_calls.py.

Runs standalone (``python test_turn_overview.py``) or under pytest.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from test_answer_summary import FOLLOW_UPS, LONG, QUESTION, SUMMARY, _built, _summary_model
from test_answer_summary import _FakeModel as _FakeSummaryModel
from test_patch_tool_calls import _caller_config, _stand_in_model, _user

import v1.core.agent as agent_mod
from v1.api.routes import overviews as route_mod
from v1.api.routes.overviews import create_overviews_router
from v1.api.thread_context import DeleteThreadContextMiddleware
from v1.core.config import Settings
from v1.core.middlewares import turn_overview
from v1.core.middlewares.shared_context import CONTEXT_NAMESPACE
from v1.core.middlewares.turn_overview import (
    OVERVIEW_NAMESPACE,
    PROMPT,
    Node,
    TurnOverview,
    TurnOverviewMiddleware,
)

OWNER = "user:tester"
THREAD = str(uuid.uuid4())
RUN_LINK = "https://adf.azure.com/en/monitoring/pipelineruns/5b0012a8?factory=sales"
RUN_ID = "5b0012a8-1c2d-4e5f-9a0b-123456789abc"
ANSWER = f"**Failed**: run {RUN_ID} of pl_orders_daily stopped at RawLoad. [Open the run]({RUN_LINK})"


def _call(call_id: str, name: str, **args: Any) -> dict[str, Any]:
    return {"name": name, "id": call_id, "args": args}


def _delegated(answer: str = ANSWER) -> list[Any]:
    """INC0004821 looked up by the ServiceNow agent, its run by the ADF agent."""

    return [
        HumanMessage("Why did INC0004821 happen?"),
        AIMessage(
            "",
            id="a1",
            tool_calls=[
                _call("c1", "read_file", file_path="/skills/message-formatting/SKILL.md"),
                _call("c2", "task", subagent_type="servicenow-ticket-agent", description="Get INC0004821"),
            ],
        ),
        ToolMessage("skill text", tool_call_id="c1"),
        ToolMessage("INC0004821 | P2 | pl_orders_daily failed", tool_call_id="c2"),
        AIMessage(
            "",
            id="a2",
            tool_calls=[_call("c3", "task", subagent_type="adf-agent", description="Find the failed run")],
        ),
        ToolMessage(f"Run {RUN_ID} failed at RawLoad. {RUN_LINK}", tool_call_id="c3"),
        AIMessage(answer, id="final", additional_kwargs={"refusal": None}),
    ]


def _with_databricks() -> list[Any]:
    """``_delegated``, with the Databricks agent explaining the run RawLoad started."""

    *work, answer = _delegated()
    return [
        *work,
        AIMessage(
            "",
            id="a3",
            tool_calls=[_call("c4", "task", subagent_type="databricks-agent", description="Explain RawLoad's run")],
        ),
        ToolMessage("Run 7741 of notebook txn_load failed: CUST_ID missing", tool_call_id="c4"),
        answer,
    ]


def _node(label: str, agent: str = "adf-agent", **fields: Any) -> Node:
    return Node(
        label=label,
        type=fields.get("type", ""),
        system=fields.get("system", ""),
        place=fields.get("place", ""),
        note=fields.get("note", ""),
        agent=agent,
        detail=fields.get("detail", ""),
        url=fields.get("url", ""),
        failed=fields.get("failed", False),
    )


GOOD = TurnOverview(
    nodes=[
        _node("INC0004821", "servicenow-ticket-agent", type="Incident", system="ServiceNow", detail="P2"),
        _node(
            "pl_orders_daily",
            type="Pipeline run",
            system="Data Factory",
            place="example-data-factory",
            note="03:58-04:09 PDT",
            url=RUN_LINK,
            detail="Failed at RawLoad",
        ),
        _node("RawLoad", type="Activity", detail="CUST_ID missing", failed=True),
    ],
)


class _FakeModel:
    """The overview deployment: records the call and replies ``reply``, or raises ``error``."""

    def __init__(
        self,
        reply: TurnOverview = GOOD,
        error: type[BaseException] | None = None,
        delay: float = 0.0,
    ):
        self.reply, self.error, self.delay = reply, error, delay
        self.calls: list[list[Any]] = []
        self.schema: Any = None

    def with_structured_output(self, schema: Any, **kwargs: Any) -> _FakeModel:
        assert kwargs == {"method": "json_schema", "strict": True}
        self.schema = schema
        return self

    async def ainvoke(self, messages: list[Any], config: Any = None) -> TurnOverview:
        self.calls.append(messages)
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error("the overview call did not finish")
        return self.reply


@contextmanager
def _overview_model(model: Any) -> Iterator[None]:
    saved = agent_mod.get_turn_overview_model
    agent_mod.get_turn_overview_model = lambda: model
    try:
        yield
    finally:
        agent_mod.get_turn_overview_model = saved


@contextmanager
def _run_config(thread_id: str | None = THREAD, owner: str | None = OWNER) -> Iterator[None]:
    saved = turn_overview.get_config
    configurable: dict[str, Any] = {"thread_id": thread_id}
    if owner:
        configurable["langgraph_auth_user"] = {"identity": owner}
    turn_overview.get_config = lambda: {"configurable": configurable}
    try:
        yield
    finally:
        turn_overview.get_config = saved


def _after_agent(
    messages: list[Any],
    model: _FakeModel,
    store: Any = None,
    thread_id: str | None = THREAD,
    owner: str | None = OWNER,
) -> tuple[dict[str, Any] | None, Any]:
    """The hook, then the overview it started; the hook's update and the store."""

    store = InMemoryStore() if store is None else store

    async def scenario() -> dict[str, Any] | None:
        update = await TurnOverviewMiddleware().aafter_agent(
            {"messages": messages}, SimpleNamespace(store=store)
        )
        await asyncio.gather(*turn_overview._RUNNING)
        return update

    with _overview_model(model), _run_config(thread_id, owner):
        return asyncio.run(scenario()), store


def _saved(store: Any, key: str = "final", thread_id: str = THREAD) -> dict[str, Any] | None:
    item = store.get((OVERVIEW_NAMESPACE, thread_id), key)
    return None if item is None else item.value


# -- which turns get one ---------------------------------------------------------------


def test_a_delegated_turn_is_flagged_and_its_overview_saved_for_its_owner() -> None:
    model = _FakeModel()
    update, store = _after_agent(_delegated(), model)
    (message,) = update["messages"]
    # The same message, its content unchanged: only the flag is added.
    assert message.id == "final" and message.content == ANSWER
    assert message.additional_kwargs == {"refusal": None, "overview": True}
    saved = _saved(store)
    assert saved["owner"] == OWNER and saved["status"] == "ready"
    # Only the failed stop keeps a detail.
    expected = [{**node.model_dump(), "detail": node.detail if node.failed else ""} for node in GOOD.nodes]
    assert saved["overview"] == {"nodes": expected}
    # The model read the question, the agents that ran, what each was asked and
    # returned, and the answer; the bookkeeping skill read is not a step.
    system, digest = model.calls[0]
    assert system.content == turn_overview.PROMPT
    text = digest.content
    assert "Why did INC0004821 happen?" in text
    assert "Agents: orchestrator, servicenow-ticket-agent, adf-agent" in text
    assert "adf-agent was asked: Find the failed run" in text and RUN_LINK in text
    assert "skill text" not in text and "read_file" not in text
    assert text.endswith(ANSWER)


def test_the_follow_up_questions_are_not_in_the_digest() -> None:
    model = _FakeModel()
    _after_agent(_delegated(ANSWER + FOLLOW_UPS), model)
    assert model.calls[0][1].content.endswith(ANSWER)


def test_a_simple_turn_gets_none() -> None:
    simple = [
        HumanMessage(QUESTION),
        AIMessage("", id="a1", tool_calls=[_call("c1", "ai_search_tool", query="orders")]),
        ToolMessage("one document", tool_call_id="c1"),
        AIMessage("Short answer [1].", id="final"),
    ]
    # Bookkeeping calls are not work: the skill read, the todo list, /context/ files.
    busy = [
        HumanMessage(QUESTION),
        AIMessage(
            "",
            id="a1",
            tool_calls=[
                _call("c1", "read_file", file_path="/skills/x.md"),
                _call("c2", "write_todos", todos=[]),
                _call("c3", "ls", path="/context/"),
                _call("c4", "ai_search_tool", query="orders"),
            ],
        ),
        AIMessage("Short answer.", id="final"),
    ]
    for messages in (simple, busy, [HumanMessage(QUESTION), AIMessage("Hi.", id="final")]):
        model = _FakeModel()
        update, store = _after_agent(messages, model)
        assert update is None and model.calls == [] and _saved(store) is None


def test_three_work_steps_or_a_long_answer_is_enough() -> None:
    three = [
        HumanMessage(QUESTION),
        AIMessage(
            "",
            id="a1",
            tool_calls=[_call(f"c{n}", "ai_search_tool", query=f"q{n}") for n in range(3)],
        ),
        AIMessage("Short answer.", id="final"),
    ]
    long = [HumanMessage(QUESTION), AIMessage(LONG, id="final")]
    found = TurnOverview(
        nodes=[
            _node("Retention policy", "orchestrator", type="Document", system="Knowledge base"),
            _node("Archive runbook", "orchestrator", type="Document", system="Knowledge base"),
        ]
    )
    for messages in (three, long):
        update, store = _after_agent(messages, _FakeModel(reply=found))
        assert update["messages"][0].additional_kwargs["overview"] is True
        assert _saved(store)["status"] == "ready"


def test_only_this_turns_steps_count() -> None:
    earlier = _delegated()[:-1] + [AIMessage("Earlier answer.", id="e1")]
    update, store = _after_agent([*earlier, HumanMessage("Thanks"), AIMessage("Welcome.", id="final")], _FakeModel())
    assert update is None and _saved(store) is None


def test_no_answer_no_thread_or_no_store_gets_none() -> None:
    cut_off = _delegated()[:-1] + [AIMessage("", id="final", tool_calls=[_call("c9", "task")])]
    for messages, thread_id in ((cut_off, THREAD), (_delegated(), None)):
        model = _FakeModel()
        update, store = _after_agent(messages, model, thread_id=thread_id)
        assert update is None and model.calls == []

    async def no_store() -> Any:
        return await TurnOverviewMiddleware().aafter_agent(
            {"messages": _delegated()}, SimpleNamespace(store=None)
        )

    with _overview_model(_FakeModel()), _run_config():
        assert asyncio.run(no_store()) is None
    # Outside a run there is no config: nothing, and no error.
    assert asyncio.run(
        TurnOverviewMiddleware().aafter_agent({"messages": _delegated()}, SimpleNamespace(store=InMemoryStore()))
    ) is None


def test_the_run_does_not_wait_for_the_overview() -> None:
    store = InMemoryStore()

    async def scenario() -> tuple[Any, Any, Any]:
        update = await TurnOverviewMiddleware().aafter_agent(
            {"messages": _delegated()}, SimpleNamespace(store=store)
        )
        during = _saved(store)
        await asyncio.gather(*turn_overview._RUNNING)
        return update, during, _saved(store)

    with _overview_model(_FakeModel(delay=0.2)), _run_config():
        update, during, after = asyncio.run(scenario())
    assert update["messages"][0].additional_kwargs["overview"] is True
    assert during == {"owner": OWNER, "status": "pending"}
    assert after["status"] == "ready"
    assert not turn_overview._RUNNING


def test_a_failed_or_timed_out_call_is_saved_as_failed() -> None:
    saved = turn_overview._TIMEOUT_SECONDS
    turn_overview._TIMEOUT_SECONDS = 0.01
    try:
        for model in (_FakeModel(error=RuntimeError), _FakeModel(delay=1)):
            update, store = _after_agent(_delegated(), model)
            assert update["messages"][0].additional_kwargs["overview"] is True
            assert _saved(store) == {"owner": OWNER, "status": "failed"}
    finally:
        turn_overview._TIMEOUT_SECONDS = saved


def test_a_store_that_fails_leaves_the_answer_unflagged() -> None:
    class Broken(InMemoryStore):
        async def aput(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("store down")

    model = _FakeModel()
    update, _ = _after_agent(_delegated(), model, store=Broken())
    assert update is None and model.calls == []


# -- what is kept ----------------------------------------------------------------------


def _checked(overview: TurnOverview, messages: list[Any] | None = None) -> dict[str, Any] | None:
    update, store = _after_agent(messages or _delegated(), _FakeModel(reply=overview))
    saved = _saved(store)
    return saved.get("overview")


def test_a_link_the_turn_does_not_have_is_dropped() -> None:
    made_up = "https://evil.example/phish"
    overview = TurnOverview(
        nodes=[_node("pl_orders_daily", url=made_up), _node("The run", url=RUN_LINK + ".")],
    )
    first, second = _checked(overview)["nodes"]
    assert first["url"] == ""
    # The trailing full stop is not part of the link.
    assert second["url"] == RUN_LINK


def test_an_agent_that_did_not_run_is_not_named() -> None:
    overview = TurnOverview(
        nodes=[_node("Job run", "databricks-agent"), _node("Answer", "orchestrator"), _node("Run")],
    )
    kept = _checked(overview)["nodes"]
    assert [node["agent"] for node in kept] == ["", "orchestrator", "adf-agent"]


def test_a_systems_stop_is_its_agents_and_only_when_that_agent_ran() -> None:
    # A ticket whose ADF run had expired: the only source of the pipeline,
    # activity and notebook was the ticket. The model drew a Databricks stop no Databricks
    # lookup backed, and credited every stop to the ServiceNow agent.
    overview = TurnOverview(
        nodes=[
            _node("INC0004821", "servicenow-ticket-agent", type="Incident", system="ServiceNow"),
            _node("pl_orders_daily", "servicenow-ticket-agent", type="Pipeline run", system="Data Factory"),
            _node("RawLoad", "servicenow-ticket-agent", type="Activity", system="data factory", failed=True),
            _node("txn_load", "servicenow-ticket-agent", type="Notebook run", system="Databricks"),
        ],
    )
    kept = _checked(overview)["nodes"]
    assert [(node["label"], node["agent"]) for node in kept] == [
        ("INC0004821", "servicenow-ticket-agent"),
        ("pl_orders_daily", "adf-agent"),
        ("RawLoad", "adf-agent"),
    ], "no Databricks stop without a Databricks lookup; ADF's stops are ADF's"
    with_databricks = _checked(overview, _with_databricks())["nodes"]
    assert [(node["label"], node["agent"]) for node in with_databricks][-1] == ("txn_load", "databricks-agent")
    # A system no single agent owns keeps the model's (running) agent.
    other = TurnOverview(
        nodes=[_node("Runbook", "orchestrator", system="Knowledge base"), _node("RawLoad", system="Data Factory")],
    )
    assert [node["agent"] for node in _checked(other)["nodes"]] == ["orchestrator", "adf-agent"]


def test_a_stop_naming_a_record_the_turn_does_not_have_goes() -> None:
    overview = TurnOverview(
        nodes=[
            _node("INC0009999"),
            _node("inc0004821", detail=f"run {RUN_ID}", failed=True),
            _node("RawLoad"),
        ],
    )
    kept = _checked(overview)
    assert [node["label"] for node in kept["nodes"]] == ["inc0004821", "RawLoad"]


def test_texts_are_short_stops_capped_and_details_only_where_it_failed() -> None:
    overview = TurnOverview(
        nodes=[
            _node("  "),
            *[_node(f"Step {n}", detail="y" * 400, failed=n == 2) for n in range(9)],
        ],
    )
    kept = _checked(overview)["nodes"]
    assert [node["label"] for node in kept] == [f"Step {n}" for n in range(6)]
    assert [len(node["detail"]) for node in kept] == [0, 0, 300, 0, 0, 0]


def test_the_same_thing_twice_in_a_row_is_one_stop() -> None:
    overview = TurnOverview(
        nodes=[
            _node("INC0004821", "servicenow-ticket-agent"),
            _node("pl_orders_daily", type="Pipeline run"),
            _node("PL_ORDERS_DAILY", type="Pipeline run", url=RUN_LINK, failed=True, detail="Failed"),
        ],
    )
    kept = _checked(overview)["nodes"]
    assert [node["label"] for node in kept] == ["INC0004821", "pl_orders_daily"]
    assert kept[1]["url"] == RUN_LINK and kept[1]["failed"] and kept[1]["detail"] == "Failed"


def test_a_name_shared_across_systems_is_two_stops() -> None:
    # The ADF activity and the Databricks run it started can share a name; merged,
    # the map lost its Databricks side.
    overview = TurnOverview(
        nodes=[
            _node("pl_orders_daily", type="Pipeline run", system="Data Factory"),
            _node("RawLoad", type="Activity", system="Data Factory", failed=True, detail="Failed"),
            _node("RawLoad", "databricks-agent", type="Notebook run", system="Databricks"),
            _node("txn_load", "databricks-agent", type="Notebook", system="Databricks"),
        ],
    )
    kept = _checked(overview, _with_databricks())["nodes"]
    assert [(node["label"], node["system"]) for node in kept] == [
        ("pl_orders_daily", "Data Factory"),
        ("RawLoad", "Data Factory"),
        ("RawLoad", "Databricks"),
        ("txn_load", "Databricks"),
    ]
    assert kept[1]["failed"] and not kept[2]["failed"]
    assert "two stops, one in each" in PROMPT


_GENERATED = "ADF_adf-sales_pl_orders_daily_RawLoad_5b0012a8-1c2d-4e5f-9a0b-123456789abc"


def test_a_databricks_run_data_factory_named_is_shown_by_its_activity() -> None:
    def labels(*nodes: Node) -> list[str]:
        overview = TurnOverview(nodes=list(nodes))
        return [node["label"] for node in _checked(overview, _with_databricks())["nodes"]]

    pipeline = _node("pl_orders_daily", type="Pipeline run", system="Data Factory")
    activity = _node("RawLoad", type="Activity", system="Data Factory", failed=True)
    run = {"agent": "databricks-agent", "type": "Notebook run", "system": "Databricks"}

    # The name ends in the activity's stop, or follows the pipeline's; else it loses only
    # its prefix and ID.
    assert labels(pipeline, activity, _node(_GENERATED, **run)) == ["pl_orders_daily", "RawLoad", "RawLoad"]
    assert labels(pipeline, _node(_GENERATED, **run)) == ["pl_orders_daily", "RawLoad"]
    assert labels(_node("INC0004821"), _node(_GENERATED, **run)) == [
        "INC0004821",
        "adf-sales_pl_orders_daily_RawLoad",
    ]
    assert labels(pipeline, activity, _node("RawLoad_5b0012a8-1c2d-4e5f-9a0b-123456789abc", **run)) == [
        "pl_orders_daily",
        "RawLoad",
        "RawLoad",
    ]
    # Any other name ending in an ID is the thing's own.
    own = "tmp_5b0012a8-1c2d-4e5f-9a0b-123456789abc"
    assert labels(pipeline, _node(own, **run)) == ["pl_orders_daily", own]
    assert "named after its notebook" in PROMPT and "ADF_ then the factory" in PROMPT


def test_fewer_than_two_nodes_is_saved_as_failed() -> None:
    for nodes in ([], [_node("RawLoad")], [_node("RawLoad"), _node("INC0009999")]):
        _, store = _after_agent(_delegated(), _FakeModel(reply=TurnOverview(nodes=nodes)))
        assert _saved(store) == {"owner": OWNER, "status": "failed"}, nodes


# -- reading it ------------------------------------------------------------------------


def _read(store: Any, caller: str | None, thread_id: str = THREAD, key: str = "final") -> Any:
    async def get_store() -> Any:
        return store

    (route,) = create_overviews_router(get_store=get_store).routes
    request = SimpleNamespace(user=SimpleNamespace(identity=caller)) if caller else SimpleNamespace()
    try:
        return asyncio.run(route.endpoint(thread_id, key, request))
    except Exception as exc:  # HTTPException
        return getattr(exc, "status_code", exc)


def test_only_the_owner_reads_an_overview() -> None:
    _, store = _after_agent(_delegated(), _FakeModel())
    read = _read(store, OWNER, thread_id=THREAD.upper())
    assert read["status"] == "ready" and read["overview"]["nodes"][0]["label"] == "INC0004821"
    assert _read(store, "user:someone-else") == 404
    assert _read(store, None) == 404
    assert _read(store, OWNER, key="other") == 404
    assert _read(store, OWNER, thread_id="not-a-thread") == 404
    assert _read(store, OWNER, key="../x/y") == 404


def test_a_pending_overview_reads_pending_then_failed_once_stale() -> None:
    store = InMemoryStore()
    store.put((OVERVIEW_NAMESPACE, THREAD), "final", {"owner": OWNER, "status": "pending"})
    assert _read(store, OWNER) == {"status": "pending", "overview": None}
    saved = route_mod._PENDING_SECONDS
    route_mod._PENDING_SECONDS = -1
    try:
        assert _read(store, OWNER) == {"status": "failed", "overview": None}
    finally:
        route_mod._PENDING_SECONDS = saved


def test_the_route_is_on_the_app() -> None:
    from v1.api.main import app

    assert any(getattr(r, "path", "") == "/overviews/{thread_id}/{message_id}" for r in app.routes)


def test_deleting_a_conversation_deletes_its_overviews_and_nothing_else() -> None:
    store = InMemoryStore()
    other = str(uuid.uuid4())
    for i in range(130):  # more than one page of the store's search
        store.put((OVERVIEW_NAMESPACE, THREAD), f"m{i}", {"owner": OWNER, "status": "ready"})
    store.put((OVERVIEW_NAMESPACE, other), "keep", {"owner": OWNER, "status": "ready"})
    store.put((CONTEXT_NAMESPACE, THREAD), "/note.md", {"content": "x"})

    async def platform(scope: dict, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 204, "headers": []})

    async def send(_message: dict) -> None:
        return None

    async def get_store() -> Any:
        return store

    middleware = DeleteThreadContextMiddleware(platform, get_store=get_store)
    asyncio.run(middleware({"type": "http", "method": "DELETE", "path": f"/threads/{THREAD}"}, None, send))
    assert store.search((OVERVIEW_NAMESPACE, THREAD), limit=200) == []
    assert store.search((CONTEXT_NAMESPACE, THREAD)) == []
    assert [item.key for item in store.search((OVERVIEW_NAMESPACE, other))] == ["keep"]


# -- wiring ----------------------------------------------------------------------------


def _built_with(deployment: str | None) -> dict[str, Any]:
    saved = agent_mod.settings.turn_overview_deployment
    agent_mod.settings.turn_overview_deployment = deployment
    try:
        return _built("gpt-5.2")
    finally:
        agent_mod.settings.turn_overview_deployment = saved


def test_wired_on_the_orchestrator_only_when_a_deployment_is_set() -> None:
    for off in (None, "", "  "):
        kinds = [type(m).__name__ for m in _built_with(off)["middleware"]]
        assert "TurnOverviewMiddleware" not in kinds, repr(off)
    built = _built_with("gpt-5.2")
    kinds = [type(m).__name__ for m in built["middleware"]]
    assert kinds.count("TurnOverviewMiddleware") == 1
    # Before the summary, so its after_agent runs after the summary's and the two
    # never call the deployment at once; Citations' after_agent runs before both.
    overview, summary, citations = (
        kinds.index(name) for name in ("TurnOverviewMiddleware", "AnswerSummaryMiddleware", "CitationsMiddleware")
    )
    assert overview + 1 == summary == citations - 1
    for spec in built["subagents"]:
        assert not any(isinstance(m, TurnOverviewMiddleware) for m in spec["middleware"])


def test_the_overview_model_sends_no_temperature() -> None:
    assert Settings.model_fields["turn_overview_deployment"].default is None
    assert Settings.model_fields["turn_overview_reasoning_effort"].default == "none"
    settings = agent_mod.settings
    names = ("turn_overview_deployment", "turn_overview_reasoning_effort", "use_managed_identity")
    saved = {name: getattr(settings, name) for name in names}
    saved_model = agent_mod._turn_overview_model
    try:
        settings.turn_overview_deployment = "gpt-5.2"
        settings.use_managed_identity = False
        for effort, sent in (("none", "none"), (" ", None)):
            settings.turn_overview_reasoning_effort = effort
            agent_mod._turn_overview_model = None
            model = agent_mod.get_turn_overview_model()
            assert agent_mod.get_turn_overview_model() is model
            assert model.deployment_name == "gpt-5.2"
            payload = model._get_request_payload([HumanMessage(QUESTION)])
            assert "temperature" not in payload
            assert payload.get("reasoning_effort") == sent
            assert payload["max_completion_tokens"] == 4000
    finally:
        for name, value in saved.items():
            setattr(settings, name, value)
        agent_mod._turn_overview_model = saved_model


def test_the_flag_never_goes_back_to_the_model() -> None:
    answer = AIMessage(LONG, id="a1", additional_kwargs={"overview": True})
    payload = _stand_in_model([])._get_request_payload([HumanMessage(QUESTION), answer])
    assert "overview" not in str(payload)


def test_in_the_agent_the_flag_and_the_summary_both_ride_on_the_answer() -> None:
    model = _stand_in_model([AIMessage(LONG + FOLLOW_UPS)])
    drawer = _FakeModel(
        reply=TurnOverview(nodes=[_node("Search"), _node("Answer")])
    )
    thread_id = str(uuid.uuid4())
    config = _caller_config(thread_id=thread_id)
    store = InMemoryStore()
    names = ("answer_summary_deployment", "turn_overview_deployment")
    saved = (agent_mod.get_azure_chat_model, *(getattr(agent_mod.settings, n) for n in names))
    agent_mod.get_azure_chat_model = lambda: model
    for name in names:
        setattr(agent_mod.settings, name, "gpt-5.2")

    async def scenario() -> tuple[Any, list[Any]]:
        graph = agent_mod._build_agent_sync(InMemorySaver(), store)
        async for _ in graph.astream(_user(QUESTION), config):
            pass
        await asyncio.gather(*turn_overview._RUNNING)
        return graph, (await graph.aget_state(config)).values["messages"]

    try:
        with _summary_model(_FakeSummaryModel()), _overview_model(drawer):
            graph, messages = asyncio.run(scenario())
    finally:
        agent_mod.get_azure_chat_model = saved[0]
        for name, value in zip(names, saved[1:]):
            setattr(agent_mod.settings, name, value)

    assert "TurnOverviewMiddleware.after_agent" in graph.nodes
    _, answer = messages
    assert answer.content == LONG + FOLLOW_UPS
    assert answer.additional_kwargs["overview"] is True
    assert answer.additional_kwargs["answer_summary"] == SUMMARY
    saved_overview = store.get((OVERVIEW_NAMESPACE, thread_id), answer.id).value
    assert saved_overview["owner"] == "user:tester" and saved_overview["status"] == "ready"
    assert [node["label"] for node in saved_overview["overview"]["nodes"]] == ["Search", "Answer"]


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
