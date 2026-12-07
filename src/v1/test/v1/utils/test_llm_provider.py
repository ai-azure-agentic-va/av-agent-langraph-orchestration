"""Tests for AI_LLM_PROVIDER: the Azure OpenAI deployment or a Claude deployment in
the same Azure AI Foundry resource answers the chat calls.

Covers the setting, the Claude client v1.core.agent builds on the shared settings
(checked through its Foundry client and the request payload langchain-anthropic
would send, so no network is needed), and Anthropic prompt caching: on for Claude,
off for Azure OpenAI, with no general-purpose subagent on either, through a real
orchestrator build.

Runs standalone (``python test_llm_provider.py``) or under pytest.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import anthropic
from anthropic._models import FinalRequestOptions
from deepagents.profiles.harness.harness_profiles import _harness_profile_for_model
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import AzureChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field, ValidationError

import v1.core.agent as agent_mod
from v1.core.config import Settings
from v1.core.middlewares.safety import SAFETY_CLASSIFIER_SYSTEM_PROMPT

# The one group access-control.test.json configures (see test_patch_tool_calls.py).
_TEST_GROUP = "7e57a11a-0000-4000-8000-00000000007e"
_ENDPOINT = "https://my-foundry.cognitiveservices.azure.com"
_AZURE = {
    "azure_endpoint": "https://dummy.openai.azure.com",
    "azure_deployment": "gpt-test",
    "api_version": "2024-10-21",
    "api_key": "dummy-key",
}


@contextmanager
def _settings(**overrides: Any) -> Iterator[None]:
    """These settings on the agent module's shared Settings, with its model
    singletons reset before and after."""

    settings = agent_mod.settings
    saved = {name: getattr(settings, name) for name in overrides}

    def _reset() -> None:
        for name in ("_chat_model", "_answer_summary_model", "_turn_overview_model"):
            setattr(agent_mod, name, None)

    _reset()
    for name, value in overrides.items():
        setattr(settings, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(settings, name, value)
        _reset()


def _claude(**overrides: Any) -> Any:
    return _settings(ai_llm_provider="anthropic", endpoint=_ENDPOINT, **overrides)


def _payload(model: Any, messages: list[BaseMessage] | None = None) -> dict[str, Any]:
    """The request body langchain-anthropic would send."""

    return model._get_request_payload(messages or [HumanMessage("hi")])


def _effort(payload: dict[str, Any]) -> str | None:
    return (payload.get("output_config") or {}).get("effort")


def test_defaults() -> None:
    s = Settings(_env_file=None)
    assert s.ai_llm_provider == "azure_openai" and not s.anthropic_enabled
    assert s.anthropic_model == "claude-sonnet-5-5"
    assert s.ai_llm_default_max_tokens == 50000


def test_provider_is_normalised_and_checked() -> None:
    assert Settings(_env_file=None, AI_LLM_PROVIDER=" Anthropic ").anthropic_enabled
    assert Settings(_env_file=None, AI_LLM_PROVIDER="").ai_llm_provider == "azure_openai"
    try:
        Settings(_env_file=None, AI_LLM_PROVIDER="openai")
    except ValidationError:
        return
    raise AssertionError("an unknown provider was accepted")


def test_claude_chat_model_on_the_shared_settings() -> None:
    with _claude(ai_llm_reasoning_effort="none"):
        model = agent_mod.build_azure_chat_model()
        payload = _payload(model)
    assert isinstance(model, agent_mod.FoundryChatAnthropic)
    assert payload["model"] == "claude-sonnet-5-5", "the deployment name"
    assert payload["max_tokens"] == 50000
    assert _effort(payload) == "medium", "'none' is medium, whatever the model's default"
    assert "temperature" not in payload, "Claude 400s on any temperature"
    assert payload["thinking"] == {
        "type": "adaptive",
        "display": "omitted",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    assert payload["betas"] == ["thinking-binding-controls-2026-08-01"]
    # Summarization keeps today's budget instead of 85% of Claude's 1M window.
    assert model.profile["max_input_tokens"] == agent_mod._DEFAULT_MAX_INPUT_TOKENS

    with _claude(ai_llm_reasoning_effort=" Medium "):
        assert _effort(_payload(agent_mod.build_azure_chat_model())) == "medium"


def _headers(client: Any) -> dict[str, Any]:
    """The auth headers ``client`` would put on a request."""

    options = FinalRequestOptions.construct(method="post", url="/v1/messages")
    prepared = client._prepare_options(options)
    if asyncio.iscoroutine(prepared):
        prepared = asyncio.run(prepared)
    return dict(prepared.headers)


def test_foundry_client_signs_in_like_azure_openai() -> None:
    async def _async_token() -> str:
        return "mi-token-async"

    saved = agent_mod._auth_kwargs
    try:
        # The managed identity (what _auth_kwargs gives AzureChatOpenAI): a bearer token,
        # whatever Anthropic key may sit in the environment.
        agent_mod._auth_kwargs = lambda: {
            "azure_ad_token_provider": lambda: "mi-token",
            "azure_ad_async_token_provider": _async_token,
        }
        with _claude():
            model = agent_mod.build_azure_chat_model()
            sync, async_ = model._client, model._async_client
        assert isinstance(sync, anthropic.AnthropicFoundry)
        assert isinstance(async_, anthropic.AsyncAnthropicFoundry)
        for client in (sync, async_):
            assert str(client.base_url) == "https://my-foundry.services.ai.azure.com/anthropic/"
            # A call Foundry never answers times out and is retried; it doesn't hang.
            assert client.timeout == 120.0 and client.max_retries == 2
        for client, token in ((sync, "mi-token"), (async_, "mi-token-async")):
            headers = _headers(client)
            assert headers.get("Authorization") == f"Bearer {token}"
            assert "x-api-key" not in headers, "no Anthropic key is sent"

        # No managed identity: the resource key, as AzureChatOpenAI uses.
        agent_mod._auth_kwargs = lambda: {"api_key": "resource-key"}
        with _claude():
            headers = _headers(agent_mod.build_azure_chat_model()._async_client)
        assert headers.get("x-api-key") == "resource-key"
        assert "Authorization" not in headers
    finally:
        agent_mod._auth_kwargs = saved


def test_missing_endpoint_fails_the_build() -> None:
    with _settings(ai_llm_provider="anthropic", endpoint=None):
        try:
            agent_mod.build_azure_chat_model()
        except RuntimeError as exc:
            assert "AZURE_OPENAI_ENDPOINT" in str(exc)
        else:
            raise AssertionError("built a Claude client with no Foundry resource")


def test_earlier_thinking_is_sent_back() -> None:
    # Claude's reasoning between tool calls lives in these blocks. Sent back, it carries over;
    # one whose history this backend later rewrote is dropped by the API (drop_block), not
    # failed. Checked on Foundry: 200, input_transformations thinking_dropped.
    thinking = {"type": "thinking", "thinking": "", "signature": "sig"}
    history = [
        HumanMessage("q1"),
        AIMessage(content=[thinking, {"type": "text", "text": "Answer one."}]),
        HumanMessage("q2"),
        AIMessage(
            content=[thinking, {"type": "tool_use", "id": "c1", "name": "t", "input": {}}],
            tool_calls=[{"name": "t", "args": {}, "id": "c1"}],
        ),
        ToolMessage("result", tool_call_id="c1"),
    ]
    with _claude():
        payload = _payload(agent_mod.build_azure_chat_model(), history)
    blocks = [
        block
        for message in payload["messages"]
        if message["role"] == "assistant"
        for block in message["content"]
    ]
    assert [b["type"] for b in blocks] == ["thinking", "text", "thinking", "tool_use"]
    assert all(b["signature"] == "sig" for b in blocks if b["type"] == "thinking")


def test_summary_and_overview_use_anthropic_model_and_their_efforts() -> None:
    with _claude(
        anthropic_model="claude-opus-5-5",
        answer_summary_reasoning_effort="low",
        turn_overview_reasoning_effort="none",
    ):
        summary = _payload(agent_mod.get_answer_summary_model())
        overview = _payload(agent_mod.get_turn_overview_model())
    assert summary["model"] == overview["model"] == "claude-opus-5-5"
    assert _effort(summary) == "low"
    assert _effort(overview) == "medium"


def test_caching_profile_per_provider() -> None:
    agent_mod._ensure_harness_profiles_registered()
    claude = _harness_profile_for_model(
        agent_mod.FoundryChatAnthropic(model="claude-opus-5-5", foundry_resource="x"), None
    )
    azure = _harness_profile_for_model(AzureChatOpenAI(**_AZURE), None)
    assert "AnthropicPromptCachingMiddleware" not in claude.excluded_middleware
    assert "AnthropicPromptCachingMiddleware" in azure.excluded_middleware
    for profile in (claude, azure):
        assert profile.general_purpose_subagent.enabled is False, "a GP subagent came back"


# --- A real orchestrator build on each provider -------------------------------


def _reply(model: Any, messages: list[BaseMessage], kwargs: dict[str, Any]) -> ChatResult:
    first = messages[0] if messages else None
    if isinstance(first, SystemMessage) and first.content == SAFETY_CLASSIFIER_SYSTEM_PROMPT:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ALLOW"))])
    model.calls.append(dict(kwargs))
    return ChatResult(generations=[ChatGeneration(message=AIMessage(content="Done."))])


class _ClaudeStandIn(agent_mod.FoundryChatAnthropic):
    """The Foundry Claude model, never touching the network; records each call."""

    calls: list[Any] = Field(default_factory=list)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return _reply(self, messages, kwargs)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return _reply(self, messages, kwargs)


class _AzureStandIn(AzureChatOpenAI):
    calls: list[Any] = Field(default_factory=list)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return _reply(self, messages, kwargs)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return _reply(self, messages, kwargs)


def _one_turn(model: Any, provider: str) -> None:
    saved = agent_mod.get_azure_chat_model
    agent_mod.get_azure_chat_model = lambda: model
    config = {
        "configurable": {
            "thread_id": f"provider-{provider}",
            "langgraph_auth_user": {"identity": "user:tester", "groups": [_TEST_GROUP]},
        }
    }
    try:
        with _settings(ai_llm_provider=provider):
            graph = agent_mod._build_agent_sync(InMemorySaver())
            asyncio.run(graph.ainvoke({"messages": [{"role": "user", "content": "Hi"}]}, config))
    finally:
        agent_mod.get_azure_chat_model = saved


def test_claude_orchestrator_caches_its_prompt() -> None:
    model = _ClaudeStandIn(model="claude-opus-5-5", foundry_resource="x", disable_streaming=True)
    _one_turn(model, "anthropic")
    assert model.calls, "the orchestrator never called the model"
    assert all(c.get("cache_control", {}).get("type") == "ephemeral" for c in model.calls), (
        "AnthropicPromptCachingMiddleware did not run: is it excluded for 'anthropic'?"
    )


def test_azure_orchestrator_does_not() -> None:
    model = _AzureStandIn(**_AZURE, disable_streaming=True)
    _one_turn(model, "azure_openai")
    assert model.calls, "the orchestrator never called the model"
    assert all("cache_control" not in c for c in model.calls)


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
