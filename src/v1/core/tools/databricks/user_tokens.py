"""Users' Databricks tokens, for DATABRICKS_CONFIG's ``auth_mode: "obo"`` with JWT auth.

At sign-in (``v1.utils.auth``) a caller allowed the databricks-agent has their access token
exchanged on their behalf (Entra OBO) for a Databricks token, kept in this process by the
caller's hashed identity until it expires; the tools read it back with :func:`get`. A token
never goes into the run config or a log line. Lost on restart, not shared between replicas.
"""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
import weakref
from collections import OrderedDict
from typing import Any

from v1.core.config import Settings, get_settings
from v1.utils.graph_groups import acquire_obo_token

logger = logging.getLogger(__name__)

# A token this close to expiry counts as gone (see expiry_margin_seconds).
EXPIRY_MARGIN_SECONDS = 120
# Sign-in refreshes a token with less than this left: the token a run starts with must last
# the whole run, and Entra issues Databricks tokens for 60-90 minutes.
REFRESH_BEFORE_SECONDS = 1800
# After a failed exchange, sign-in doesn't retry for this user for this long.
FAILURE_BACKOFF_SECONDS = 300
_CACHE_MAX = 10_000
_PRUNE_INTERVAL_SECONDS = 60
# Bound on the sign-in exchange, so a slow Entra can't stall sign-in.
_OBO_TIMEOUT_SECONDS = 5.0

_lock = threading.Lock()
# identity -> (token, expires_at), least recently stored first.
_tokens: OrderedDict[str, tuple[str, float]] = OrderedDict()
# identity -> when sign-in may try the exchange again.
_failed_until: OrderedDict[str, float] = OrderedDict()
# One exchange at a time per identity; a lock lives while a request holds or awaits it.
_exchanges: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_last_prune = 0.0


def stores_tokens(settings: Settings | None = None) -> bool:
    """Whether Databricks calls use users' kept tokens (``Settings.databricks_obo_mode``)."""

    return (settings or get_settings()).databricks_obo_mode


def expiry_margin_seconds(settings: Settings | None = None) -> float:
    """How long a token must still be valid for a tool to use it: the longest tool
    timeout plus a minute, and never under :data:`EXPIRY_MARGIN_SECONDS`."""

    settings = settings or get_settings()
    longest = settings.databricks_longest_timeout_seconds
    return max(float(EXPIRY_MARGIN_SECONDS), math.ceil(longest) + 60.0)


def _remember(cache: OrderedDict[str, Any], key: str, value: Any) -> None:
    with _lock:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > _CACHE_MAX:
            cache.popitem(last=False)


async def put(identity: str, token: str, expires_at: float) -> None:
    """Keep ``token`` for ``identity`` until ``expires_at`` (epoch seconds)."""

    _remember(_tokens, identity, (token, expires_at))


async def get(identity: str) -> str | None:
    """The caller's Databricks token, or None if absent or too close to expiry (then dropped)."""

    with _lock:
        found = _tokens.get(identity)
        if found is not None and found[1] - time.time() <= expiry_margin_seconds():
            del _tokens[identity]
            return None
    return found[0] if found else None


def settled(identity: str) -> bool:
    """Whether sign-in has nothing to do for ``identity``: its kept token has more than
    :data:`REFRESH_BEFORE_SECONDS` left, or a failed exchange is backing off."""

    now = time.time()
    with _lock:
        found = _tokens.get(identity)
        until = _failed_until.get(identity)
    return (found is not None and found[1] - now > REFRESH_BEFORE_SECONDS) or (
        until is not None and now < until
    )


def _prune(now: float) -> None:
    """At most once per :data:`_PRUNE_INTERVAL_SECONDS`, drop tokens too close to expiry
    for any tool and finished backoffs."""

    global _last_prune
    if now - _last_prune < _PRUNE_INTERVAL_SECONDS:
        return
    _last_prune = now
    unusable = now + expiry_margin_seconds()
    with _lock:
        for identity in [i for i, (_, exp) in _tokens.items() if exp <= unusable]:
            del _tokens[identity]
        for identity in [i for i, until in _failed_until.items() if until <= now]:
            del _failed_until[identity]


async def refresh_on_sign_in(identity: str, user_assertion: str) -> None:
    """Exchange (OBO) and keep a Databricks token for ``identity`` unless one is fresh.

    One exchange at a time per identity, none for :data:`FAILURE_BACKOFF_SECONDS` after
    one fails. Best-effort: a failure is logged (error class only) and swallowed.
    """

    _prune(time.time())
    if settled(identity):
        return
    lock = _exchanges.setdefault(identity, asyncio.Lock())
    try:
        async with lock:
            if settled(identity):
                return
            result = await asyncio.to_thread(
                acquire_obo_token,
                user_assertion,
                get_settings().databricks_scope,
                _OBO_TIMEOUT_SECONDS,
            )
            if result.expires_at - time.time() <= expiry_margin_seconds():
                raise ValueError("short_lived_token")
            await put(identity, result.token, result.expires_at)
    except Exception as exc:  # noqa: BLE001 - sign-in must not fail because of Databricks
        _remember(_failed_until, identity, time.time() + FAILURE_BACKOFF_SECONDS)
        error = "short_lived_token" if str(exc) == "short_lived_token" else type(exc).__name__
        logger.warning("databricks_obo_failed identity=%s error=%s", identity, error)


__all__ = ["expiry_margin_seconds", "get", "put", "refresh_on_sign_in", "settled", "stores_tokens"]
