"""One tool call per orchestrator step.

The orchestrator prompt says to call one capability at a time, never two in the
same step, even when they look independent: wait for each result and feed it
into the next. The model does not always do so. Seen on stage and locally, asked
to "get the details of ADF run X and have Databricks investigate the notebook run
behind that failure", it handed the ADF agent and the Databricks agent their
tasks in one step. The Databricks agent then started before the ADF agent had
looked the run up, so it had no run to investigate: nothing in its task, and
nothing yet in the shared context (``/context/``) for it to read.

This middleware asks the model API for at most one tool call per response
(``parallel_tool_calls=False``) on every orchestrator model call. Every request
that needs several capabilities becomes the sequence the prompt asks for: each
hand-over is written after the previous result is in, and starts once the
records the previous one saved are in ``/context/``. Nothing the model writes is
changed or dropped.

Orchestrator only. Subagents batch on purpose (several knowledge-base numbers in
one turn, a skill read alongside the first tool call).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse,
)


def _sequential(request: ModelRequest) -> ModelRequest:
    # The API rejects parallel_tool_calls on a request that carries no tools.
    if not request.tools:
        return request
    return request.override(model_settings={**request.model_settings, "parallel_tool_calls": False})


class SequentialToolCallsMiddleware(AgentMiddleware):
    """Bind the model with ``parallel_tool_calls=False`` on every call that offers tools."""

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        return handler(_sequential(request))

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        return await handler(_sequential(request))


__all__ = ["SequentialToolCallsMiddleware"]
