"""Who does which part of a request that needs several agents.

The orchestrator hands a subagent the user's request quoted verbatim, so a
subagent often reads more than its tools can do. Seen on stage: asked to "get
the details of ADF run X and have Databricks investigate the notebook run
behind that failure", the ADF agent did its part, then ended its answer with
"I can't directly run Databricks-side investigation from here (no Databricks
tools are available in this session). If you want, paste the run output...".
The orchestrator, which runs one capability per step, took that as the end of
the request, relayed it, and never handed the Databricks part to the Databricks
agent.

:class:`HandoverScopeMiddleware`, one in every agent, adds a fixed paragraph to
the end of its system message:

- a subagent does the part its tools cover and says nothing about the rest:
  never that it cannot be done, never asking the user for it;
- the orchestrator, when it can hand work over (it is offered ``task``), sees a
  request through: a part the user asked for goes to the capability that owns
  it, whatever an earlier subagent said about that part.

Neither names a capability, so it holds for every agent and every request, and
a fixed paragraph keeps the system message cacheable.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import SystemMessage

from v1.core.middlewares.access_control import ORCHESTRATOR

HANDOVER_HEADER = "=== PARTS OF A REQUEST ==="
_ORCHESTRATOR_SCOPE = (
    "A request with several parts is answered only when each part the user asked "
    "for has gone to the capability that owns it. After each result, hand the next "
    "part on, even when a subagent said that part was not its own to do or asked the "
    "user for it: a subagent only sees its own tools. Answer when every part has its "
    "result, or when no capability available to you owns a part; then say so."
)
_SUBAGENT_SCOPE = (
    "Your task may quote a user request that asks for more than your tools can do. "
    "Do the part your tools cover and report what you found. Leave the rest out of "
    "your answer: never say it cannot be done and never ask the user for it, because "
    "the assistant that handed you this task gives each part to the agent that owns it."
)


def _offered(request: ModelRequest, name: str) -> bool:
    for tool in request.tools:
        if isinstance(tool, Mapping):
            function = tool.get("function")
            tool_name = function.get("name") if isinstance(function, Mapping) else tool.get("name")
        else:
            tool_name = getattr(tool, "name", None)
        if tool_name == name:
            return True
    return False


class HandoverScopeMiddleware(AgentMiddleware):
    """Add the fixed parts-of-a-request paragraph to an agent's system message.

    The orchestrator gets its paragraph only when it is offered ``task``; a caller
    with no subagent has nothing to hand on. ``v1.core.agent`` puts it inside each
    agent's AccessControlMiddleware, so the tools it checks are the caller's.
    """

    def __init__(self, agent: str) -> None:
        super().__init__()
        self.agent = agent
        scope = _ORCHESTRATOR_SCOPE if agent == ORCHESTRATOR else _SUBAGENT_SCOPE
        self.block = f"{HANDOVER_HEADER}\n{scope}"

    def _with_scope(self, request: ModelRequest) -> ModelRequest:
        if self.agent == ORCHESTRATOR and not _offered(request, "task"):
            return request
        system = request.system_message
        existing = (system.text or "") if system is not None else ""
        content = f"{existing}\n\n{self.block}" if existing else self.block
        return request.override(system_message=SystemMessage(content=content))

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        return handler(self._with_scope(request))

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        return await handler(self._with_scope(request))


__all__ = ["HANDOVER_HEADER", "HandoverScopeMiddleware"]
