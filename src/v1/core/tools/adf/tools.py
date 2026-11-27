"""Azure Data Factory tools for the ``adf-agent`` subagent.

Authentication uses the process-wide ``DefaultAzureCredential`` through
:class:`v1.utils.azure_credentials.ThreadOffloadAsyncCredential`, so the same
code runs locally off the developer's ``az login`` session and in Azure off the
resource's managed identity. No keys or secrets are stored. Read-only tools
require a role that can read the target factory; mutation tools additionally
require write permission, reach only the callers the access-control file grants
them to, and change only the factories ``ADF_WRITE_FACTORY_ALLOWLIST`` names.

The target factory comes from ``ADF_FACTORY_MAPPING`` (friendly alias →
subscription / resource group / factory name). With a single entry it is used
automatically, so the optional ``factory`` alias each tool accepts stays empty in
normal single-factory use.

All errors (auth, permission, unknown factory, ...) are returned as
``[adf-agent]``-prefixed text so the model can read them and react, matching
the ServiceNow tools' surface-errors-to-the-model convention. The exception is
a refused or unauthorized CHANGE: the model is told only that nothing changed,
and the reason is logged (see ``_write_guard``).
"""

from __future__ import annotations

import asyncio
import difflib
import functools
import itertools
import logging
import re
import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Annotated
from urllib.parse import quote

from azure.core.exceptions import ResourceNotFoundError
from azure.mgmt.datafactory.aio import DataFactoryManagementClient
from azure.mgmt.datafactory.models import (
    RunFilterParameters,
    RunQueryFilter,
    RunQueryOrderBy,
)
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState
from langsmith import traceable

from v1.core.config import get_settings
from v1.utils.azure_credentials import ThreadOffloadAsyncCredential

logger = logging.getLogger(__name__)
settings = get_settings()

_MAX_MSG = 600  # truncate long ADF error blobs (some are full HTML pages)

_RUN_ID_HELP = "[adf-agent] Please provide a pipeline run_id (get one from list_pipeline_runs)."

# Run-listing pagination bound: 20 pages × 100 runs keeps count questions exact
# up to 2,000 runs per window while capping worst-case latency.
_RUNS_MAX_PAGES = 20

# Analytics/recovery page the WHOLE window (their counts/averages must be exact,
# not one page's worth), so they use a much higher cap. This is only a runaway-
# loop guard: 200 pages × 100 runs ≈ 20k runs, well past any single pipeline's
# history in ADF's ~45-day retention. When it IS hit the "complete" flag is
# False and the caller must label the result incomplete rather than exact.
_ANALYTICS_MAX_PAGES = 200

# ADF retains pipeline-run history for roughly this many days. Analysis requests
# longer than this cannot be fully answered from ADF alone; the tools say so
# rather than implying the whole period was covered.
_ADF_HISTORY_DAYS = 45

# Rows rendered per run listing; totals are still reported for the whole window.
_MAX_RUN_ROWS = 40

# Rows rendered per source-system discovery group. Lower than _MAX_RUN_ROWS
# because discovery SWEEPS every configured factory by default, so its row count
# is the sum across the estate rather than one factory's newest runs — and each
# row now carries a ~250-character run link. Without a cap a broad needle across
# three factories renders tens of kilobytes of URL into a tool result the
# subagent must reproduce into an answer capped at AI_LLM_DEFAULT_MAX_TOKENS,
# and the orchestrator must reproduce again. The candidate COUNT in the header is
# computed before this cap and stays exact.
_DISCOVERY_MAX_ROWS = 25

# What "active" means for a pipeline, everywhere: it has at least one run in the
# trailing window. ONE definition on purpose — inventory and source-system
# discovery disagreeing about which pipelines count would put two different
# answers to "what pipelines are there" in front of the same user.
_ACTIVE_RUN_DAYS = 30
_INVENTORY_ACTIVE_DAYS = _ACTIVE_RUN_DAYS

# Hidden pipelines are named up to this many; past it the rest are counted.
_INACTIVE_NAMES_MAX = 50

# list_pipelines' factory-wide activity sweep. Newest-first, so these pages are
# the most recent runs in the window — in a factory with an every-minute trigger
# that is only the last few hours, and pages beyond it cost ~0.4 s each while
# mostly re-reading the same noisy trigger. Pipelines the sweep did not reach are
# then checked one by one (see _latest_runs), which is exact and far cheaper than
# paging the whole window: 200 pages took 79 s live and STILL came up short.
_INVENTORY_SWEEP_PAGES = 10

# Per-pipeline "latest run" checks after a truncated sweep. A bound, not a
# target: past it the remaining pipelines stay unverified and the output says so,
# rather than spending ADF's monitoring-query quota on one inventory answer.
_INVENTORY_PROBE_MAX = 200

# Concurrent ADF calls one tool may have in flight (definition reads, latest-run
# checks). Enough to turn an N-call loop into ~N/8 round trips, low enough to
# stay well clear of ARM / ADF monitoring throttles.
_ADF_CONCURRENCY = 8

# find_pipelines rows rendered; the match COUNT in the header stays exact.
_FIND_MAX_ROWS = 25

# Closest-name suggestions offered when a pipeline name matches nothing.
_SUGGESTIONS_MAX = 5

# Said wherever the agent reports a pipeline as absent. ADF Studio in git mode
# shows the BRANCH it is on; the management API this agent reads only sees what
# has been PUBLISHED to the live factory. A pipeline created on a feature branch
# is therefore visible to the user and invisible here — which, without this
# sentence, reads as the agent missing something that is plainly on screen.
_PUBLISHED_ONLY_NOTE = (
    "This agent reads the PUBLISHED (live) factory only: a pipeline that exists only "
    "on a git branch in ADF Studio and has not been published yet is not visible here."
)

# Statuses ADF reports on a pipeline run. The run-query filter is case-sensitive
# and matches nothing on an unknown value, so a caller's status is checked
# against this set instead of being passed through to a silent empty result.
# ADF spells the in-progress cancel state "Canceling" (one 'l'); the terminal
# state is "Cancelled" (two 'l's).
_RUN_STATUSES = ("Queued", "InProgress", "Succeeded", "Failed", "Canceling", "Cancelled")

# Terminal states carry a final runtime; active ones do not yet. "Completed"
# below means terminal (Succeeded/Failed/Cancelled) — deliberately NOT
# "successful", per the runtime use cases.
_TERMINAL_STATUSES = frozenset({"Succeeded", "Failed", "Cancelled"})
_ACTIVE_STATUSES = frozenset({"Queued", "InProgress", "Canceling"})


# ARM error blobs embed full resource paths; the subscription GUID in them is
# not something a chat answer should relay verbatim.
_SUB_ID_RE = re.compile(r"(/subscriptions/)[0-9a-fA-F-]{36}", re.IGNORECASE)


def _truncate(text) -> str:
    """Collapse whitespace, redact subscription ids, and cap length."""
    text = _SUB_ID_RE.sub(r"\1<redacted>", " ".join(str(text).split()))
    return text if len(text) <= _MAX_MSG else text[:_MAX_MSG] + " …[truncated]"


def _clean_error(text) -> str:
    """Azure error blobs often embed whole HTML pages — strip tags, then cap."""
    return _truncate(re.sub(r"<[^>]+>", " ", str(text)))


class _InputError(ValueError):
    """Raised for caller input a tool cannot use; the message is model-facing.

    Every tool turns this into its return value, so the model reads what was
    wrong (unknown factory, unusable date window, bad status) and can retry.
    """


def _factory_aliases() -> list[str]:
    return sorted(settings.adf_factory_mapping)


def _default_alias() -> str | None:
    mapping = settings.adf_factory_mapping
    if settings.adf_default_factory and settings.adf_default_factory in mapping:
        return settings.adf_default_factory
    if len(mapping) == 1:
        return next(iter(mapping))
    return None


def _factory_label(alias: str) -> str:
    """Render a factory by its ADF resource name — the name the Azure UI shows.

    The alias is only THIS deployment's shorthand for a config key; it is not
    what the factory is called anywhere the user can look. Aliases are routinely
    an abbreviation of the resource name, so a portal search for one finds
    nothing — and an answer built on the alias cannot be verified. Naming BOTH
    halves fixed the verifiability but made every sentence carry a name that
    does not exist in Azure, which read as two different factories. Model-facing
    text therefore names the resource alone.

    The alias keeps working as the ``factory`` ARGUMENT (see _resolve_factory),
    and operator-facing messages about ADF_FACTORY_MAPPING still name it,
    because there it identifies the config key that needs fixing. Falls back to
    the alias when no resource name is configured, so a half-filled mapping
    still renders something a human can act on.
    """
    return f"'{_factory_name(alias)}'"


def _factory_name(alias: str) -> str:
    """The bare ADF resource name — for table cells, where quotes are noise."""
    name = str((settings.adf_factory_mapping.get(alias) or {}).get("factory_name", "")).strip()
    return name or alias


def _alias_for_resource(mapping: dict, wanted: str) -> str | None:
    """The alias owning the ADF resource named ``wanted``, if any.

    Tool output names a factory by its RESOURCE name, so that is what comes back
    as the ``factory`` argument — from the user reading it, or from the model
    echoing it. ARM resource names are case-insensitive, so compare that way.
    """
    wanted = wanted.casefold()
    for alias, entry in mapping.items():
        if str((entry or {}).get("factory_name", "")).strip().casefold() == wanted:
            return alias
    return None


def _alias_for_loose_name(mapping: dict, wanted: str) -> str | None:
    """The alias a spoken or retyped factory name means, if exactly one fits.

    Users say "file share" for 'file-share' / 'fileShare-to-ADF', and the
    model passes that through verbatim. Compared with case and separators
    removed — first as a whole name, then as a fragment of exactly one alias or
    resource name. Anything that fits several factories stays unresolved, so the
    caller still gets the list of real names to pick from.
    """
    squashed = _squash(wanted)
    if not squashed:
        return None
    names = {
        alias: (_squash(alias), _squash((entry or {}).get("factory_name", "")))
        for alias, entry in mapping.items()
    }
    exact = [alias for alias, keys in names.items() if squashed in keys]
    if len(exact) == 1:
        return exact[0]
    if len(squashed) < 4:
        return None
    partial = [alias for alias, keys in names.items() if any(squashed in key for key in keys)]
    return partial[0] if len(partial) == 1 else None


def _resolve_factory(factory: str) -> tuple[str, str, str, str]:
    """Resolve an alias to ``(alias, subscription_id, resource_group, factory_name)``."""
    mapping = settings.adf_factory_mapping
    if not mapping:
        raise _InputError(
            "[adf-agent] No Data Factory is configured (ADF_FACTORY_MAPPING is empty)."
        )
    alias = (factory or "").strip()
    if not alias:
        alias = _default_alias() or ""
        if not alias:
            # Named by resource, like every other list: this one TELLS the
            # caller to type a value back, so an alias here would re-teach the
            # vocabulary the rest of the output no longer uses.
            raise _InputError(
                "[adf-agent] Several factories are configured and no default is set, so "
                "the factory has to be named. Available: "
                + ", ".join(_factory_label(a) for a in _factory_aliases())
            )
    entry = mapping.get(alias)
    if entry is None:
        # Tool output names factories by their ADF RESOURCE name, so that is what
        # comes back here — quoting the tool's own words must not be an error,
        # and a user who only knows the Azure name has nothing else to type.
        resolved = _alias_for_resource(mapping, alias)
        if resolved is None:
            resolved = _alias_for_loose_name(mapping, alias)
            if resolved is not None:
                logger.info(
                    "ADF factory '%s' resolved to alias '%s' (loose match)", alias, resolved
                )
        if resolved is not None:
            alias, entry = resolved, mapping[resolved]
    if entry is None:
        raise _InputError(
            f"[adf-agent] Unknown factory '{alias}'. Available: "
            + ", ".join(_factory_label(a) for a in _factory_aliases())
        )
    missing = [
        key for key in ("subscription_id", "resource_group", "factory_name") if not entry.get(key)
    ]
    if missing:
        # Deliberately the ALIAS and not the resource name: this is the one
        # message aimed at whoever edits the config, and the alias IS the broken
        # key. Naming the resource here would point at a value that may be the
        # very field that is missing.
        raise _InputError(
            f"[adf-agent] Factory '{alias}' is misconfigured — ADF_FACTORY_MAPPING entry "
            f"is missing: {', '.join(missing)}."
        )
    return alias, entry["subscription_id"], entry["resource_group"], entry["factory_name"]


def _resolve_factory_targets(
    factory: str = "", *, all_when_empty: bool = False
) -> list[tuple[str, str, str, str]]:
    """Resolve one factory, or all configured factories for cross-factory discovery.

    Most tools intentionally keep the configured default behavior. Discovery is
    different: the acceptance criteria require searching every configured ADF
    instance unless the caller explicitly narrows the request to one alias.
    """
    explicit = (factory or "").strip()
    if explicit or not all_when_empty:
        return [_resolve_factory(explicit)]
    mapping = settings.adf_factory_mapping
    if not mapping:
        raise _InputError(
            "[adf-agent] No Data Factory is configured (ADF_FACTORY_MAPPING is empty)."
        )
    return [_resolve_factory(alias) for alias in _factory_aliases()]


# ADF Studio's own monitoring UI. "en" is the locale segment Studio itself
# emits; it redirects to the browser's locale, so it is safe to hard-code.
_ADF_STUDIO = "https://adf.azure.com/en/monitoring"

# What Studio shows when it opens cold. Repeated in model-facing text because it
# is the single most common reason a tester reports "the run isn't there".
_MONITOR_WINDOW_HINT = (
    "ADF Studio's Monitor tab opens on the last 24 hours — widen the time range "
    "to see older runs"
)


def _factory_arm_path(sub: str, rg: str, factory_name: str) -> str:
    """The factory's ARM resource id — what ADF Studio needs to open a factory."""
    return (
        f"/subscriptions/{sub}/resourceGroups/{rg}"
        f"/providers/Microsoft.DataFactory/factories/{factory_name}"
    )


def _run_url(sub: str, rg: str, factory_name: str, run_id: str) -> str:
    """A deep link that opens ONE pipeline run in ADF Studio's Monitor tab.

    Without it a run id is, in practice, unverifiable. Monitor has no find-by-
    run-id box and opens on the last 24 hours, so any older run renders as an
    empty grid until the tester guesses the right range — which is exactly the
    "I can't see the runs in ADF to validate the run id" report. This link opens
    that one run whatever the filter says.

    It embeds the factory's ARM path because Studio has no other way to know
    which factory to open. That is a deliberate exception to the routing rule
    against printing ARM paths: here the path IS the link, and it names only the
    factory the user already asked about.
    """
    arm = _factory_arm_path(sub, rg, factory_name)
    return f"{_ADF_STUDIO}/pipelineruns/{quote(str(run_id), safe='')}?factory={arm}"


def _factory_monitor_url(sub: str, rg: str, factory_name: str, pipeline_name: str = "") -> str:
    """A deep link to a factory's Monitor tab — the run list, not a single run.

    ``pipeline_name`` pre-fills Monitor's own pipeline filter. Without it a line
    that names ONE pipeline opens a grid reading "Pipeline name: All", so the
    reader has to re-find the pipeline by hand and routinely concludes the link
    is broken. The parameter is undocumented and Studio ignores query keys it
    does not know, so the worst case is exactly the unfiltered tab this link
    opened before. There is no equivalent for the time range, which is why the
    window caveat has to travel with every one of these links.
    """
    url = f"{_ADF_STUDIO}/pipelineruns?factory={_factory_arm_path(sub, rg, factory_name)}"
    if pipeline_name:
        url += f"&filter.pipelinename={quote(pipeline_name, safe='')}"
    return url


# --- how a link is rendered, everywhere ---------------------------------------
# ONE shape per kind of link, so the model has one thing to pass through and a
# reader one thing to recognise. Two rules govern every site below:
#
#   * a run id is only checkable if the line that PRINTS it also links it, built
#     from the factory THAT run lives in. A link to the wrong factory opens a
#     real Studio page showing nothing, which reads as "the run does not exist" —
#     worse than no link at all. So a run id goes unlinked only when the factory
#     is genuinely unknown (a lookup that failed), or when the same run is
#     already linked a line or two away in the same block;
#   * the factory's Monitor tab is NOT a substitute for a run link (it opens on
#     the last 24 hours and cannot search by run id). It appears at most once per
#     answer, on outputs that claim something about runs but have no run id to
#     link — an empty listing, or rows beyond a display cap.
#
# Both are rendered as markdown rather than bare URLs. A factory's ARM path makes
# a run URL ~250 characters, which swamps the pipe-delimited row or aligned field
# it belongs to, and forty of them turn a listing into a wall of subscription
# paths. The destination is wrapped in angle brackets because the ARM path
# carries the resource group verbatim and Azure permits parentheses in a resource
# group name: an unwrapped CommonMark destination ends at the first unbalanced
# ')', which would truncate the link silently in one deployment and nowhere else.
# Labels are always WORDS. A bracketed number would collide with the [n]
# knowledge-base citation markers the UI turns into "Referenced Sources" entries.


def _run_link(sub: str, rg: str, factory_name: str, run_id: str) -> str:
    """The link that opens ONE run — appended to the line that prints its id."""
    return f"[open run](<{_run_url(sub, rg, factory_name, run_id)}>)"


def _capped_rows(rows: list[str], cap: int = _DISCOVERY_MAX_ROWS) -> list[str]:
    """Trim a discovery row group, saying so rather than truncating silently.

    The overflow line carries no link: the rows past the cap are not named, so
    there is no run to open — and a factory Monitor link here would answer a
    question about specific pipelines with a 24-hour grid.
    """
    if len(rows) <= cap:
        return rows
    return rows[:cap] + [
        f"  … and {len(rows) - cap} more not shown (showing the first {cap}); "
        "narrow the source system or name a single factory to see them"
    ]


def _monitor_footer(
    sub: str, rg: str, factory_name: str, indent: str = "  ", pipeline_name: str = ""
) -> list[str]:
    """The once-per-answer Monitor line, with the caveat that bounds what it shows.

    The caveat travels WITH the link rather than living in the prompt: a reader
    who opens Monitor cold sees the last 24 hours, finds an empty grid, and
    concludes the tool invented the runs it just listed.

    ``pipeline_name`` is passed only where ONE pipeline is genuinely in scope,
    and the label then names it: a filtered tab and a factory-wide one look
    identical until the grid loads, so a reader told only "open Monitor" reads
    the missing rows as the pipeline having no runs anywhere.
    """
    url = _factory_monitor_url(sub, rg, factory_name, pipeline_name)
    label = f"open Monitor filtered to '{pipeline_name}'" if pipeline_name else "open Monitor"
    return [f"{indent}in ADF Studio: [{label}](<{url}>)", f"{indent}({_MONITOR_WINDOW_HINT})"]


# Which factory each run id was seen in. A run id carries no factory, so with
# none named every factory was asked in turn, even for a run the previous answer
# had just listed. A run never moves between factories, so a remembered one is
# wrong only once the run ages out of ADF's history, and a miss there falls back
# to asking every factory. Bounded, oldest out first; per call only the first
# _RUN_MEMO_PER_CALL are noted, since an analytics query can page 20,000 runs
# and the newest are the ones an answer prints.
_RUN_MEMO_MAX = 20_000
_RUN_MEMO_PER_CALL = 1_000
# run id (casefolded) → (resource group, factory), both casefolded.
_run_factories: OrderedDict[str, tuple[str, str]] = OrderedDict()


def _remember_runs(rg: str, factory_name: str, run_ids) -> None:
    """Note that each of ``run_ids`` lives in this factory."""
    where = (rg.casefold(), factory_name.casefold())
    for run_id in itertools.islice(filter(None, run_ids), _RUN_MEMO_PER_CALL):
        key = str(run_id).casefold()
        _run_factories[key] = where
        _run_factories.move_to_end(key)
    while len(_run_factories) > _RUN_MEMO_MAX:
        _run_factories.popitem(last=False)


async def _fetch_run(sub: str, rg: str, name: str, run_id: str):
    """``(client, run)`` from one factory, None when it does not hold the run, else the error."""
    try:
        client = await _client(sub)
        return client, await client.pipeline_runs.get(rg, name, run_id)
    except ResourceNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001 - each caller words its own failure
        return exc


def _fetch_everywhere(run_id: str, targets) -> list[asyncio.Task]:
    """Start ``_fetch_run`` in every target at once.

    Callers await the tasks in ``targets`` order and stop at the first outcome
    that settles their answer, so they say exactly what asking one factory at a
    time said, in the time of the slowest factory they needed rather than the sum
    of all of them. They cancel the rest when done.
    """
    return [asyncio.create_task(_fetch_run(sub, rg, name, run_id)) for _, sub, rg, name in targets]


async def _remembered_run(run_id: str, targets):
    """``_locate_run``'s answer from the factory ``run_id`` was seen in, or None."""
    seen = _run_factories.get(run_id.casefold())
    target = next((t for t in targets if (t[2].casefold(), t[3].casefold()) == seen), None)
    if seen is None or target is None:
        return None
    alias, sub, rg, name = target
    outcome = await _fetch_run(sub, rg, name, run_id)
    if outcome is None:  # aged out of ADF's history
        _run_factories.pop(run_id.casefold(), None)
    if not isinstance(outcome, tuple):
        return None
    logger.info("ADF run %s: fetched from factory %s, where it was seen before", run_id, name)
    return alias, sub, rg, name, *outcome


async def _locate_run(run_id: str, factory: str):
    """Find which configured factory a run id lives in.

    A run id is globally unique and carries no factory in it, so a caller who
    has one often does NOT know where it lives — incident correlation routinely
    hands back runs from several factories at once. Defaulting an un-named
    factory to ADF_DEFAULT_FACTORY and stopping at the first 404 therefore fails
    exactly the case cross-factory work creates, and fails it noisily: the ARM
    error carries a request id and an RFC link that end up in the user's answer.

    An EXPLICIT alias is honoured and a miss there stays a miss — quietly
    answering about a different factory than the one asked for would be worse
    than the error. Only an empty ``factory`` sweeps, default first: a run seen
    before is fetched from its own factory, any other is asked of every factory
    at once, and the answers are read in that order.

    Returns ``(alias, sub, rg, name, client, run)`` — the run itself comes back
    because locating it already fetched it — or a model-facing string naming
    every factory searched.

    That returned triple is what every caller must build a run link from: it
    names the factory the run was FOUND in, which for a sweep is routinely not
    the default one. Neither string return carries a link, and neither can: one
    reports a factory that errored mid-sweep (the run may be in the next one),
    the other that no configured factory holds the id at all.
    """
    explicit = (factory or "").strip()
    try:
        targets = _resolve_factory_targets(explicit, all_when_empty=True)
    except _InputError as exc:
        return str(exc)

    if not explicit:
        default = _default_alias()
        targets = sorted(targets, key=lambda target: target[0] != default)
        if located := await _remembered_run(run_id, targets):
            return located

    missed: list[str] = []
    tasks = _fetch_everywhere(run_id, targets)
    try:
        for (alias, sub, rg, name), task in zip(targets, tasks):
            outcome = await task
            if outcome is None:
                missed.append(alias)
                continue
            if isinstance(outcome, Exception):
                return (
                    f"[adf-agent] ERROR fetching run '{run_id}' in factory "
                    f"{_factory_label(alias)}: {_truncate(outcome)}"
                )
            _remember_runs(rg, name, [run_id])
            return alias, sub, rg, name, *outcome
    finally:
        for task in tasks:
            task.cancel()

    searched = ", ".join(_factory_label(alias) for alias in missed)
    # Facts only: the subagent copies tool lines into its answer, and a hint to
    # name the factory reached a user who had already named it (UC2-09, run 8).
    elsewhere = "in another factory" if explicit else "in a factory this deployment does not read"
    return (
        f"[adf-agent] Run '{run_id}' was not found in "
        + (f"factory {searched}." if len(missed) == 1 else f"any configured factory: {searched}.")
        + f" ADF keeps runs for about {_ADF_HISTORY_DAYS} days, so a run older than that, or "
        f"one {elsewhere}, is not found either."
    )


def _write_guard(alias: str) -> str | None:
    """Return a model-facing denial when ``alias`` is not a factory writes may change.

    Who may call a mutating tool at all is the access-control file's grant; this
    names the factories those calls may change. It is enforced inside each
    mutating tool rather than only in the prompt, so a model mistake or direct
    tool invocation cannot bypass it.

    The denial says only that nothing changed. Tool text can reach the user, and
    this one used to arrive in chat with the setting name and the allowed
    aliases in it, so those go to the server log instead. It has no 'blocked'
    label either, because the model repeated that too.
    """
    allowed = {
        str(value).strip()
        for value in getattr(settings, "adf_write_factory_allowlist", [])
        if str(value).strip()
    }
    if alias in allowed:
        return None
    reason = f"alias not in ADF_WRITE_FACTORY_ALLOWLIST ({', '.join(sorted(allowed)) or 'empty'})"
    logger.warning("ADF write blocked for factory alias '%s': %s", alias, reason)
    return (
        f"[adf-agent] Nothing was changed in factory {_factory_label(alias)}. "
        "That change can't be made from this assistant."
    )


def _change_error(exc: Exception) -> str:
    """Model-facing text for a change ADF itself rejected.

    A 401/403 names the runtime identity, the action its role lacks and the
    factory's resource path, so like a _write_guard denial it is logged rather
    than returned, and reads the same. Any other failure is returned as usual.
    """
    if getattr(exc, "status_code", None) in (401, 403):
        logger.warning("ADF change not authorized: %s", _truncate(exc))
        return "that change can't be made from this assistant"
    return _truncate(exc)


# One ARM client per subscription (aliases can share a subscription); all share
# the process-wide async credential so token caches are reused.
_clients: dict[str, DataFactoryManagementClient] = {}
_clients_lock = asyncio.Lock()


async def _client(subscription_id: str) -> DataFactoryManagementClient:
    client = _clients.get(subscription_id)
    if client is None:
        async with _clients_lock:
            client = _clients.get(subscription_id)
            if client is None:
                logger.info(
                    "Creating DataFactoryManagementClient for subscription %s", subscription_id
                )
                client = DataFactoryManagementClient(
                    # NOT azure.identity.aio: its AzureCliCredential leg still
                    # blocks on os.stat, which `langgraph dev`'s detector rejects
                    # (see ThreadOffloadAsyncCredential for the full reason).
                    credential=ThreadOffloadAsyncCredential(),
                    subscription_id=subscription_id,
                )
                _clients[subscription_id] = client
    return client


async def close_adf_resources() -> None:
    """Close every cached ADF management client and drop the cached pipeline lists (idempotent)."""
    global _clients
    _reset_adf_caches()
    clients, _clients = _clients, {}
    for subscription_id, client in clients.items():
        try:
            await client.close()
        except Exception:  # noqa: BLE001 - best-effort shutdown
            logger.warning(
                "Error closing DataFactoryManagementClient for subscription %s",
                subscription_id,
                exc_info=True,
            )


def _error_text(err) -> str | None:
    """Render an activity error dict as one line, or None if there is none."""
    if isinstance(err, dict) and err.get("message"):
        code = err.get("errorCode", "")
        return f"error{f' {code}' if code else ''}: {_clean_error(err['message'])}"
    return None


# A failed activity's error line is often only ADF's wrapper ("Databricks execution
# failed ... see run output for details"), while the activity's own report of what
# went wrong sits in its output, in fields named for it: a notebook's runError, a
# copy's errors. Any activity type: the field's name says error, exception or
# failure. Only its text is shown: a string as it is, and from a list or object the
# strings under keys named message, never the whole structure (a copy's errors carry
# codes, stack traces and the error line's message again).
_OUTPUT_ERROR_KEY_RE = re.compile(r"error|exception|fail", re.IGNORECASE)
_MESSAGE_KEY_RE = re.compile(r"message", re.IGNORECASE)
_MAX_OUTPUT_ERROR_TEXTS = 3
# How much of two texts' start must match for them to say the same thing.
_SAME_TEXT_PREFIX = 150


def _message_texts(value, depth: int = 0) -> list[str]:
    """The human-readable text in an output error field's ``value``."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    if depth >= 3:
        return []
    found: list[str] = []
    if isinstance(value, dict):
        for key, inner in value.items():
            if isinstance(inner, str):
                if isinstance(key, str) and _MESSAGE_KEY_RE.search(key) and inner.strip():
                    found.append(inner)
            elif isinstance(inner, dict | list):
                found.extend(_message_texts(inner, depth + 1))
    elif isinstance(value, list):
        for inner in value:
            found.extend(_message_texts(inner, depth + 1))
    return found


def _normalized(text) -> str:
    return " ".join(_clean_error(text).split()).lower()


def _says_the_same(text: str, other: str) -> bool:
    """Whether two normalized texts say the same thing (one starts the other)."""
    return bool(text) and (
        text[:_SAME_TEXT_PREFIX] in other or bool(other) and other[:_SAME_TEXT_PREFIX] in text
    )


def _output_error_text(output, err) -> str | None:
    """What a failed activity's ``output`` says went wrong, as one line, or None.

    The text of its top-level error fields, at most :data:`_MAX_OUTPUT_ERROR_TEXTS`
    texts, each cleaned and capped like an error message. A text the error line
    already says (its code or its message) is left out, and so is a repeat, so
    nothing is printed twice.
    """
    if not isinstance(output, dict):
        return None
    shown = _normalized(_error_text(err) or "")
    kept: list[str] = []
    parts = []
    for key, value in output.items():
        if not isinstance(key, str) or not _OUTPUT_ERROR_KEY_RE.search(key):
            continue
        texts = []
        for raw in _message_texts(value):
            text = _clean_error(raw)
            normalized = _normalized(text)
            if any(_says_the_same(normalized, said) for said in (shown, *kept)):
                continue
            kept.append(normalized)
            texts.append(text)
            if len(kept) == _MAX_OUTPUT_ERROR_TEXTS:
                break
        if texts:
            parts.append(f"{key}: {' | '.join(texts)}")
        if len(kept) == _MAX_OUTPUT_ERROR_TEXTS:
            break
    return f"output {'; '.join(parts)}" if parts else None


# What tells one attempt of a failure from the next though the failure is the same:
# the links and ids that name the attempt.
_ATTEMPT_ID_RE = re.compile(
    r"https?://\S+|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _failure_lines(activity) -> list[str]:
    """A failed activity's error line and its output's error fields, each if any."""
    lines = [_error_text(activity.error)]
    if activity.status == "Failed":
        lines.append(_output_error_text(activity.output, activity.error))
    return [line for line in lines if line]


def _same_failure_key(activity) -> tuple:
    """Equal for two runs of one activity that failed the same way, whatever their
    links and ids: a retry, or loop iterations that failed alike."""
    lines = tuple(_ATTEMPT_ID_RE.sub("<id>", line) for line in _failure_lines(activity))
    return (activity.activity_name, activity.status, lines)


def _invoked_text(run) -> str:
    """Render what started a run, including the PARENT RUN ID when a pipeline did.

    ``invoked_by.pipeline_run_id`` is the only link from a child run back up to
    its parent — ADF has no "list my parents" API — so it must be surfaced for
    callers to navigate a hierarchy upward.

    The parent id is NOT deep-linked. This helper is a fragment embedded in rows
    across half the tools and is handed a run, not a factory, so it has nothing
    to build a URL from; threading a factory triple through every caller to link
    a second id on a line that already links its own would cost more than it
    pays. get_pipeline_run_tree is the intended way to walk to the parent, and
    it links every member of the family.
    """
    ib = getattr(run, "invoked_by", None)
    if not ib:
        return "?"
    # A parent's Execute Pipeline puts its ACTIVITY run's id in ``name``, which
    # says nothing about who started the run; the parent pipeline's name does.
    who = (getattr(ib, "pipeline_name", None) if _is_child_run(run) else None) or ib.name
    text = f"{who} ({ib.invoked_by_type})"
    if _is_child_run(run):
        text += f" parentRunId={ib.pipeline_run_id}"
    return text


def _is_child_run(run) -> bool:
    """True when this run was started by a parent pipeline's Execute Pipeline."""
    ib = getattr(run, "invoked_by", None)
    return bool(ib and ib.invoked_by_type == "PipelineActivity" and ib.pipeline_run_id)


def _child_run_id(activity) -> str | None:
    """The pipeline run an Execute Pipeline activity started, if it started one."""
    if activity.activity_type != "ExecutePipeline" or not isinstance(activity.output, dict):
        return None
    return activity.output.get("pipelineRunId")


def _as_utc(moment: datetime) -> datetime:
    """A timestamp made tz-aware (UTC) so it can be compared against ``now``.

    msrest deserializes ADF timestamps as aware UTC; this only guards the
    arithmetic against a naive value, which would raise on the subtraction.
    """
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _parse_date(value: str, label: str) -> datetime:
    """Parse a caller-supplied date, defaulting a bare date to UTC midnight."""
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise _InputError(
            f"[adf-agent] Invalid {label} '{value}' — use YYYY-MM-DD, e.g. "
            "start_date='2026-07-10', end_date='2026-07-12'."
        ) from exc
    return _as_utc(moment)


def _inclusive_end(before: datetime) -> date:
    """The last day a window covers, given its exclusive end."""
    return (before - timedelta(seconds=1)).date()


def _resolve_window(start_date: str, end_date: str, last_n_days: int) -> tuple[datetime, datetime]:
    """The ``(after, before)`` UTC window a run query covers; ``before`` is exclusive.

    ``last_n_days`` is the span and the dates anchor it: with only ``end_date``
    the span is counted BACK from that date, because anchoring the start to
    "now" leaves an empty window whenever end_date is in the past.
    """
    before = datetime.now(timezone.utc)
    if end_date:
        before = _parse_date(end_date, "end_date")
        # A bare date means "through the end of that day".
        if len(end_date.strip()) == 10:
            before += timedelta(days=1)
    if start_date:
        after = _parse_date(start_date, "start_date")
    else:
        after = before - timedelta(days=max(1, last_n_days))
    if after >= before:
        # Phrased from the resolved window, since the end may come from end_date
        # or from "now" (a start_date in the future lands here too).
        raise _InputError(
            f"[adf-agent] Empty date window: it starts {after.date()} and ends "
            f"{_inclusive_end(before)}. Pass a start_date that is earlier than end_date "
            "and not in the future."
        )
    return after, before


def _window_text(after: datetime, before: datetime, dated: bool, last_n_days: int) -> str:
    """Describe the window a query covered, for a no-results message."""
    if not dated:
        return f"in the last {max(1, last_n_days)} day(s)"
    # UTC day boundaries, and named as such: a run late on a local evening falls
    # into the NEXT UTC day, so an unlabelled range invites an off-by-one read.
    return f"between {after.date()} and {_inclusive_end(before)} (UTC)"


def _normalize_status(status: str) -> str:
    """Canonical ADF run status for a caller's casing (empty means no filter)."""
    wanted = (status or "").strip()
    if not wanted:
        return ""
    for known in _RUN_STATUSES:
        if known.lower() == wanted.lower():
            return known
    raise _InputError(
        f"[adf-agent] Unknown status '{status}'. Use one of: " + ", ".join(_RUN_STATUSES) + "."
    )


def _run_filters(pipeline_name: str, status: str | tuple[str, ...]) -> list[RunQueryFilter]:
    """Build a run-query filter for each server-supported criterion supplied.

    Only fields ADF's Pipeline Runs Query API actually filters on are sent:
    PipelineName and Status. Trigger/invoker is NOT a supported run-query filter
    operand (the old "TriggeredByName" matched nothing), so trigger matching is
    done client-side from each run's invocation info — see ``_extract_trigger_name``.

    Several statuses go as ONE ``In`` filter: ADF ANDs the filters it is sent,
    so an Equals filter per status would match nothing.

    ``values`` is the kwarg name on azure-mgmt-datafactory 9.2.0 (the pinned
    version); 10.x renamed it to ``values_property`` and rejects this one, so
    every run query here fails loudly on an unreviewed SDK bump — by design.
    """
    criteria = (
        ("PipelineName", [pipeline_name]),
        ("Status", [status] if isinstance(status, str) else list(status)),
    )
    return [
        RunQueryFilter(
            operand=operand, operator="In" if len(values) > 1 else "Equals", values=values
        )
        for operand, values in criteria
        if any(values)
    ]


def _runs_params(
    pipeline_name: str, after: datetime, before: datetime, status: str | tuple[str, ...] = ""
) -> RunFilterParameters:
    """A RunFilterParameters for one pipeline/status(es) over [after, before), newest first."""
    return RunFilterParameters(
        last_updated_after=after,
        last_updated_before=before,
        filters=_run_filters(pipeline_name, status),
        order_by=[RunQueryOrderBy(order_by="RunStart", order="DESC")],
    )


def _query_text(params) -> str:
    """A run query's filters and window as one log-friendly line."""
    filters = " ".join(
        f"{f.operand}={'|'.join(map(str, f.values or []))!r}"
        for f in (getattr(params, "filters", None) or [])
    )
    after = getattr(params, "last_updated_after", None)
    before = getattr(params, "last_updated_before", None)
    window = f"{_fmt_ts(after)} → {_fmt_ts(before)}"
    return f"{filters or 'all pipelines'} | {window}"


async def _page_runs(
    client,
    rg: str,
    factory_name: str,
    params,
    max_pages: int,
    *,
    quiet: bool = False,
    stop: Callable[[list], bool] | None = None,
) -> tuple[list, bool]:
    """Page a run query up to ``max_pages``; returns (runs, fully_paged).

    ``fully_paged`` is True only when ADF stopped handing back a continuation
    token before the cap — the signal callers use to decide whether a count is a
    total or a lower bound. ``stop`` ends the paging as soon as the runs read so
    far are all its caller needs, and that counts as fully paged too: the pages
    left cannot change that caller's answer.

    Every query is logged with what it asked for and what came back, because "no
    runs" is the answer users most often dispute and the one that is hardest to
    reconstruct afterwards (wrong name casing, wrong factory, too narrow a
    window). ``quiet`` drops that to DEBUG for the one-page latest-run checks,
    which run in batches and are summarised by their caller instead; a truncated
    page there is the design, not a warning.
    """
    started = time.perf_counter()
    resp = await client.pipeline_runs.query_by_factory(rg, factory_name, filter_parameters=params)
    runs = list(resp.value or [])
    token = getattr(resp, "continuation_token", None)
    pages = 1
    while token and pages < max_pages and not (stop is not None and stop(runs)):
        params.continuation_token = token
        resp = await client.pipeline_runs.query_by_factory(
            rg, factory_name, filter_parameters=params
        )
        runs.extend(resp.value or [])
        token = getattr(resp, "continuation_token", None)
        pages += 1
    # Asked again rather than remembered from the loop: the page at the cap
    # may be the one that held enough.
    enough = token is not None and stop is not None and stop(runs)
    complete = token is None or enough
    _remember_runs(rg, factory_name, (getattr(run, "run_id", None) for run in runs))
    if token is None:
        outcome = "complete"
    elif enough:
        outcome = "stopped early, enough read"
    else:
        outcome = f"TRUNCATED at the {max_pages}-page cap"
    level = logging.DEBUG if quiet else (logging.INFO if complete else logging.WARNING)
    logger.log(
        level,
        "ADF run query %s [%s]: %d run(s) in %d page(s), %s, %.0f ms",
        factory_name,
        _query_text(params),
        len(runs),
        pages,
        outcome,
        (time.perf_counter() - started) * 1000,
    )
    return runs, complete


async def _query_runs(client, rg: str, factory_name: str, params) -> tuple[list, bool]:
    """Runs matching ``params`` for a DISPLAY listing, bounded by ``_RUNS_MAX_PAGES``.

    The bound caps latency for conversational listings; the returned flag tells
    the caller when the window ran past it so counts can be marked lower bounds.
    """
    return await _page_runs(client, rg, factory_name, params, _RUNS_MAX_PAGES)


async def _query_all_runs(client, rg: str, factory_name: str, params) -> tuple[list, bool]:
    """Runs matching ``params`` for ANALYTICS — pages to the end of the window.

    The discovery/recovery/runtime tools must not compute an "exact" result from
    a truncated window, so this pages until ADF stops returning a continuation
    token (bounded only by the runaway-loop guard ``_ANALYTICS_MAX_PAGES``). If
    that guard is hit the returned flag is False and the caller MUST report the
    result as incomplete rather than exact.
    """
    return await _page_runs(client, rg, factory_name, params, _ANALYTICS_MAX_PAGES)


async def _latest_run(
    client, rg: str, factory_name: str, pipeline_name: str, after: datetime, before: datetime
):
    """The newest run of ONE pipeline in [after, before), or None — one page, always.

    "Did it run, and when last?" never needs the whole history: the query is
    ordered RunStart DESC, so the first page already holds the newest run. Paging
    a pipeline's full window just to keep its first row is what made discovery
    slow on every-minute pipelines and flagged them "incomplete" for no reason.
    The name check guards against a filter that matched nothing being read as a
    run of something else.
    """
    runs, _ = await _page_runs(
        client, rg, factory_name, _runs_params(pipeline_name, after, before), 1, quiet=True
    )
    runs = [r for r in runs if getattr(r, "pipeline_name", None) == pipeline_name]
    return _sort_by_start(runs)[0] if runs else None


async def _latest_runs(
    sub: str,
    rg: str,
    factory_name: str,
    names: list[str],
    after: datetime,
    before: datetime,
    *,
    gate: asyncio.Semaphore | None = None,
) -> tuple[dict, dict]:
    """``_latest_run`` for many pipelines of one factory, a bounded few at a time.

    Returns ``(latest, errors)``: name -> newest run (None when it has no run in
    the window), and name -> error text for the checks that failed. A failed
    check is NOT reported as "no run" — callers say they could not tell.
    ``gate`` bounds the checks in flight; a caller checking several factories
    at once passes one gate to all of them.
    """
    started = time.perf_counter()
    if gate is None:
        gate = asyncio.Semaphore(_ADF_CONCURRENCY)
    client = await _client(sub)

    async def _one(name: str):
        async with gate:
            try:
                return name, await _latest_run(client, rg, factory_name, name, after, before), None
            except Exception as exc:  # noqa: BLE001 - reported per pipeline
                return name, None, _truncate(exc)

    latest: dict = {}
    errors: dict = {}
    for name, run, error in await asyncio.gather(*(_one(n) for n in names)):
        if error is not None:
            errors[name] = error
        else:
            latest[name] = run
    logger.info(
        "ADF latest-run checks %s: %d pipeline(s), %d ran since %s, %d error(s), %.0f ms",
        factory_name,
        len(names),
        sum(1 for run in latest.values() if run is not None),
        _fmt_ts(after),
        len(errors),
        (time.perf_counter() - started) * 1000,
    )
    return latest, errors


# --- pipeline inventory and name resolution -----------------------------------
# ADF Studio files pipelines into folders, but a folder is ONLY organisation: the
# management API addresses a pipeline by its bare name, unique per factory and
# case-insensitive, with the folder carried as metadata. Pipeline names cannot
# contain '/', '\\', '.', '>' or ':', so anything a caller writes around a name in
# those characters is a folder path or a file name, never part of the name.
#
# The run-query API, however, matches PipelineName CASE-SENSITIVELY and returns an
# empty page for any spelling that is not exact — indistinguishable from "this
# pipeline exists but is idle". Every pipeline-name tool therefore runs its query
# first and, only when that comes back empty, resolves the name against the real
# inventory of every configured factory and retries on what it finds.


@dataclass(frozen=True)
class _PipelineInfo:
    """One published pipeline, as list_by_factory reports it."""

    alias: str
    name: str
    folder: str = ""  # '' = the factory root
    description: str = ""
    annotations: tuple = ()
    # The pipeline's raw ARM JSON, as the list page carried it; None when the
    # page could not be read as JSON. Kept out of equality and repr: it is the
    # whole definition, and two listings of one pipeline are the same pipeline.
    definition: dict | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class _PipelineHit:
    """Where a requested pipeline name actually lives, and how it was matched."""

    alias: str
    sub: str
    rg: str
    factory_name: str
    name: str
    folder: str
    how: str
    # The same pipeline published in other configured factories, as hits.
    copies: tuple = ()


# Separators people and models swap freely inside a pipeline name.
_SEPARATORS_RE = re.compile(r"[\s_\-./\\>:]+")
# Characters ADF forbids in a pipeline name, so they can only be path syntax.
_PATH_SPLIT_RE = re.compile(r"[/\\>]")
# Characters ADF forbids anywhere in a pipeline, dataset or trigger name. One
# leading or trailing a name can only be punctuation around it.
_FORBIDDEN_NAME_CHARS = ".+?/<>*%&:\\"
# Quotes and bracket pairs people and models wrap a name in. A QA script asked
# for pipelines named "<surveyco>", and the brackets were searched for
# literally, so nothing matched.
_NAME_QUOTES = "`'\"‘’“”"
_NAME_BRACKETS = (("<", ">"), ("[", "]"), ("(", ")"), ("{", "}"))


def _squash(text) -> str:
    """Casefolded text with every separator removed: 'PL_A-b c' -> 'plabc'."""
    return _SEPARATORS_RE.sub("", str(text or "")).casefold()


def _tokens(text) -> list[str]:
    """Casefolded words of a query or name, split on every separator."""
    return [t for t in _SEPARATORS_RE.split(str(text or "").casefold()) if t]


def _clean_name(raw) -> str:
    """A name or search term without the quotes, brackets and punctuation around it.

    '"<surveyco>"', '`pl_x`.', '[pl_x]' and 'pl_x,' all come back as the bare
    text. Only the ENDS are touched — what ADF forbids in a name cannot be part
    of one there — so an interior '(' or ',' that a name may legitimately hold
    survives.
    """
    text = str(raw or "").strip()
    while True:
        before = text
        text = text.strip(_NAME_QUOTES).strip()
        for left, right in _NAME_BRACKETS:
            if len(text) >= 2 and text.startswith(left) and text.endswith(right):
                text = text[1:-1].strip()
        text = text.strip(_FORBIDDEN_NAME_CHARS).rstrip(",;").strip()
        if text == before:
            return text


def _bare_pipeline_name(raw: str) -> str:
    """The pipeline name inside whatever the caller wrapped around it.

    'ingestion/surveyco/pl-100-01-…' (an ADF Studio folder path), the git
    file 'pipeline/pl-x.json', and a quoted, bracketed or back-ticked name all
    come back as the bare name ADF knows. A folder-qualified name used to be
    passed straight to ADF, which can never match it, and came back as "DOES
    NOT EXIST".
    """
    text = _clean_name(raw)
    if _PATH_SPLIT_RE.search(text):
        segments = [s for s in (_clean_name(s) for s in _PATH_SPLIT_RE.split(text)) if s]
        text = segments[-1] if segments else ""
    if text.casefold().endswith(".json"):
        text = _clean_name(text[: -len(".json")])
    if text != (raw or "").strip():
        logger.info("ADF pipeline name %r normalised to %r", raw, text)
    return text


def _folder_of(pipeline) -> str:
    """A pipeline's ADF Studio folder path ('' at the root), model or wire dict.

    The raw ARM JSON (_keep_wire) nests it under 'properties'; the model and a
    flat as_dict() carry it at the top level.
    """
    if isinstance(pipeline, dict):
        folder = pipeline.get("folder") or (pipeline.get("properties") or {}).get("folder")
    else:
        folder = getattr(pipeline, "folder", None)
    name = folder.get("name") if isinstance(folder, dict) else getattr(folder, "name", None)
    return str(name or "").strip().strip("/")


def _description_line(pipeline) -> str:
    """The description stored on a pipeline as its own line ('' when it has none).

    Shown with the structure, so 'what is pl_x for?' gets the factory's own
    one-liner from the same call instead of a second listing.
    """
    if isinstance(pipeline, dict):
        text = pipeline.get("description") or (pipeline.get("properties") or {}).get("description")
    else:
        text = getattr(pipeline, "description", None)
    text = _truncate(text or "")
    return f"\n  Description: {text}" if text else ""


def _parameters_line(pipeline) -> str:
    """The parameters a pipeline declares as their own line: name (type, default ...).

    Recovery matches a run's exact parameter set, so a definition shown without
    them reads as having none. '' off the typed fallback, which says nothing.
    """
    if not isinstance(pipeline, dict):
        return ""
    declared = (pipeline.get("properties") or {}).get("parameters") or {}
    if not isinstance(declared, dict) or not declared:
        return "\n  Parameters: none declared"
    parts = []
    for name, spec in declared.items():
        spec = spec if isinstance(spec, dict) else {}
        text = f"{name} ({spec.get('type') or 'type not set'}"
        if "defaultValue" in spec:
            default = _truncate(repr(spec["defaultValue"]))
            text += f", default {default if len(default) <= 80 else default[:80] + ' …'}"
        parts.append(text + ")")
    return "\n  Parameters: " + ", ".join(parts)


def _folder_text(folder: str) -> str:
    return folder or "(root)"


def _trace_factory_only(inputs: dict) -> dict:
    """A factory read's trace inputs: the factory, not its subscription or resource group."""
    return {"factory": inputs.get("factory_name")}


def _inventory_trace(pipelines) -> dict:
    """What a factory's pipeline list held, for the LangSmith trace: the root, then each folder.

    The model sees only matches and counts; the trace keeps the whole tree, so
    which pipelines ADF returned, and in which folder, can be checked against
    ADF Studio from the trace alone. A list that failed shows as the error.
    """
    tree: dict[str, list[str]] = {}
    for p in pipelines or ():
        tree.setdefault(_folder_text(p.folder), []).append(p.name)
    ordered = sorted(tree.items(), key=lambda kv: (kv[0] != "(root)", kv[0].casefold()))
    return {
        "pipelines": sum(len(names) for names in tree.values()),
        "at_root": len(tree.get("(root)", ())),
        "folders": len(tree) - ("(root)" in tree),
        "tree": {folder: sorted(names, key=str.casefold) for folder, names in ordered},
    }


@traceable(
    name="adf_pipeline_inventory",
    run_type="tool",
    process_inputs=_trace_factory_only,
    process_outputs=_inventory_trace,
)
async def _factory_inventory(
    alias: str, sub: str, rg: str, factory_name: str
) -> list[_PipelineInfo]:
    """Every published pipeline in one factory, with folder, description and annotations.

    ONE paged list call: list_by_factory returns every pipeline regardless of
    folder, with its metadata, so nothing here needs a per-pipeline read. Each
    page also carries every pipeline's FULL definition, which the SDK keeps
    only as typed models; the raw JSON is kept alongside (``definition``), so a
    definition search costs the list pages rather than a GET per pipeline.
    """
    started = time.perf_counter()
    client = await _client(sub)
    wire: dict[str, dict] = {}

    def _keep_page(response) -> None:
        # The same raw read _keep_wire makes, for the same reason: the model
        # drops the 'type' of any activity 9.2.0 cannot model. Called once per
        # page by azure-core, after the body is loaded.
        try:
            body = response.http_response.json()
        except Exception:  # noqa: BLE001 - an unreadable page leaves definition None
            return
        for item in (body.get("value") if isinstance(body, dict) else None) or ():
            if isinstance(item, dict) and item.get("name"):
                wire[item["name"]] = item

    listed = [
        p
        async for p in client.pipelines.list_by_factory(
            rg, factory_name, raw_response_hook=_keep_page
        )
        if getattr(p, "name", None)
    ]
    pipelines = [
        _PipelineInfo(
            alias=alias,
            name=p.name,
            folder=_folder_of(p),
            description=str(getattr(p, "description", None) or ""),
            annotations=tuple(str(a) for a in (getattr(p, "annotations", None) or ())),
            definition=wire.get(p.name),
        )
        for p in listed
    ]
    foldered = [p for p in pipelines if p.folder]
    logger.info(
        "ADF inventory %s: %d pipeline(s) — %d at the root, %d in %d folder(s), %.0f ms",
        factory_name,
        len(pipelines),
        len(pipelines) - len(foldered),
        len(foldered),
        len({p.folder for p in foldered}),
        (time.perf_counter() - started) * 1000,
    )
    return pipelines


# A factory's pipeline list is reused across tool calls for
# ADF_INVENTORY_CACHE_SECONDS. With no default factory named and one of the
# factories holding thousands of pipelines, listing them all is slow, and every
# lookup by name listed every factory again: three follow-ups about pipelines the
# previous answer had just located cost three full listings. A list that SHOWS a
# pipeline is trusted while it is cached. An answer that rests on a pipeline NOT
# being listed is re-checked against a list at most this many seconds old
# (_reread_stale), and a listed pipeline whose run query comes back empty is
# confirmed with one GET (_still_published), so a pipeline published or deleted
# a minute ago is not answered from an old list.
_INVENTORY_RECHECK_SECONDS = 30.0

# (alias, subscription, resource group, factory) → (time.monotonic() at the end
# of the read, pipelines). Kept WITHOUT definitions: those are each pipeline's
# whole JSON, and only discovery reads them, so discovery lists afresh.
_inventory_cache: dict[tuple, tuple[float, list[_PipelineInfo]]] = {}
# The read in flight per key, so calls made together share one listing.
_inventory_reads: dict[tuple, asyncio.Task] = {}


def _inventory_ttl() -> float:
    # getattr: a settings object without the field (the tests' fake) keeps the default.
    return float(getattr(settings, "adf_inventory_cache_seconds", 600.0) or 0.0)


def _inventory_age(target) -> float | None:
    """Seconds since ``target``'s cached list was read; None when none is cached."""
    entry = _inventory_cache.get(tuple(target))
    return None if entry is None else time.monotonic() - entry[0]


def _fresh_inventory(target) -> list[_PipelineInfo] | None:
    """``target``'s cached list while it is within ADF_INVENTORY_CACHE_SECONDS, else None."""
    age = _inventory_age(target)
    if age is None or age > _inventory_ttl():
        return None
    return _inventory_cache[tuple(target)][1]


def _forget_inventory(target) -> bool:
    """Drop ``target``'s cached list; True when there was one."""
    return _inventory_cache.pop(tuple(target), None) is not None


def _store_inventory(key: tuple, task: asyncio.Task) -> None:
    """Cache what a finished read listed. A failed read is not cached."""
    # Read first, always: a failure nobody else awaited must not be logged as
    # "exception was never retrieved".
    failed = task.cancelled() or task.exception() is not None
    if _inventory_reads.get(key) is not task:  # superseded, or reset while in flight
        return
    del _inventory_reads[key]
    if not failed:
        light = [replace(p, definition=None) for p in task.result()]
        _inventory_cache[key] = (time.monotonic(), light)


async def _cached_inventory(
    alias: str,
    sub: str,
    rg: str,
    factory_name: str,
    *,
    max_age: float | None = None,
    definitions: bool = False,
) -> list[_PipelineInfo]:
    """``_factory_inventory``, reused while the cached list is younger than ``max_age``.

    ``max_age`` defaults to ADF_INVENTORY_CACHE_SECONDS. Calls that need the
    same list at the same time share one read. ``definitions=True`` reads
    afresh, since the cache keeps none.
    """
    ttl = _inventory_ttl()
    if ttl <= 0:
        return await _factory_inventory(alias, sub, rg, factory_name)
    key = (alias, sub, rg, factory_name)
    age = _inventory_age(key)
    limit = ttl if max_age is None else min(ttl, max_age)
    if age is not None and age <= limit and not definitions:
        cached = _inventory_cache[key][1]
        logger.info(
            "ADF inventory %s: cached, %d pipeline(s), age %.0f s", factory_name, len(cached), age
        )
        return cached
    loop = asyncio.get_running_loop()
    task = _inventory_reads.get(key)
    # A task from another event loop cannot be awaited here; the tests run each
    # call in a fresh loop.
    if task is None or task.get_loop() is not loop:
        task = loop.create_task(_factory_inventory(alias, sub, rg, factory_name))
        _inventory_reads[key] = task
        task.add_done_callback(functools.partial(_store_inventory, key))
    # Shielded: one caller being cancelled must not cancel the read the others await.
    return await asyncio.shield(task)


def _reset_adf_caches() -> None:
    """Forget every cached pipeline list and remembered run, and cancel the reads in flight."""
    reads = list(_inventory_reads.values())
    _inventory_reads.clear()
    _inventory_cache.clear()
    _run_factories.clear()
    for task in reads:
        if not task.done() and not task.get_loop().is_closed():
            task.cancel()


def _configured_targets() -> list[tuple[str, str, str, str]]:
    """Every usable configured factory, the default first.

    A half-filled mapping entry is skipped (and logged) rather than failing a
    lookup that the other factories could answer.
    """
    default = _default_alias()
    targets = []
    for alias in sorted(_factory_aliases(), key=lambda a: a != default):
        try:
            targets.append(_resolve_factory(alias))
        except _InputError as exc:
            logger.warning("ADF factory alias '%s' skipped: %s", alias, exc)
    return targets


async def _inventories(
    targets: list, *, max_age: float | None = None, definitions: bool = False
) -> tuple[dict, dict]:
    """``_cached_inventory`` for several factories at once: (alias -> list, alias -> error)."""

    async def _one(alias: str, sub: str, rg: str, name: str):
        try:
            listed = await _cached_inventory(
                alias, sub, rg, name, max_age=max_age, definitions=definitions
            )
            return alias, listed, None
        except Exception as exc:  # noqa: BLE001 - reported per factory
            logger.warning(
                "ADF inventory %s failed (%s): %s", name, type(exc).__name__, _truncate(exc)
            )
            return alias, None, _truncate(exc)

    found: dict = {}
    failed: dict = {}
    for alias, pipelines, error in await asyncio.gather(*(_one(*t) for t in targets)):
        if error is None:
            found[alias] = pipelines
        else:
            failed[alias] = error
    return found, failed


async def _reread_stale(targets: list, inventories: dict, failed: dict) -> tuple[dict, dict] | None:
    """Re-read the lists a NEGATIVE answer rests on that are over _INVENTORY_RECHECK_SECONDS old.

    Returns ``(inventories, failed)`` updated and in ``targets`` order, or None
    when every list read was already that fresh, so the answer stands. A
    factory that could not be read is not retried.
    """
    stale = [
        t
        for t in targets
        if t[0] in inventories and (_inventory_age(t) or 0.0) > _INVENTORY_RECHECK_SECONDS
    ]
    if not stale:
        return None
    logger.info("ADF inventory re-read before a negative answer: %s", [t[3] for t in stale])
    fresh, errors = await _inventories(stale, max_age=_INVENTORY_RECHECK_SECONDS)
    lists, problems = {**inventories, **fresh}, {**failed, **errors}
    return (
        {t[0]: lists[t[0]] for t in targets if t[0] in lists and t[0] not in errors},
        {t[0]: problems[t[0]] for t in targets if t[0] in problems},
    )


async def _still_published(hit: _PipelineHit) -> bool:
    """False only when ``hit`` came from a list over _INVENTORY_RECHECK_SECONDS old and ADF
    no longer has it.

    A cached list that names a pipeline can be wrong in one way that changes an
    answer: the pipeline was deleted since, and an empty run list would then be
    answered as an idle pipeline instead of a missing one. One GET settles it.
    Any error other than a 404 keeps the list's answer.
    """
    target = (hit.alias, hit.sub, hit.rg, hit.factory_name)
    if (_inventory_age(target) or 0.0) <= _INVENTORY_RECHECK_SECONDS:
        return True
    try:
        await (await _client(hit.sub)).pipelines.get(hit.rg, hit.factory_name, hit.name)
    except ResourceNotFoundError:
        logger.info(
            "ADF pipeline %r is no longer in %s; its cached list is dropped",
            hit.name, hit.factory_name,
        )
        _forget_inventory(target)
        return False
    except Exception as exc:  # noqa: BLE001 - cannot tell, so the list stands
        logger.info("ADF check that %r still exists skipped: %s", hit.name, _truncate(exc))
    return True


def _name_matches(pipelines: list[_PipelineInfo], wanted: str) -> tuple[list[_PipelineInfo], str]:
    """The pipelines ``wanted`` names, at the strictest tier that matches anything.

    exact → case-insensitive (ADF names are unique that way, so at most one) →
    separator-insensitive ('pl_a_b' for 'pl-a-b', which can match several).
    """
    exact = [p for p in pipelines if p.name == wanted]
    if exact:
        return exact, "exact"
    folded = [p for p in pipelines if p.name.casefold() == wanted.casefold()]
    if folded:
        return folded, "case-insensitive"
    squashed = _squash(wanted)
    loose = [p for p in pipelines if squashed and _squash(p.name) == squashed]
    return loose, ("separator-insensitive" if loose else "")


_MATCH_TIERS = ("exact", "case-insensitive", "separator-insensitive")


def _closest_names(wanted: str, pipelines: list[_PipelineInfo]) -> list[_PipelineInfo]:
    """Up to _SUGGESTIONS_MAX published pipelines that look like ``wanted``.

    Scored two ways and the better one kept: character similarity on the
    squashed names (typos, a dropped segment) and the share of the caller's
    words that appear in the name or folder (a partial name such as 'surveyco
    daily ingest'). Similarity alone needs 0.7: at 0.56, 'LedgerSync' (a wiki
    page) offered pl_FileShareSync, and the agent described that pipeline.
    Default factory first on a tie.
    """
    target = _squash(wanted)
    words = _tokens(wanted)
    scored = []
    for p in pipelines:
        similarity = difflib.SequenceMatcher(None, target, _squash(p.name)).ratio()
        haystack = f"{p.name} {p.folder}".casefold()
        coverage = sum(1 for w in words if w in haystack) / len(words) if words else 0.0
        if coverage >= 0.5 or similarity >= 0.7:
            scored.append((max(similarity, coverage), p))
    scored.sort(key=lambda item: -item[0])
    return [p for _, p in scored[:_SUGGESTIONS_MAX]]


def _pipeline_cells(p: _PipelineInfo) -> str:
    """'factory | folder | pipeline' — how every pipeline listing names one."""
    return f"{_factory_name(p.alias)} | {_folder_text(p.folder)} | {p.name}"


# What a missing pipeline means, per kind of caller. The run tools reached here
# from an EMPTY run list; the structure tool from a 404 on the definition.
_MISSING_FROM_RUNS = " — the empty run list means the pipeline is missing, not idle."
_MISSING_FROM_STRUCTURE = (
    ", so it has no structure to show. This is a definitive answer, not a lookup failure."
)


def _missing_pipeline_text(
    wanted: str, searched: list[str], failed: dict, inventories: dict, consequence: str
) -> str:
    """The "does not exist" answer, naming everywhere that was searched and what is close.

    DOES NOT EXIST only when every factory was read: a factory whose list could
    not be read may hold the pipeline, so then it is "not found" there instead.
    """
    read = ", ".join(_factory_label(a) for a in searched)
    if failed:
        headline = (
            f"[adf-agent] Pipeline '{wanted}' was NOT FOUND in the factories that could be "
            f"read ({read}), but these could NOT be read, so it may be in one of them: "
            + "; ".join(f"{_factory_label(a)} ({error})" for a, error in failed.items())
            + ". So this is NOT an answer that it does not exist."
        )
    elif len(searched) == 1:
        headline = f"[adf-agent] Pipeline '{wanted}' DOES NOT EXIST in factory {read}{consequence}"
    else:
        headline = (
            f"[adf-agent] Pipeline '{wanted}' DOES NOT EXIST in any configured factory "
            f"(searched {read}){consequence}"
        )
    lines = [
        headline,
        "  Matched ignoring letter case, '-'/'_'/space differences and any folder path.",
    ]
    close = _closest_names(wanted, [p for a in searched for p in inventories.get(a, [])])
    if close:
        lines.append("  Closest published names (factory | folder | pipeline):")
        lines += [f"    - {_pipeline_cells(p)}" for p in close]
        # Facts, not "call again with …": the subagent copies tool lines into
        # its answer, and an instruction to call a tool reached users verbatim.
        lines.append(
            "  None of these is the name asked for; each is named exactly as published, "
            "with its factory."
        )
    else:
        # Said outright: with neither suggestions nor this line, the answer could
        # not tell "nothing is close" from "nothing was compared" (UC2-08).
        lines.append(f"  No published pipeline in {read} has a similar name.")
    lines.append(
        "  This was a check for the name itself; a keyword or partial-name search "
        "(names, folders, descriptions) can still be run."
    )
    lines.append(f"  {_PUBLISHED_ONLY_NOTE}")
    return "\n".join(lines)


async def _locate_pipeline(
    requested: str,
    factory: str,
    consequence: str = _MISSING_FROM_RUNS,
    *,
    max_age: float | None = None,
) -> _PipelineHit | str | None:
    """Find the pipeline a caller meant, across every configured factory.

    Returns a ``_PipelineHit`` (where it is and its exact name), a model-facing
    string (it does not exist, or the name is ambiguous), or None when no
    inventory could be read at all — the caller then keeps its plain answer
    rather than claiming anything.

    The named (or default) factory is searched first; with neither, every
    factory is searched alike. An EXPLICIT factory is honoured: a pipeline found
    only elsewhere is reported as being there, never silently answered from a
    factory the caller did not ask about. With no factory named, a pipeline in
    other factories under one name is used — that is the common "the tool
    looked in the default factory" miss — and different names are handed back
    as a choice. Same-name copies in other factories ride along on the hit.
    """
    wanted = _bare_pipeline_name(requested)
    explicit = (factory or "").strip()
    try:
        primary = _resolve_factory(explicit) if explicit or _default_alias() else None
    except _InputError as exc:
        return str(exc)
    others = [t for t in _configured_targets() if primary is None or t[0] != primary[0]]
    targets = [primary, *others] if primary else others
    inventories, failed = await _inventories(targets, max_age=max_age)
    by_alias = {t[0]: t for t in targets}

    def _hit(p: _PipelineInfo, how: str) -> _PipelineHit:
        alias, sub, rg, name = by_alias[p.alias]
        copies = tuple(
            _PipelineHit(*by_alias[q.alias], q.name, q.folder, _name_matches([q], wanted)[1])
            for a, listed in inventories.items()
            if a != alias
            for q in listed
            if q.name.casefold() == p.name.casefold()
        )
        found = _PipelineHit(alias, sub, rg, name, p.name, p.folder, how, copies)
        logger.info(
            "ADF pipeline %r resolved to %r in %s (folder %s, %s match, %d other copies)",
            requested, p.name, name, _folder_text(p.folder), how, len(copies),
        )
        return found

    def _choice(matches: list[_PipelineInfo], intro: str) -> str:
        logger.info(
            "ADF pipeline %r is ambiguous: %s", requested, [_pipeline_cells(p) for p in matches]
        )
        return "\n".join(
            [f"[adf-agent] {intro} (factory | folder | pipeline):"]
            + [f"  - {_pipeline_cells(p)}" for p in matches]
            + ["  Each is a separate pipeline, and which one is meant decides the answer."]
        )

    def _decide() -> _PipelineHit | str | None:
        if not inventories:
            return None
        matches, how = _name_matches(inventories.get(primary[0], []) if primary else [], wanted)
        if len(matches) == 1:
            return _hit(matches[0], how)
        if matches:
            return _choice(
                matches,
                f"'{wanted}' matches {len(matches)} pipelines in factory "
                f"{_factory_label(primary[0])} once case and separators are ignored",
            )

        elsewhere: list[tuple[int, _PipelineInfo, str]] = []
        for alias, *_ in others:
            found, tier = _name_matches(inventories.get(alias, []), wanted)
            elsewhere += [(_MATCH_TIERS.index(tier), p, tier) for p in found]
        if elsewhere:
            best = min(rank for rank, _, _ in elsewhere)
            elsewhere = [(rank, p, tier) for rank, p, tier in elsewhere if rank == best]
            if explicit:
                logger.info(
                    "ADF pipeline %r not in named factory %s; found elsewhere",
                    requested, primary[3],
                )
                return _choice(
                    [p for _, p, _ in elsewhere],
                    f"Pipeline '{wanted}' DOES NOT EXIST in factory {_factory_label(primary[0])}, "
                    "the factory that was named — it exists in another configured factory",
                )
            if len({p.name.casefold() for _, p, _ in elsewhere}) == 1:
                _, p, tier = elsewhere[0]
                return _hit(p, tier)
            return _choice(
                [p for _, p, _ in elsewhere],
                f"Pipeline '{wanted}' is not in the default factory "
                f"{_factory_label(primary[0])} and exists in more than one other factory"
                if primary
                else f"'{wanted}' matches more than one pipeline across the configured factories",
            )

        searched = [t[0] for t in targets if t[0] in inventories]
        logger.info(
            "ADF pipeline %r not found in %s", requested, [_factory_name(a) for a in searched]
        )
        return _missing_pipeline_text(wanted, searched, failed, inventories, consequence)

    # Every text answer (the pipeline is missing, is not in the factory named, or
    # the name is ambiguous) rests on what a list did NOT show, so it is decided
    # again on lists no older than _INVENTORY_RECHECK_SECONDS. _hit and _decide
    # read the re-read lists through the closure.
    located = _decide()
    if isinstance(located, str):
        reread = await _reread_stale(targets, inventories, failed)
        if reread is not None:
            inventories, failed = reread
            located = _decide()
    return located


def _resolution_note(
    requested: str, hit: _PipelineHit, asked_alias: str | None, status: str = ""
) -> str:
    """The line that says the answer below is for a resolved name or factory.

    Said up front, with the exact values to reuse, because every follow-up call
    that repeats the original spelling would otherwise miss again. Stated as a
    fact, not an instruction: "in follow-up calls pass pipeline_name=…" reached
    the user word for word (QA-02, run 6). ``asked_alias`` is None when no
    factory was named and none is the default; ``status`` is the run status the
    other copy was checked for.
    """
    changes = []
    if hit.name != requested:
        changes.append(f"'{requested}' matched pipeline '{hit.name}' ({hit.how})")
    copies = [c.alias for c in hit.copies]
    if asked_alias is None:
        changes.append(f"it is in factory {_factory_label(hit.alias)}")
    elif asked_alias in copies:
        # The status is named: "no matching runs" read as "no runs" next to that
        # copy's Succeeded run listed in the same answer (QA-02, run l6).
        changes.append(
            f"factory {_factory_label(asked_alias)} also has it, but no "
            f"{status + ' ' if status else ''}runs in this window"
        )
    elif hit.alias != asked_alias:
        changes.append(
            f"it is in factory {_factory_label(hit.alias)}, not {_factory_label(asked_alias)}"
        )
    if others := [a for a in copies if a != asked_alias]:
        changes.append("also published in factory " + ", ".join(map(_factory_label, others)))
    folder = f"; ADF Studio folder: {_folder_text(hit.folder)}"
    return (
        f"[adf-agent] NOTE: {'; '.join(changes) or f'pipeline {hit.name!r}'}{folder}. "
        f"The results below are for pipeline '{hit.name}' in factory "
        f"{_factory_label(hit.alias)}."
    )


def _folder_clause(hit, alias: str, pipeline_name: str, note: str) -> str:
    """' (ADF Studio folder: …)' for an answer with no run rows, or ''.

    No row is left to say where the pipeline sits in ADF Studio, and the agent
    does not always search for it first (SRCH-08, run l8). '' at the root, when
    ``hit`` is another pipeline, or when the NOTE above already names the folder.
    """
    if (
        not isinstance(hit, _PipelineHit)
        or not hit.folder
        or (hit.alias, hit.name) != (alias, pipeline_name)
        or "ADF Studio folder:" in note
    ):
        return ""
    return f" (ADF Studio folder: {hit.folder})"


async def _probe_runs(
    hit: _PipelineHit, after: datetime, before: datetime | None, status: str = ""
) -> bool | None:
    """Whether ``hit`` has any run in the window with that status (None = could not tell)."""
    try:
        client = await _client(hit.sub)
        page = await client.pipeline_runs.query_by_factory(
            hit.rg,
            hit.factory_name,
            _runs_params(hit.name, after, before or datetime.now(timezone.utc), status),
        )
    except Exception as exc:  # noqa: BLE001 - an unknown just cannot decide
        logger.warning(
            "ADF run probe for %s in %s failed: %s", hit.name, hit.factory_name, _truncate(exc)
        )
        return None
    return bool(getattr(page, "value", None))


async def _retarget(
    requested: str,
    pipeline_name: str,
    factory: str,
    alias: str,
    *,
    after: datetime,
    before: datetime | None = None,
    status: str = "",
    hit: _PipelineHit | None = None,
) -> _PipelineHit | str | None:
    """After an EMPTY run query: the pipeline to query instead, a final answer, or None.

    None means "the name was right — it simply has no runs" (or nothing could be
    checked), so the caller keeps its own no-runs answer. ``hit`` is a lookup the
    caller already made. With no factory named, a pipeline published in several
    factories is settled by which copy has runs in the window with that
    ``status``: the copy queried can be the empty one (QA's pl-100-00 failures
    were in its second factory).
    """
    if hit is None:
        hit = await _locate_pipeline(requested or pipeline_name, factory)
    if isinstance(hit, _PipelineHit) and not await _still_published(hit):
        hit = await _locate_pipeline(
            requested or pipeline_name, factory, max_age=_INVENTORY_RECHECK_SECONDS
        )
    if not isinstance(hit, _PipelineHit):
        return hit
    queried = (alias, pipeline_name)
    if hit.copies and not (factory or "").strip():
        everywhere = (hit, *hit.copies)
        candidates = [c for c in everywhere if (c.alias, c.name) != queried]
        found = await asyncio.gather(*(_probe_runs(c, after, before, status) for c in candidates))
        with_runs = [c for c, ok in zip(candidates, found) if ok]
        # The factory just queried, under its exact name, wins over the others.
        chosen = [c for c in with_runs if c.alias == alias] or with_runs
        if len(chosen) == 1:
            logger.info("ADF pipeline %r: runs found in copy %s", hit.name, chosen[0].factory_name)
            return replace(chosen[0], copies=tuple(c for c in everywhere if c is not chosen[0]))
        if chosen:
            head = f"Pipeline '{hit.name}' has such runs in more than one factory"
            return "\n".join(
                [f"[adf-agent] {head} (factory | folder | pipeline):"]
                + [f"  - {_factory_name(c.alias)} | {_folder_text(c.folder)} | {c.name}"
                   for c in chosen]
                + [
                    (
                        "  Each factory's copy has its own runs, and which one is meant "
                        "decides the answer."
                    )
                ]
            )
    return None if (hit.alias, hit.name) == queried else hit


async def _start_pipeline(requested: str, pipeline_name: str, factory: str):
    """Where a run tool queries first: ``(target, pipeline name, note, hit)``, or a final answer.

    The named or default factory, as always. With several factories and no
    default, the pipeline is found in all of them first, instead of the "pass
    factory=" error that left the model guessing one of seven.
    """
    if pipeline_name and not (factory or "").strip() and _default_alias() is None:
        hit = await _locate_pipeline(requested or pipeline_name, "")
        if isinstance(hit, str):
            return hit
        if hit is not None:
            target = (hit.alias, hit.sub, hit.rg, hit.factory_name)
            return target, hit.name, _resolution_note(requested, hit, None) + "\n", hit
    try:
        return _resolve_factory(factory), pipeline_name, "", None
    except _InputError as exc:
        return str(exc)


async def _copies_note(
    alias: str,
    pipeline_name: str,
    *,
    after: datetime | None,
    before: datetime | None,
    status: str = "",
) -> str:
    """A NOTE naming the other factories that publish this pipeline name ('' if none).

    For an answer from one factory's copy that no lookup has described: when
    that copy had runs, nothing said another factory publishes the same name,
    and its runs went unmentioned (QA-07: pl-100-00 is in example-data-factory and
    fileShare-to-ADF). A factory whose pipeline list is cached is checked in
    that list; any other gets one GET, which ADF answers for any casing. Then a
    probe for ``status`` runs in the same window for each copy. Without
    ``after`` (a definition, which has no window) nothing is probed. A factory
    that can't be read is left out.
    """
    if not pipeline_name:
        return ""

    async def _copy(other: str, sub: str, rg: str, factory_name: str):
        listed = _fresh_inventory((other, sub, rg, factory_name))
        if listed is not None:
            wanted = pipeline_name.casefold()
            name = next((p.name for p in listed if p.name.casefold() == wanted), None)
            if name is None:
                return None
        else:
            try:
                found = await (await _client(sub)).pipelines.get(rg, factory_name, pipeline_name)
            except Exception as exc:  # noqa: BLE001 - no copy, or none that can be seen
                if not isinstance(exc, ResourceNotFoundError):
                    logger.info("ADF copy check in %s skipped: %s", factory_name, _truncate(exc))
                return None
            name = getattr(found, "name", None) or pipeline_name
        hit = _PipelineHit(other, sub, rg, factory_name, name, "", "exact")
        return hit, await _probe_runs(hit, after, before, status) if after else None

    others = [t for t in _configured_targets() if t[0] != alias]
    copies = [c for c in await asyncio.gather(*(_copy(*t) for t in others)) if c]
    if not copies:
        return ""
    kind = f"{status} runs" if status else "runs"
    probed = {True: f"it has {kind} in this window", False: f"no {kind} in this window"}
    where = ", ".join(
        _factory_label(hit.alias)
        + (f" ({probed.get(has, 'its runs could not be checked')})" if after else "")
        for hit, has in copies
    )
    return (
        f"[adf-agent] NOTE: pipeline '{pipeline_name}' is also published in factory {where}. "
        f"Each factory's copy is a separate pipeline with its own {'runs' if after else 'definition'}"
        f"; the results below are for factory {_factory_label(alias)} only.\n"
    )


# --- shared analytics helpers -------------------------------------------------
# Deterministic building blocks for the discovery / recovery / runtime tools.
# The business rules (trigger match, exact-parameter match, runtime maths) live
# HERE, in code, not in the model — the tools compute; the model presents.


def _extract_trigger_name(run) -> str:
    """The invoking entity's name from a run's invocation info ('' if unknown).

    ADF records what started a run on ``invoked_by`` — a manual start, a trigger,
    or a parent pipeline's Execute Pipeline activity. Trigger comparisons read
    this CLIENT-SIDE because the run-query API has no trigger filter operand.
    """
    ib = getattr(run, "invoked_by", None)
    return (getattr(ib, "name", "") or "") if ib else ""


def _invoker_identity(run) -> str:
    """Who started a run, as recovery compares it ('' if unknown).

    A trigger or a manual start is named by ``invoked_by.name``. A parent's
    Execute Pipeline activity is not: ADF puts that ACTIVITY run's id there,
    new on every run of the parent, so a child pipeline could never match its
    own rerun. Its invoker is the parent PIPELINE, which ADF names separately.
    """
    ib = getattr(run, "invoked_by", None)
    parent = getattr(ib, "pipeline_name", None) if ib else None
    if parent and getattr(ib, "invoked_by_type", None) == "PipelineActivity":
        return f"pipeline {parent}"
    return _extract_trigger_name(run)


def _started_by_activity(run, triggered_by: str) -> bool:
    """True when ``triggered_by`` is the GUID ADF Monitor shows as this run's Triggered By.

    A pipeline a parent starts through Execute Pipeline — QA's "generic"
    pipelines are — shows that ACTIVITY run's id in Monitor's Triggered By
    column: neither a trigger name nor a pipeline run id, so neither lookup
    finds it. ADF records it as the invoker's ``name`` and ``id``.
    """
    ib = getattr(run, "invoked_by", None)
    if not ib or getattr(ib, "invoked_by_type", None) != "PipelineActivity":
        return False
    wanted = (triggered_by or "").strip().casefold()
    return bool(wanted) and any(
        wanted == (getattr(ib, field, None) or "").casefold() for field in ("name", "id")
    )


def _started_by(run, trigger_name: str) -> bool:
    """list_pipeline_runs' trigger filter: what started the run, by any name it goes by.

    A trigger or a manual start matches its exact name, as before. A child run
    has no trigger of its own, so it also matches the Triggered By GUID Monitor
    shows for it, or its parent pipeline's name — spelled loosely, or in the
    'pipeline <name>' form the recovery tool prints.
    """
    if _extract_trigger_name(run) == trigger_name or _started_by_activity(run, trigger_name):
        return True
    parent = _invoker_identity(run).removeprefix("pipeline ") if _is_child_run(run) else ""
    wanted = trigger_name.strip().removeprefix("pipeline ")
    return bool(parent) and _squash(parent) == _squash(wanted)


def _normalized_parameters(run) -> dict:
    """A run's parameter dict, treating a missing/None set as empty.

    Values are returned EXACTLY as ADF gave them — no case-folding, type
    coercion, or key dropping — so a later exact comparison stays faithful.
    """
    return dict(getattr(run, "parameters", None) or {})


def _exact_parameter_match(left, right) -> bool:
    """True only if two parameter sets are identical.

    ``dict ==`` is order-independent (different key order still matches) yet key-
    and value-exact (a changed value, or an added/removed parameter, does NOT
    match). A missing set is treated as empty, never as a wildcard.
    """
    return (left or {}) == (right or {})


def _runtime_ms(run):
    """A run's duration in ms, or None when it has no final runtime yet."""
    return getattr(run, "duration_in_ms", None)


def _completed_runs(runs: list) -> list:
    """Terminal runs (Succeeded/Failed/Cancelled) that carry a real duration.

    Active runs are excluded because they have no final runtime. Per the runtime
    use cases this is "completed", NOT "successful": a Failed or Cancelled run
    still completed and its runtime counts toward the history.
    """
    return [r for r in runs if _is_terminal_run(r) and _runtime_ms(r) is not None]


def _is_terminal_run(run) -> bool:
    """True when a run has reached a final state (Succeeded/Failed/Cancelled)."""
    return getattr(run, "status", None) in _TERMINAL_STATUSES


def _runtime_stats(runs: list) -> dict | None:
    """count / avg / min / max duration (ms) over the given completed runs.

    Returns None when there is nothing to aggregate, so callers say "no runtime
    history" rather than dividing by zero.
    """
    durations = [_runtime_ms(r) for r in runs]
    durations = [d for d in durations if d is not None]
    if not durations:
        return None
    return {
        "count": len(durations),
        "avg_ms": sum(durations) / len(durations),
        "min_ms": min(durations),
        "max_ms": max(durations),
    }


def _fmt_duration(ms) -> str:
    """Render a millisecond duration as e.g. '2h 48m 03s' ('—' when unknown)."""
    if ms is None:
        return "—"
    total_seconds = int(round(ms / 1000))
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes or hours:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds:02d}s" if (hours or minutes) else f"{seconds}s")
    return " ".join(parts)


def _fmt_ts(value) -> str:
    """Render an ADF timestamp as unambiguous UTC: '2026-09-16 00:43:21 UTC'.

    Every time ADF returns is UTC, but ``str(datetime)`` spells that zone as a
    bare '+00:00' offset — and the ADF Portal shows LOCAL time by default, so a
    run at 00:43 UTC is displayed there on the PREVIOUS evening. Read side by
    side, the unlabelled form looks like the agent invented a date a day out.
    Labelling the zone HERE rather than in the prompt means every tool line
    carries it whether or not the model remembers to — it does not always: it
    has relayed a start time with the offset stripped off entirely. Sub-second
    precision is dropped as operational noise; run IDs, not microseconds, are
    what tell two runs apart. A naive datetime is rendered as-is and still
    labelled (ADF's wire format is Z-suffixed, so naive can only mean UTC),
    while a value that is not a datetime is passed through untouched rather
    than labelled on an assumption.
    """
    if value is None:
        return "(unknown)"
    if not isinstance(value, datetime):
        return str(value)
    moment = value.astimezone(timezone.utc) if value.utcoffset() is not None else value
    return moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def _sort_by_start(runs: list, newest_first: bool = True) -> list:
    """Runs ordered by start time; runs without a start sink to the end.

    Client-side ordering the analytics tools rely on — ADF's DESC order applies
    to a single query, but recovery/estimate merge and re-slice runs after
    filtering, so they re-sort explicitly rather than trust arrival order.
    """
    dated = [r for r in runs if getattr(r, "run_start", None) is not None]
    undated = [r for r in runs if getattr(r, "run_start", None) is None]
    dated.sort(key=lambda r: r.run_start, reverse=newest_first)
    return dated + undated


# --- pipeline-definition search (used by discover_pipelines_by_source_system) --
# The named sections of a pipeline definition a source-system reference can hide
# in. azure-mgmt-datafactory 9.2.0's as_dict() puts these at the TOP level;
# the attribute fallback below (and the offline fake) nest everything but the
# name under 'properties'. _matched_sections reads either shape. 'folder' is the
# ADF Studio folder path: a pipeline filed under 'SurveyCo Outbound' is about
# SurveyCo even when nothing else in it says so, and without the section that
# match was reported as the meaningless 'matched: definition'.
_DEFINITION_SECTIONS = (
    "name", "description", "folder", "parameters", "variables", "annotations", "activities"
)


def _definition_wire(pipeline) -> dict:
    """A pipeline definition as a plain nested dict (wire shape when available)."""
    if isinstance(pipeline, dict):
        # Raw ARM JSON from _keep_wire: already the nested {name, properties}
        # shape _matched_sections prefers, and the only shape that still carries
        # the 'type' discriminator of an activity 9.2.0 cannot model. Rebuild it
        # rather than returning it whole so the ARM 'id' — which spells out the
        # subscription, resource group and factory — cannot manufacture a
        # source-system "match" out of infrastructure names. Mirrors the
        # attribute branch below, including omitting an absent name.
        out: dict = {}
        name = pipeline.get("name")
        if name is not None:
            out["name"] = name
        props = pipeline.get("properties")
        out["properties"] = props if isinstance(props, dict) else {}
        return out
    as_dict = getattr(pipeline, "as_dict", None)
    if callable(as_dict):
        try:
            return as_dict()
        except Exception:  # noqa: BLE001 - fall back to attribute reading
            pass
    props = getattr(pipeline, "properties", None)
    source = props if props is not None else pipeline
    out: dict = {}
    name = getattr(pipeline, "name", None)
    if name is not None:
        out["name"] = name
    section: dict = {}
    for key in _DEFINITION_SECTIONS:
        if key == "name":
            continue
        value = getattr(source, key, None)
        if value is None and source is not pipeline:
            value = getattr(pipeline, key, None)
        if value is not None:
            section[key] = value
    out["properties"] = section
    return out


def _deep_text(obj) -> str:
    """A recursive text rendering of a nested structure for substring search.

    Keys AND values are included, so a token that appears only as a parameter
    name, an annotation, a dataset/linked-service referenceName, or a deeply
    nested activity property is still found. Azure SDK models are unwrapped via
    as_dict; everything else is walked structurally.
    """
    as_dict = getattr(obj, "as_dict", None)
    if callable(as_dict) and not isinstance(obj, dict):
        try:
            obj = as_dict()
        except Exception:  # noqa: BLE001
            pass
    if isinstance(obj, dict):
        return " ".join(f"{k} {_deep_text(v)}" for k, v in obj.items())
    if isinstance(obj, (list, tuple, set)):
        return " ".join(_deep_text(v) for v in obj)
    return str(obj)


def _serialize_pipeline_definition(pipeline) -> str:
    """The whole pipeline definition as one lowercased searchable string."""
    return _deep_text(_definition_wire(pipeline)).lower()


def _definition_props(wire: dict) -> dict:
    """The section-bearing half of a wire definition, whichever shape it is in.

    9.2.0's as_dict() has no 'properties' wrapper — the sections sit at the top
    level. Without this the evidence silently collapses to 'name'.
    """
    props = wire.get("properties")
    return props if isinstance(props, dict) else wire


def _matched_sections(pipeline, needle: str) -> list[str]:
    """Which named definition sections contain ``needle`` (already lowercased)."""
    wire = _definition_wire(pipeline)
    props = _definition_props(wire)
    hits = []
    if needle in _deep_text(wire.get("name", "")).lower():
        hits.append("name")
    for key in _DEFINITION_SECTIONS:
        if key == "name":
            continue
        value = props.get(key)
        if value is not None and needle in _deep_text(value).lower():
            hits.append(key)
    return hits


# Evidence is quoted from the definition, so it is bounded twice: at most this
# many "field=value" specifics per matched section, each value windowed to this
# many characters. A discovery row has to JUSTIFY its match on one line, not
# reprint the pipeline.
_EVIDENCE_PER_SECTION = 2
_EVIDENCE_SNIPPET = 60


def _evidence_leaf(text: str, needle: str) -> str:
    """The matching value, windowed around ``needle`` when it is long."""
    text = " ".join(str(text).split())
    if len(text) <= _EVIDENCE_SNIPPET:
        return text
    # Keep the match itself inside the window — a head-only clip of a long
    # description usually cuts off the very word that justified the row.
    start = max(0, max(text.lower().find(needle), 0) - _EVIDENCE_SNIPPET // 3)
    return ("…" if start else "") + text[start : start + _EVIDENCE_SNIPPET] + "…"


def _evidence_paths(value, needle: str, path: str) -> list[str]:
    """``field="value"`` specifics naming exactly where ``needle`` sits in a section.

    Walks the same structure _deep_text flattens, but KEEPS THE KEY PATH, so a
    hit can be quoted as the smallest self-justifying fact: 'matched: parameters'
    never told anyone the pipeline carries SourceSystem="LOANSYS", and a match
    nobody can check reads as an arbitrary one. Dict KEYS are matched too (a
    parameter *named* LOANSYS_ID is a real hit with no matching value); list
    indices are dropped, because an annotation's position is noise.
    """
    as_dict = getattr(value, "as_dict", None)
    if callable(as_dict) and not isinstance(value, dict):
        try:
            value = as_dict()
        except Exception:  # noqa: BLE001 - fall back to the structural walk
            pass
    if isinstance(value, dict):
        hits: list[str] = []
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            if needle in str(key).lower():
                hits.append(child_path)
            else:
                hits.extend(_evidence_paths(child, needle, child_path))
        return hits
    if isinstance(value, (list, tuple, set)):
        return [hit for child in value for hit in _evidence_paths(child, needle, path)]
    text = str(value)
    if needle not in text.lower():
        return []
    return [f'{path}="{_evidence_leaf(text, needle)}"']


def _match_evidence(pipeline, needle: str) -> list[str]:
    """Per-section evidence, each entry naming the field that carried ``needle``.

    Same sections as _matched_sections — which stays the section-level contract
    the SDK-shape tests pin — drilled down one level further. A section falls
    back to its bare name only when the hit spans a key/value boundary _deep_text
    joined and no single field contains the needle.
    """
    props = _definition_props(_definition_wire(pipeline))
    evidence = []
    for section in _matched_sections(pipeline, needle):
        if section == "name":
            evidence.append("name")  # already the row's second column
            continue
        paths = _evidence_paths(props.get(section), needle, section)
        if not paths:
            evidence.append(section)
            continue
        # How MANY fields carried the needle is the strength of the match, and a
        # row that shows two of five understates it — which is how a candidate
        # gets judged weak and dropped. No '|' and no bracketed number: this text
        # lands in a pipe-delimited row that also carries [n] citation markers.
        hidden = len(paths) - _EVIDENCE_PER_SECTION
        shown = ", ".join(paths[:_EVIDENCE_PER_SECTION])
        evidence.append(f"{shown} (… and {hidden} more in {section})" if hidden > 0 else shown)
    return evidence


def _render_runs(
    runs: list, alias: str, pipeline_name: str, complete: bool, sub: str, rg: str, name: str,
    status_asked: str = "",
) -> str:
    """Render a run listing: header, per-pipeline totals when capped, then rows.

    Every row carries a deep link to its own run — this tool is the single
    biggest producer of run ids in the file, and its docstring tells the model to
    hand those ids onward, so an unopenable id here propagates everywhere. The
    Monitor footer is NOT what makes them checkable: it opens on the last 24
    hours while this tool's default window is 7 days, so most rows it prints are
    invisible behind it. It stays because it is the only affordance for the runs
    BEYOND the row cap, and for a reader who wants to browse rather than open one
    run. The factory triple is taken rather than a finished URL so the rows and
    the footer cannot come to name two different factories.
    """
    # The status filter is in the count: '1 run(s)' over a Failed-only listing
    # read as the pipeline having run once (QA-02, run l5).
    header = (
        f"[adf-agent] {len(runs)}{'' if complete else '+'} "
        f"{status_asked + ' ' if status_asked else ''}run(s) (newest first) in factory "
        f"{_factory_label(alias)}" + (f" for '{pipeline_name}'" if pipeline_name else "")
    )
    if not complete:
        header += (
            f" (window has even more runs — counts are lower bounds after "
            f"{_RUNS_MAX_PAGES} pages; narrow the window or filters for exact totals)"
        )
    if len(runs) > _MAX_RUN_ROWS:
        header += "\n  totals by pipeline and status:"
        counts = Counter((r.pipeline_name, r.status) for r in runs)
        for (pipe, run_status), n in sorted(counts.items()):
            header += f"\n    - {pipe} | {run_status}: {n}"
        header += f"\n  showing the newest {_MAX_RUN_ROWS} runs:"
    # The link is the LAST column on purpose: 'runId={id} ' keeps its trailing
    # space, so anything parsing the id out of a row still reads a clean value.
    rows = [
        f"  - runId={r.run_id} | {r.pipeline_name} | {r.status} | "
        f"start={_fmt_ts(r.run_start)} | {r.duration_in_ms or 0} ms | "
        f"triggeredBy={_invoked_text(r)} | {_run_link(sub, rg, name, r.run_id)}"
        for r in runs[:_MAX_RUN_ROWS]
    ]
    footer = "\n" + "\n".join(_monitor_footer(sub, rg, name, pipeline_name=pipeline_name))
    return header + "\n" + "\n".join(rows) + footer


@tool
async def list_factories() -> str:
    """List the Azure Data Factories this agent can query, marking the default.

    Use this when the user asks which factories/environments are available, or
    when a factory is needed and the user has not named one. Takes no arguments.
    Returns the factories' Azure resource names — the names the ADF UI shows.
    Pass a returned name straight back as the `factory` argument of other tools.
    """
    mapping = settings.adf_factory_mapping
    if not mapping:
        return "[adf-agent] No Data Factory is configured (ADF_FACTORY_MAPPING is empty)."
    default = _default_alias()
    lines = [
        f"  - {_factory_label(alias)}" + ("  (default)" if alias == default else "")
        for alias in _factory_aliases()
    ]
    return f"[adf-agent] {len(mapping)} configured factory(ies):\n" + "\n".join(lines)


def _pipeline_row(name: str, description, run=None, link: str = "", folder: str = "") -> str:
    """One inventory row: the factory's own description, plus the last run if known."""
    # The description is the factory's own metadata; pipelines without one get
    # "(no description set)" so the model reports that honestly instead of
    # inventing a gloss from the pipeline name.
    text = _truncate(description) if description else "(no description set)"
    # The folder rides in brackets AFTER the name, never as a path prefix: a
    # 'folder/name' rendering gets copied back as a pipeline name, which ADF
    # cannot match.
    label = f"{name} [folder: {folder}]" if folder else name
    if run is None:
        return f"  - {label} — {text}"
    row = (
        f"  - {label} — {text} | last run {_fmt_ts(getattr(run, 'run_start', None))} "
        f"({getattr(run, 'status', 'unknown')})"
    )
    return f"{row} | {link}" if link else row


def _inactive_names(names: list[str]) -> str:
    """The hidden pipelines by name, the first _INACTIVE_NAMES_MAX of them.

    A bare count reads as "trust me", and was all a factory with more than a
    handful of retired pipelines ever got — so the one pipeline the user was
    looking for was routinely among the unnamed. Past the cap the rest are
    counted, with the way to see them all.
    """
    if not names:
        return "."
    shown = sorted(names)[:_INACTIVE_NAMES_MAX]
    rest = len(names) - len(shown)
    return ": " + ", ".join(shown) + (f" … and {rest} more" if rest else "") + "."


async def _latest_run_by_pipeline(
    sub: str, rg: str, factory_name: str, names: list[str], after: datetime, before: datetime
) -> tuple[dict, bool]:
    """Map pipeline name -> its most recent run in the window, plus a complete flag.

    One factory-wide, newest-first sweep first, never one query per definition
    up front: most "what pipelines are there" questions are answered by it alone.
    The sweep is capped (_INVENTORY_SWEEP_PAGES), and in a factory with an
    every-minute trigger the cap is reached within hours — every pipeline that
    last ran before that was then reported as inactive. So when the sweep is cut
    short, the pipelines it did not see are checked individually, one page each
    (_latest_runs), over the whole window. The flag is False only when some
    pipeline could still not be checked.
    """
    client = await _client(sub)
    runs, complete = await _page_runs(
        client, rg, factory_name, _runs_params("", after, before), _INVENTORY_SWEEP_PAGES
    )
    latest: dict = {}
    for run in _sort_by_start(runs):
        key = getattr(run, "pipeline_name", None)
        if key and key not in latest:
            latest[key] = run
    if complete:
        return latest, True

    unseen = [n for n in names if n not in latest]
    probe = unseen[:_INVENTORY_PROBE_MAX]
    logger.info(
        "ADF inventory %s: activity sweep truncated after %d run(s); checking %d of %d "
        "unseen pipeline(s) individually back to %s",
        factory_name, len(runs), len(probe), len(unseen), _fmt_ts(after),
    )
    # Over the WHOLE window, not just the part older than the sweep: the window
    # filters on last-updated while the sweep is ordered by start, so a
    # long-running run can fall between the two.
    found, errors = await _latest_runs(sub, rg, factory_name, probe, after, before)
    latest.update({n: r for n, r in found.items() if r is not None})
    # Newest-first is the contract callers rank by, so re-sort after the merge.
    latest = {r.pipeline_name: r for r in _sort_by_start(list(latest.values()))}
    return latest, not errors and len(probe) == len(unseen)


@tool
async def list_pipelines(
    factory: str = "",
    include_inactive: bool = False,
    active_days: int = _INVENTORY_ACTIVE_DAYS,
) -> str:
    """List the pipelines that are actually in use in an Azure Data Factory.

    By DEFAULT this returns only ACTIVE pipelines — those with at least one run
    in the last 30 days. A factory keeps every definition ever deployed, so the
    unfiltered inventory buries the handful anyone operates under retired ones.
    Same activity rule as discover_pipelines_by_source_system, so "active" means
    one thing across every ADF answer.

    Args:
        factory: Optional factory alias. Leave empty to
                 use the default factory.
        include_inactive: Set true ONLY when the user explicitly asks for every
                 pipeline, for retired/archived/all pipelines, or for a pipeline
                 the default window hid. Never set it to pad a thin answer.
        active_days: Size of the activity window in days (default 30). Set it
                 only when the user names a different period. Ignored entirely
                 when include_inactive is true.

    Pipelines in ADF Studio folders (at any depth) are included; each row gives
    the bare pipeline name — the only form other tools accept — with its folder
    in brackets.

    Use this when the user asks what pipelines exist in a factory, or as a first
    step before looking at runs. To look for a particular pipeline by keyword,
    partial name or folder, use find_pipelines instead: it searches every
    configured factory, inactive pipelines included.
    """
    try:
        alias, sub, rg, name = _resolve_factory(factory)
    except _InputError as exc:
        return str(exc)
    target = (alias, sub, rg, name)
    try:
        inventory = await _cached_inventory(*target)
        if not inventory and (_inventory_age(target) or 0.0) > _INVENTORY_RECHECK_SECONDS:
            # "Has no pipelines" is a negative answer: never from an old list.
            inventory = await _cached_inventory(*target, max_age=_INVENTORY_RECHECK_SECONDS)
    except Exception as exc:  # surface auth/permission errors to the model as text
        return (
            f"[adf-agent] ERROR listing pipelines in factory {_factory_label(alias)}: "
            f"{_truncate(exc)}"
        )
    pipes = [(p.name, p.description) for p in inventory]
    folders = {p.name: p.folder for p in inventory}

    def _plain_row(n: str, d) -> str:
        return _pipeline_row(n, d, folder=folders.get(n, ""))

    # No link on either branch below, and the rule is the same one: link only
    # where the output asserts something about RUNS. "No pipelines" and the full
    # definition inventory make no run claim at all, so a Monitor link would
    # answer a question nobody asked — on the longest output this tool produces.
    if not pipes:
        return (
            f"[adf-agent] Factory {_factory_label(alias)} has no pipelines.\n"
            f"  {_PUBLISHED_ONLY_NOTE}"
        )

    if include_inactive:
        listing = "\n".join(_plain_row(n, d) for n, d in pipes)
        return (
            f"[adf-agent] Factory {_factory_label(alias)} has {len(pipes)} pipeline(s) "
            f"— FULL inventory, active and inactive:\n{listing}"
        )

    days = max(1, int(active_days or _INVENTORY_ACTIVE_DAYS))
    now = datetime.now(timezone.utc)
    try:
        latest, complete = await _latest_run_by_pipeline(
            sub, rg, name, [n for n, _ in pipes], now - timedelta(days=days), now
        )
    except Exception as exc:
        # Fail OPEN. A run-query outage must not silently shrink the inventory:
        # hiding pipelines we merely could not check reads as "these do not
        # exist", which is the worse error. Show everything and say why.
        listing = "\n".join(_plain_row(n, d) for n, d in pipes)
        # This branch's whole message is "I could not check which of these
        # actually run", and Monitor is exactly where the reader checks that.
        return (
            f"[adf-agent] Factory {_factory_label(alias)} has {len(pipes)} pipeline(s). "
            f"The {days}-day activity filter could NOT be applied ({_truncate(exc)}), so "
            f"this is the full inventory, active and inactive:\n{listing}\n"
            + "\n".join(_monitor_footer(sub, rg, name))
        )

    # Newest run first, which is what the header promises: _latest_run_by_pipeline
    # fills the map in newest-first order, so its key order IS the ranking and
    # re-sorting on run_start here would only re-litigate the missing-timestamp
    # case it already settled. ADF hands back pipelines alphabetically, and
    # alphabetical order tells nobody which pipeline is running today.
    rank = {n: i for i, n in enumerate(latest)}
    active = sorted(((n, d) for n, d in pipes if n in latest), key=lambda row: rank[row[0]])
    inactive = [n for n, _ in pipes if n not in latest]
    window = f"the last {days} day(s)"
    if not active:
        # The strongest negative claim this tool can make about a whole factory,
        # and the one most often disbelieved (usually it means the wrong factory,
        # a permission problem, or too narrow a window). The link lets the reader
        # disprove it in one click — with the caveat, or the 24-hour grid it
        # opens on "confirms" the claim for entirely the wrong reason.
        return (
            f"[adf-agent] Factory {_factory_label(alias)} has {len(pipes)} pipeline(s), but "
            f"NONE has run in {window} — the factory is not idle-free, it is entirely idle "
            "by this measure. The full inventory, inactive pipelines included, is listed "
            "on request.\n" + "\n".join(_monitor_footer(sub, rg, name))
        )
    # Each active row quotes a last-run time and status, so it makes a claim
    # about one specific run — and _latest_run_by_pipeline already holds that
    # whole run object, run id included, so linking it costs no extra call.
    def _row(n: str, d) -> str:
        run = latest.get(n)
        run_id = getattr(run, "run_id", None) if run is not None else None
        link = _run_link(sub, rg, name, run_id) if run_id else ""
        return _pipeline_row(n, d, run, link, folders.get(n, ""))

    logger.info(
        "ADF list_pipelines %s: %d active, %d hidden (window %d day(s), activity %s)",
        name, len(active), len(inactive), days, "exact" if complete else "PARTIAL",
    )
    listing = "\n".join(_row(n, d) for n, d in active)
    lines = [
        f"[adf-agent] Factory {_factory_label(alias)}: {len(active)} ACTIVE pipeline(s) "
        f"(ran in {window}), newest run first:",
        listing,
    ]
    # Declarative on purpose: an imperative here ("Call list_pipelines(…)")
    # was copied into users' answers word for word (SUP-06, SRCH-10, run 6).
    if inactive:
        lines.append(
            f"  Hidden: {len(inactive)} pipeline(s) defined but with no run in {window}"
            f"{_inactive_names(inactive)} They are listed on request, and a keyword search "
            "covers them too."
        )
    if not complete:
        lines.append(
            "  NOTE: the run history for this window was truncated and not every pipeline "
            "could be checked individually, so a pipeline listed as inactive may have run "
            "early in the window."
        )
    # Monitor IN ADDITION to the per-row links above, not instead of them: the
    # rows cover the active pipelines, while the Hidden and truncated-history
    # notes make claims about runs this listing does NOT name — which is exactly
    # the "no id to link" case the footer exists for.
    lines.extend(_monitor_footer(sub, rg, name))
    return "\n".join(lines)


def _find_rank(p: _PipelineInfo, query: str, words: list[str]) -> tuple[int, list[str]] | None:
    """How strongly a pipeline matches a find_pipelines query, and on which fields.

    Every word of the query must appear somewhere in the pipeline's name,
    folder path, description or annotations (casefolded, separators ignored by
    splitting the query into words). The rank orders the results:
    0 the name itself, 1 every word in the name, 2 name + folder, 3 needs the
    description or annotations. None when some word appears nowhere.
    """
    fields = {
        "name": p.name.casefold(),
        "folder": p.folder.casefold(),
        "description": p.description.casefold(),
        "annotations": " ".join(p.annotations).casefold(),
    }
    squashed = _squash(query)
    if squashed and squashed == _squash(p.name):
        return 0, ["name"]
    whole_in_name = bool(squashed) and squashed in _squash(p.name)
    matched_on = [
        field
        for field, text in fields.items()
        if (field == "name" and whole_in_name) or any(w in text for w in words)
    ]
    if whole_in_name or all(w in fields["name"] for w in words):
        return 1, matched_on
    if not all(any(w in text for text in fields.values()) for w in words):
        return None
    if all(w in fields["name"] or w in fields["folder"] for w in words):
        return 2, matched_on
    return 3, matched_on


@tool
async def find_pipelines(query: str, factory: str = "") -> str:
    """Search for pipelines by keyword, partial name or folder, across every factory.

    The way to FIND a pipeline when the exact name is not known, or to check
    whether one exists at all. Searches every configured factory unless
    ``factory`` names one, and covers every published pipeline — at the root or
    in any ADF Studio folder, active or not. Matching ignores case and treats
    '-', '_', '/', '.' and spaces alike: every word of the query must appear in
    the pipeline's name, folder path, description or annotations.

    Args:
        query:   Words to look for, e.g. "surveyco", "surveyco daily ingest",
                 a folder such as "ingestion/surveyco", or part of a name
                 such as "pl-100".
        factory: Optional factory name to search only that factory. Leave empty
                 to search all of them.

    Returns factory | folder | pipeline | matched-on | last run in the last 30
    days, strongest name matches first. Pass a returned Pipeline value (the bare
    name, never the folder) together with its factory to the other tools.
    """
    query = _clean_name(query)
    words = _tokens(query)
    if not words:
        return (
            "[adf-agent] Please provide words to search for (part of a pipeline name, a "
            "folder, or a keyword such as a source system)."
        )
    explicit = (factory or "").strip()
    try:
        targets = [_resolve_factory(explicit)] if explicit else _configured_targets()
    except _InputError as exc:
        return str(exc)
    if not targets:
        return "[adf-agent] No Data Factory is configured (ADF_FACTORY_MAPPING is empty)."

    order = {t[0]: i for i, t in enumerate(targets)}

    def _ranked(inventories: dict) -> list:
        ranked = []
        for alias, pipelines in inventories.items():
            for p in pipelines:
                found = _find_rank(p, query, words)
                if found is not None:
                    folder, name = p.folder.casefold(), p.name.casefold()
                    ranked.append((found[0], order[alias], folder, name, p, found[1]))
        ranked.sort(key=lambda item: item[:4])
        return ranked

    inventories, failed = await _inventories(targets)
    ranked = _ranked(inventories)
    # "No pipeline matches" is a negative answer: never from an old list.
    if not ranked and (reread := await _reread_stale(targets, inventories, failed)):
        inventories, failed = reread
        ranked = _ranked(inventories)
    unread = "; ".join(f"{_factory_label(a)} ({error})" for a, error in failed.items())
    if not inventories:
        return f"[adf-agent] Could NOT search: no pipeline list could be read — {unread}"
    searched = sum(len(v) for v in inventories.values())
    logger.info(
        "ADF find_pipelines %r: %d match(es) among %d pipeline(s) in %d factory(ies), "
        "%d factory error(s)",
        query, len(ranked), searched, len(inventories), len(failed),
    )

    read = [t[0] for t in targets if t[0] in inventories]
    if len(targets) == 1:
        scope = f"factory {_factory_label(read[0])}"
    elif failed:
        scope = f"the {len(read)} of {len(targets)} configured factories that could be read"
    else:
        scope = f"all {len(targets)} configured factories"
    lines: list[str] = []
    if not ranked:
        everything = [p for pipelines in inventories.values() for p in pipelines]
        lines.append(
            f"[adf-agent] No pipeline matches '{query}' in {scope} (searched {searched} "
            "published pipeline(s) by name, folder, description and annotations)."
        )
        close = _closest_names(query, everything)
        if close:
            lines.append("  Closest names (factory | folder | pipeline):")
            lines += [f"    - {_pipeline_cells(p)}" for p in close]
        lines.append(f"  {_PUBLISHED_ONLY_NOTE}")
    else:
        shown = ranked[:_FIND_MAX_ROWS]
        now = datetime.now(timezone.utc)
        after = now - timedelta(days=_ACTIVE_RUN_DAYS)
        by_alias = {t[0]: t for t in targets}
        # Every factory's rows are checked at once, so the answer waits on the
        # slowest factory rather than on each in turn. One gate still bounds the
        # checks in flight for the whole answer.
        gate = asyncio.Semaphore(_ADF_CONCURRENCY)

        async def _checked(alias: str) -> tuple[str, dict, dict]:
            _, sub, rg, name = by_alias[alias]
            names = [item[4].name for item in shown if item[4].alias == alias]
            try:
                runs, errs = await _latest_runs(sub, rg, name, names, after, now, gate=gate)
            except Exception as exc:  # noqa: BLE001 - reported on the rows
                runs, errs = {}, {n: _truncate(exc) for n in names}
            return alias, runs, errs

        latest: dict = {}
        errors: dict = {}
        aliases = dict.fromkeys(item[4].alias for item in shown)
        for alias, runs, errs in await asyncio.gather(*(_checked(a) for a in aliases)):
            latest.update({(alias, n): r for n, r in runs.items()})
            errors.update({(alias, n): e for n, e in errs.items()})

        lines.append(
            f"[adf-agent] {len(ranked)} pipeline(s) match '{query}' in {scope} "
            f"(name, folder, description and annotations searched; strongest name "
            f"matches first):"
        )
        lines.append("  Factory | Folder | Pipeline | Matched on | Last run (30 days)")
        for _, _, _, _, p, matched_on in shown:
            alias, sub, rg, name = by_alias[p.alias]
            key = (p.alias, p.name)
            run = latest.get(key)
            if key in errors:
                last = f"could not check runs: {errors[key]}"
            elif run is None:
                last = f"no run in the last {_ACTIVE_RUN_DAYS} days"
            else:
                last = (
                    f"{_fmt_ts(getattr(run, 'run_start', None))} ({run.status}) | "
                    f"{_run_link(sub, rg, name, run.run_id)}"
                )
            lines.append(f"  - {_pipeline_cells(p)} | {', '.join(matched_on)} | {last}")
        if len(ranked) > len(shown):
            lines.append(
                f"  … and {len(ranked) - len(shown)} more not shown (showing the first "
                f"{len(shown)}); add words to the query or name a factory to narrow it"
            )
        # No "use the Pipeline value … in other tools" line: it reached users
        # verbatim, and the other tools take a folder path or no factory anyway
        # (_bare_pipeline_name, _locate_pipeline).
    if len(targets) > 1:
        lines.insert(1, "  Factories searched: " + ", ".join(map(_factory_label, read)))
    if failed:
        lines.insert(1, f"  Could NOT search, so matches there are unknown: {unread}")
    return "\n".join(lines)


@tool
async def list_pipeline_runs(
    pipeline_name: str = "",
    last_n_days: int = 7,
    status: str = "",
    trigger_name: str = "",
    start_date: str = "",
    end_date: str = "",
    factory: str = "",
) -> str:
    """List recent pipeline runs in an Azure Data Factory, newest first.

    Args:
        pipeline_name: Optional exact pipeline name to filter by (e.g. "pl_orchestrator").
                       Leave empty to list runs across all pipelines.
        last_n_days:   How far back to look (default 7, minimum 1 — ADF always
                       needs a bounded window, so 0 is treated as 1 day). When
                       end_date is given the span is counted back from it.
        status:        Optional status filter, one of "Queued", "InProgress",
                       "Succeeded", "Failed", "Canceling", "Cancelled" (any
                       casing). Leave empty for all statuses.
        trigger_name:  Optional exact trigger name to filter by (e.g.
                       "tr_every_2_hours") — only runs started by
                       that trigger are returned. For a child pipeline (a
                       "generic" one a parent starts) pass the parent
                       pipeline's name, or the GUID ADF Monitor shows as its
                       Triggered By. Matched against each run's invocation
                       info AFTER the query (ADF's run-query API has no
                       trigger filter). Leave empty for all runs.
        start_date:    Optional window start, "YYYY-MM-DD" (UTC, inclusive).
                       Use with end_date for questions about a specific date
                       range (e.g. "between Jul 10 and Jul 12").
        end_date:      Optional window end, "YYYY-MM-DD" (UTC, inclusive —
                       covers that whole day). On its own it means "the
                       last_n_days ending on that date".
        factory:       Optional factory alias. Leave empty
                       to use the default factory.

    Returns each run's runId, pipeline name, status, start time, duration and
    what triggered it (trigger or parent pipeline).
    Use the returned runId with get_pipeline_run_tree (hierarchical pipelines)
    or get_pipeline_run_details (child-free pipelines) to see error logs.
    """
    # Normalized once here, so the filters ADF receives and the names echoed
    # back to the model are the same text.
    requested = (pipeline_name or "").strip()
    pipeline_name = _bare_pipeline_name(requested)
    trigger_name = (trigger_name or "").strip()
    try:
        after, before = _resolve_window(start_date, end_date, last_n_days)
        run_status = _normalize_status(status)
    except _InputError as exc:
        return str(exc)
    start = await _start_pipeline(requested, pipeline_name, factory)
    if isinstance(start, str):
        return start
    (alias, sub, rg, name), pipeline_name, note, located = start
    # ADF returns pages oldest-first by default, so RunStart DESC (inside
    # _runs_params) is what makes the display cap show the NEWEST runs.
    params = _runs_params(pipeline_name, after, before, run_status)

    try:
        client = await _client(sub)
        runs, complete = await _query_runs(client, rg, name, params)
    except Exception as exc:
        return (
            f"[adf-agent] ERROR querying runs in factory {_factory_label(alias)}: "
            f"{_truncate(exc)}"
        )

    if not runs and pipeline_name:
        # Empty for a NAME is ambiguous: idle, or a spelling ADF's case-
        # sensitive filter cannot match, or a pipeline in another factory. The
        # lookup is kept for the folder the no-runs line names.
        if located is None:
            located = await _locate_pipeline(requested or pipeline_name, factory)
        hit = None if located is None else await _retarget(
            requested, pipeline_name, factory, alias,
            after=after, before=before, status=run_status, hit=located,
        )
        if isinstance(hit, str):
            return hit
        if hit is not None:
            note = _resolution_note(requested, hit, alias, run_status) + "\n"
            alias, sub, rg, name, pipeline_name = (
                hit.alias, hit.sub, hit.rg, hit.factory_name, hit.name
            )
            try:
                client = await _client(sub)
                runs, complete = await _query_runs(
                    client, rg, name, _runs_params(pipeline_name, after, before, run_status)
                )
            except Exception as exc:
                return (
                    f"{note}[adf-agent] ERROR querying runs in factory "
                    f"{_factory_label(alias)}: {_truncate(exc)}"
                )
    if not note:
        note = await _copies_note(
            alias, pipeline_name, after=after, before=before, status=run_status
        )

    window = _window_text(after, before, bool(start_date or end_date), last_n_days)
    # pipeline_name is "" on an all-pipelines listing, which leaves the footer
    # factory-wide; both branches that use this string name one pipeline when it
    # is set, and an unfiltered tab there is the "Pipeline name: All" report.
    monitor = "\n" + "\n".join(_monitor_footer(sub, rg, name, pipeline_name=pipeline_name))
    # The status asked for is part of every empty answer: 'No runs … in the last
    # 7 day(s)' for an InProgress-only query read as the pipeline having no runs
    # at all, beside the last run the same answer showed (QA-03, run l4).
    kind = f"{run_status} runs" if run_status else "runs"
    unasked = "; runs with any other status were not asked for" if run_status else ""
    if not runs:
        scope = f" for pipeline '{pipeline_name}'" if pipeline_name else ""
        folder = _folder_clause(located, alias, pipeline_name, note)
        return (
            f"{note}[adf-agent] No {kind}{scope} in factory {_factory_label(alias)}{folder} "
            f"{window}{unasked}.{monitor}"
        )

    # Trigger filtering is client-side: ADF's run-query API cannot filter on the
    # trigger, so the window is queried without it and each run's invocation
    # info is compared here. Counts/rows below reflect the trigger-matched set.
    if trigger_name:
        matched = [r for r in runs if _started_by(r, trigger_name)]
        if not matched:
            scope = f" for pipeline '{pipeline_name}'" if pipeline_name else ""
            # Monitor, not a run link: there is no run to open, and this is the
            # branch most likely to be a typo'd trigger name (the match is exact
            # and client-side), so the reader's next move is to browse the
            # factory and find what the trigger is actually called.
            return (
                f"{note}[adf-agent] No {kind}{scope} started by trigger '{trigger_name}' in "
                f"factory {_factory_label(alias)} {window} ({len(runs)} "
                f"{run_status + ' ' if run_status else ''}run(s) matched the window under "
                f"other triggers/invokers){unasked}.{monitor}"
            )
        runs = matched
    return note + _render_runs(runs, alias, pipeline_name, complete, sub, rg, name, run_status)


async def _activity_runs_for(client, rg: str, factory_name: str, run, run_id: str) -> list:
    """Query a run's activity runs using a window around the run itself."""
    now = datetime.now(timezone.utc)
    params = RunFilterParameters(
        last_updated_after=(run.run_start or now) - timedelta(hours=1),
        last_updated_before=now + timedelta(days=1),
        filters=[],
    )
    resp = await client.activity_runs.query_by_pipeline_run(
        rg, factory_name, run_id, filter_parameters=params
    )
    return list(resp.value or [])


def _run_fields(run, indent: str = "  ") -> list[str]:
    """The field block of a run's detail card, indented for its context.

    Shared so a run reads IDENTICALLY wherever it is shown — the run-detail tool
    and the incident correlation both render this block, and a reader comparing
    the two against the ADF Portal should never have to reconcile two layouts.
    """
    out = [
        f"{indent}pipeline    : {run.pipeline_name}",
        f"{indent}status      : {run.status}",
        f"{indent}triggeredBy : {_invoked_text(run)}",
        f"{indent}start       : {_fmt_ts(run.run_start)}",
        f"{indent}end         : {_fmt_ts(run.run_end)}",
        f"{indent}duration    : {run.duration_in_ms or 0} ms",
    ]
    if run.parameters:
        out.append(f"{indent}parameters  : {_truncate(dict(run.parameters))}")
    if run.message:
        out.append(f"{indent}message     : {_clean_error(run.message)}")
    return out


def _activity_lines(acts: list, indent: str = "  ") -> list[str]:
    """One line per activity run, plus its error (with its output's error fields when
    it failed) and, on success, its output. Every attempt is listed."""
    out = [f"{indent}activities ({len(acts)}):"]
    for a in acts:
        out.append(
            f"{indent}  • {a.activity_name} [{a.activity_type}] → {a.status} "
            f"(activityRunId={a.activity_run_id})"
        )
        out.extend(f"{indent}      {line}" for line in _failure_lines(a))
        if a.status == "Succeeded" and a.output:
            out.append(f"{indent}      output: {_truncate(a.output)}")
    return out


async def _activity_block(sub: str, rg: str, factory_name: str, run, indent: str) -> list[str]:
    """A run's activity lines, or a line saying why they could not be read.

    The activity query is a SECOND call that can fail on its own after the run
    itself was read fine; that is reported in place rather than discarding the
    run, because the run's own status and message are still the answer.
    """
    try:
        client = await _client(sub)
        acts = await _activity_runs_for(client, rg, factory_name, run, run.run_id)
    except Exception as exc:  # noqa: BLE001 - surfaced to the model as text
        return [f"{indent}activities: ERROR querying activity runs: {_truncate(exc)}"]
    if not acts:
        return [f"{indent}activities: (none reported)"]
    return _activity_lines(acts, indent)


@tool
async def get_pipeline_run_details(run_id: str, factory: str = "") -> str:
    """Fetch a single pipeline run's status and its per-activity logs/errors.

    Args:
        run_id:  The pipeline run GUID (from list_pipeline_runs).
        factory: Optional factory alias. LEAVE IT EMPTY unless the user named a
                 factory: a run id carries no factory, so an empty value searches
                 every configured one and reports where the run actually lives.
                 Naming an alias restricts the search to it, and a run that lives
                 elsewhere then reports as not found.

    Returns the overall run status, what triggered the run, plus for each
    activity in the run its name, type, status, activityRunId, any error
    message, and a short output preview — one level only. Use this to answer
    questions about a specific activity (by name or activityRunId) inside a run.
    For runs of hierarchical pipelines (with Execute Pipeline activities), prefer
    get_pipeline_run_tree, which follows the errors into the child runs.
    """
    if not run_id or not run_id.strip():
        return _RUN_ID_HELP
    run_id = run_id.strip()
    located = await _locate_run(run_id, factory)
    if isinstance(located, str):
        return located
    alias, sub, rg, name, client, run = located

    # On the header, beside the id it opens, instead of as a separate field
    # below: one convention for a run link across every tool, and the id and its
    # link cannot drift apart when the field block grows. The factory triple is
    # whichever one _locate_run actually found the run in, which for a
    # factory-less call is often not the default.
    out = [
        f"[adf-agent] Run {run_id} (factory {_factory_label(alias)}) "
        f"{_run_link(sub, rg, name, run_id)}"
    ]
    out.extend(_run_fields(run))
    out.extend(await _activity_block(sub, rg, name, run, "  "))
    return "\n".join(out)


# Recursion guards for run trees: a ForEach over hundreds of pages could fan
# out into hundreds of child runs — walk failures fully, but bound the total.
# Depth is counted in PIPELINE levels; 8 clears the deepest real hierarchy seen
# (5) with headroom. The run budget, not depth, is what bounds a wide ForEach.
_TREE_MAX_DEPTH = 8
_TREE_MAX_RUNS = 25


async def _climb_to_root(client, rg: str, factory_name: str, run_id: str, run=None) -> list:
    """Follow ``invoked_by.pipeline_run_id`` up to the run a trigger started.

    A failed run found via ``list_pipeline_runs`` is usually a CHILD, so the
    family can only be built after climbing to its root first. ``run`` lets a
    caller that already fetched the starting run skip re-fetching it.

    Returns every run fetched on the way, the starting run first and the root
    last, so the walk back down does not fetch them again.
    """
    if run is None:
        run = await client.pipeline_runs.get(rg, factory_name, run_id)
    climbed = [run]
    visited = {run_id}
    while _is_child_run(run):
        parent_id = run.invoked_by.pipeline_run_id
        if parent_id in visited:  # defensive: ADF should never cycle
            break
        visited.add(parent_id)
        run = await client.pipeline_runs.get(rg, factory_name, parent_id)
        climbed.append(run)
    _remember_runs(rg, factory_name, visited)
    return climbed


class _RunFamily:
    """One family's runs and activity runs, fetched ahead of ``_walk_run_tree``.

    The walk goes one run at a time, depth first, because its run budget and its
    lines follow that order. Fetching each run and then its activity runs as the
    walk reached them made a 25-run family wait on ~50 calls in a row. Here a run
    is fetched as soon as its id is known: the runs the climb fetched at once, and
    a run's child runs as soon as its activity runs arrive. The walk takes each
    run from here, so it prints exactly what it printed when it fetched them.

    At most _TREE_MAX_RUNS runs are fetched ahead, the most the walk can show, and
    none at or past _TREE_MAX_DEPTH, where it shows none. A run the walk reaches
    that was not fetched ahead is fetched then, as before. One gate bounds every
    call, ahead or not, to _ADF_CONCURRENCY in flight.
    """

    def __init__(self, client, rg: str, factory_name: str) -> None:
        self._client = client
        self._rg = rg
        self._factory_name = factory_name
        self._gate = asyncio.Semaphore(_ADF_CONCURRENCY)
        self._ahead: dict[str, asyncio.Task] = {}
        self._calls_in_turn = 0

    def fetch_ahead(self, run_id: str, depth: int, run=None) -> None:
        """Start fetching ``run_id``, reached at ``depth``, if the walk can show it."""
        if run_id in self._ahead or depth >= _TREE_MAX_DEPTH or len(self._ahead) >= _TREE_MAX_RUNS:
            return
        self._ahead[run_id] = asyncio.create_task(self._fetch(run_id, depth, run))

    async def _fetch(self, run_id: str, depth: int, run) -> tuple:
        """``(run, activity runs)``; either is the exception fetching it raised instead."""
        async with self._gate:
            if run is None:
                try:
                    run = await self._client.pipeline_runs.get(self._rg, self._factory_name, run_id)
                except Exception as exc:  # noqa: BLE001 - the walk reports it in place
                    return exc, None
            try:
                acts = await _activity_runs_for(
                    self._client, self._rg, self._factory_name, run, run_id
                )
            except Exception as exc:  # noqa: BLE001 - the walk reports it in place
                return run, exc
        for a in acts:
            if child_run_id := _child_run_id(a):
                self.fetch_ahead(child_run_id, depth + 1)
        return run, acts

    async def run(self, run_id: str):
        """``run_id``'s run; raises what fetching it raised."""
        ahead = self._ahead.get(run_id)
        if ahead is None:
            self._calls_in_turn += 1
            async with self._gate:
                return await self._client.pipeline_runs.get(self._rg, self._factory_name, run_id)
        run, _ = await ahead
        if isinstance(run, Exception):
            raise run
        return run

    async def activities(self, run_id: str, run) -> list:
        """``run``'s activity runs; raises what querying them raised."""
        ahead = self._ahead.get(run_id)
        if ahead is None:
            self._calls_in_turn += 1
            async with self._gate:
                return await _activity_runs_for(
                    self._client, self._rg, self._factory_name, run, run_id
                )
        _, acts = await ahead
        if isinstance(acts, Exception):
            raise acts
        return acts

    def close(self) -> None:
        """Cancel the fetches the walk did not get to."""
        for ahead in self._ahead.values():
            ahead.cancel()
        logger.info(
            "ADF run tree %s: %d run(s) fetched ahead, %d call(s) made as the walk reached a run",
            self._factory_name,
            len(self._ahead),
            self._calls_in_turn,
        )


async def _walk_run_tree(
    family: _RunFamily,
    sub: str,
    rg: str,
    factory_name: str,
    run_id: str,
    depth: int,
    budget: dict,
    stats: Counter,
    run=None,
) -> list[str]:
    # ``run`` is the run itself when the caller already has it (the root, which
    # the climb just fetched), so it is not fetched a second time. Every other
    # run, and every run's activity runs, come from ``family``.
    #
    # ``sub`` is carried purely to build each node's link. A whole family lives
    # in ONE factory (Execute Pipeline cannot cross factories), so it is the same
    # triple at every depth — passed down rather than closed over so the walker
    # stays a plain function of its arguments.
    #
    # EVERY node is linked, succeeded ones included. The tree's job is to show
    # which branch failed, and a reader who can only open the failures cannot
    # check the branch that supposedly worked — which is exactly what gets
    # disputed when a family is "partially" fine.
    indent = "    " * depth
    if depth >= _TREE_MAX_DEPTH:
        # Truncation lines name and link the run the walk stopped AT, so the
        # reader can continue in Studio (or pass that id back) instead of being
        # told only that something was cut off.
        return [
            f"{indent}…[max depth {_TREE_MAX_DEPTH} reached at runId={run_id}] "
            f"{_run_link(sub, rg, factory_name, run_id)}"
        ]
    if budget["runs"] <= 0:
        # Deliberately NOT linked, unlike every other line in this walk. This
        # branch returns without spending budget, so it fires once per remaining
        # sibling rather than once per tree: a ForEach that fanned out to 200
        # child runs emits ~175 of these. At ~250 characters each a link here
        # would add ~45 KB to one tool message — on the only lines in the answer
        # describing runs the walker deliberately never fetched. The id is kept
        # because it is what the reader passes back to narrow the walk; the URL
        # is what they can build from any linked node once they do.
        budget["truncated"] = True
        return [
            f"{indent}…[run budget reached at runId={run_id} — narrow to a specific "
            f"child run_id]"
        ]
    budget["runs"] -= 1

    if run is None:
        try:
            run = await family.run(run_id)
        except Exception as exc:
            # Linked despite the failure: the id came from the PARENT's activity,
            # so the run is known to exist in this factory — the fetch is what
            # broke, and Studio is where the reader confirms which of the two it was.
            return [
                f"{indent}✗ runId={run_id}: ERROR fetching: {_truncate(exc)} "
                f"{_run_link(sub, rg, factory_name, run_id)}"
            ]

    stats[run.status] += 1
    # Each node carries its times: "what happened in run X" lands here, and an
    # answer read off a node without them cannot say when any of it happened.
    took = "not finished" if run.status in _ACTIVE_STATUSES else _fmt_duration(_runtime_ms(run))
    lines = [
        (
            f"{indent}{run.pipeline_name} (runId={run_id}) → {run.status} "
            f"{_run_link(sub, rg, factory_name, run_id)}"
        ),
        (
            f"{indent}  start: {_fmt_ts(run.run_start)}, end: {_fmt_ts(run.run_end)}, "
            f"duration: {took}"
        ),
    ]

    try:
        acts = await family.activities(run_id, run)
    except Exception as exc:
        lines.append(f"{indent}  activities: ERROR querying: {_truncate(exc)}")
        return lines

    # ADF re-wraps a child's error into the parent's message and into the
    # parent's Execute Pipeline activity error, so printing every level repeats
    # one blob and buries the root cause. Print an error only where it
    # ORIGINATED, never on a hop that merely relays a failed child's error up.
    relays = {a.activity_name for a in acts if a.status == "Failed" and _child_run_id(a)}
    if run.message and not relays:
        lines.append(f"{indent}  message: {_clean_error(run.message)}")

    # Every child run is expanded, succeeded ones included: a family's
    # "N failed / M succeeded" count is only true if those branches were
    # actually visited. Activity detail stays failures-only so a wide ForEach
    # does not drown the answer. For the same reason a failure repeated alike (an
    # activity its retry policy reran, loop iterations that failed the same way) is
    # printed once, at its last run, with how many times it happened; the run's
    # details still list every attempt.
    def _repeat_key(activity) -> tuple | None:
        if activity.status == "Succeeded" or activity.activity_name in relays:
            return None
        return _same_failure_key(activity)

    repeats = Counter(key for key in map(_repeat_key, acts) if key is not None)
    seen: Counter = Counter()
    for a in acts:
        key = _repeat_key(a)
        if key is not None:
            seen[key] += 1
        last_of_its_kind = key is None or seen[key] == repeats[key]
        if a.status != "Succeeded" and last_of_its_kind:
            relayed = a.activity_name in relays
            times = repeats[key] if key is not None else 1
            if relayed:
                suffix = " (failed because its child run below failed)"
            elif times > 1 and key[2]:
                suffix = f" ({times} times with the same error, shown once)"
            elif times > 1:
                suffix = f" ({times} times)"
            else:
                suffix = ""
            lines.append(
                f"{indent}  • {a.activity_name} [{a.activity_type}] → {a.status}{suffix}"
            )
            if not relayed:
                lines.extend(f"{indent}      {line}" for line in _failure_lines(a))
        child_run_id = _child_run_id(a)
        if child_run_id:
            # Noted even past the run budget: those ids are the ones the reader is
            # told to pass back, and Execute Pipeline cannot cross factories.
            _remember_runs(rg, factory_name, [child_run_id])
            lines.extend(
                await _walk_run_tree(
                    family, sub, rg, factory_name, child_run_id, depth + 1, budget, stats
                )
            )

    total_failed = sum(1 for a in acts if a.status == "Failed")
    lines.append(f"{indent}  ({len(acts)} activities: {total_failed} failed)")
    return lines


@tool
async def get_pipeline_run_tree(run_id: str, factory: str = "") -> str:
    """Show the WHOLE pipeline family a run belongs to, from ANY run in it.

    Args:
        run_id:  Any pipeline run GUID in the family — parent, child or deep
                 grandchild. It does NOT have to be the top-level run.
        factory: Optional factory alias. LEAVE IT EMPTY unless the user named a
                 factory: a run id carries no factory, so an empty value searches
                 every configured one and reports where the run actually lives.
                 Naming an alias restricts the search to it, and a run that lives
                 elsewhere then reports as not found.

    This is THE tool for diagnosing hierarchical pipelines (parents that invoke
    children via Execute Pipeline activities, e.g. pl_orchestrator). It first
    climbs UP via each run's parent run id to the run a trigger started, then
    walks the whole tree back down, so passing a failed child still returns the
    entire family — every member's pipeline name, run id and status, plus the
    error messages on failed activities, and a count of how many runs in the
    family failed vs succeeded.

    Note that a child's failure normally fails its parent too, so several failed
    runs in one family are usually ONE root cause echoing upward: the real error
    is the deepest failed activity. Sibling branches can still succeed, so
    report the counts rather than assuming the whole family failed.
    """
    if not run_id or not run_id.strip():
        return _RUN_ID_HELP
    requested = run_id.strip()
    located = await _locate_run(requested, factory)
    if isinstance(located, str):
        return located
    alias, sub, rg, name, client, run = located

    try:
        climbed = await _climb_to_root(client, rg, name, requested, run)
    except Exception as exc:
        # Linked, unlike the fetch errors elsewhere: _locate_run already FOUND
        # this run in this factory, so the failure is somewhere up the parent
        # chain and the requested run itself is known to be openable here.
        return (
            f"[adf-agent] ERROR fetching run '{requested}' in factory "
            f"{_factory_label(alias)}: {_truncate(exc)} "
            f"{_run_link(sub, rg, name, requested)}"
        )
    root = climbed[-1]

    budget = {"runs": _TREE_MAX_RUNS, "truncated": False}
    stats: Counter = Counter()
    family = _RunFamily(client, rg, name)
    try:
        # The root at depth 0, then each run climbed through, one level deeper.
        for depth, member in enumerate(reversed(climbed)):
            family.fetch_ahead(member.run_id, depth, member)
        lines = await _walk_run_tree(
            family, sub, rg, name, root.run_id, depth=0, budget=budget, stats=stats, run=root
        )
    finally:
        family.close()

    header = f"[adf-agent] Pipeline family (factory {_factory_label(alias)})"
    if root.run_id != requested:
        # Normally neither id is linked here: both are linked a few lines below
        # on their own nodes, and repeating a ~250-character URL twice in one
        # answer costs more than the shorter path to it saves.
        #
        # But "a few lines below" is not guaranteed. The walk starts at the ROOT
        # and can exhaust its run budget on earlier branches, so a requested run
        # sitting under a later branch never gets a node — leaving this header as
        # its only mention, and the run the caller actually asked about as the one
        # run in the answer with no way to open it. Test for the link rather than
        # for the id: the budget-truncation line above prints an id WITHOUT a
        # link, so matching on the id alone would read as covered when it is not.
        linked = f"/pipelineruns/{quote(requested, safe='')}?"
        reached = any(linked in line for line in lines)
        header += (
            f"\n  run {requested} is a CHILD; its family root is "
            f"{root.pipeline_name} (runId={root.run_id}), started by {_invoked_text(root)}"
        )
        if not reached:
            header += f" — {_run_link(sub, rg, name, requested)}"
    total = sum(stats.values())
    counts = ", ".join(f"{n} {status}" for status, n in sorted(stats.items()))
    summary = f"\n  family: {total} pipeline run(s) — {counts or 'none'}"
    if budget["truncated"]:
        summary += " (partial — run budget reached, counts are lower bounds)"
    # No link on the summary: the root run is the tree's first line and is
    # already linked there, so a second copy of the same URL would only add
    # length. Every other member is linked on its own node.
    return header + ":\n" + "\n".join(lines) + summary


_CAMEL_BOUNDARY = re.compile(r"(?<!^)(?=[A-Z])")


def _model_field(obj, wire_key: str):
    """Read ``wire_key`` off an SDK model or a wire dict, whichever ``obj`` is.

    azure-mgmt-datafactory 9.2.0 deserializes activities into TYPED msrest models
    (ExecutePipelineActivity, ForEachActivity, ...) which have no dict access,
    expose snake_case attributes, and flatten typeProperties onto the activity
    itself. Raw wire dicts — the offline fake, and anything read back through
    as_dict — keep the camelCase spelling instead. Accept either.
    """
    if obj is None:
        return None
    snake = _CAMEL_BOUNDARY.sub("_", wire_key).lower()
    if hasattr(obj, "get"):
        for key in (wire_key, snake):
            value = obj.get(key)
            if value is not None:
                return value
        return None
    value = getattr(obj, snake, None)
    if value is not None:
        return value
    # 9.2.0 deserializes any activity whose 'type' is outside its discriminator
    # map into the BASE Activity class — DatabricksJob today, plus whatever ADF
    # ships after this SDK generation. Those models have none of the typed
    # attributes; the whole typeProperties blob is parked in
    # additional_properties instead, so without this fallback a container-shaped
    # unknown activity renders as a childless leaf and its invoked pipeline
    # disappears. The discriminator value itself is consumed and discarded by the
    # deserializer (absent from additional_properties AND from as_dict), so off a
    # model such an activity can only render as '[?]' — which is precisely why
    # get_pipeline_structure reads the raw wire via _keep_wire instead. This
    # branch is the fallback for when that wire read is unavailable.
    extra = getattr(obj, "additional_properties", None)
    if isinstance(extra, dict):
        for key in (wire_key, snake):
            if extra.get(key) is not None:
                return extra[key]
    return None


def _keep_wire(response, deserialized, _headers):
    """``cls`` hook for pipelines.get that returns the untouched ARM JSON.

    Worth the indirection because 9.2.0 DISCARDS the 'type' discriminator of any
    activity it does not model (DatabricksJob today, and more as ADF ships types
    faster than this deliberately-pinned SDK learns them). That value survives
    nowhere on the model — not as an attribute, not in additional_properties,
    not in as_dict() — so the wire is the only place it can be read. Falls back
    to the model if the body will not parse as JSON.
    """
    try:
        return response.http_response.json()
    except Exception:  # noqa: BLE001 - any unreadable body falls back to the model
        return deserialized


def _wire_activities(pipeline) -> list:
    """A pipeline's activity list, accepting the wire dict or the typed model."""
    if isinstance(pipeline, dict):
        return (pipeline.get("properties") or {}).get("activities") or []
    return getattr(pipeline, "activities", None) or []


def _walk_definition(activities: list, depth: int) -> list[str]:
    """Render an activity tree from typed SDK models or raw wire dicts.

    On 9.2.0 a container's children hang off the activity itself (``.activities``,
    ``.if_true_activities``); in the wire shape they are nested under
    'typeProperties'. Look under typeProperties first, then on the activity.
    """
    lines = []
    for a in activities or []:
        name = _model_field(a, "name") or "?"
        a_type = _model_field(a, "type") or "?"
        props = _model_field(a, "typeProperties") or {}
        pipeline_ref = _model_field(props, "pipeline") or _model_field(a, "pipeline")
        ref_name = _model_field(pipeline_ref, "referenceName")
        ref = f" → invokes {ref_name}" if ref_name else ""
        lines.append(f"{'  ' * depth}- {name} [{a_type}]{ref}")
        for key in ("activities", "ifTrueActivities", "ifFalseActivities"):
            children = _model_field(props, key) or _model_field(a, key)
            if children:
                lines.extend(_walk_definition(children, depth + 1))
    return lines


@tool
async def get_pipeline_structure(pipeline_name: str, factory: str = "") -> str:
    """Show a pipeline's definition: its stored description and an activity tree,
    including which child pipelines it invokes (its hierarchy).

    Args:
        pipeline_name: Exact pipeline name, e.g. "pl_orchestrator".
        factory:       Optional factory alias. Leave empty
                       to use the default factory.

    Use this to explain what a pipeline does or whether it is hierarchical —
    Execute Pipeline activities are shown with the child pipeline they invoke,
    and activities nested inside ForEach/If containers are indented under them.
    """
    requested = (pipeline_name or "").strip()
    pipeline_name = _bare_pipeline_name(requested)
    if not pipeline_name:
        return "[adf-agent] Please provide a pipeline name (get one from list_pipelines)."
    try:
        alias, sub, rg, name = _resolve_factory(factory)
    except _InputError as exc:
        return str(exc)
    note = ""
    try:
        client = await _client(sub)
        pipeline = await client.pipelines.get(rg, name, pipeline_name, cls=_keep_wire)
    except ResourceNotFoundError:
        # A missing pipeline is an ANSWER, not a failure, and it must not read as
        # one: rendered through the generic branch below it became "ERROR fetching
        # pipeline ...", which the model treated as a dead end and stopped at —
        # skipping the documentation that may well describe this name. GET already
        # ignores case, so what is left to try is the other factories and a name
        # retyped with different separators. The search is an ANSWER REQUIREMENT,
        # which the keep middleware has the agent leave out: unmarked, it reached
        # the user word for word (SUP-06, run l8).
        kb_tail = (
            " ANSWER REQUIREMENT: the knowledge base may still document this name (retired, "
            "not yet built, or in an unconfigured factory); search it and report the two "
            "findings separately."
        )
        hit = await _locate_pipeline(requested, factory, _MISSING_FROM_STRUCTURE)
        if isinstance(hit, _PipelineHit) and not await _still_published(hit):
            hit = await _locate_pipeline(
                requested, factory, _MISSING_FROM_STRUCTURE, max_age=_INVENTORY_RECHECK_SECONDS
            )
        if isinstance(hit, str):
            return hit + ("\n " + kb_tail if "DOES NOT EXIST" in hit else "")
        if hit is None:
            return (
                f"[adf-agent] Pipeline '{pipeline_name}' DOES NOT EXIST in factory "
                f"{_factory_label(alias)}{_MISSING_FROM_STRUCTURE}{kb_tail}"
            )
        note = _resolution_note(requested, hit, alias) + "\n"
        alias, sub, rg, name, pipeline_name = (
            hit.alias, hit.sub, hit.rg, hit.factory_name, hit.name
        )
        try:
            client = await _client(sub)
            pipeline = await client.pipelines.get(rg, name, pipeline_name, cls=_keep_wire)
        except Exception as exc:
            return (
                f"{note}[adf-agent] ERROR fetching pipeline '{pipeline_name}' in factory "
                f"{_factory_label(alias)}: {_truncate(exc)}"
            )
    except Exception as exc:
        return (
            f"[adf-agent] ERROR fetching pipeline '{pipeline_name}' in factory "
            f"{_factory_label(alias)}: {_truncate(exc)}"
        )
    if not note:
        note = await _copies_note(alias, pipeline_name, after=None, before=None)
    folder = _folder_of(pipeline)
    where = f"factory {_factory_label(alias)}" + (f", folder '{folder}'" if folder else "")
    lines = _walk_definition(_wire_activities(pipeline), depth=1)
    described = _description_line(pipeline) + _parameters_line(pipeline)
    if not lines:
        return f"{note}[adf-agent] Pipeline '{pipeline_name}' ({where}) has no activities.{described}"
    header = f"{note}[adf-agent] Structure of '{pipeline_name}' ({where}):{described}"
    return header + "\n" + "\n".join(lines)


# ============================================================================
# Business tools (read-only): discovery, recovery, runtime/ETA, SLA, triggers.
# Each computes its rule deterministically here and returns finished text — the
# model chooses the tool and presents the result, it does not do the maths.
# ============================================================================

# A matched pipeline counts as a candidate only if it ran within this window —
# the same window list_pipelines uses, so "active" cannot mean two things.
_DISCOVERY_ACTIVE_DAYS = _ACTIVE_RUN_DAYS

# Past this many candidates the answer requirement states the obligation but
# stops naming them: a roster longer than this is a second copy of the table,
# and the line it lives on has to stay readable to be obeyed.
_DISCOVERY_ROSTER_MAX = 25


@tool
async def discover_pipelines_by_source_system(
    source_system_name: str,
    view_name: str = "",
    factory: str = "",
) -> str:
    """Find every active pipeline that references a source system.

    Unless ``factory`` is explicitly supplied, this searches ALL configured ADF
    factories. Definition matching is case-insensitive and deterministic; only
    pipelines with a run in the last 30 days are returned as candidates. Matching
    but inactive definitions are counted and excluded, per the use-case rule.

    Args:
        source_system_name: Source-system text such as ``LOANSYS``.
        view_name: Optional view-name context. A matching view groups those
                   candidates first; candidates that match the source system but
                   not the view are still returned, under their own heading.
                   Never a definitive lineage mapping.
        factory: Optional alias to deliberately narrow the search to one factory.
    """
    needle = _clean_name(source_system_name)
    if not needle:
        return "[adf-agent] Please provide a source system name to search for (e.g. 'LOANSYS')."
    needle_lower = needle.lower()
    view = _clean_name(view_name)
    view_lower = view.lower()
    try:
        targets = _resolve_factory_targets(factory, all_when_empty=True)
    except _InputError as exc:
        return str(exc)

    now = datetime.now(timezone.utc)
    after = now - timedelta(days=_DISCOVERY_ACTIVE_DAYS)
    active: list[str] = []
    off_view: list[str] = []
    # The rendered rows above are pipe-delimited prose. The roster the answer
    # requirement below has to quote needs the NAMES alone, so they are kept as
    # they are found rather than parsed back out of the table.
    active_names: list[str] = []
    off_view_names: list[str] = []
    matched_definitions = 0
    inactive_count = 0
    inactive_rows: list[str] = []
    searched_definitions = 0
    errors: list[str] = []
    # Every definition has to be searched, and the factory list already carries
    # them all (_factory_inventory). The GET per pipeline this tool used to make
    # returned the same body, and took 115 s on a large factory. A GET is left
    # only for a definition the list did not deliver.
    gate = asyncio.Semaphore(_ADF_CONCURRENCY)

    async def _bounded(make):
        async with gate:
            try:
                return await make(), None
            except Exception as exc:  # noqa: BLE001 - reported per pipeline
                return None, _truncate(exc)

    # All factories listed at once: the sweep's cost is then the slowest
    # factory's list, not the sum of them. Listed afresh, since cached lists
    # carry no definitions.
    inventories, unlisted = await _inventories(targets, definitions=True)

    async def _scan(alias: str, sub: str, rg: str, factory_name: str) -> tuple:
        """One factory's matches, their latest runs, and its failed definition reads."""
        started = time.perf_counter()
        client = await _client(sub)
        inventory = inventories[alias]
        pipeline_names = [p.name for p in inventory]
        unread = [p.name for p in inventory if p.definition is None]
        fetched = await asyncio.gather(
            *(
                _bounded(
                    functools.partial(
                        client.pipelines.get, rg, factory_name, n, cls=_keep_wire
                    )
                )
                for n in unread
            )
        )
        definitions = {p.name: (p.definition, None) for p in inventory}
        definitions.update(zip(unread, fetched))
        unreadable: list[str] = []
        matches: list[tuple[str, list[str], bool]] = []
        for pipeline_name in pipeline_names:
            definition, error = definitions[pipeline_name]
            if error is not None:
                unreadable.append(
                    f"definition lookup failed for {_factory_name(alias)}/{pipeline_name}: "
                    f"{error}"
                )
                continue
            blob = _serialize_pipeline_definition(definition)
            name_hit = needle_lower in pipeline_name.lower()
            if needle_lower not in blob and not name_hit:
                continue
            sections = _match_evidence(definition, needle_lower)
            if name_hit and "name" not in sections:
                sections = ["name"] + sections
            sections = sections or ["definition"]
            view_hit = bool(view) and (view_lower in blob or view_lower in pipeline_name.lower())
            if view_hit:
                sections.append(f"view '{view}'")
            matches.append((pipeline_name, sections, view_hit))

        # Only "did it run in the window, and when last" is needed, which the
        # first page of a newest-first query answers — paging every match's full
        # history is what made an every-minute pipeline slow AND "incomplete".
        latest_runs = await asyncio.gather(
            *(
                _bounded(
                    functools.partial(_latest_run, client, rg, factory_name, n, after, now)
                )
                for n, _, _ in matches
            )
        )
        logger.info(
            "ADF discovery %s for %r: %d definition(s) searched (%d fetched individually), "
            "%d matched, %d active, %.0f ms",
            factory_name,
            needle,
            len(pipeline_names),
            len(unread),
            len(matches),
            sum(1 for run, error in latest_runs if run is not None),
            (time.perf_counter() - started) * 1000,
        )
        return unreadable, matches, latest_runs

    # Every factory is searched at once through the one gate above, so the
    # answer waits on the slowest factory rather than on each in turn. The
    # results are read back in the configured order: rows and errors come out
    # as they did when the factories were searched one at a time.
    listed = [t for t in targets if t[0] not in unlisted]
    scans = dict(zip((t[0] for t in listed), await asyncio.gather(*(_scan(*t) for t in listed))))
    for alias, sub, rg, factory_name in targets:
        if alias in unlisted:
            errors.append(f"{_factory_name(alias)}: could not list pipelines: {unlisted[alias]}")
            continue
        unreadable, matches, latest_runs = scans[alias]
        searched_definitions += len(inventories[alias])
        matched_definitions += len(matches)
        errors.extend(unreadable)
        for (pipeline_name, sections, view_hit), (latest, error) in zip(matches, latest_runs):
            if error is not None:
                errors.append(
                    f"{_factory_name(alias)}/{pipeline_name}: run-history lookup failed: "
                    f"{error}"
                )
                continue
            if latest is None:
                inactive_count += 1
                # Deliberately unlinked: the whole point of this row is that the
                # pipeline has NO run in the window, so there is no run id to
                # open, and a factory link here would offer a 24-hour grid as
                # evidence about a 30-day absence.
                inactive_rows.append(
                    f"  - {_factory_name(alias)} | {pipeline_name} "
                    f"(matched: {', '.join(sections)})"
                )
                continue
            # Built from THIS row's factory triple, never the default and never
            # targets[0]: this loop sweeps every configured factory, so the row
            # being printed is routinely from a different subscription than the
            # one a factory-less call would have resolved to. A link to the wrong
            # factory opens a real Studio page with nothing in it, which reads as
            # "this run does not exist" — the exact doubt the link exists to end.
            row = (
                f"  {_factory_name(alias)} | {pipeline_name} | {latest.status} | "
                f"{_fmt_ts(latest.run_start)} | runId={latest.run_id} | "
                f"matched: {', '.join(sections)} | "
                f"{_run_link(sub, rg, factory_name, latest.run_id)}"
            )
            # A view narrows the answer, so the source-system matches it does NOT
            # cover are split out HERE rather than left for the model to drop
            # silently: they are still active candidates for the source system,
            # and a reader who never sees them cannot tell a deliberate narrowing
            # from a missed pipeline.
            if view and not view_hit:
                off_view.append(row)
                off_view_names.append(pipeline_name)
            else:
                active.append(row)
                active_names.append(pipeline_name)

    # Name the ADF RESOURCE, never the alias: a discovery answer is only
    # checkable if the reader can find the factory in the portal, and the alias
    # is this deployment's shorthand, which matches nothing there.
    scope = (
        f"factory {_factory_label(targets[0][0])}"
        if len(targets) == 1
        else f"all {len(targets)} configured factories"
    )
    candidates = len(active) + len(off_view)
    monitor_tail: list[str] = []
    if not candidates:
        lines = [
            f"[adf-agent] No active pipeline candidate for source system '{needle}' in {scope} "
            f"(searched {searched_definitions} definition(s); active means a run in the last "
            f"{_DISCOVERY_ACTIVE_DAYS} days)."
        ]
        # Monitor only when ONE factory was searched. It is the same negative
        # claim list_pipelines makes when nothing has run, and a reader checks it
        # the same way — but a sweep has no single factory to point at, and one
        # Monitor link per configured factory is a link list, not an answer.
        # Held back to the very end: it is a footer, and the inactive rows and
        # lookup errors below it are findings, which belong above it.
        if len(targets) == 1:
            _, only_sub, only_rg, only_name = targets[0]
            monitor_tail = _monitor_footer(only_sub, only_rg, only_name)
    else:
        scope_prefix = "in" if len(targets) == 1 else "across"
        # Said on the header line, which is the one line a reader is certain to
        # take the answer's size from: a group count read as the total is how a
        # six-candidate result gets reported as two.
        split_note = ""
        if active and off_view:
            split_note = (
                f", of which {len(active)} also reference view '{view}' and "
                f"{len(off_view)} do not name it — the groups below are a "
                "SORT ORDER, not a filter, and every row in both is a candidate"
            )
        lines = [
            f"[adf-agent] Source system '{needle}' — {candidates} active candidate pipeline(s) "
            f"{scope_prefix} {scope} (last {_DISCOVERY_ACTIVE_DAYS} days){split_note}:",
            # The header now names every field the rows carry, run id included:
            # it was already one short of them, and a legend that stops before the
            # last column invites the reader to read the link as part of Evidence.
            "  Factory | Pipeline | Status | Last Run | Run Id | Evidence | Open",
        ]
        # Both headings state what the group IS. The old pair opened by negating
        # the caller's own filter ("BUT NOT VIEW ...", "set aside by the view
        # only"), which reads as a disposition already taken on the reader's
        # behalf — an invitation to drop the group rather than report it.
        if active and off_view:
            lines.append(
                f"  GROUP A — candidates that also reference view '{view}' ({len(active)}):"
            )
        lines.extend(_capped_rows(active))
        if off_view:
            lines.append(
                # Membership here is decided by one substring test: the caller's
                # view string is ABSENT from the definition. The tool never
                # extracts a view name, so a heading claiming these "populate a
                # different view" would order the model to name something the
                # search never determined.
                f"  GROUP B — candidates that reference '{needle}' without naming view "
                f"'{view}' ({len(off_view)}):"
            )
            lines.extend(_capped_rows(off_view))
    if len(targets) > 1:
        # One legend line rather than repeating the scope per row: the reader
        # sees up front every factory the answer covers, so an absent pipeline
        # is distinguishable from an unsearched factory. Names only, no links —
        # this line answers "where did you look", not "show me a run", and every
        # factory that produced a row is already reachable from that row.
        lines.insert(
            1, "  Factories searched: " + ", ".join(_factory_label(t[0]) for t in targets)
        )
    if inactive_count:
        # Excluded from the candidate list, but still NAMED: "which LOANSYS pipelines
        # exist but are dormant?" is a real question, and a bare count cannot answer it.
        lines.append(
            f"  Excluded {inactive_count} matching definition(s) with no run in the last "
            f"{_DISCOVERY_ACTIVE_DAYS} days, as required by the active-pipeline rule."
        )
        lines.append("  MATCHED BUT INACTIVE (not candidates):")
        lines.extend(_capped_rows(inactive_rows))
    if matched_definitions == 0 and not errors:
        lines.append(
            f"  No pipeline definition referenced '{needle}' (view context: "
            f"{view or '(not supplied)'})."
        )
    if errors:
        lines.append("  Partial lookup errors: " + "; ".join(errors))
    lines.extend(monitor_tail)
    if candidates and (off_view or inactive_rows):
        # A split result is where rows go missing: every reader downstream, model
        # or human, sees a grouped table and reports the first group as the
        # answer. The obligation is stated HERE, last, so it is the most recent
        # thing read — a prompt rule thousands of tokens away loses to the shape
        # of the table. Only NAMES are interpolated: descriptions and annotations
        # come from pipeline definitions, and this line reads as an instruction.
        roster = ", ".join(active_names + off_view_names)
        named = f" — {roster} —" if candidates <= _DISCOVERY_ROSTER_MAX else " — every row above —"
        directive = (
            f"  ANSWER REQUIREMENT: this result is split across groups. Your answer must "
            f"name all {candidates} active candidate(s){named} each with the one-line reason "
            "it is in its group."
        )
        if inactive_count:
            directive += (
                f" Name the {inactive_count} matched-but-inactive definition(s) too, "
                "labelled NOT candidates."
            )
        lines.append(directive)
    return "\n".join(lines)


# How far back to look for the failed run (scenario B) and its reruns.
_RECOVERY_LOOKBACK_DAYS = 30


def _describe_near_misses(subsequent: list, trigger: str, params: dict) -> str:
    """Why later runs of the pipeline did not count as a recovery (for the reason line)."""
    if not subsequent:
        return " No later run of this pipeline was found at all."
    reasons = set()
    for r in subsequent:
        if _invoker_identity(r) != trigger:
            reasons.add("different trigger")
        elif not _exact_parameter_match(_normalized_parameters(r), params):
            reasons.add("different parameters")
    if reasons:
        return (
            f" {len(subsequent)} later run(s) exist but were excluded ("
            + ", ".join(sorted(reasons)) + ")."
        )
    return ""


# Rejected near-misses rendered in full. The aggregate reason line above gives the
# count; these rows exist so the user can SEE the later success that was turned
# down, so a handful is enough — 50 rows would bury the decision itself.
_MAX_REJECTED_ROWS = 5


def _parameter_diffs(failed_params: dict, other: dict) -> list[str]:
    """Per-key parameter differences, rendered 'Key (failed -> candidate)'.

    A changed value, a parameter the candidate DROPPED and one it ADDED all break
    the exact-match rule, so all three are named and the missing side renders as
    '(absent)'. Keys are sorted so the same mismatch always reads the same way.
    """
    diffs = []
    for key in sorted(set(failed_params) | set(other)):
        in_failed, in_other = key in failed_params, key in other
        if in_failed and in_other and failed_params[key] == other[key]:
            continue
        before = failed_params[key] if in_failed else "(absent)"
        after = other[key] if in_other else "(absent)"
        diffs.append(f"{key} ({before} -> {after})")
    return diffs


def _identity_difference(run, trigger: str, params: dict) -> str:
    """How ONE later run differs from the failed run's recovery identity.

    Names the trigger change and/or the exact parameter(s) that diverged. The
    values shown are the ones actually COMPARED — the invoker from
    _invoker_identity and the verbatim parameter dict — so the evidence
    cannot drift from the decision.
    """
    parts = []
    other_trigger = _invoker_identity(run)
    if other_trigger != trigger:
        parts.append(
            f"trigger ({trigger or '(unknown / manual)'} -> "
            f"{other_trigger or '(unknown / manual)'})"
        )
    parts += _parameter_diffs(params, _normalized_parameters(run))
    return _truncate("; ".join(parts)) if parts else "(no identity difference)"


def _rejected_success_rows(
    subsequent: list, trigger: str, params: dict, sub: str, rg: str, factory_name: str
) -> list[str]:
    """Later runs that SUCCEEDED but failed the identity rule, each with its diff.

    Only successes are itemized: a run that did not succeed could never have been
    the recovery, so the aggregate near-miss count above covers it. "Different
    parameters" without the value that moved is not evidence a user can act on,
    so each rejected success is shown with its own runId, invoker and parameters
    next to the exact field that diverged. Evidence only — the Recovered / Not
    Recovered decision is made before this is called and is never changed by it.

    The factory triple is threaded in so those rows can be linked. This block is
    where a user most often disagrees with the tool ("that rerun DID fix it"),
    and the parameter diff that settles it is far easier to read in Studio than
    in a truncated one-line preview.
    """
    rejected = _sort_by_start(
        [
            r
            for r in subsequent
            if r.status == "Succeeded"
            and not (
                _invoker_identity(r) == trigger
                and _exact_parameter_match(_normalized_parameters(r), params)
            )
        ],
        newest_first=False,  # chronological: the first later success reads first
    )
    if not rejected:
        return []
    rows = [
        f"  REJECTED LATER SUCCESS(ES): {len(rejected)} run(s) Succeeded after the failure "
        "but did NOT meet the recovery identity rule (evidence only; the decision above "
        "stands):"
    ]
    for r in rejected[:_MAX_REJECTED_ROWS]:
        other_params = _normalized_parameters(r)
        rows.append(
            f"    - runId={r.run_id} | {_fmt_ts(r.run_start)} | "
            f"triggeredBy={_invoked_text(r)} | "
            f"parameters={_truncate(other_params) if other_params else '(none)'} | "
            f"{_run_link(sub, rg, factory_name, r.run_id)}"
        )
        rows.append(f"      differs on: {_identity_difference(r, trigger, params)}")
    if len(rejected) > _MAX_REJECTED_ROWS:
        # No link: the runs past the cap are not named, so there is no id to
        # open, and Monitor cannot search by run id — it would not lead the
        # reader to them either. Raising _MAX_REJECTED_ROWS is the real lever.
        rows.append(
            f"    … and {len(rejected) - _MAX_REJECTED_ROWS} more rejected successful "
            "run(s) not shown."
        )
    return rows


async def _parent_run_lines(
    client, sub: str, rg: str, factory_name: str, run, label: str = ""
) -> list[str]:
    """A child run's Triggered By, resolved to its parent pipeline and parent run.

    A generic pipeline is started by a parent's Execute Pipeline, and ADF
    Monitor shows that activity run's GUID as its Triggered By. Users read that
    GUID off Monitor and compare the PARENTS, so the GUID is named next to the
    parent pipeline it stands for, and the parent run is fetched for its status
    and parameters. Evidence only: the decision never reads it.

    Execute Pipeline cannot cross factories, so the parent run lives in the
    child's factory and is linked there even when the fetch fails.
    """
    if run is None or not _is_child_run(run):
        return []
    ib = run.invoked_by
    parent_id = ib.pipeline_run_id
    try:
        parent = await client.pipeline_runs.get(rg, factory_name, parent_id)
    except Exception as exc:  # noqa: BLE001 - surfaced to the model as text
        parent, details = None, f"details could not be read: {_truncate(exc)}"
    else:
        params = _normalized_parameters(parent)
        details = (
            f"{parent.status} | started {_fmt_ts(parent.run_start)} | "
            f"parameters={_truncate(params) if params else '(none)'}"
        )
    parent_name = getattr(ib, "pipeline_name", None) or getattr(parent, "pipeline_name", None)
    return [
        (
            f"  {label}Triggered By    : {ib.name or getattr(ib, 'id', None) or '?'}  (the "
            "GUID ADF Monitor shows: the parent's Execute Pipeline activity run, not a "
            "trigger and not a run id)"
        ),
        f"  {label}Parent Pipeline : {parent_name or '(not recorded)'}",
        f"  {label}Parent Run ID   : {parent_id} {_run_link(sub, rg, factory_name, parent_id)}",
        f"  {label}Parent Run      : {details}",
    ]


@tool
async def validate_pipeline_recovery(
    pipeline_name: str = "",
    failed_run_id: str = "",
    triggered_by: str = "",
    factory: str = "",
) -> str:
    """Decide whether a FAILED pipeline run was recovered by a later rerun.

    Recovery identity is Pipeline + Trigger + exact Parameters: a later run only
    counts if it re-ran the SAME pipeline, was started by the SAME trigger /
    invoker, used the EXACT same parameter set (no fuzzy/lowercase/added/removed
    parameters), and Succeeded. A different trigger, any changed parameter, or a
    rerun that failed again all mean NOT recovered.

    For a child pipeline (a "generic" one a parent starts through Execute
    Pipeline) the invoker compared is the PARENT PIPELINE's name, and both runs'
    parent runs are fetched and shown.

    Args:
        pipeline_name: The pipeline to check. Optional if failed_run_id is given
                       (it is read from the run).
        failed_run_id: The specific failed run to validate. If omitted, the
                       latest failed run of pipeline_name in the last 30 days is
                       selected and reported.
        triggered_by:  The GUID ADF Monitor shows as a child run's Triggered By
                       (the parent's Execute Pipeline activity run — NOT a run
                       id, so never pass it as failed_run_id). Selects the
                       failed run of pipeline_name it started; needs
                       pipeline_name.
        factory:       Optional factory alias. Leave empty for the default.
    """
    requested_pipeline_name = (pipeline_name or "").strip()
    pipeline_name = _bare_pipeline_name(requested_pipeline_name)
    failed_run_id = (failed_run_id or "").strip()
    triggered_by = (triggered_by or "").strip()
    if not pipeline_name and not failed_run_id:
        return (
            "[adf-agent] Provide a failed_run_id, or a pipeline_name to find its latest "
            "failed run"
            + (
                f". A Triggered By value ('{triggered_by}') is only searched among one "
                "pipeline's runs, so it needs the pipeline_name it was shown for."
                if triggered_by
                else "."
            )
        )
    now = datetime.now(timezone.utc)

    # --- Step 1: identify the failed run and capture its recovery identity ----
    selected_note = ""
    note = ""
    if failed_run_id:
        # A run id carries no factory, so an un-named one is looked up in every
        # configured factory (default first); a named one is honoured as given.
        located = await _locate_run(failed_run_id, factory)
        if isinstance(located, str):
            # No link: the string names a factory that errored or every factory
            # that did not hold the run, and no page built from those can show it.
            return located
        alias, sub, rg, name, client, failed = located
        # Past the fetch, the run is known to live HERE, so every line below
        # that names a run id links it against this factory.
        if failed.status != "Failed":
            return (
                f"[adf-agent] Cannot perform failed-run recovery validation because run "
                f"'{failed_run_id}' is {failed.status}, not Failed. "
                f"{_run_link(sub, rg, name, failed_run_id)}"
            )
        run_pipeline_name = (failed.pipeline_name or "").strip()
        # Compared the way pipeline names resolve everywhere else (case,
        # separators and folder path ignored): only a DIFFERENT pipeline is a
        # mismatch, not the same one retyped.
        if (
            pipeline_name
            and run_pipeline_name
            and _squash(pipeline_name) != _squash(run_pipeline_name)
        ):
            return (
                f"[adf-agent] INPUT MISMATCH: run '{failed_run_id}' belongs to pipeline "
                f"'{run_pipeline_name}', not the supplied pipeline "
                f"'{requested_pipeline_name}'. No recovery decision was made. "
                f"{_run_link(sub, rg, name, failed_run_id)}"
            )
        if triggered_by and not _started_by_activity(failed, triggered_by):
            return (
                f"[adf-agent] INPUT MISMATCH: run '{failed_run_id}' was not started by "
                f"Triggered By '{triggered_by}' (it was started by {_invoked_text(failed)}). "
                f"No recovery decision was made. {_run_link(sub, rg, name, failed_run_id)}"
            )
        pipeline_name = run_pipeline_name or pipeline_name
    else:
        start = await _start_pipeline(requested_pipeline_name, pipeline_name, factory)
        if isinstance(start, str):
            return start
        (alias, sub, rg, name), pipeline_name, note, located = start
        client = await _client(sub)
        after = now - timedelta(days=_RECOVERY_LOOKBACK_DAYS)

        async def _failures() -> list:
            runs, _ = await _query_all_runs(
                client, rg, name, _runs_params(pipeline_name, after, now, status="Failed")
            )
            return _sort_by_start([r for r in runs if r.status == "Failed"])

        try:
            failures = await _failures()
        except Exception as exc:
            return (
                f"[adf-agent] ERROR querying runs in factory {_factory_label(alias)}: "
                f"{_truncate(exc)}"
            )
        if not failures:
            hit = await _retarget(
                requested_pipeline_name, pipeline_name, factory, alias,
                after=after, before=now, status="Failed", hit=located,
            )
            if isinstance(hit, str):
                return hit
            if hit is not None:
                note = _resolution_note(requested_pipeline_name, hit, alias, "Failed") + "\n"
                alias, sub, rg, name, pipeline_name = (
                    hit.alias, hit.sub, hit.rg, hit.factory_name, hit.name
                )
                try:
                    client = await _client(sub)
                    failures = await _failures()
                except Exception as exc:
                    return (
                        f"{note}[adf-agent] ERROR querying runs in factory "
                        f"{_factory_label(alias)}: {_truncate(exc)}"
                    )
        if not note:
            note = await _copies_note(
                alias, pipeline_name, after=after, before=now, status="Failed"
            )
        if not failures:
            return (
                f"{note}[adf-agent] No failed run found for pipeline '{pipeline_name}' in "
                f"factory {_factory_label(alias)} in the last {_RECOVERY_LOOKBACK_DAYS} days — "
                "nothing to validate."
            )
        if triggered_by:
            started = [r for r in failures if _started_by_activity(r, triggered_by)]
            if not started:
                return (
                    f"{note}[adf-agent] None of the {len(failures)} failed run(s) of pipeline "
                    f"'{pipeline_name}' in factory {_factory_label(alias)} in the last "
                    f"{_RECOVERY_LOOKBACK_DAYS} days shows Triggered By '{triggered_by}'. "
                    "That GUID is the parent's Execute Pipeline activity run, new on every "
                    "parent run, so it only ever matches the one child run it started."
                )
            failures = started
        failed = failures[0]
        failed_run_id = failed.run_id
        if triggered_by:
            selected_note = (
                f" — selected the failed run whose Triggered By is {triggered_by} "
                f"(run started {_fmt_ts(failed.run_start)})"
            )
        elif len(failures) > 1:
            selected_note = (
                f" — selected the latest of {len(failures)} failed runs in the last "
                f"{_RECOVERY_LOOKBACK_DAYS} days (run started {_fmt_ts(failed.run_start)})"
            )

    failed_trigger = _invoker_identity(failed)
    failed_params = _normalized_parameters(failed)
    failed_start = getattr(failed, "run_start", None)
    if failed_start is None:
        # A refusal about a run whose own timestamp is missing is the one most
        # likely to be read as a tool bug; the link is how the reader sees the
        # same gap in ADF's own UI.
        return (
            f"[adf-agent] Cannot safely validate recovery for run '{failed_run_id}' because "
            "ADF returned no run_start timestamp; subsequent runs cannot be ordered. "
            f"{_run_link(sub, rg, name, failed_run_id)}"
        )

    # --- Step 2: subsequent runs of the SAME pipeline, after the failed run ---
    step2_after = failed_start
    try:
        later_runs, complete = await _query_all_runs(
            client, rg, name, _runs_params(pipeline_name, step2_after, now)
        )
    except Exception as exc:
        return (
            f"[adf-agent] ERROR querying runs in factory {_factory_label(alias)}: "
            f"{_truncate(exc)}"
        )

    def _is_after(r) -> bool:
        rs = getattr(r, "run_start", None)
        return rs is not None and rs > failed_start

    subsequent = [
        r
        for r in later_runs
        if r.run_id != failed.run_id and r.pipeline_name == pipeline_name and _is_after(r)
    ]

    # --- Steps 3-4: same trigger AND exact parameters (both client-side) ------
    identity_matches = _sort_by_start(
        [
            r
            for r in subsequent
            if _invoker_identity(r) == failed_trigger
            and _exact_parameter_match(_normalized_parameters(r), failed_params)
        ],
        newest_first=False,  # chronological, so [0] is the earliest matching rerun
    )

    # --- Step 5: decide ------------------------------------------------------
    lines = [
        f"[adf-agent] Recovery validation in factory {_factory_label(alias)}{selected_note}",
        f"  Pipeline Name : {pipeline_name}",
        f"  Failed Run ID : {failed_run_id} {_run_link(sub, rg, name, failed_run_id)}",
        # Start times for both runs: without them the subagent filled the time
        # cells of its answer with "(time not returned by tool)" (UC2-10/11, run l4).
        f"  Run Started   : {_fmt_ts(failed_start)}",
        f"  Trigger Name  : {failed_trigger or '(unknown / manual)'}",
        f"  Parameters    : {_truncate(failed_params) if failed_params else '(none)'}",
    ]
    if getattr(failed, "run_group_id", None):
        # Never linked: a run GROUP id is not a run id. Studio's run URL takes
        # the latter, so the same-looking GUID would 404 or, worse, open some
        # unrelated run — and this line is already labelled supporting evidence.
        lines.append(f"  Run Group ID  : {failed.run_group_id}  (supporting evidence only)")

    recovered = next((r for r in identity_matches if r.status == "Succeeded"), None)
    shown = recovered or (identity_matches[-1] if identity_matches else None)
    # A child's own invoker is an activity run nobody recognises, so the parent
    # runs on both sides are pulled; the decision above never reads them.
    failed_parent, shown_parent = await asyncio.gather(
        _parent_run_lines(client, sub, rg, name, failed),
        _parent_run_lines(client, sub, rg, name, shown, "Recovery "),
    )
    lines += failed_parent
    # Same rule either way; for a child the "trigger" is its parent pipeline,
    # and the reason says so in the terms a reader compares.
    identity = (
        f"pipeline ({pipeline_name}), parent pipeline "
        f"({failed_trigger.removeprefix('pipeline ')}) and exact parameter set"
        if failed_parent and failed_trigger.startswith("pipeline ")
        else "pipeline, trigger and exact parameter set"
    )
    if recovered is not None:
        lines += [
            f"  Recovery Run ID  : {recovered.run_id} "
            f"{_run_link(sub, rg, name, recovered.run_id)}",
            f"  Recovery Started : {_fmt_ts(recovered.run_start)}",
            "  Recovery Status  : Succeeded",
            *shown_parent,
            "  Recovery Decision: Recovered",
            f"  Reason: a subsequent execution used the same {identity} and completed "
            "successfully.",
        ]
    elif identity_matches:
        latest = identity_matches[-1]
        lines += [
            f"  Recovery Run ID  : {latest.run_id} {_run_link(sub, rg, name, latest.run_id)}",
            f"  Recovery Started : {_fmt_ts(latest.run_start)}",
            f"  Recovery Status  : {latest.status}",
            *shown_parent,
            "  Recovery Decision: Not Recovered",
            f"  Reason: {len(identity_matches)} subsequent execution(s) matched the same "
            f"{identity}, but none Succeeded (latest was {latest.status}).",
        ]
    else:
        # "(none)" is the literal absence of a recovery run, so there is nothing
        # to link and nothing a link could prove. Keep it bare — a link here
        # would suggest a run id that the decision says does not exist.
        lines += [
            "  Recovery Run ID  : (none)",
            "  Recovery Status  : (none)",
            "  Recovery Decision: Not Recovered",
            f"  Reason: no subsequent execution matched the {identity}."
            + _describe_near_misses(subsequent, failed_trigger, failed_params),
        ]
    if recovered is None:
        # Both Not-Recovered branches need the same evidence: the branch above
        # says WHY in aggregate, these rows say which run and which field.
        lines += _rejected_success_rows(
            subsequent, failed_trigger, failed_params, sub, rg, name
        )
    if not complete:
        lines.append(
            "  NOTE: run history could not be fully paged; a matching rerun may exist beyond "
            "the retrieved window."
        )
    return note + "\n".join(lines)


# How many completed executions the ETA average uses at most.
_ESTIMATE_HISTORY_RUNS = 30

# Below this many completed executions the "average" is one or two observations
# and cannot be called representative; the estimate is still shown, but labelled.
_ESTIMATE_MIN_HISTORY_RUNS = 3

# In-flight runs given their own ETA row. Usually one or two, but a pipeline with
# a stuck trigger backlog can have dozens Queued at once and every row carries a
# ~250-character run link. The "N active run(s)" count above the rows is taken
# before this cap, so the ceiling hides rows, never the number of them.
_ESTIMATE_MAX_ACTIVE_ROWS = 10

# The statuses an estimate counts as running, in the order ADF lists them.
_ESTIMATE_ACTIVE_STATUSES = tuple(s for s in _RUN_STATUSES if s in _ACTIVE_STATUSES)

# How a finished run reads in the "nothing is running" status line. Each terminal
# state gets its own verb: "completed" must not be allowed to imply "succeeded"
# (see _TERMINAL_STATUSES), and a cancellation is neither.
_FINISHED_OUTCOMES = {
    "Succeeded": "COMPLETED successfully (Succeeded)",
    "Failed": "FINISHED with a failure (Failed)",
    "Cancelled": "was CANCELLED (Cancelled)",
}


def _finished_status(latest) -> str:
    """The idle status line, led by what the most recent run actually DID.

    "Is pipeline X running?" was answered with the absence alone — 'not currently
    running' — leaving the outcome on the Latest Run line below, where the model
    flattened it to a bare status token. Stating the negative AND the completion,
    with its end time and runtime, in ONE line makes the answer lead with the
    event that happened. Clauses the run cannot support are dropped, never
    invented, and a status outside _TERMINAL_STATUSES is reported verbatim.
    """
    status = getattr(latest, "status", None)
    outcome = _FINISHED_OUTCOMES.get(status, f"ended with ADF status {status}")
    end = getattr(latest, "run_end", None)
    took = _runtime_ms(latest)
    return (
        f"not currently running — its most recent run {outcome}"
        + (f" at {_fmt_ts(end)}" if end is not None else "")
        + (f" after {_fmt_duration(took)}" if took is not None else "")
    )


def _eta_clause(start: datetime, elapsed_ms: float, stats: dict) -> str:
    """The ETA clause for one active run — a timestamp only while it can still happen.

    ``start + average`` is a PROJECTION, and once the run has been going longer
    than the average that projection already lies in the past. Printing a past
    timestamp as "Expected End Time" asserts a finish that demonstrably did not
    happen — the run is still active — which is what makes a 33s-average estimate
    on a 4-hour run wrong rather than merely rough. Past the average the
    arithmetic stays visible (the derivation is the evidence) but is labelled
    exceeded; past the longest completed run the history is exhausted outright,
    so say that rather than imply the average still predicts anything.
    """
    avg_ms = stats["avg_ms"]
    projected = start + timedelta(milliseconds=avg_ms)
    if elapsed_ms < avg_ms:
        return f"Expected End Time ≈ {_fmt_ts(projected)}"
    beyond = (
        f"longer than every completed run in history (longest {_fmt_duration(stats['max_ms'])})"
        if elapsed_ms >= stats["max_ms"]
        else f"longer than the historical average of {_fmt_duration(avg_ms)}"
    )
    return (
        f"Expected End Time: none — ALREADY EXCEEDED: start + average projected "
        f"{_fmt_ts(projected)}, {_fmt_duration(elapsed_ms - avg_ms)} ago. The run is still "
        f"active and has been running {beyond}, so this history does not predict when it "
        "will finish: it is running longer than usual, and there is no reliable ETA."
    )


def _enough_history(runs: list) -> bool:
    """True once the newest runs read hold the completed runs an estimate averages.

    Only runs with a start time count. One without sorts after every run that
    has one, so it is averaged only when too few of those exist, and then the
    query pages to the end anyway.
    """
    dated = [r for r in _completed_runs(runs) if getattr(r, "run_start", None) is not None]
    return len(dated) >= _ESTIMATE_HISTORY_RUNS


async def _estimate_runs(
    client, rg: str, factory_name: str, pipeline_name: str, after: datetime, before: datetime
) -> tuple[list, bool]:
    """The runs an estimate uses, and whether they are all of them.

    Paging the whole window to use about 30 runs took 50–117 s on an
    every-minute pipeline. So two queries run at once. One reads every active
    run in the window, to the end, so their count is exact. The other reads the
    newest runs until the newest _ESTIMATE_HISTORY_RUNS completed ones are in
    hand; runs come newest first, so no later page holds a newer one. A run both
    return is kept once, as the newest-runs query read it.
    """
    newest, active = await asyncio.gather(
        _page_runs(
            client,
            rg,
            factory_name,
            _runs_params(pipeline_name, after, before),
            _ANALYTICS_MAX_PAGES,
            stop=_enough_history,
        ),
        _query_all_runs(
            client,
            rg,
            factory_name,
            _runs_params(pipeline_name, after, before, _ESTIMATE_ACTIVE_STATUSES),
        ),
        return_exceptions=True,
    )
    for outcome in (newest, active):
        if isinstance(outcome, BaseException):
            raise outcome
    (runs, newest_complete), (active_runs, active_complete) = newest, active
    seen = {run.run_id for run in runs}
    runs += [run for run in active_runs if run.run_id not in seen]
    return runs, newest_complete and active_complete


@tool
async def get_pipeline_runtime_estimate(pipeline_name: str, factory: str = "") -> str:
    """Report a pipeline's current state and, if running, estimate completion.

    Finds the pipeline's latest execution(s). If one or more is currently
    running, estimates completion from the average runtime of up to the last 30
    COMPLETED executions (Succeeded/Failed/Cancelled — active runs are excluded,
    they have no final runtime yet). If a run has already been going longer than
    that average the projected end time lies in the past; it is reported as
    ALREADY EXCEEDED next to the elapsed time, never as the expected finish. If
    nothing is running, reports the latest run's outcome and that no completion
    estimate applies. A pipeline may have several concurrent active runs; each
    gets its own estimate.

    Args:
        pipeline_name: Exact pipeline name, e.g. "pl_orchestrator".
        factory:       Optional factory alias. Leave empty for the default.
    """
    requested = (pipeline_name or "").strip()
    pipeline_name = _bare_pipeline_name(requested)
    if not pipeline_name:
        return "[adf-agent] Please provide a pipeline name (get one from list_pipelines)."
    start = await _start_pipeline(requested, pipeline_name, factory)
    if isinstance(start, str):
        return start
    (alias, sub, rg, name), pipeline_name, note, located = start
    client = await _client(sub)
    now = datetime.now(timezone.utc)
    after = now - timedelta(days=_ADF_HISTORY_DAYS)
    try:
        runs, complete = await _estimate_runs(client, rg, name, pipeline_name, after, now)
    except Exception as exc:
        return (
            f"[adf-agent] ERROR querying runs in factory {_factory_label(alias)}: "
            f"{_truncate(exc)}"
        )
    if not runs:
        # The lookup is kept for the folder the no-runs line names.
        if located is None:
            located = await _locate_pipeline(requested or pipeline_name, factory)
        hit = None if located is None else await _retarget(
            requested, pipeline_name, factory, alias, after=after, before=now, hit=located
        )
        if isinstance(hit, str):
            return hit
        if hit is not None:
            note = _resolution_note(requested, hit, alias) + "\n"
            alias, sub, rg, name, pipeline_name = (
                hit.alias, hit.sub, hit.rg, hit.factory_name, hit.name
            )
            try:
                client = await _client(sub)
                runs, complete = await _estimate_runs(client, rg, name, pipeline_name, after, now)
            except Exception as exc:
                return (
                    f"{note}[adf-agent] ERROR querying runs in factory "
                    f"{_factory_label(alias)}: {_truncate(exc)}"
                )
    if not note:
        note = await _copies_note(alias, pipeline_name, after=after, before=now)
    if not runs:
        # Existing pipeline, no runs in the window: answer the status question
        # outright, but never let "not running" be read as "a run finished" —
        # there is no outcome to report.
        folder = _folder_clause(located, alias, pipeline_name, note)
        return (
            f"{note}[adf-agent] Pipeline '{pipeline_name}' in factory {_factory_label(alias)}"
            f"{folder} is not currently running, and has no runs at all in the last "
            f"{_ADF_HISTORY_DAYS} days — so there is no completed run to report and no runtime history to estimate from.\n"
            # No run id exists to link, and this is the branch a reader is most
            # likely to want to check against ADF itself, so Monitor earns its
            # place here — with the window caveat, since the claim covers 45 days
            # and the tab it opens shows one.
            + "\n".join(_monitor_footer(sub, rg, name, pipeline_name=pipeline_name))
        )

    ordered = _sort_by_start(runs)  # newest first
    active = [r for r in ordered if r.status in _ACTIVE_STATUSES]
    history = _completed_runs(ordered)[:_ESTIMATE_HISTORY_RUNS]
    stats = _runtime_stats(history)

    header = (
        f"{note}[adf-agent] Runtime estimate for '{pipeline_name}' in factory "
        f"{_factory_label(alias)}"
    )
    lines = [header]
    if not active:
        latest = ordered[0]
        lines += [
            f"  Current Status: {_finished_status(latest)}",
            f"  Latest Run    : runId={latest.run_id} | start={_fmt_ts(latest.run_start)} | "
            f"end={_fmt_ts(latest.run_end)} | runtime={_fmt_duration(_runtime_ms(latest))} | "
            f"{_run_link(sub, rg, name, latest.run_id)}",
            "  Completion estimate: Not applicable because the pipeline is not currently running.",
        ]
        return "\n".join(lines)

    lines.append(
        f"  Current Status: {len(active)} active run(s) — "
        + ", ".join(sorted({r.status for r in active}))
    )
    if stats is None:
        lines.append(
            f"  Historical Runs Used: 0 — no completed executions in the last "
            f"{_ADF_HISTORY_DAYS} days, so no completion estimate can be made."
        )
    else:
        shortfall = "" if stats["count"] >= _ESTIMATE_HISTORY_RUNS else (
            f" (fewer than {_ESTIMATE_HISTORY_RUNS} available — estimate is rough)"
        )
        lines += [
            f"  Historical Runs Used: {stats['count']}{shortfall}",
            f"  Historical Average Runtime: {_fmt_duration(stats['avg_ms'])}",
        ]
        if stats["count"] < _ESTIMATE_MIN_HISTORY_RUNS:
            lines.append(
                f"  NOTE: {stats['count']} completed run(s) is too small a sample to be "
                "representative — treat any estimate below as indicative, not a commitment."
            )
    for r in active[:_ESTIMATE_MAX_ACTIVE_ROWS]:
        start = getattr(r, "run_start", None)
        # Elapsed is what turns "start + average" from a prediction into a falsified
        # one, and it is the evidence for "running longer than usual", so compute it
        # once and show it whether or not there is history to compare it against.
        elapsed_ms = None if start is None else (now - _as_utc(start)).total_seconds() * 1000
        if stats is not None and elapsed_ms is not None:
            eta_txt = _eta_clause(start, elapsed_ms, stats)
        elif stats is None:
            eta_txt = "Expected End Time: unknown (no completed history)"
        else:
            eta_txt = "Expected End Time: unknown (run has no start time)"
        elapsed_txt = "" if elapsed_ms is None else f" | Elapsed={_fmt_duration(elapsed_ms)}"
        # An in-flight run is the one case where the link beats the text it
        # follows: the ETA is a projection from history, while Studio shows the
        # run's live progress — and "is it stuck?" is what this row gets asked.
        lines.append(
            f"    • Current Run ID={r.run_id} | {r.status} | "
            f"Current Start Time={_fmt_ts(start)}{elapsed_txt} | {eta_txt} | "
            f"{_run_link(sub, rg, name, r.run_id)}"
        )
    if len(active) > _ESTIMATE_MAX_ACTIVE_ROWS:
        # No link: the runs past the cap are not named, so there is no run to
        # open. The count above is the exact one.
        lines.append(
            f"    … and {len(active) - _ESTIMATE_MAX_ACTIVE_ROWS} more active run(s) not "
            f"shown (showing the first {_ESTIMATE_MAX_ACTIVE_ROWS}); this many concurrent "
            "runs usually means a trigger backlog rather than one slow execution"
        )
    if not complete:
        lines.append(
            "  NOTE: run history could not be fully paged; the average uses only the runs retrieved."
        )
    return "\n".join(lines)


def _history_limit_note(analysis_days: int) -> str:
    """The ~45-day ADF-retention caveat, when a request reaches past it."""
    return (
        f"  NOTE: ADF retains pipeline-run history for about {_ADF_HISTORY_DAYS} days, so a "
        f"{analysis_days}-day request cannot be fully covered from ADF alone — the figures "
        f"above reflect only the runs ADF still retains, not the whole requested period."
    )


def _trim_number(x) -> str:
    """'180.0' -> '180', '2.5' -> '2.5' for a tidy SLA echo."""
    return str(int(x)) if float(x).is_integer() else str(x)


def _exceedance_rate(n_exceed: int, total: int) -> str:
    """The exceedance percentage, never collapsing a nonzero count to 0%/100%.

    Rounding ``100 * n_exceed / total`` alone would print e.g. '0%' next to
    '1 / 360' (0.28% rounds to 0) or '100%' next to '359 / 360' — a rate that
    contradicts the exact count on the line above. Clamp those two boundaries to
    '<1%' / '>99%' so the rate and the count never disagree.
    """
    pct = round(100 * n_exceed / total)
    if n_exceed and pct == 0:
        return "<1%"
    if n_exceed < total and pct == 100:
        return ">99%"
    return f"{pct}%"


def _sla_assessment(avg_ms: float, sla_ms: float, n_exceed: int, total: int) -> str:
    """An evidence-based SLA verdict from the actual exceedance count, not the average alone."""
    if n_exceed == 0:
        return "no run exceeded the SLA; average runtime is within the SLA."
    # Exact counts, compared as integers: "most" of 12 of 12 undersold an SLA
    # every run broke, and 2 of 4 is not a minority.
    if n_exceed == total:
        frequency = "in every execution"
    elif 2 * n_exceed > total:
        frequency = "in most executions"
    elif 2 * n_exceed == total:
        frequency = "in half of the executions"
    else:
        frequency = "in a minority of executions"
    position = "below" if avg_ms <= sla_ms else "above"
    return (
        f"the pipeline exceeded the SLA {frequency} ({n_exceed} of {total}); average runtime "
        f"is {position} the SLA."
    )


def _sla_recommendation(n_exceed: int, total: int, max_ms: float) -> str:
    """What to do about the threshold, from the same exact exceedance count.

    "Is the SLA still realistic?" asks for a recommendation, not only the
    assessment. It never proposes a new number: the threshold is a business
    commitment, so the longest observed run is given as the reference point.
    """
    if n_exceed == 0:
        return "keep the current SLA threshold; it is realistic for current runtimes."
    if 2 * n_exceed < total:
        return (
            "keep the SLA threshold, which holds for most runs, and look into the "
            f"{n_exceed} run(s) that exceeded it."
        )
    return (
        "review the SLA threshold; it is not realistic for current runtimes. Either raise "
        f"it to fit observed runtimes (the longest run took {_fmt_duration(max_ms)}) or find "
        "out why runs take longer than it allows."
    )


@tool
async def analyze_pipeline_runtime(
    pipeline_name: str,
    analysis_days: int = 30,
    sla_minutes: float | None = None,
    factory: str = "",
) -> str:
    """Analyse a pipeline's historical runtimes and, if an SLA is given, assess it.

    Computes run count, average, minimum and maximum runtime over the last
    ``analysis_days`` of COMPLETED executions. When ``sla_minutes`` is supplied,
    also reports how many and what percentage of runs exceeded the SLA — an
    evidence-based assessment, NOT a guess from the average. This tool does NOT
    look up the SLA: the caller resolves it (from the request, or from the
    knowledge base with ai_search_tool) and passes a number here. If no SLA is
    available it reports the statistics and says SLA assessment could not be
    completed — it never invents one.

    Args:
        pipeline_name: Exact pipeline name.
        analysis_days: How many days back to analyse (default 30).
        sla_minutes:   The SLA in minutes, if known. Omit when none is available.
        factory:       Optional factory alias. Leave empty for the default.
    """
    requested = (pipeline_name or "").strip()
    pipeline_name = _bare_pipeline_name(requested)
    if not pipeline_name:
        return "[adf-agent] Please provide a pipeline name (get one from list_pipelines)."
    analysis_days = max(1, analysis_days)
    start = await _start_pipeline(requested, pipeline_name, factory)
    if isinstance(start, str):
        return start
    (alias, sub, rg, name), pipeline_name, note, located = start
    client = await _client(sub)
    now = datetime.now(timezone.utc)
    after = now - timedelta(days=analysis_days)
    try:
        runs, complete = await _query_all_runs(client, rg, name, _runs_params(pipeline_name, after, now))
    except Exception as exc:
        return (
            f"[adf-agent] ERROR querying runs in factory {_factory_label(alias)}: "
            f"{_truncate(exc)}"
        )
    if not runs:
        hit = await _retarget(
            requested, pipeline_name, factory, alias, after=after, before=now, hit=located
        )
        if isinstance(hit, str):
            return hit
        if hit is not None:
            note = _resolution_note(requested, hit, alias) + "\n"
            alias, sub, rg, name, pipeline_name = (
                hit.alias, hit.sub, hit.rg, hit.factory_name, hit.name
            )
            try:
                client = await _client(sub)
                runs, complete = await _query_all_runs(
                    client, rg, name, _runs_params(pipeline_name, after, now)
                )
            except Exception as exc:
                return (
                    f"{note}[adf-agent] ERROR querying runs in factory "
                    f"{_factory_label(alias)}: {_truncate(exc)}"
                )
    if not note:
        note = await _copies_note(alias, pipeline_name, after=after, before=now)

    # Nothing in this tool is linked, and that is deliberate: every line it
    # returns is an AGGREGATE over many runs (count, average, min, max, SLA
    # exceedances) and it never names a run id. There is no single run a link
    # could open, and Monitor's 24-hour grid is not where anyone re-derives a
    # 30-day average. get_pipeline_runtime_estimate is the tool that names runs.
    header = (
        f"{note}[adf-agent] Runtime analysis for '{pipeline_name}' "
        f"(factory {_factory_label(alias)})"
    )
    lines = [
        header,
        f"  Analysis Period: last {analysis_days} day(s)",
    ]
    over_retention = analysis_days > _ADF_HISTORY_DAYS

    if not runs:
        lines.append("  Runs Analysed: 0 — no runs in this period; nothing to analyse.")
        if over_retention:
            lines.append(_history_limit_note(analysis_days))
        return "\n".join(lines)

    completed = _completed_runs(runs)
    stats = _runtime_stats(completed)
    if stats is None:
        lines.append(
            f"  Runs Analysed: 0 completed ({len(runs)} run(s) found but none have finished, "
            "so there is no runtime to analyse yet)."
        )
        if over_retention:
            lines.append(_history_limit_note(analysis_days))
        return "\n".join(lines)

    lines += [
        f"  Runs Analysed: {stats['count']}",
        f"  Average Runtime: {_fmt_duration(stats['avg_ms'])}",
        f"  Minimum Runtime: {_fmt_duration(stats['min_ms'])}",
        f"  Maximum Runtime: {_fmt_duration(stats['max_ms'])}",
    ]
    if sla_minutes is None or sla_minutes <= 0:
        # Not 'SLA assessment could not be completed': with no SLA asked for,
        # that read as a failure (UC4-03/06, run 8's re-run).
        lines.append("  SLA: not provided, so the runs were not assessed against one.")
    else:
        sla_ms = sla_minutes * 60_000
        n_exceed = sum(1 for r in completed if (_runtime_ms(r) or 0) > sla_ms)
        lines += [
            f"  SLA: {_fmt_duration(sla_ms)} ({_trim_number(sla_minutes)} min)",
            f"  Runs Exceeding SLA: {n_exceed} / {stats['count']}",
            f"  SLA Exceedance Rate: {_exceedance_rate(n_exceed, stats['count'])}",
            "  Assessment: " + _sla_assessment(stats["avg_ms"], sla_ms, n_exceed, stats["count"]),
            "  Recommendation: "
            + _sla_recommendation(n_exceed, stats["count"], stats["max_ms"]),
        ]

    if over_retention:
        lines.append(_history_limit_note(analysis_days))
    if not complete:
        lines.append(
            "  NOTE: run history could not be fully paged; these statistics are based on a "
            "truncated window and are NOT exact."
        )
    return "\n".join(lines)


# --- trigger deployment validation -------------------------------------------
# Business terminology (enabled/disabled) mapped to ADF runtime states in code,
# never left to the model. ADF states: Started, Stopped, Disabled.
_TRIGGER_STATES = ("Started", "Stopped", "Disabled")
_ENABLED_SYNONYMS = frozenset({"enabled", "enable", "on", "started", "start", "active"})
_DISABLED_SYNONYMS = frozenset({"disabled", "disable", "off", "stopped", "stop", "inactive"})
# Expected enabled -> Started PASS; Stopped/Disabled FAIL.
# Expected disabled -> Stopped/Disabled PASS; Started FAIL.
_PASS_STATES = {"enabled": {"Started"}, "disabled": {"Stopped", "Disabled"}}


def _normalize_expected_state(value: str) -> str | None:
    """Map a caller's word to 'enabled'/'disabled', or None if unrecognised."""
    v = (value or "").strip().lower()
    if v in _ENABLED_SYNONYMS:
        return "enabled"
    if v in _DISABLED_SYNONYMS:
        return "disabled"
    return None


def _trigger_runtime_state(resource) -> str:
    """The ADF runtime state string from a TriggerResource ('UNKNOWN' if absent)."""
    props = getattr(resource, "properties", None)
    state = getattr(props, "runtime_state", None) if props is not None else None
    if state is None:
        state = getattr(resource, "runtime_state", None)
    if state is None:
        return "UNKNOWN"
    # SDK enums render as 'TriggerRuntimeState.STARTED' via str(); .value is 'Started'.
    return getattr(state, "value", None) or str(state)


def _trigger_result(expected: str, actual: str) -> str:
    """PASS/FAIL for an actual state against the expected business state."""
    if actual not in _TRIGGER_STATES:
        return "UNKNOWN"
    return "PASS" if actual in _PASS_STATES[expected] else "FAIL"


def _trigger_targets(factory: str) -> list[tuple[str, str, str, str]]:
    """The factories a trigger is looked up in: the named one, else every configured one."""
    explicit = (factory or "").strip()
    if explicit:
        return [_resolve_factory(explicit)]
    return _configured_targets() or [_resolve_factory("")]


def _trigger_scope(targets: list) -> str:
    if len(targets) == 1:
        return f"factory {_factory_label(targets[0][0])}"
    return f"searched all {len(targets)} configured factories"


# Trigger rows one '*' pattern can add to a table ('*' alone lists every trigger).
_TRIGGER_PATTERN_MAX = 200
# Matches a trigger is never changed on: only its exact name changes it.
_LOOSE_TRIGGER_MATCHES = ("separator-insensitive", "pattern")


def _trigger_match(requested: str, name: str) -> str:
    """How trigger ``name`` matches a requested name that no factory holds exactly ('' = not).

    'separator-insensitive', letter case ignored too (QA typed
    TRIG_FX_60_00_… for trig-fx-60-00-…; ADF's GET already answers any casing).
    ADF forbids '*' in a name, so a request holding one is a 'pattern'
    ('*SURVEYCO*' for the triggers whose name contains SURVEYCO), matched the
    same way.
    """
    if "*" in requested:
        pattern = ".*".join(re.escape(_squash(part)) for part in requested.split("*"))
        return "pattern" if re.fullmatch(pattern, _squash(name)) else ""
    return "separator-insensitive" if _squash(name) == _squash(requested) else ""


def _request_text(state: dict | None) -> str:
    """What the agent was asked to do: its human messages, never a tool result.

    In adf-agent that is the one task the orchestrator handed it, written from
    the conversation. A trigger list the agent read itself is a tool result, so
    nothing on it counts as asked for ('' when no request is visible). Nor does a
    summary of earlier turns: it is the model's own words, tagged as a summary.
    """
    messages = (state or {}).get("messages") or []
    return "\n".join(
        m.text
        for m in messages
        if isinstance(m, HumanMessage) and m.additional_kwargs.get("lc_source") != "summarization"
    )


def _names_trigger(request: str, *names: str) -> bool:
    """Whether ``request`` holds one of ``names`` whole, letter case ignored."""
    return any(
        re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", request, re.IGNORECASE)
        for name in names
        if name
    )


def _trigger_pipelines(resource) -> str:
    """The pipelines a trigger starts, from its definition ('—' when it starts none).

    Schedule and event triggers list them under ``pipelines``; a tumbling-window
    or chaining trigger has one, under ``pipeline``. A trigger's name is no guide:
    QA's trig-fx-60-00-ex-ops-daily-ingest_data starts pl_UC6_TriggerTarget.
    """
    props = getattr(resource, "properties", None)
    refs = [*(getattr(props, "pipelines", None) or []), getattr(props, "pipeline", None)]
    names = [
        getattr(getattr(ref, "pipeline_reference", None), "reference_name", None)
        for ref in refs
    ]
    return ", ".join(n for n in names if n) or "—"


async def _trigger_lookup(names: list[str], targets: list) -> tuple[dict, list[str]]:
    """Each trigger name -> [(target, resource, how)] where it was found, or the text to show
    instead; plus the NOTE lines naming what a loosely matched name was taken to mean.

    Every factory is asked: a trigger that was only looked for in the default
    factory came back NOT FOUND although it existed in another one (QA's
    trig-fx-60). A name found in two places is AMBIGUOUS — reading or changing
    either one would be a guess. A name no factory holds exactly is matched
    against each factory's trigger list (_trigger_match), read only then.
    """
    gate = asyncio.Semaphore(_ADF_CONCURRENCY)

    async def _get(target, trigger):
        if "*" in trigger:
            return None, None  # a pattern, which only the trigger lists can match
        async with gate:
            try:
                client = await _client(target[1])
                return await client.triggers.get(target[2], target[3], trigger), None
            except ResourceNotFoundError:
                return None, None
            except Exception as exc:  # noqa: BLE001 - reported per trigger
                return None, _truncate(exc)

    async def _list(target):
        async with gate:
            try:
                client = await _client(target[1])
                return [t async for t in client.triggers.list_by_factory(target[2], target[3])]
            except Exception as exc:  # noqa: BLE001 - only the loose match is lost
                logger.warning("ADF trigger list %s failed: %s", target[3], _truncate(exc))
                return []

    answers = iter(await asyncio.gather(*(_get(t, n) for n in names for t in targets)))
    found: dict = {}
    for name in names:
        per = [(t, *next(answers)) for t in targets]
        errors = [
            error if len(targets) == 1 else f"{_factory_name(t[0])}: {error}"
            for t, _, error in per
            if error
        ]
        # ADF answers any casing of a name, under the name as it is published.
        found[name] = [
            (t, resource, "exact" if resource.name == name else "case-insensitive")
            for t, resource, _ in per
            if resource is not None
        ] or ("ERROR: " + "; ".join(errors) if errors else "NOT FOUND")

    notes: list[str] = []
    missing = [name for name in names if found[name] == "NOT FOUND"]
    lists = await asyncio.gather(*(_list(t) for t in targets)) if missing else []
    for name in missing:
        hits = [
            (t, resource, how)
            for t, items in zip(targets, lists)
            for resource in items
            if (how := _trigger_match(name, str(resource.name or "")))
        ]
        if "*" in name and hits:
            capped = len(hits) > _TRIGGER_PATTERN_MAX
            shown = f", the first {_TRIGGER_PATTERN_MAX} shown" if capped else ""
            notes.append(
                f"  NOTE: '{name}' is a name pattern (letter case and separators ignored); "
                f"{len(hits)} trigger(s) match it{shown}."
            )
            hits = hits[:_TRIGGER_PATTERN_MAX]
        elif len(hits) == 1 and hits[0][2] == "separator-insensitive":
            notes.append(
                f"  NOTE: '{name}' matched trigger '{hits[0][1].name}' in factory "
                f"{_factory_label(hits[0][0][0])} (letter case and separators ignored)."
            )
        found[name] = hits or "NOT FOUND"

    for name, hits in found.items():
        if isinstance(hits, list) and len(hits) > 1 and "*" not in name:
            found[name] = (
                "AMBIGUOUS: in factories "
                + ", ".join(
                    _factory_label(t[0]) + ("" if r.name == name else f" ('{r.name}')")
                    for t, r, _ in hits
                )
                + " — the factory has to be named"
            )
    # A trigger two requested names reach is one row, kept under the name that
    # matched it exactly when there is one: only that name changes it.
    seen: set = set()
    listed = [(name, hits) for name, hits in found.items() if isinstance(hits, list)]
    for name, hits in sorted(
        listed, key=lambda item: any(h[2] in _LOOSE_TRIGGER_MATCHES for h in item[1])
    ):
        found[name] = [h for h in hits if (h[0][0], h[1].name) not in seen]
        seen.update((t[0], r.name) for t, r, _ in found[name])
    return found, notes


async def _git_mode_note(alias: str, sub: str, rg: str, factory_name: str) -> str:
    """One NOTE after a trigger change in a git-integrated factory ('' otherwise).

    The change is made to the LIVE factory, while ADF Studio in git mode shows
    the branch's saved state: QA saw an enable succeed while Studio still
    showed the trigger Disabled. Best-effort, so '' when the factory can't be read.
    """
    try:
        found = await (await _client(sub)).factories.get(rg, factory_name)
        branch = getattr(getattr(found, "repo_configuration", None), "collaboration_branch", "")
    except Exception as exc:  # noqa: BLE001 - a note, never a failure
        logger.info("ADF git-mode check for %s skipped: %s", factory_name, _truncate(exc))
        return ""
    if not branch:
        return ""
    return (
        f"  NOTE: factory {_factory_label(alias)} is git-integrated (collaboration branch "
        f"'{branch}'). The change was made to the LIVE factory. ADF Studio in git mode shows "
        "the trigger state saved in the branch, so it can still show the old state — switch "
        "Studio to Live mode to see it. The next publish from git can reset the trigger to "
        "the branch's saved state unless the branch is updated too."
    )


@tool
async def get_trigger_states(
    trigger_names: list[str],
    factory: str = "",
) -> str:
    """Read current ADF trigger states without requiring an expected state.

    Use this for questions such as "are these triggers enabled or disabled?"
    where the user has not supplied a deployment expectation. Missing triggers
    are reported individually and do not suppress the rest of the batch. A name
    with '*' is a pattern: '*SURVEYCO*' reads every trigger whose name contains
    SURVEYCO; '*' alone reads every trigger. Each row names the pipeline(s) its
    trigger starts.
    """
    names = list(
        dict.fromkeys(
            name.strip()
            for name in (trigger_names or [])
            if name and name.strip()
        )
    )
    if not names:
        return "[adf-agent] Please provide at least one trigger name to inspect."
    try:
        targets = _trigger_targets(factory)
    except _InputError as exc:
        return str(exc)
    lookup, notes = await _trigger_lookup(names, targets)

    rows: list[tuple[str, str, str, str, str]] = []
    for trigger_name in names:
        if isinstance(lookup[trigger_name], str):
            missing = lookup[trigger_name]
            rows.append((trigger_name, "—", missing, missing.split(":")[0], "—"))
            continue
        for target, resource, _ in lookup[trigger_name]:
            actual = _trigger_runtime_state(resource)
            if actual == "Started":
                business = "Enabled"
            elif actual in {"Stopped", "Disabled"}:
                business = "Disabled"
            else:
                business = "Unknown"
            rows.append(
                (resource.name, _factory_name(target[0]), actual, business,
                 _trigger_pipelines(resource))
            )

    found = sum(1 for row in rows if row[1] != "—")
    lines = [
        f"[adf-agent] Current trigger states ({_trigger_scope(targets)}) - "
        f"{found}/{len(rows)} found",
        "  Trigger | Factory | ADF State | Business State | Starts pipeline(s)",
        *[f"  {' | '.join(row)}" for row in rows],
        *notes,
    ]
    return "\n".join(lines)


@tool
async def validate_trigger_states(
    trigger_names: list[str],
    expected_state: str,
    factory: str = "",
) -> str:
    """Validate that ADF triggers are in an expected state (read-only).

    For each trigger, reads its ADF runtime state and checks it against the
    expected business state. This is validation ONLY — it never starts, stops or
    otherwise changes a trigger.

    Args:
        trigger_names:  The trigger names to check, e.g.
                        ["TR_CUSTOMER_LOAD", "TR_FINANCE_LOAD"].
        expected_state: "enabled" or "disabled" (deployment intent). ADF maps
                        enabled -> Started; disabled -> Stopped or Disabled.
        factory:        Optional factory alias. Leave empty to search every factory.

    Returns a Trigger | Factory | Expected State | Actual State | Result table. A
    missing trigger is reported on its own row without failing the others.
    """
    names = [n.strip() for n in (trigger_names or []) if n and n.strip()]
    if not names:
        return "[adf-agent] Please provide at least one trigger name to validate."
    expected = _normalize_expected_state(expected_state)
    if expected is None:
        return (
            f"[adf-agent] Unknown expected_state '{expected_state}'. Use 'enabled' (ADF "
            "Started) or 'disabled' (ADF Stopped/Disabled)."
        )
    try:
        targets = _trigger_targets(factory)
    except _InputError as exc:
        return str(exc)
    lookup, notes = await _trigger_lookup(names, targets)

    rows: list[tuple[str, str, str, str, str]] = []
    for trig in names:
        if isinstance(lookup[trig], str):
            missing = lookup[trig]
            result = "FAIL" if missing == "NOT FOUND" else missing.split(":")[0]
            rows.append((trig, "—", expected, missing, result))
            continue
        for target, resource, _ in lookup[trig]:
            actual = _trigger_runtime_state(resource)
            rows.append(
                (resource.name, _factory_name(target[0]), expected, actual,
                 _trigger_result(expected, actual))
            )

    passed = sum(1 for *_, res in rows if res == "PASS")
    header = (
        f"[adf-agent] Trigger deployment validation ({_trigger_scope(targets)}) — expected "
        f"'{expected}': {passed}/{len(rows)} PASS"
    )
    body = ["  Trigger | Factory | Expected State | Actual State | Result"]
    body += [f"  {' | '.join(row)}" for row in rows]
    return header + "\n" + "\n".join(body + notes)


@tool
async def manage_trigger_states(
    trigger_names: list[str],
    action: str,
    execute: bool = False,
    factory: str = "",
    state: Annotated[dict | None, InjectedState] = None,
) -> str:
    """Idempotently enable or disable ADF triggers, then verify each result.

    ``execute=False`` returns a dry-run plan. A real mutation requires an explicit
    ``execute=True`` plus both ADF write gates. Every trigger is processed and
    verified independently, so one missing or failed trigger does not hide the
    outcome of the others. Only a trigger the request itself names is changed:
    one taken from a trigger listing is reported, not changed.
    """
    # ``state`` is injected by LangGraph (not a model argument): the request the
    # names are checked against (_request_text).
    request = _request_text(state)
    names = list(
        dict.fromkeys(
            name.strip()
            for name in (trigger_names or [])
            if name and name.strip()
        )
    )
    if not names:
        return "[adf-agent] Please provide at least one trigger name to manage."
    desired = _normalize_expected_state(action)
    if desired is None:
        return (
            f"[adf-agent] Unknown trigger action '{action}'. Use 'enable' or 'disable'."
        )
    try:
        targets = _trigger_targets(factory)
    except _InputError as exc:
        return str(exc)
    if execute and len(targets) == 1:
        denied = _write_guard(targets[0][0])
        if denied:
            return denied
    lookup, notes = await _trigger_lookup(names, targets)
    target_adf_state = "Started" if desired == "enabled" else "Stopped"
    rows: list[tuple[str, str, str, str, str]] = []
    # Found factories, with whether this assistant may change them ('' = yes).
    refused: dict[str, str | None] = {}
    changed: dict[str, tuple[str, str, str, str]] = {}
    attempted = False

    for requested in names:
        if isinstance(lookup[requested], str):
            missing = lookup[requested]
            if missing == "NOT FOUND":
                rows.append((requested, "—", "NOT FOUND", "NOT FOUND", "NOT EXECUTED"))
            elif missing.startswith("ERROR"):
                rows.append((requested, "—", "ERROR", "ERROR", missing))
            else:
                rows.append((requested, "—", "—", "—", f"NOT EXECUTED — {missing}"))
            continue
        for target, resource, how in lookup[requested]:
            alias, sub, rg, factory_name = target
            where = _factory_name(alias)
            # The published name: the one requested may differ in case or separators.
            trigger_name = resource.name

            previous = _trigger_runtime_state(resource)
            if previous in _PASS_STATES[desired]:
                rows.append((trigger_name, where, previous, previous, "NO ACTION REQUIRED"))
                continue
            if execute and alias not in refused:
                refused[alias] = _write_guard(alias)
            if execute and refused[alias]:
                # Ahead of the confirmation below, which would only lead to this (QA-18).
                rows.append(
                    (trigger_name, where, "—", "—",
                     "NOT EXECUTED — that change can't be made from this assistant")
                )
                continue
            if how in _LOOSE_TRIGGER_MATCHES:
                asked = (
                    f"'{requested}' is a name pattern; '{trigger_name}'"
                    if how == "pattern"
                    else f"no trigger is named exactly '{requested}'; the closest is "
                    f"'{trigger_name}', which"
                )
                result = (
                    f"NOT EXECUTED — {asked} is changed only once it is confirmed by that "
                    "exact name"
                )
                rows.append((trigger_name, where, previous, previous, result))
                continue
            if execute and not _names_trigger(request, requested, trigger_name):
                # A name read off a trigger list is the agent's guess: given a bare
                # 'disable the triggers', adf-agent listed every trigger and passed
                # them all back to be disabled.
                result = (
                    f"NOT EXECUTED — the request does not name '{trigger_name}', which is "
                    "changed only once it is confirmed by that exact name"
                )
                rows.append((trigger_name, where, previous, previous, result))
                continue
            if not execute:
                rows.append((trigger_name, where, previous, target_adf_state, "WOULD CHANGE"))
                continue

            attempted = True
            client = await _client(sub)
            try:
                if desired == "enabled":
                    poller = await client.triggers.begin_start(rg, factory_name, trigger_name)
                else:
                    poller = await client.triggers.begin_stop(rg, factory_name, trigger_name)
                await poller.result()
                verified = await client.triggers.get(rg, factory_name, trigger_name)
                current = _trigger_runtime_state(verified)
                result = "SUCCESS" if current in _PASS_STATES[desired] else "VERIFY FAILED"
                rows.append((trigger_name, where, previous, current, result))
                if result == "SUCCESS":
                    changed[alias] = target
            except Exception as exc:  # noqa: BLE001 - one trigger must not abort the batch
                try:
                    verified = await client.triggers.get(rg, factory_name, trigger_name)
                    current = _trigger_runtime_state(verified)
                except Exception:  # noqa: BLE001 - verification itself failed
                    current = "UNKNOWN"
                rows.append(
                    (trigger_name, where, previous, current, f"ERROR: {_change_error(exc)}")
                )

    successes = sum(
        1
        for *_, result in rows
        if result in {"SUCCESS", "NO ACTION REQUIRED"}
    )
    # "EXECUTED" over rows that were all left alone read as a change made.
    mode = "EXECUTED" if attempted else "NO CHANGE MADE" if execute else "DRY RUN"
    lines = [
        f"[adf-agent] Trigger management {mode} ({_trigger_scope(targets)}) - requested "
        f"'{desired}'; {successes}/{len(rows)} already-correct or successful",
        "  Trigger | Factory | Previous State | Current/Planned State | Result",
        *[f"  {' | '.join(row)}" for row in rows],
        *notes,
    ]
    for target in changed.values():
        if note := await _git_mode_note(*target):
            lines.append(note)
    return "\n".join(lines)


_RERUN_MODES = {
    "from_failure": True,
    "from-failure": True,
    "failed_activities": True,
    "full": False,
    "all": False,
}


@tool
async def rerun_failed_pipeline(
    failed_run_id: str,
    mode: str = "from_failure",
    execute: bool = False,
    factory: str = "",
) -> str:
    """Safely create a recovery run from one exact failed pipeline run.

    The tool requires a failed run ID (not only a pipeline name), reuses that
    run's parameter set, blocks duplicate active/successful runs with the same
    pipeline and exact parameters, and defaults to dry-run. Real execution also
    requires the configured ADF write gates.
    """
    failed_run_id = (failed_run_id or "").strip()
    if not failed_run_id:
        return _RUN_ID_HELP
    normalized_mode = (mode or "from_failure").strip().lower()
    if normalized_mode not in _RERUN_MODES:
        return (
            f"[adf-agent] Unknown rerun mode '{mode}'. Use 'from_failure' or 'full'."
        )
    start_from_failure = _RERUN_MODES[normalized_mode]
    try:
        alias, sub, rg, factory_name = _resolve_factory(factory)
    except _InputError as exc:
        return str(exc)
    if execute:
        denied = _write_guard(alias)
        if denied:
            return denied
    client = await _client(sub)

    try:
        failed = await client.pipeline_runs.get(rg, factory_name, failed_run_id)
    except Exception as exc:
        # Unlinked for the same reason as in validate_pipeline_recovery: this
        # tool takes the factory it was given (the default, when none), so a
        # failed fetch usually means the run lives in ANOTHER factory, and a
        # link built here would open a page that cannot contain it.
        return (
            f"[adf-agent] ERROR fetching run '{failed_run_id}' in factory "
            f"{_factory_label(alias)}: {_truncate(exc)}"
        )
    # The fetch succeeded, so the run is in THIS factory: everything below links.
    # This tool's refusals are the ones users argue with ("it IS failed, rerun
    # it"), and the link is what settles the argument in one click.
    if failed.status != "Failed":
        return (
            f"[adf-agent] RERUN NOT STARTED: run '{failed_run_id}' is "
            f"{failed.status}, not Failed. {_run_link(sub, rg, factory_name, failed_run_id)}"
        )
    pipeline_name = (failed.pipeline_name or "").strip()
    failed_start = getattr(failed, "run_start", None)
    if not pipeline_name or failed_start is None:
        return (
            f"[adf-agent] RERUN NOT STARTED: failed run '{failed_run_id}' is missing "
            "its pipeline name or start timestamp, so it cannot be validated safely. "
            f"{_run_link(sub, rg, factory_name, failed_run_id)}"
        )
    parameters = _normalized_parameters(failed)

    now = datetime.now(timezone.utc)
    try:
        later_runs, complete = await _query_all_runs(
            client,
            rg,
            factory_name,
            _runs_params(pipeline_name, failed_start, now),
        )
    except Exception as exc:
        return f"[adf-agent] ERROR checking duplicate runs: {_truncate(exc)}"
    duplicate = next(
        (
            run
            for run in _sort_by_start(later_runs)
            if run.run_id != failed_run_id
            and getattr(run, "run_start", None) is not None
            and run.run_start > failed_start
            and _exact_parameter_match(_normalized_parameters(run), parameters)
            and run.status in (_ACTIVE_STATUSES | {"Succeeded"})
        ),
        None,
    )
    if duplicate is not None:
        # The blocking run is linked, not the failed one: the reader's question
        # here is "what is this other run and is it really the same work?", and
        # that is answered by opening IT.
        return (
            f"[adf-agent] RERUN BLOCKED: pipeline '{pipeline_name}' already has a later "
            f"{duplicate.status} run with the exact same parameters "
            f"(runId={duplicate.run_id}). "
            f"{_run_link(sub, rg, factory_name, duplicate.run_id)}"
        )
    if not complete:
        return (
            "[adf-agent] RERUN NOT STARTED: duplicate-run history could not be fully "
            "paged, so safe duplicate protection could not be completed."
        )

    mode_text = "restart from failed activities" if start_from_failure else "rerun full pipeline"
    preview = [
        f"[adf-agent] Pipeline rerun {'EXECUTION' if execute else 'DRY RUN'} "
        f"(factory {_factory_label(alias)})",
        f"  Pipeline Name : {pipeline_name}",
        f"  Failed Run ID : {failed_run_id} {_run_link(sub, rg, factory_name, failed_run_id)}",
        f"  Parameters    : {_truncate(parameters) if parameters else '(none)'}",
        f"  Mode          : {mode_text}",
    ]
    if not execute:
        preview.append(
            "  Result        : NOT EXECUTED - call again with execute=true after explicit "
            "user authorization."
        )
        return "\n".join(preview)

    # ADF reuses the referenced run's parameters when reference_pipeline_run_id
    # is supplied; the API ignores a separate parameters payload in that case.
    kwargs = {
        "reference_pipeline_run_id": failed_run_id,
        "is_recovery": True,
        "start_from_failure": start_from_failure,
    }
    try:
        response = await client.pipelines.create_run(
            rg, factory_name, pipeline_name, **kwargs
        )
    except Exception as exc:
        return "\n".join(preview + [f"  Result        : ERROR - {_change_error(exc)}"])
    new_run_id = getattr(response, "run_id", None)
    if not new_run_id:
        # No run link is possible — ADF may well have STARTED a run and merely
        # failed to return its id, and a link needs an id. This is the one
        # branch where Monitor is genuinely the right answer AND its 24-hour
        # window is no handicap: the run, if it exists, was created seconds ago.
        return "\n".join(
            preview
            + ["  Result        : ERROR - ADF returned no new run ID."]
            + _monitor_footer(sub, rg, factory_name, pipeline_name=pipeline_name)
        )
    try:
        created = await client.pipeline_runs.get(rg, factory_name, new_run_id)
        created_status = getattr(created, "status", "UNKNOWN")
    except Exception:
        created_status = "SUBMITTED (status not yet readable)"
    return "\n".join(
        preview
        + [
            f"  New Run ID    : {new_run_id} {_run_link(sub, rg, factory_name, new_run_id)}",
            f"  Initial Status: {created_status}",
            "  Result        : SUBMITTED",
            "  Follow-up     : validate recovery after the new run completes; the strict "
            "recovery rule still compares pipeline, invoker/trigger, and exact parameters.",
        ]
    )


# --- ServiceNow incident ↔ Data Factory correlation ---------------------------
# The hybrid use case: an incident says a pipeline failed and carries the moment
# it was raised, and an engineer's first ten minutes go into finding the run
# behind it BY HAND — read the ticket, pick out the name, open ADF, guess which
# factory, scroll the run list to the right hour. This does that in one call.
# Two rules are what make the result safe to hand to a reader:
#   * every pipeline name is checked against the factory's REAL pipeline list
#     before a single run is fetched. A name lifted out of prose is a CLAIM, and
#     one the factory does not have is reported as exactly that — never quietly
#     dropped, and never rendered as though the pipeline existed;
#   * runs are ranked by how close their FAILURE sits to the moment the ticket
#     was opened, and every row spells out that gap AND its direction, so the
#     reader judges the link instead of inheriting one the tool asserted.

# The incident use case searches 30 minutes either side of the moment the ticket
# was opened. The old 24h-before / 4h-after default pulled a day of unrelated
# failures into the answer; a wider window is for when the user asks for one.
_INCIDENT_WINDOW_MINUTES = 30
_INCIDENT_MAX_SPAN_MINUTES = 24 * 60 * _ADF_HISTORY_DAYS  # nothing older is in ADF anyway
_INCIDENT_MAX_ROWS = 8  # failed-run rows listed; the count is still exact
_INCIDENT_MAX_CARDS = 3  # full activity-level cards, closest failures first
_INCIDENT_MAX_TEXT = 20_000  # guard against a pasted attachment dump

# A pipeline run id as ADF spells it. A GUID pasted into a ticket is the
# strongest correlation signal there is — an exact run, not a time guess.
_GUID_RE = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.IGNORECASE)

# ...but a ticket's GUIDs are mostly NOT runs. An auto-raised alert ticket
# carries three in its template alone — 'Subscription ID:', a 'Resource Group:'
# holding a GUID, and the tenant in its portal link — and each was looked up as
# a run: three NOT FOUND paragraphs on every such ticket, and the
# _INCIDENT_MAX_CARDS lookups spent before a run id pasted further down (the
# work notes) was reached. So each GUID is read with the label just before it.
# A deny-list, not "skip unless labelled a run": an unlabelled GUID is still
# looked up, because a real run id skipped costs more than a stray NOT FOUND.
#
# What may sit between a label and its GUID: 'Run ID: x', '"runId": "x"',
# '| Tenant | x', '/subscriptions/x', 'Subscription ID – x'.
_LABEL_GAP = r"""[\s:=*`'"(\[{|>/#–—-]*"""
# Labels whose GUID is never a pipeline run. 'Triggered By' names the parent's
# activity run or a trigger run, and '#@' is the tenant in a portal link.
_NOT_RUN_WORDS = (
    r"(?:subscription|tenant|directory|resource[\s_-]*group|workspace|client|object"
    r"|app(?:lication)?|principal|correlation|operation|request|tracking"
    r"|alert(?:[\s_-]*rule)?|activity(?:[\s_-]*run)?|trigger(?:[\s_-]*run)?)"
    r"s?(?:[\s_-]*(?:id|guid|name)s?)?"
    r"|triggered[\s_-]*by"
)
# 'run x', 'Run ID: x', 'pipelineRunId=x', and '/pipelineruns/x' in an ADF link.
_RUN_WORDS = r"(?:pipeline[\s_-]*)?runs?(?:[\s_-]*ids?)?"
_NOT_RUN_LABEL_RE = re.compile(
    r"(?:(?<![a-z0-9])(?:" + _NOT_RUN_WORDS + r")" + _LABEL_GAP + r"|#@)\Z",
    re.IGNORECASE,
)
_RUN_LABEL_RE = re.compile(r"(?<![a-z0-9])" + _RUN_WORDS + _LABEL_GAP + r"\Z", re.IGNORECASE)
# A qualified label — 'Subscription ID (prod): x', 'Tenant for QA: x',
# '| Run ID (retry) | x' — puts words between the label and its GUID, so the
# two checks above see none. When the GUID is a field's whole value, its key
# is read instead: up to 40 characters from the line start or the last
# separator to the ':', '=' or '|' just ahead of the GUID. Longer is prose.
_FIELD_KEY_RE = re.compile(r"""(?:\A|[\n|;,:=])([^\n|;,:=]{1,40})[:=|][\s*`'"]*\Z""")
# Any label word in that key. A run word outranks the others ('Subscription
# ID (used by run)' is looked up): a stray NOT FOUND is the cheaper mistake.
_KEY_LABEL_RE = re.compile(
    r"(?<![a-z0-9])(?:(?P<other>" + _NOT_RUN_WORDS + r")|(?P<run>" + _RUN_WORDS + r"))(?![a-z])",
    re.IGNORECASE,
)


def _ticket_run_ids(text: str) -> list[str]:
    """The GUIDs in a ticket that may be pipeline runs, run-labelled ones first.

    Run-labelled first so the _INCIDENT_MAX_CARDS lookups go to them before any
    unlabelled GUID. Lower-cased, as ADF spells run ids: one id pasted in two
    cases is one lookup, and still matches a run the window search ranked.
    """
    # The deployment's own subscriptions are never runs, whatever the label;
    # a pasted agent answer carries one in every ADF link it quotes.
    own = {
        str(entry.get("subscription_id", "")).strip().lower()
        for entry in settings.adf_factory_mapping.values()
    }
    # GUID -> 2 run-labelled, 1 labelled as something else, 0 unlabelled. The
    # strongest label any copy of a GUID carries wins.
    kinds: dict[str, int] = {}
    for match in _GUID_RE.finditer(text):
        guid = match.group().lower()
        before = text[max(0, match.start() - 80) : match.start()]
        if _NOT_RUN_LABEL_RE.search(before):
            kind = 1  # checked first: 'Activity Run ID' is not a pipeline run
        elif _RUN_LABEL_RE.search(before):
            kind = 2
        else:
            key = _FIELD_KEY_RE.search(before)
            words = {m.lastgroup for m in _KEY_LABEL_RE.finditer(key.group(1))} if key else set()
            kind = 2 if "run" in words else 1 if "other" in words else 0
        kinds[guid] = max(kinds.get(guid, 0), kind)
    runs = [guid for guid, kind in kinds.items() if kind == 2 and guid not in own]
    bare = [guid for guid, kind in kinds.items() if kind == 0 and guid not in own]
    return runs + bare


# A token in the ticket that CLAIMS to be a pipeline. Deliberately narrow — the
# 'pl_' naming convention only — because this feeds the "named but not in any
# factory" line, and a looser pattern turns ordinary prose ('the pipeline_name
# field') into a phantom pipeline. Hyphens are allowed INSIDE the name because
# real tickets spell pipelines both ways ('pl_UC2_TriggerMismatch' and
# 'PL-EX-04-SAMPLE-LEDGER-DAILY-INGEST'), and clipping the second form at
# its first hyphen would report a pipeline nobody named. Names NOT matching the
# pattern are still found when they are real: those are matched against the
# factory's own list instead.
_CLAIMED_PIPELINE_RE = re.compile(r"\bpl[_-][A-Za-z0-9][A-Za-z0-9_-]*\b", re.IGNORECASE)


# ' UTC' / '(GMT)' after a ticket time: what a person or the model adds to the
# value ServiceNow returned. Without it removed the time could not be read.
_UTC_WORD_RE = re.compile(r"\s*\(?(?:utc|gmt)\)?$", re.IGNORECASE)


def _parse_moment(value: str, label: str) -> datetime:
    """Parse a ticket timestamp: 'YYYY-MM-DD HH:MM:SS', ISO-8601, or a bare date.

    ServiceNow hands back ``opened_at`` as "2026-09-12 14:03:22" in UTC, which
    ``fromisoformat`` reads directly; a trailing 'Z' is normalized first because
    ADF and the knowledge base both spell UTC that way. A value with no zone is
    taken as UTC — that is what ServiceNow stores, and assuming local time would
    silently shift the whole correlation window by hours.
    """
    raw = _UTC_WORD_RE.sub("", (value or "").strip())
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        return _as_utc(datetime.fromisoformat(raw))
    except ValueError as exc:
        raise _InputError(
            f"[adf-agent] Could not read {label} '{value}'. Pass the ticket's "
            "opened/created timestamp in UTC as 'YYYY-MM-DD HH:MM:SS', e.g. "
            f"{label}='2026-09-12 14:03:22'."
        ) from exc


def _incident_span(minutes_before, minutes_after) -> tuple[int, int]:
    """Clamp the caller's correlation window, in minutes, to something ADF can answer."""

    def _minutes(value, floor: int) -> int:
        try:
            minutes = int(value)
        except (TypeError, ValueError):
            return _INCIDENT_WINDOW_MINUTES
        return max(floor, min(minutes, _INCIDENT_MAX_SPAN_MINUTES))

    return _minutes(minutes_before, 1), _minutes(minutes_after, 0)


def _span_text(minutes: int) -> str:
    """A window side as a reader says it: '30 min', '2h', '1h 30 min'."""
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest} min"
    return f"{hours}h {rest} min" if rest else f"{hours}h"


def _mentions(text: str, name: str, squashed: str | None = None) -> bool:
    """True when ``name`` appears in ``text`` as a whole token, any casing.

    Token boundaries are checked against ``[A-Za-z0-9_-]`` rather than ``\\b`` so
    a shorter pipeline name cannot match inside a longer one: 'pl_UC2_Trigger'
    must NOT be reported as mentioned by a ticket that says
    'pl_UC2_TriggerMismatch', and 'PL-EX-04' must not match inside
    'PL-EX-04-SAMPLE-LEDGER'.

    '-' and '_' are interchangeable, and optional, inside the name: tickets are
    typed by people, and 'pl-acme-rate-feed-…' must still find the pipeline
    'pl-acme_rate_feed-…'. ``squashed`` is ``_squash(text)``, passed when one
    ticket is checked against thousands of names, so the patterns only run for
    names whose squashed form is in the ticket at all.
    """
    key = _squash(name)
    if not key or key not in (_squash(text) if squashed is None else squashed):
        return False
    exact = rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])"
    if re.search(exact, text, re.IGNORECASE):
        return True
    loose = "[_-]?".join(re.escape(c) for c in key)
    pattern = rf"(?<![A-Za-z0-9])(?<![A-Za-z0-9][_-]){loose}(?![A-Za-z0-9]|[_-][A-Za-z0-9])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _failure_moment(run):
    """When a run's failure actually landed: its end, or its start if it never ended."""
    return getattr(run, "run_end", None) or getattr(run, "run_start", None)


def _gap_text(moment, anchor: datetime) -> str:
    """The gap between a run and the ticket, WITH its direction.

    Direction is the whole point: a run that ended twelve minutes BEFORE the
    ticket is a candidate cause, while one that started an hour AFTER it cannot
    be — and a bare "12m" reads the same either way.
    """
    if moment is None:
        return "an unknown distance from the ticket (ADF reported no timestamp)"
    # Whole seconds on both sides, as _fmt_ts prints them: a gap rounded from
    # the exact times can sit a second off the two times printed beside it.
    seconds = (
        _as_utc(moment).replace(microsecond=0) - anchor.replace(microsecond=0)
    ).total_seconds()
    if abs(seconds) < 1:
        return "at the moment the ticket was opened"
    side = "BEFORE" if seconds < 0 else "AFTER"
    return f"{_fmt_duration(abs(seconds) * 1000)} {side} the ticket was opened"


def _by_proximity(pairs: list, anchor: datetime) -> list:
    """``(alias, run)`` pairs ordered by how close each failure is to ``anchor``.

    Distinct from ``_sort_by_start``: this ranks by DISTANCE from a moment, in
    either direction, which is the question an incident asks ("what failed
    around then?") rather than "what happened most recently".
    """
    dated = [p for p in pairs if _failure_moment(p[1]) is not None]
    undated = [p for p in pairs if _failure_moment(p[1]) is None]
    dated.sort(key=lambda p: abs((_as_utc(_failure_moment(p[1])) - anchor).total_seconds()))
    return dated + undated


@tool
async def correlate_incident_with_pipeline_runs(
    incident_text: str = "",
    opened_at: str = "",
    incident_number: str = "",
    pipeline_names: str = "",
    minutes_before: int = _INCIDENT_WINDOW_MINUTES,
    minutes_after: int = _INCIDENT_WINDOW_MINUTES,
    factory: str = "",
) -> str:
    """Find the Data Factory runs behind a ServiceNow incident, ranked by time.

    The ticket→pipeline investigation in one call. Given an incident's TEXT and
    the moment it was OPENED, this (1) matches every pipeline the ticket mentions
    against the factories' real pipeline lists, (2) lists the FAILED runs of
    those pipelines within 30 minutes either side of the ticket's creation
    time — closest failure first, with the gap and its direction spelled out —
    and (3) returns full activity-level detail for the closest ones, so the
    likely root cause is in the first answer instead of three tool calls later.
    Any run GUID pasted into the ticket is looked up directly as well; one the
    ticket labels as something else (subscription, tenant, resource group,
    alert or correlation id) is skipped. When the ticket names no pipeline this
    deployment has, it falls back to every failed run in the window.

    Args:
        incident_text:   The ticket's text — short description, description and
                         work notes, pasted together. Pipeline names and run
                         GUIDs are read out of it, so pass it VERBATIM; a
                         summary drops exactly the names this needs.
        opened_at:       When the ticket was opened/created, UTC, as
                         "YYYY-MM-DD HH:MM:SS" (ISO-8601 also accepted). Every
                         run is ranked against this moment — take it from the
                         ticket, never estimate it.
        incident_number: Optional ticket number (e.g. "INC0002278"), echoed back
                         so the answer names what was correlated. A ticket looked
                         up in this conversation is then read as ServiceNow
                         returned it: its saved text and opened time replace the
                         two arguments above.
        pipeline_names:  Optional comma-separated pipeline names, for when the
                         caller already knows which ones the ticket means. They
                         are validated against the factory exactly like names
                         found in the text.
        minutes_before:  How far BEFORE the ticket's opened time to look, in
                         minutes (default 30). Change it only when the user
                         asks for a different window.
        minutes_after:   How far AFTER it to look, in minutes (default 30).
        factory:         Optional factory alias. Leave EMPTY to search every
                         configured factory — a ticket rarely says which one.
    """
    incident_number = (incident_number or "").strip()
    # A ticket this conversation looked up is in its shared context as ServiceNow
    # returned it. Its text and opened time win over the ones passed in: those
    # were copied on by a model, which has been seen to invent an opened time
    # when the ServiceNow answer it relayed did not show one.
    saved = None
    if incident_number:
        from v1.core.middlewares.shared_context import saved_ticket  # here: no import cycle

        saved = await saved_ticket(incident_number)
    if saved is not None:
        incident_text = saved.text or incident_text
        opened_at = saved.opened_at or opened_at
    raw_text = incident_text or ""
    text = raw_text[:_INCIDENT_MAX_TEXT]
    explicit = [
        n for n in map(_clean_name, (pipeline_names or "").replace(";", ",").split(",")) if n
    ]
    if not text and not explicit:
        return (
            "[adf-agent] Nothing to correlate: pass the incident's text as incident_text "
            "(short description, description and work notes), or the pipeline name(s) it "
            "names as pipeline_names."
        )

    anchor = None
    if (opened_at or "").strip():
        try:
            anchor = _parse_moment(opened_at, "opened_at")
        except _InputError as exc:
            return str(exc)
    ticket_run_ids = _ticket_run_ids(text)
    if anchor is None and not ticket_run_ids:
        return (
            "[adf-agent] Missing the ticket's opened/created timestamp. Pass it as "
            "opened_at (e.g. opened_at='2026-09-12 14:03:22', UTC) — without it there is "
            "no moment to rank runs against, and this ticket's text carries no run id to "
            "fall back on. Read it off the incident rather than estimating one."
        )

    try:
        targets = _resolve_factory_targets(factory, all_when_empty=True)
    except _InputError as exc:
        return str(exc)
    before_m, after_m = _incident_span(minutes_before, minutes_after)
    by_alias = {alias: (sub, rg, name) for alias, sub, rg, name in targets}

    # --- Step 1: which of the ticket's names are REAL pipelines, and where ----
    wanted = {_squash(n) for n in explicit}
    squashed = _squash(text)
    claimed = list(dict.fromkeys(_CLAIMED_PIPELINE_RE.findall(text) + explicit))

    def _step1(inventories: dict, unlisted: dict) -> tuple[dict, list, list]:
        known: dict[str, list[str]] = {}
        problems: list[str] = []
        real_squashed: set[str] = set()
        for alias, *_ in targets:
            if alias in unlisted:
                problems.append(
                    f"    - could not list pipelines in factory {_factory_label(alias)}: "
                    f"{unlisted[alias]} — nothing was correlated there."
                )
                continue
            names = [p.name for p in inventories[alias]]
            real_squashed.update(map(_squash, names))
            known[alias] = sorted(
                n for n in names if _squash(n) in wanted or _mentions(text, n, squashed)
            )
        return known, problems, [c for c in claimed if _squash(c) not in real_squashed]

    inventories, unlisted = await _inventories(targets)
    known, problems, absent = _step1(inventories, unlisted)
    # "Not in Data Factory" is a negative answer: never from an old list.
    if absent and (reread := await _reread_stale(targets, inventories, unlisted)):
        known, problems, absent = _step1(*reread)
    # "Not in Data Factory" is only known when every factory's list was read.
    searched = "any searched factory" if len(known) == len(targets) else (
        "the factories that could be read"
    )
    matched = [(alias, n) for alias, names in sorted(known.items()) for n in names]
    sweep = not matched

    # --- Step 2: failed runs in the window around the ticket ------------------
    after = before = None
    hits: list[tuple[str, object]] = []
    truncated = False
    if anchor is not None:
        after = anchor - timedelta(minutes=before_m)
        before = anchor + timedelta(minutes=after_m)
        # A factory-wide sweep only when the ticket named nothing real
        # ANYWHERE; otherwise a factory that matched no name stays quiet
        # instead of burying the match in unrelated failures. A factory whose
        # pipeline list failed above is not queried at all.
        queries = [
            (alias, sub, rg, name, pipe)
            for alias, sub, rg, name in targets
            if alias in known
            for pipe in known[alias] or ([""] if sweep else [])
        ]
        gate = asyncio.Semaphore(_ADF_CONCURRENCY)

        async def _failed_runs(sub: str, rg: str, name: str, pipe: str) -> tuple:
            async with gate:
                try:
                    client = await _client(sub)
                    params = _runs_params(pipe, after, before, "Failed")
                    return await _query_all_runs(client, rg, name, params), None
                except Exception as exc:  # noqa: BLE001 - surfaced to the model as text
                    return None, exc

        # Every query starts at once, with the gate bounding how many are in
        # flight. The answers are read back in the order the queries used to run
        # in, so the hits and the problem lines come out as before.
        outcomes = await asyncio.gather(*(_failed_runs(*q[1:]) for q in queries))
        for (alias, *_, pipe), (result, exc) in zip(queries, outcomes):
            if exc is not None:
                scope = f" for '{pipe}'" if pipe else ""
                problems.append(
                    f"    - could not query runs in factory {_factory_label(alias)}"
                    f"{scope}: {_truncate(exc)}"
                )
                continue
            runs, complete = result
            truncated = truncated or not complete
            hits.extend((alias, r) for r in runs if r.status == "Failed")

    ranked: list[tuple[str, object]] = []
    seen_ids: set = set()
    if anchor is not None:
        for pair in _by_proximity(hits, anchor):
            run_id = getattr(pair[1], "run_id", None)
            if run_id in seen_ids:  # two aliases can point at one ADF resource
                continue
            seen_ids.add(run_id)
            ranked.append(pair)

    # A window reaching back past ADF's run history comes back empty because the
    # runs are gone, not because nothing failed — a different answer, and
    # widening the window cannot change it.
    history_start = datetime.now(timezone.utc) - timedelta(days=_ADF_HISTORY_DAYS)
    expired = anchor is not None and after < history_start

    # --- Step 3: render -------------------------------------------------------
    label = f"Incident {incident_number}" if incident_number else "Incident"
    out = [f"[adf-agent] {label} ↔ Data Factory correlation"]
    if saved is not None:
        out.append(f"  ticket        : as ServiceNow returned it ({saved.path})")
    if anchor is not None:
        out.append(f"  ticket opened : {_fmt_ts(anchor)}")
        out.append(
            f"  search window : {_fmt_ts(after)} → {_fmt_ts(before)} "
            f"({_span_text(before_m)} before / {_span_text(after_m)} after the ticket)"
        )
    if expired:
        out.append(
            f"  run history   : this window reaches back past ADF's ~{_ADF_HISTORY_DAYS}-day "
            f"run history (it keeps runs from about {_fmt_ts(history_start)} on), so runs "
            "from before then may no longer be held, failed or not — a run missing from "
            "there proves nothing."
        )
    # Labelled as SEARCHED: under a bare 'factories' the line read as a detail
    # and was dropped, leaving 'not found' with no scope.
    out.append("  factories searched: " + ", ".join(_factory_label(a) for a, *_ in targets))
    if len(raw_text) > _INCIDENT_MAX_TEXT:
        # This clip moves the tool's INPUTS, not just its output: run ids and
        # pipeline names live in work notes appended at the END of a long ticket,
        # so a silent clip turns "named in the ticket" into NONE and diverts the
        # whole correlation onto the factory-wide sweep — a different answer, with
        # nothing anywhere saying the ticket was only partly read.
        out.append(
            f"  ticket text   : CLIPPED at {_INCIDENT_MAX_TEXT:,} of {len(raw_text):,} "
            "characters — pipeline names and run ids past that point were NOT read, so "
            "this correlation may be missing both. Pass the tail as incident_text, or the "
            "names directly as pipeline_names."
        )

    if matched:
        out.append("  pipelines named in the ticket AND present in Data Factory:")
        out.extend(f"    - {n} — factory {_factory_label(a)}" for a, n in matched)
    else:
        out.append(
            "  pipelines named in the ticket AND present in Data Factory: NONE — no "
            f"pipeline whose name appears in this ticket is in {searched}."
        )
    if absent:
        out.append(
            f"  named in the ticket but NOT in {searched} — NO runs were "
            "fetched for these, so no run in this answer is theirs:"
        )
        out.extend(f"    - {c}" for c in absent[:_INCIDENT_MAX_ROWS])
        if len(absent) > _INCIDENT_MAX_ROWS:
            # The heading's whole promise is completeness, so a clipped list is
            # worse than a short one: a name that WAS checked and found absent
            # becomes indistinguishable from a name the ticket never mentioned,
            # and no count elsewhere in this answer recovers the difference.
            out.append(
                f"    … and {len(absent) - _INCIDENT_MAX_ROWS} more name(s) in the ticket "
                "that no searched factory has — NO runs were fetched for them either, so no "
                "run in this answer is theirs."
            )

    if anchor is None:
        out.append(
            "  time correlation: SKIPPED — no opened_at was supplied, so only the run "
            "id(s) found in the ticket text were looked up."
        )
    elif not ranked and expired:
        out.append(
            "  failed runs   : NONE RETAINED. The window reaches past ADF's run history, so "
            "this cannot show whether a run failed then — it does not mean no run failed — "
            "and a wider window cannot change that: runs that old are gone."
        )
    elif not ranked:
        scope = (
            "the pipeline(s) listed above"
            if matched
            else "ANY pipeline in any configured factory (swept, because the ticket "
            "named none this deployment has)"
        )
        out.append(
            f"  failed runs   : NONE. No run of {scope} failed in that window, so the "
            "failure this ticket describes is not in the window searched. A wider window "
            "is searched only on request."
        )
    else:
        # Proximity is all this tool measures. The caveat rides the result itself,
        # so it reaches every answer built from these rows, not only the turns on
        # which the model happens to read the correlation skill.
        out.append(
            "  caveat        : closeness in time is a lead, not proof — a run is tied to "
            "this incident only if the ticket names it or its pipeline."
        )
        lead = f"  failed runs   : {len(ranked)} in the window, closest failure first"
        if sweep:
            lead += " (factory-wide sweep — the ticket named no pipeline this deployment has)"
        if truncated:
            lead += " (paging guard hit — this count is a lower bound)"
        out.append(lead + ":")
        for alias, run in ranked[:_INCIDENT_MAX_ROWS]:
            # Per-row factory, looked up from the row's OWN alias. These rows are
            # merged from every configured factory and re-sorted by proximity, so
            # consecutive rows routinely come from different subscriptions — the
            # module default is wrong here by construction.
            row_sub, row_rg, row_name = by_alias[alias]
            out.append(
                f"    - runId={run.run_id} | {run.pipeline_name} | {run.status} | failed "
                f"{_gap_text(_failure_moment(run), anchor)}"
            )
            # The link rides the continuation line, which already names the
            # factory: the id and the resource it belongs to stay together, and
            # the ranked first line stays short enough to scan down.
            out.append(
                f"        start={_fmt_ts(run.run_start)} | end={_fmt_ts(run.run_end)} | "
                f"{_fmt_duration(run.duration_in_ms)} | triggeredBy={_invoked_text(run)} | "
                f"factory {_factory_label(alias)} | "
                f"{_run_link(row_sub, row_rg, row_name, run.run_id)}"
            )
        if len(ranked) > _INCIDENT_MAX_ROWS:
            # Unlinked: these runs are counted, not named. A Monitor link cannot
            # reach them either (no search by run id, 24-hour window), and there
            # is no one factory to point at in a multi-factory correlation.
            out.append(
                f"    … and {len(ranked) - _INCIDENT_MAX_ROWS} more failed run(s) in the "
                "window, further from the ticket time."
            )

    carded = ranked[:_INCIDENT_MAX_CARDS]
    # Every card's activity query runs at once; the cards still print closest first.
    blocks = await asyncio.gather(
        *(_activity_block(*by_alias[alias], run, "    ") for alias, run in carded)
    )
    carded_ids = set()
    for (alias, run), block in zip(carded, blocks):
        sub, rg, name = by_alias[alias]
        carded_ids.add(getattr(run, "run_id", None))
        out.append("")
        # Linked again even though the same run appears in the ranked rows above:
        # a card is a page of activity detail, and by the time a reader is
        # reading one, the row it came from has scrolled away.
        out.append(
            f"  FULL DETAIL — run {run.run_id} ({run.pipeline_name}, factory "
            f"{_factory_label(alias)}, failed {_gap_text(_failure_moment(run), anchor)}) "
            f"{_run_link(sub, rg, name, run.run_id)}"
        )
        out.extend(_run_fields(run, "    "))
        out.extend(block)
    if len(ranked) > _INCIDENT_MAX_CARDS:
        # Says un-EXPANDED, never un-examined: these runs were fetched, ranked and
        # (up to the row cap) printed above. Without the line the asymmetry between
        # three cards and eight rows reads as the rest having no error detail.
        out.append("")
        out.append(
            f"  FULL DETAIL covers only the {_INCIDENT_MAX_CARDS} failure(s) closest to the "
            f"ticket. The other {len(ranked) - _INCIDENT_MAX_CARDS} failed run(s) were "
            "ranked but NOT expanded to activity level; the errors of any one of them are "
            "read by its run id on request."
        )

    for run_id in ticket_run_ids[:_INCIDENT_MAX_CARDS]:
        out.append("")
        if run_id in seen_ids:
            # "already listed above" was the entire message, which sent the
            # reader scrolling for the pipeline, the factory and now the link.
            # seen_ids is filled only from `ranked`, so the pair is always there.
            seen_alias, seen_run = next(
                pair for pair in ranked if getattr(pair[1], "run_id", None) == run_id
            )
            seen_sub, seen_rg, seen_name = by_alias[seen_alias]
            # Linked only if this run did NOT get a FULL DETAIL card. With a card
            # its link sits a handful of lines up, and the commonest correlation
            # of all — a ticket quoting one run id that also correlates — would
            # otherwise carry the same ~250-character URL three times: ranked row,
            # card header, and here. Past _INCIDENT_MAX_CARDS there IS no card,
            # so the only other copy is a ranked row far above and the link earns
            # its place again.
            here = (
                ""
                if run_id in carded_ids
                else f" {_run_link(seen_sub, seen_rg, seen_name, run_id)}"
            )
            out.append(
                f"  RUN ID IN THE TICKET — run {run_id} ({seen_run.pipeline_name}, factory "
                f"{_factory_label(seen_alias)}): correlated above.{here}"
            )
            continue
        asked: list[str] = []
        # Every factory is asked at once and the answers read in order, so the
        # lines below are the ones asking them one at a time gave.
        tasks = _fetch_everywhere(run_id, targets)
        try:
            for (alias, sub, rg, name), task in zip(targets, tasks):
                outcome = await task
                if outcome is None:
                    asked.append(_factory_label(alias))
                    continue  # not this factory's run; try the next one
                if isinstance(outcome, Exception):
                    # No link: this is a per-factory probe in a search that is still
                    # running, and the next factory may well hold the run. A link to
                    # the factory that just errored would name the wrong one.
                    problems.append(
                        f"    - could not fetch run '{run_id}' in factory "
                        f"{_factory_label(alias)}: {_truncate(outcome)}"
                    )
                    continue
                _, run = outcome
                _remember_runs(rg, name, [run_id])
                gap = f", failed {_gap_text(_failure_moment(run), anchor)}" if anchor else ""
                # Built inside the loop, from the factory the search actually landed
                # in — this is the branch that RESOLVES which factory owns a GUID
                # pasted into a ticket, so any other triple would undo that work.
                out.append(
                    f"  RUN ID IN THE TICKET — run {run_id} ({run.pipeline_name}, factory "
                    f"{_factory_label(alias)}, {run.status}"
                    f"{gap if run.status == 'Failed' else ''}) {_run_link(sub, rg, name, run_id)}"
                )
                out.extend(_run_fields(run, "    "))
                out.extend(await _activity_block(sub, rg, name, run, "    "))
                break
            else:
                # Deliberately unlinked: every configured factory was asked and none
                # owns this id, so there is no factory a link could be built from.
                # Guessing one would manufacture the "the run does not exist" page
                # that this message is carefully NOT claiming. The factories asked
                # are named on this line: an answer that dropped the 'factories
                # searched' header said "not found" with no scope (UC8-05, run l5).
                # One whose lookup failed is not among them; it is under the
                # lookups that did not complete.
                if asked:
                    out.append(
                        f"  RUN ID IN THE TICKET — {run_id}: NOT FOUND in {', '.join(asked)}. "
                        f"ADF keeps runs for about {_ADF_HISTORY_DAYS} days, so a run older than "
                        "that, or one in a factory this deployment does not search, is not found "
                        "either; this does not show that the run never existed."
                    )
                else:
                    out.append(
                        f"  RUN ID IN THE TICKET — {run_id}: could NOT be looked up; the lookup "
                        "failed in every factory (listed below)."
                    )
        finally:
            for task in tasks:
                task.cancel()
    if len(ticket_run_ids) > _INCIDENT_MAX_CARDS:
        # The worst of the caps: a run id the ticket itself pasted appears nowhere
        # else in this answer, so a reader cannot tell it was even seen.
        overflow = ticket_run_ids[_INCIDENT_MAX_CARDS:]
        # Past the card cap a pasted id may still have been resolved: the window
        # sweep ranks Failed runs by proximity to the ticket, not by what the
        # ticket quoted, so one of these can already be printed and linked in the
        # ranked list above. Calling that one un-checked would tell the reader to
        # downgrade a run this same answer correlated.
        correlated = [r for r in overflow if r in seen_ids]
        skipped = [r for r in overflow if r not in seen_ids]
        if correlated:
            out.append("")
            out.append(
                f"  {len(correlated)} further run id(s) pasted in the ticket are among the "
                f"ranked failures above — correlated, NOT expanded here: "
                f"{', '.join(correlated)}."
            )
        if skipped:
            # Named but deliberately unlinked — which factory owns each is
            # precisely what was not resolved, and a guessed one manufactures
            # the "run does not exist" page.
            out.append("")
            out.append(
                f"  … and {len(skipped)} more run id(s) pasted in the ticket, NOT looked up "
                f"(only the first {_INCIDENT_MAX_CARDS} are resolved by id): "
                f"{', '.join(skipped)}. These are un-checked, not missing."
            )

    if problems:
        out.append("")
        out.append("  lookups that did not complete (results above are partial):")
        out.extend(problems)
    # No closing "lead, not proof" NOTE: the caveat line above the ranked runs
    # says it once, and the NOTE also printed under a NONE, about runs the
    # answer does not have.
    return "\n".join(out)


# The adf-agent's tool set (see v1.core.subagents.adf).
ADF_TOOLS = [
    list_factories,
    list_pipelines,
    find_pipelines,
    list_pipeline_runs,
    get_pipeline_run_details,
    get_pipeline_run_tree,
    get_pipeline_structure,
    correlate_incident_with_pipeline_runs,
    discover_pipelines_by_source_system,
    validate_pipeline_recovery,
    get_pipeline_runtime_estimate,
    analyze_pipeline_runtime,
    get_trigger_states,
    validate_trigger_states,
    manage_trigger_states,
    rerun_failed_pipeline,
]


# --- tool-call logging --------------------------------------------------------
# One INFO line when a tool is called (its arguments) and one when it returns
# (time taken, size, and its first line — the verdict every answer here leads
# with), plus the full text at DEBUG. Applied to each tool's coroutine rather than
# inside the tools, so no return path can skip it; functools.wraps keeps the
# signature StructuredTool inspects, and the args schema the model sees was
# already built by @tool, so neither changes.

_LOG_ARG_CHARS = 200
_LOG_FIRST_LINE_CHARS = 300
# Logged by size only: pasted ticket text can carry names, emails and anything
# else an incident holds.
_LOG_ARGS_BY_SIZE = frozenset({"incident_text"})
# Never logged: injected by LangGraph, not passed by the model, it is the agent's
# whole message history (the request manage_trigger_states checks names against).
_LOG_ARGS_SKIPPED = frozenset({"state"})


def _log_args(kwargs: dict) -> str:
    parts = []
    for key, value in kwargs.items():
        if key in _LOG_ARGS_SKIPPED:
            continue
        if key in _LOG_ARGS_BY_SIZE:
            parts.append(f"{key}=<{len(str(value or ''))} chars>")
            continue
        text = repr(value)
        if len(text) > _LOG_ARG_CHARS:
            text = text[:_LOG_ARG_CHARS] + "…"
        parts.append(f"{key}={text}")
    return ", ".join(parts) or "(no arguments)"


def _logged_coroutine(tool_name: str, coroutine):
    @functools.wraps(coroutine)
    async def _call(*args, **kwargs):
        started = time.perf_counter()
        logger.info("ADF tool %s called: %s", tool_name, _log_args(kwargs))
        try:
            result = await coroutine(*args, **kwargs)
        except Exception:
            logger.exception(
                "ADF tool %s raised after %.0f ms",
                tool_name,
                (time.perf_counter() - started) * 1000,
            )
            raise
        text = str(result)
        first = text.split("\n", 1)[0]
        if len(first) > _LOG_FIRST_LINE_CHARS:
            first = first[:_LOG_FIRST_LINE_CHARS] + "…"
        logger.info(
            "ADF tool %s returned in %.0f ms: %d chars, %d line(s) — %s",
            tool_name,
            (time.perf_counter() - started) * 1000,
            len(text),
            text.count("\n") + 1,
            first,
        )
        logger.debug("ADF tool %s output:\n%s", tool_name, text)
        return result

    return _call


for _adf_tool in ADF_TOOLS:
    _adf_tool.coroutine = _logged_coroutine(_adf_tool.name, _adf_tool.coroutine)


__all__ = ["ADF_TOOLS", "close_adf_resources"]
