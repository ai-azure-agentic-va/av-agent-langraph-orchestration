"""Delete a conversation's shared context and overviews when it is deleted.

The files (``/context/``, see ``v1.core.middlewares.shared_context``) and the turn
overviews (``v1.core.middlewares.turn_overview``) live in the LangGraph store, which
the platform does not tie to threads: deleting a thread leaves them. langgraph-api has no hook for a deleted thread, so this ASGI
middleware watches ``DELETE /threads/{thread_id}`` and, once the platform has
answered it with success, deletes the files stored under that thread's id.

It acts only after a successful answer, so only a delete the platform authorized
(the thread's owner, see ``v1.utils.auth``) and carried out removes files. Custom
app middleware wraps every route, the platform's included, unless
``http.middleware_order`` is ``auth_first`` in langgraph.json (it is not set). A
failure here is logged; the thread is already deleted. ``POST /threads/prune``
and thread TTL sweeps are not covered: the app uses neither.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from langgraph.store.base import BaseStore

from v1.core.middlewares.shared_context import delete_thread_context
from v1.core.middlewares.turn_overview import delete_thread_overviews

logger = logging.getLogger(__name__)

_THREAD_PATH = re.compile(r"\A/threads/([0-9a-fA-F-]{36})/?\Z")

ASGIApp = Callable[
    [dict, Callable[[], Awaitable[dict]], Callable[[dict], Awaitable[None]]], Awaitable[None]
]


async def platform_store() -> BaseStore:
    from langgraph_api.store import get_store  # the platform's own; not a dependency here

    return await get_store()


class DeleteThreadContextMiddleware:
    """After a successful ``DELETE /threads/{id}``, delete that thread's shared context."""

    def __init__(
        self, app: ASGIApp, get_store: Callable[[], Awaitable[BaseStore]] = platform_store
    ):
        self.app = app
        self.get_store = get_store

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        match = None
        if scope.get("type") == "http" and scope.get("method") == "DELETE":
            match = _THREAD_PATH.match(scope.get("path") or "")
        if match is None:
            await self.app(scope, receive, send)
            return

        status = 0

        async def send_and_note_status(message: dict) -> None:
            nonlocal status
            if message.get("type") == "http.response.start":
                status = int(message.get("status") or 0)
            await send(message)

        await self.app(scope, receive, send_and_note_status)
        if not 200 <= status < 300:
            return
        thread_id = match.group(1).lower()
        for what, delete in (
            ("shared context file(s)", delete_thread_context),
            ("turn overview(s)", delete_thread_overviews),
        ):
            try:
                deleted = await delete(await self.get_store(), thread_id)
            except Exception:  # the thread is gone either way
                logger.warning("Could not delete the %s of thread %s", what, thread_id, exc_info=True)
                continue
            if deleted:
                logger.info("Deleted %d %s with thread %s", deleted, what, thread_id)


__all__ = ["DeleteThreadContextMiddleware", "platform_store"]
