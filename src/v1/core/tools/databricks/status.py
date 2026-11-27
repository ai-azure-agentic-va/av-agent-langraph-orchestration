"""Status lines from the Databricks tools ("Running the query…"), sent on the run's stream."""

import logging

from langgraph.config import get_stream_writer

# ``get_stream_writer`` is looked up on this module at call time so tests can replace it.

logger = logging.getLogger(__name__)


def emit_status(text: str) -> None:
    """Send a status line to the UI; a no-op outside a run. Never raises."""
    try:
        get_stream_writer()({"type": "status", "text": text})
    except Exception as exc:  # noqa: BLE001 - status is best-effort; never fail a tool over it
        # Outside a LangGraph run ``get_stream_writer`` raises; that is the expected no-op case.
        logger.debug("databricks_status_not_sent error=%s", type(exc).__name__)


__all__ = ["emit_status"]
