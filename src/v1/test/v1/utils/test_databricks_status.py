"""Tests for the Databricks status lines (``v1.core.tools.databricks.status``).

No LangGraph run is needed: ``get_stream_writer`` is replaced on the status module.
Runs standalone (``python test_databricks_status.py``).
"""

from __future__ import annotations

import contextlib

from databricks_test_support import run_tests

import v1.core.tools.databricks.status as status
from v1.core.tools.databricks.status import emit_status


@contextlib.contextmanager
def _stream_writer(get_writer):
    """Replace ``get_stream_writer`` on the status module for the block."""
    saved = status.get_stream_writer
    status.get_stream_writer = get_writer
    try:
        yield
    finally:
        status.get_stream_writer = saved


def test_emit_status_sends_a_status_line() -> None:
    sent: list[dict] = []
    with _stream_writer(lambda: sent.append):
        emit_status("Searching tables…")
        emit_status("Running query…")
    assert sent == [
        {"type": "status", "text": "Searching tables…"},
        {"type": "status", "text": "Running query…"},
    ]


def test_emit_status_outside_a_run_is_a_noop() -> None:
    # The real get_stream_writer raises outside a run; emit_status swallows it.
    emit_status("Running query…")


def test_emit_status_never_raises() -> None:
    def no_run() -> None:
        raise RuntimeError("Called get_config outside of a runnable context")

    with _stream_writer(no_run):
        emit_status("Running query…")

    def broken(_: dict) -> None:
        raise ValueError("stream closed")

    with _stream_writer(lambda: broken):
        emit_status("Running query…")


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
