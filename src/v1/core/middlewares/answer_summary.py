"""A short summary of a long final answer, for the UI to show first.

The orchestrator relays what a subagent returns whole, so an answer can run to
several screens. Once the run's answer is in (``after_agent``), a small model
(ANSWER_SUMMARY_DEPLOYMENT) writes a summary of at most 120 words onto the SAME
message, under ``additional_kwargs["answer_summary"]``. The content stays the full
answer, so Copy, the follow-up chips, citations and the next turn's context are
unchanged, and langchain-openai never sends the key to the model. The UI shows the
summary and keeps the full answer one click away.

The call is tagged ``nostream``, so it never streams as a second answer; the UI
gets the summary as it is written through ``summary`` custom events instead, each
carrying the text so far, and a last one (``done``) with the checked summary, or
empty when there is none. What the summary may get wrong is checked here: a ``[n]`` the answer does not have is
removed, and an http(s) link the answer does not have drops the summary, as does a
pointer to the hidden answer ('see above'), more than six record IDs, and a summary
reading longer than half the answer (a near-copy of a list saves the reader nothing).
An answer under 2,000 characters gets none, and so does one whose summary fails or
times out.

An answer over 800 tokens always gets one, and with it View details: a screen of
text is what the summary is for. Its summary is kept less what the checks object
to (a link the answer does not have, a pointer to the hidden answer), and when the
call fails or nothing is left, the answer's opening paragraph stands in.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.messages.utils import count_tokens_approximately
from langgraph.config import get_stream_writer
from langgraph.constants import TAG_NOSTREAM

from v1.core.middlewares.azure_links import _BARE_URL, _trimmed
from v1.core.middlewares.citations import _CITATION_MARKER_RE, _strip_invalid_markers
from v1.core.middlewares.safety import _content_to_text, _last_user_text

logger = logging.getLogger(__name__)

PROMPT = (
    "Summarize the answer below in at most 120 words of Markdown: one plain sentence that "
    "answers the question, then at most four short bullets of plain statements.\n"
    "Keep the key findings, conclusions, warnings, errors, counts and next steps; a list "
    "becomes its count and at most three items that matter most, never every row; add "
    "nothing the answer does not say.\n"
    "Copy citation markers such as [3] and links exactly as written, next to the facts they "
    "support; never invent or renumber them; name a record by its bare ID (INC123), never "
    "in brackets of your own.\n"
    "Reply with the summary only, written to stand alone: no heading, no 'Label:' openings "
    "such as 'Answer:' or 'Key counts:', no preamble, no restated question, no follow-up "
    "questions, and no pointers to the full answer ('see above', 'links above', 'see the list')."
)

# The full answer is one click away, not on screen: a summary that points at it
# ('[links above]', 'see list') points at nothing.
_POINTER = re.compile(
    r"\b(?:see|links?|listed|list|shown)\s+(?:above|below)\b"
    r"|\bsee\s+(?:the\s+)?(?:full\s+)?(?:list|answer|links?|details)\b",
    re.IGNORECASE,
)

# A shorter answer reads at a glance: no summary, no call.
_MIN_ANSWER_CHARS = 2000
# An answer over this many tokens always gets a summary, whatever the checks
# below make of the one written. Counted as the app counts its context
# (count_tokens_approximately): no tokenizer to fetch, no network call.
_ALWAYS_SUMMARIZED_TOKENS = 800
# The opening paragraph that stands in for a summary, at most this many words.
_LEAD_WORDS = 60
_MAX_QUESTION_CHARS = 2000
# The whole written summary, streamed as it comes. 10 s was short: a summary whose
# call waited 10 s for its first byte under load was lost.
_TIMEOUT_SECONDS = 30.0

# The frontend's follow-up heading (agent-web-ui, components/thread/utils.ts). The
# formatting skill makes its block the answer's last; the UI shows it as chips.
_FOLLOW_UP_HEADING = re.compile(
    r"^[ \t]{0,3}(?:#{1,6}[ \t]+)?\*{0,2}[ \t]*want to explore further[\s*?:.]*$",
    re.IGNORECASE | re.MULTILINE,
)


def _links(text: str) -> set[str]:
    """The URLs in ``text``, each read as azure_links reads a bare one."""

    return {_trimmed(url) for url in _BARE_URL.findall(text)}


def _checked(summary: str, answer: str) -> str | None:
    """``summary`` less the ``[n]`` the answer does not have, or None when that
    leaves nothing, the summary links to an http(s) URL the answer does not have,
    points to the answer it stands in for, names more than six records, or reads
    longer than half the answer. A URL it pastes bare goes back on the answer's
    label for it."""

    cited = {int(match[2]) for match in _CITATION_MARKER_RE.finditer(answer)}
    summary = _strip_invalid_markers(summary, cited).strip()
    visible = _visible(summary)
    if (
        not summary
        or not _links(summary) <= _links(answer)
        or _POINTER.search(summary)
        or len({record.upper() for record in _RECORD_ID.findall(visible)}) > _MAX_RECORDS
        or len(visible) > len(_visible(answer)) / 2
    ):
        return None
    return _relinked(summary, answer)


# "A list becomes its count and at most three items": a summary naming more records
# than this copied the list (one named every incident of a long list). A link counts by
# its label, so the run id inside an ADF link's URL is not counted again.
_MAX_RECORDS = 6
_RECORD_ID = re.compile(
    r"\b(?:INC|CHG|RITM|PRB|KB|TASK|REQ)\d{5,}\b"
    r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)


_MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\(<?[^)\s>]*>?\)")


def _visible(text: str) -> str:
    """``text`` as read on screen: a markdown link counts as its label, not its URL."""

    return _MARKDOWN_LINK.sub(r"\1", text)


# A link the answer shows on a label, pasted bare ("INC123 is New: https://…"),
# shows on screen as a raw URL. It goes back on its label.
_LABELLED_LINK = re.compile(r"\[([^\]\n]+)\]\(<?(https?://[^)\s>]+)>?\)", re.IGNORECASE)
# What introduces a pasted URL: ': ', ' (', ' — '. A dash only after a space, so a
# list marker ('- https://…') stays.
_BEFORE_URL = re.compile(r"(?:[ \t]*(?::|\()|[ \t]+[-–—])?[ \t]*$")


def _inside(position: int, text: str) -> bool:
    return any(m.start() <= position < m.end() for m in _MARKDOWN_LINK.finditer(text))


def _relinked(summary: str, answer: str) -> str:
    """``summary`` with each bare URL the answer shows as ``[label](url)`` put back on
    that label: on its last mention before the URL, else where the URL was."""

    labels: dict[str, str] = {}
    for label, url in _LABELLED_LINK.findall(answer):
        labels.setdefault(_trimmed(url), label)
    lines = summary.split("\n")
    for index, line in enumerate(lines):
        bare = [m for m in _BARE_URL.finditer(line) if not _inside(m.start(), line)]
        for match in reversed(bare):
            url = _trimmed(match.group())
            if (label := labels.get(url)) is None:
                continue
            before, after = line[: match.start()], line[match.start() + len(url) :]
            # '<https://…>', an autolink: its brackets go with the URL, or the link
            # shows as '< open run>'.
            if before.endswith("<") and after.startswith(">"):
                before, after = before[:-1], after[1:]
            introduced = _BEFORE_URL.search(before)
            if "(" in introduced.group() and after.startswith(")"):
                after = after[1:]
            before = before[: introduced.start()]
            link = f"[{label}]({url})"
            at = before.rfind(label)
            if at >= 0 and not _inside(at, before):
                line = before[:at] + link + before[at + len(label) :] + after
            else:
                line = f"{before} {link}{after}" if before else f"{link}{after}"
        lines[index] = line
    return "\n".join(lines)


def _tokens(text: str) -> int:
    return count_tokens_approximately([AIMessage(content=text)], extra_tokens_per_message=0)


# A list item's marker, kept when a sentence after it goes.
_ITEM = re.compile(r"[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+")
_LETTER_OR_DIGIT = re.compile(r"[^\W_]")
_PARENTHESIS = re.compile(r"[ \t]*\([^()\n]*\)")
_SENTENCE_END = re.compile(r"(?<=[.!?])[ \t]+")


def _without_pointers(summary: str) -> str:
    """``summary`` less its pointers to the hidden answer: the parenthesis that
    holds one, else its sentence, and a line left empty."""

    kept = []
    for line in summary.split("\n"):
        if _POINTER.search(line):
            line = _PARENTHESIS.sub(lambda m: "" if _POINTER.search(m[0]) else m[0], line)
        if _POINTER.search(line):
            item = _ITEM.match(line)
            marker = item[0] if item else ""
            sentences = _SENTENCE_END.split(line[len(marker) :])
            body = " ".join(s for s in sentences if not _POINTER.search(s))
            if not body.strip():
                continue
            line = marker + body
        kept.append(line)
    return "\n".join(kept)


def _without_unknown_links(summary: str, answer: str) -> str:
    """``summary`` less the links the answer does not have: a markdown link keeps
    its label, a bare or <autolinked> URL goes."""

    known = _links(answer)
    summary = _LABELLED_LINK.sub(lambda m: m[0] if _trimmed(m[2]) in known else m[1], summary)
    lines = summary.split("\n")
    for index, line in enumerate(lines):
        bare = [m for m in _BARE_URL.finditer(line) if not _inside(m.start(), line)]
        for match in reversed(bare):
            url = _trimmed(match.group())
            if url in known:
                continue
            start, end = match.start(), match.start() + len(url)
            if line[start - 1 : start] == "<" and line[end : end + 1] == ">":
                start, end = start - 1, end + 1
            line = line[:start].rstrip(" \t") + line[end:]
        lines[index] = line
    return "\n".join(lines)


def _loosely_checked(summary: str, answer: str) -> str | None:
    """``summary`` kept for an answer that must have one: less the ``[n]`` and the
    links the answer does not have and its pointers to the answer. ``None`` when
    nothing is left. Its record IDs and its length are not held against it."""

    cited = {int(match[2]) for match in _CITATION_MARKER_RE.finditer(answer)}
    summary = _strip_invalid_markers(summary, cited)
    summary = _without_pointers(_without_unknown_links(summary, answer)).strip()
    if not _LETTER_OR_DIGIT.search(_visible(summary)):
        return None
    return _relinked(summary, answer)


def _lead(answer: str) -> str | None:
    """The answer's opening paragraph (or first list item), cut to the sentences
    that fit in _LEAD_WORDS words; ``None`` when it opens with no text."""

    for block in re.split(r"\n[ \t]*\n", answer):
        lines = [line.strip() for line in block.strip().split("\n") if line.strip()]
        if not lines or lines[0].startswith(("|", "#", "```")):
            continue
        item = _ITEM.match(lines[0])
        text = lines[0][item.end() :] if item else " ".join(lines)
        if _LETTER_OR_DIGIT.search(text):
            break
    else:
        return None
    words = text.split()
    if len(words) <= _LEAD_WORDS:
        return text
    cut = " ".join(words[:_LEAD_WORDS])
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > 0 else f"{cut} …"


def _teller(runtime: Any) -> Callable[[dict[str, Any]], None]:
    """Send the UI an event on this run's stream. Best-effort, never raises.

    The hook's own ``runtime.stream_writer`` first, as CitationsMiddleware sends its
    events: on the deployed server ``get_stream_writer()`` in this hook reached no
    one, though it does in a local run."""

    def tell(event: dict[str, Any]) -> None:
        try:
            writer = getattr(runtime, "stream_writer", None) or get_stream_writer()
            writer(event)
        except Exception:  # outside a run there is no stream: nothing to tell
            logger.debug("No stream to send %s on", event.get("type"))

    return tell


async def _written(model: Any, messages: list[Any], tell: Callable[[dict[str, Any]], None]) -> str:
    """The summary, streamed: the UI gets the text so far as each piece arrives."""

    text = ""
    # Off the graph's messages stream, or it shows as a second answer.
    async for chunk in model.astream(messages, config={"tags": [TAG_NOSTREAM]}):
        piece = _content_to_text(chunk.content)
        if piece:
            text += piece
            tell({"type": "summary", "text": text})
    return text


class AnswerSummaryMiddleware(AgentMiddleware):
    """Put a short summary on the run's final answer when it is long. Orchestrator only."""

    async def aafter_agent(self, state: AgentState, runtime: Any) -> dict[str, Any] | None:
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if not isinstance(last, AIMessage) or last.tool_calls:
            return None
        answer = _FOLLOW_UP_HEADING.split(_content_to_text(last.content), maxsplit=1)[0].strip()
        always = _tokens(answer) > _ALWAYS_SUMMARIZED_TOKENS
        if len(answer) < _MIN_ANSWER_CHARS and not always:
            return None
        question = _last_user_text(state)[:_MAX_QUESTION_CHARS]
        # The answer is done and nothing else on screen moves while it is summarized.
        tell = _teller(runtime)
        tell({"type": "summarizing"})
        summary: str | None = None
        written = ""
        try:
            # Imported here: agent.py imports this module.
            from v1.core.agent import get_answer_summary_model

            written = await asyncio.wait_for(
                _written(
                    get_answer_summary_model(),
                    [
                        SystemMessage(PROMPT),
                        HumanMessage(f"Question:\n{question}\n\nAnswer:\n{answer}"),
                    ],
                    tell,
                ),
                timeout=_TIMEOUT_SECONDS,
            )
            summary = _checked(written, answer)
        except Exception:  # incl. the timeout: no summary written
            logger.warning("Answer summary call failed", exc_info=True)
        if summary is None and always:
            # Over _ALWAYS_SUMMARIZED_TOKENS the answer is not shown whole.
            loose = _loosely_checked(written, answer) if written else None
            summary = loose or _lead(answer)
            logger.info(
                "Answer summary for a %d-token answer: %s",
                _tokens(answer),
                "kept less what the checks objected to" if loose else "the answer's opening",
            )
        # What the UI shows from here: the checked summary, or nothing (the full answer).
        tell({"type": "summary", "text": summary or "", "done": True})
        if summary is None:
            return None
        kwargs = {**last.additional_kwargs, "answer_summary": summary}
        # The same id replaces the message; its content stays the full answer.
        return {"messages": [last.model_copy(update={"additional_kwargs": kwargs})]}
