"""Tests for run/job reference parsing (ported from databricks-agent ``test_refs.py``).

Pure: no I/O. Runs standalone (``python test_databricks_jobs_refs.py``).
"""

from __future__ import annotations

from databricks_test_support import run_tests

from v1.core.tools.databricks.jobs.refs import is_job_link, link_host, parse_job_id, parse_run_ref

HOST = "https://adb-123.azuredatabricks.net"


def test_url_forms() -> None:
    cases = [
        ("987654", 987654),
        (" 987654 ", 987654),
        (f"{HOST}/jobs/12/runs/987654", 987654),
        (f"{HOST}/jobs/12/runs/987654/", 987654),
        (f"{HOST}/jobs/12/runs/987654?o=123456", 987654),
        ("https://ADB-123.azuredatabricks.net/jobs/12/runs/987654", 987654),
        (f"{HOST}/?o=123#job/12/run/987654", 987654),
    ]
    for text, run_id in cases:
        assert parse_run_ref(text, HOST) == run_id, text


def test_host_without_scheme_matches() -> None:
    assert parse_run_ref(f"{HOST}/jobs/1/runs/2", "adb-123.azuredatabricks.net") == 2


def test_foreign_or_malformed_urls_rejected() -> None:
    cases = [
        "https://adb-999.azuredatabricks.net/jobs/12/runs/987654",  # foreign workspace
        "http://adb-123.azuredatabricks.net/jobs/12/runs/987654",  # not https
        f"{HOST}/jobs/12/runs/abc",
        f"{HOST}/jobs/12",
        f"{HOST}/sql/editor",
        "12abc",
        "-5",
        "0",
        "9" * 20,
        "",
        "run 42",
    ]
    for text in cases:
        assert parse_run_ref(text, HOST) is None, text


def test_urls_need_a_known_host() -> None:
    assert parse_run_ref(f"{HOST}/jobs/12/runs/987654", None) is None
    assert parse_run_ref("987654", None) == 987654


def test_job_id_or_name() -> None:
    assert parse_job_id(" 42 ") == 42
    assert parse_job_id("nightly claims load") is None


def test_job_link_is_a_job_id_on_this_workspace() -> None:
    """A job page link (``/jobs/<job_id>``) on the chat's workspace gives its job ID."""

    for text in (
        f"{HOST}/jobs/512345678901234?o=2345678901234567",
        f"{HOST}/jobs/512345678901234/",
        " https://ADB-123.azuredatabricks.net/jobs/512345678901234 ",
    ):
        assert parse_job_id(text, HOST) == 512345678901234, text
    for text, host in (
        ("https://adb-999.azuredatabricks.net/jobs/42", HOST),  # another workspace
        (f"{HOST}/jobs/42", None),  # no known host
        ("http://adb-123.azuredatabricks.net/jobs/42", HOST),  # not https
        (f"{HOST}/jobs/42/runs/7", HOST),  # a run link
        (f"{HOST}/jobs/abc", HOST),
    ):
        assert parse_job_id(text, host) is None, text


def test_is_job_link() -> None:
    assert is_job_link("https://adb-999.azuredatabricks.net/jobs/42?o=1")
    for text in ("42", f"{HOST}/jobs/42/runs/7", f"{HOST}/?o=1#job/42/run/7", "nightly load"):
        assert not is_job_link(text), text


def test_link_host() -> None:
    cases = [
        (f"{HOST}/jobs/12/runs/987654", "adb-123.azuredatabricks.net"),
        (f" {HOST}/jobs/12/runs/987654/?o=1 ", "adb-123.azuredatabricks.net"),
        ("https://ADB-999.azuredatabricks.net/jobs/1/runs/2", "adb-999.azuredatabricks.net"),
        ("https://adb-999.azuredatabricks.net/?o=1#job/12/run/9", "adb-999.azuredatabricks.net"),
        ("987654", None),  # a bare run ID has no host
        ("http://adb-999.azuredatabricks.net/jobs/1/runs/2", None),  # not https
        (f"{HOST}/jobs/12", None),  # not a run link
        (f"{HOST}/sql/editor", None),
        ("https:///jobs/1/runs/2", None),
        ("https://[::1/jobs/1/runs/2", None),  # malformed
        ("", None),
        ("run 42", None),
    ]
    for text, host in cases:
        assert link_host(text) == host, text


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
