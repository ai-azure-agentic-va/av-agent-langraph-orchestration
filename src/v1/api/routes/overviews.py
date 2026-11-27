"""A turn's overview for the UI (``v1.core.middlewares.turn_overview``).

``GET /overviews/{thread_id}/{message_id}`` returns ``{"status": "pending" | "ready"
| "failed", "overview": {...} | null}`` to the overview's owner. Anyone else, and a
turn without an overview, get 404, so whether one exists stays private. The store
API itself stays closed to callers (``v1.utils.auth`` denies it): this route reads
the platform's store directly. A pending entry older than ``_PENDING_SECONDS`` is
reported failed: the process that was drawing it is gone.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from langgraph.store.base import BaseStore

from v1.api.thread_context import platform_store
from v1.core.middlewares.turn_overview import OVERVIEW_NAMESPACE

logger = logging.getLogger(__name__)

_THREAD_ID = re.compile(r"[0-9a-fA-F-]{36}")
_MESSAGE_ID = re.compile(r"[\w.:-]{1,200}")
# Well past the overview call's own timeout.
_PENDING_SECONDS = 120


def _caller(request: Request) -> str | None:
    try:
        identity = getattr(request.user, "identity", None)
    except Exception:  # no authenticated user on the connection
        return None
    return str(identity) if identity else None


def create_overviews_router(
    get_store: Callable[[], Awaitable[BaseStore]] = platform_store,
) -> APIRouter:
    """Build the /overviews router. Authentication is LangGraph's: custom routes are
    covered because ``http.enable_custom_route_auth`` is true in langgraph.json."""

    router = APIRouter(prefix="/overviews", tags=["overviews"])

    @router.get("/{thread_id}/{message_id}")
    async def get_overview(thread_id: str, message_id: str, request: Request) -> dict[str, Any]:
        caller = _caller(request)
        if (
            caller is None
            or not _THREAD_ID.fullmatch(thread_id)
            or not _MESSAGE_ID.fullmatch(message_id)
        ):
            raise HTTPException(status_code=404)
        store = await get_store()
        item = await store.aget((OVERVIEW_NAMESPACE, thread_id.lower()), message_id)
        if item is None or item.value.get("owner") != caller:
            raise HTTPException(status_code=404)
        status = item.value.get("status")
        if status == "pending":
            age = (datetime.now(UTC) - item.updated_at).total_seconds()
            if age > _PENDING_SECONDS:
                status = "failed"
        if status not in ("pending", "ready", "failed"):
            status = "failed"
        overview = item.value.get("overview") if status == "ready" else None
        return {"status": status, "overview": overview}

    return router


__all__ = ["create_overviews_router"]
