"""View-only markdown layout for a subagent's own tool results.

The ADF and ADLS tools print plain-text blocks: a header line, then
'  Pipeline Name : pl_x' fields, '•' items, 'a | b | c' rows and nested detail,
told apart by line breaks and indentation alone. Markdown keeps neither — the
lines of a paragraph render as one — and the subagent copies those lines into
its answer as the tool wrote them (AdfResultKeepMiddleware asks it to). So a
recovery validation reached the chat as one run-on paragraph: 'Pipeline Name :
pl_x Failed Run ID : … Run Started : … Trigger Name : …'.

So for each of the subagent's model calls this middleware lays every result of
the tools it is given out as markdown, line for line:

- the first line, and any later line at the left margin (a second header, a
  run-tree node, 'Folders checked:'), is a paragraph of its own;
- every indented line is a bullet, nested by its indentation. A '•' or '- '
  marker becomes the bullet's, and a 'Label : value' field reads
  '**Label:** value';
- a column-header row of 3 to 5 columns ('Trigger | Factory | ADF State |
  Business State | Starts pipeline(s)') with its rows right below it, each with
  that many cells, is a markdown table: the width the chat shows without
  scrolling sideways (the formatting skill's table rule);
- a wider header, or one whose rows don't all match it, is a bold paragraph
  above its rows, each row one bullet with its cells in order; a heading that
  ends in ':' over rows at its own indentation (GROUP A, GROUP B) is a plain
  paragraph;
- a run listing's rows ('- runId=… | pl_x | Failed | start=… | 3444 ms |
  triggeredBy=… | [open run](…)') have no header of their own and seven cells,
  too wide as they stand, and as bullets a page of failed runs read as a wall of
  text. They are a table of their values under named columns: Pipeline, Run
  ID (the ID, then its run's link as the tool wrote it), Status, Started,
  Duration and Triggered by. The run's own ID stays the first on its row and
  its link right after it, ahead of any parentRunId, as the ADF prompt reads a
  row. A column the listing's header already states for every row ('12 Failed
  run(s)', "for 'pl_x'") is left out; if six columns remain, the duration joins
  the start time. Only these rows change words: the 'runId=' style keys become
  column names.

Either way a row stays one line, so the copy check that puts back a slipped run
ID or run date by line still finds them.

It is **view-only**, like AdfResultKeepMiddleware: it calls
``handler(request.override(...))`` with patched copies, so the results in state,
the tests that pin them and the logs keep the plain text. A failed call
(``status="error"``) and non-text content are left as they are.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Iterable

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse,
)
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage

logger = logging.getLogger(__name__)

# The tools' own item markers; each becomes the bullet's.
_MARKER = re.compile(r"[-•][ \t]+")
# 'Pipeline Name : pl_x', 'Recovery Decision: Recovered', 'error 2200: sink
# timeout'. A short label from the start of the line — no '=' or '|', so a
# 'Current Run ID=q0 | …' row is never one — then a colon and a value.
_FIELD = re.compile(r"(?P<label>[A-Za-z][\w ()'/.-]{0,39}?)[ \t]*:[ \t]+(?P<value>\S.*)")
# A value holding further fields ('start: …, end: …, duration: 1s') is a line
# of several, so none of them is bolded.
_MORE_FIELDS = re.compile(r",[ \t]*[A-Za-z][\w ]{0,20}:[ \t]")
# A column-header cell: a capitalised title, no name, date, id or link in it.
_COLUMN = re.compile(r"[A-Z][A-Za-z0-9 ()/.]*")
_CELL = " | "
# The fewest and most columns laid out as a table; a wider block stays rows.
_TABLE_COLUMNS = (3, 5)
# A line that would open a heading, a quote or a list of its own, not text: the
# backslash goes before the '#', '>' or marker, after a number's digits.
_BLOCK_START = re.compile(r"(?:#|>|[*+-](?:\s|$))")
_NUMBERED = re.compile(r"(\d{1,9})([.)](?:\s|$))")
# A row of a run listing (list_pipeline_runs, adf tools._render_runs), its
# '- ' marker taken off.
_RUN_ROW = re.compile(
    r"runId=(?P<run>[^\s|]+) \| (?P<pipeline>[^|]+?) \| (?P<status>[A-Za-z]+) \| "
    r"start=(?P<start>[^|]+?) \| (?P<duration>\d+ ms) \| triggeredBy=(?P<by>[^|]+?) \| "
    r"(?P<link>\[open run\]\(<[^<>\s]+>\))"
)
# A run listing's header names what every row shares: the status asked for
# ('12 Failed run(s)') and the pipeline ("… for 'pl_x'").
_SAID_STATUS = " {} run(s)"
_SAID_PIPELINE = " for '{}'"


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _is_row(text: str) -> bool:
    return text.count(_CELL) >= 2


def _is_column_header(text: str) -> bool:
    cells = text.split(_CELL)
    return len(cells) >= 3 and all(_COLUMN.fullmatch(cell.strip()) for cell in cells)


def _is_table_line(line: str) -> bool:
    """A markdown table's line, as :func:`_table` writes one."""

    return len(line) > 1 and line.startswith("|") and line.endswith("|")


def _cells(text: str) -> list[str]:
    return [cell.strip() for cell in text.split(_CELL)]


def _table_row(cells: list[str]) -> str:
    # A '|' left inside a cell would end it early.
    return "| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |"


def _table(lines: list[str], index: int) -> tuple[list[str], int] | None:
    """The column header at ``lines[index]`` and its rows as a markdown table,
    with the index of the first line after them; ``None`` when they make none.

    A table holds 3 to 5 columns, so it fits the chat without scrolling sideways.
    Its rows are the unmarked lines right below the header, at its indentation,
    and every one of them has the header's number of cells.
    """

    header = _cells(lines[index].strip())
    if not _TABLE_COLUMNS[0] <= len(header) <= _TABLE_COLUMNS[1]:
        return None
    indent = _indent(lines[index])
    rows: list[list[str]] = []
    end = index + 1
    while end < len(lines) and lines[end].strip() and _indent(lines[end]) == indent:
        body = lines[end].strip()
        if _MARKER.match(body) or not _is_row(body):
            break
        cells = _cells(body)
        if len(cells) != len(header):
            return None
        rows.append(cells)
        end += 1
    if not rows:
        return None
    table = [_table_row(header), _table_row(["---"] * len(header))]
    return table + [_table_row(row) for row in rows], end


def _run_row(line: str) -> re.Match[str] | None:
    """``line`` read as a run listing's row, or ``None``."""

    body = line.strip()
    marked = _MARKER.match(body)
    return _RUN_ROW.fullmatch(body[marked.end() :]) if marked else None


def _starts_run_row(line: str) -> bool:
    """Whether ``line`` is written as a run listing's row, whole or not."""

    body = line.strip()
    marked = _MARKER.match(body)
    return bool(marked) and body[marked.end() :].startswith("runId=")


def _run_table(lines: list[str], index: int) -> tuple[list[str], int] | None:
    """The run listing rows from ``lines[index]`` on as a markdown table, with the
    index of the first line after them; ``None`` when they make none.

    The rows are the marked lines at its indentation, every one a whole run row,
    none with a line nested under it. ``lines[0]``, the listing's header, says
    which columns every row shares.
    """

    indent = _indent(lines[index])
    rows: list[re.Match[str]] = []
    end = index
    while end < len(lines) and lines[end].strip() and _indent(lines[end]) == indent:
        row = _run_row(lines[end])
        if row is None:
            break
        rows.append(row)
        end += 1
    after = lines[end] if end < len(lines) else ""
    if after.strip() and (
        _indent(after) > indent or (_indent(after) == indent and _starts_run_row(after))
    ):
        # A row with more under it, or one this layout cannot read: all stay bullets.
        return None
    header = lines[0]
    said = {"status": _SAID_STATUS, "pipeline": _SAID_PIPELINE}
    columns = [
        (name, group)
        for name, group in (
            ("Pipeline", "pipeline"),
            ("Run ID", "run+link"),
            ("Status", "status"),
            ("Started", "start"),
            ("Duration", "duration"),
            ("Triggered by", "by"),
        )
        if group not in said or not all(said[group].format(row[group]) in header for row in rows)
    ]
    if len(columns) > _TABLE_COLUMNS[1]:
        columns = [
            ("Started (duration)", "start+duration") if group == "start" else (name, group)
            for name, group in columns
            if group != "duration"
        ]

    def cell(row: re.Match[str], group: str) -> str:
        if group == "run+link":
            return f"{row['run']} {row['link']}"
        if group == "start+duration":
            return f"{row['start']} ({row['duration']})"
        return row[group]

    table = [_table_row([name for name, _ in columns]), _table_row(["---"] * len(columns))]
    table += [_table_row([cell(row, group) for _, group in columns]) for row in rows]
    return table, end


def _escaped(text: str) -> str:
    """``text`` with a leading '#', '>', '*' or '1.' kept as text."""

    if _BLOCK_START.match(text):
        return "\\" + text
    return _NUMBERED.sub(r"\1\\\2", text, count=1) if _NUMBERED.match(text) else text


def _field(text: str) -> str:
    """'**Label:** value' for a field line, else ``text`` unchanged."""

    match = _FIELD.fullmatch(text)
    if match is None or _MORE_FIELDS.search(match["value"]):
        return text
    return f"**{match['label'].strip()}:** {match['value']}"


def as_markdown(text: str) -> str:
    """``text``, a tool's plain-text block, laid out as markdown line for line.

    Every line keeps its words in its order; only markers, indentation, blank
    lines, table pipes and the bold around a label or column header change, but
    for a run listing's rows, whose values go under named columns.
    """

    lines = [line.rstrip() for line in text.split("\n")]
    out: list[str] = []
    # The indentation of each open list level; empty outside a list.
    levels: list[int] = []
    # Lines before this index were already laid out as a table's rows.
    resume = 0

    def paragraph(*block: str) -> None:
        if out and out[-1]:
            out.append("")
        out.extend([*block, ""])
        levels.clear()

    for index, line in enumerate(lines):
        if index < resume:
            continue
        if not line.strip():
            if out and out[-1]:
                out.append("")
            levels.clear()
            continue
        indent, body = _indent(line), line.strip()
        marked = _MARKER.match(body)
        top = not levels or indent <= levels[0]
        later = next((rest for rest in lines[index + 1 :] if rest.strip()), "")
        # The rows a column header or a group heading stands over sit at its own
        # indentation, right below it.
        heads_rows = bool(later) and _indent(later) == indent
        if indent == 0 and _is_table_line(body):
            # A table already laid out stays one block, so laying out twice is a no-op.
            resume = index
            while resume < len(lines) and _is_table_line(lines[resume]):
                resume += 1
            paragraph(*lines[index:resume])
            continue
        if index == 0 or (indent == 0 and not marked):
            paragraph(_escaped(body))
            continue
        if top and not marked and heads_rows:
            above = lines[index - 1]
            if _is_column_header(body) and not (
                _indent(above) == indent and _is_row(above.strip())
            ):
                table = _table(lines, index)
                if table is None:
                    paragraph(f"**{body}**")
                else:
                    rows, resume = table
                    paragraph(*rows)
                continue
            if body.endswith(":") and not _is_row(body):
                paragraph(_escaped(body))
                continue
        if (
            _run_row(line)
            and not (_indent(lines[index - 1]) == indent and _starts_run_row(lines[index - 1]))
            and (table := _run_table(lines, index)) is not None
        ):
            rows, resume = table
            paragraph(*rows)
            continue
        if marked:
            body = body[marked.end() :]
        while levels and indent < levels[-1]:
            levels.pop()
        if not levels or indent > levels[-1]:
            levels.append(indent)
        out.append(f"{'  ' * (len(levels) - 1)}- {_escaped(_field(body))}")
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def _call_ids(messages: list[AnyMessage], tool_names: frozenset[str]) -> set[str]:
    """Ids of the calls in ``messages`` made to one of ``tool_names``."""

    return {
        call["id"]
        for message in messages
        if isinstance(message, AIMessage)
        for call in message.tool_calls or []
        if call.get("name") in tool_names and call.get("id")
    }


def _markdown_view(
    messages: list[AnyMessage], tool_names: frozenset[str]
) -> list[AnyMessage] | None:
    """``messages`` with those tools' results laid out as markdown.

    ``None`` when nothing changes, so the caller passes the request through
    untouched.
    """

    ids = _call_ids(messages, tool_names)
    if not ids:
        return None
    view = list(messages)
    patched = 0
    for index, message in enumerate(messages):
        if (
            not isinstance(message, ToolMessage)
            or message.tool_call_id not in ids
            or message.status == "error"
            or not isinstance(message.content, str)
        ):
            continue
        content = as_markdown(message.content)
        if content == message.content:
            continue
        view[index] = message.model_copy(update={"content": content})
        patched += 1
    if not patched:
        return None
    logger.debug("Laid out %d tool result(s) as markdown in the model view", patched)
    return view


class ToolMarkdownMiddleware(AgentMiddleware):
    """Show the model its tools' plain-text results laid out as markdown, so the
    lines it copies into an answer render one per line instead of as a paragraph."""

    def __init__(self, tool_names: Iterable[str]) -> None:
        self.tool_names = frozenset(tool_names)

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        view = _markdown_view(request.messages, self.tool_names)
        return handler(request if view is None else request.override(messages=view))

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        view = _markdown_view(request.messages, self.tool_names)
        return await handler(request if view is None else request.override(messages=view))
