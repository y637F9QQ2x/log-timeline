"""Writers for the four timeline formats.

* **Text** - one :func:`~.formatter.format_entry` record per entry, optionally after
  ``#`` header lines (:func:`text_header`).  :mod:`.textformat` reads it back.
* **CSV** - RFC 4180: a header row, CRLF line endings, fields quoted only when they
  contain a comma, a double quote, CR or LF, and embedded quotes doubled.  With
  ``protect_formulas`` (the default) a text field that starts with ``=``, ``+``,
  ``-``, ``@``, TAB, CR or ``'`` gets a leading ``'`` so spreadsheet applications show
  it as text instead of evaluating it (OWASP "CSV Injection").  The reader removes
  exactly that prefix again, so the export still round-trips.  With a ``utc_offset``
  a readable ISO 8601 ``time`` column follows ``timestamp``.
* **JSON** - ``{"format": "log-timeline", "version": 1, "entries": [...]}``.
* **JSON Lines** - one compact JSON object per line.

The optional entry fields ``thread``, ``sequence`` and ``stack_trace`` are written
only when an entry has them (CSV: as columns when any entry has them, or always with
``all_columns``), so files without them keep the basic column layout.

Timestamps are written with ``repr(float)``, the shortest text that converts back to
the identical float, so CSV, JSON and JSON Lines exports round-trip exactly.

The ``iter_*`` functions yield the output in pieces and call ``progress(done,
total)`` every :data:`PROGRESS_EVERY` entries; the callback may raise
:class:`~.errors.Cancelled` to stop.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Iterable, Iterator, Sequence

from .formatter import UtcOffset, format_absolute, format_entry
from .models import LogEntry

__all__ = [
    "CSV_COLUMNS",
    "CSV_OPTIONAL_COLUMNS",
    "FORMAT_NAME",
    "FORMAT_VERSION",
    "FORMULA_PREFIXES",
    "PROGRESS_EVERY",
    "Progress",
    "TextStyle",
    "csv_field",
    "entry_to_dict",
    "iter_csv",
    "iter_json",
    "iter_jsonl",
    "iter_text",
    "json_line",
    "render_newest",
    "text_header",
    "to_csv",
    "to_json",
    "to_jsonl",
    "to_text",
]

FORMAT_NAME = "log-timeline"
FORMAT_VERSION = 1
CSV_COLUMNS = ("timestamp", "level", "logger", "message", "session")
"""The columns every CSV export has (``time`` and the optional ones are added)."""
CSV_OPTIONAL_COLUMNS = ("thread", "sequence", "stack_trace")
FORMULA_PREFIXES = frozenset("=+-@\t\r'")
PROGRESS_EVERY = 1000
_CSV_SPECIAL = frozenset(',"\r\n')

Progress = Callable[[int, int], None]
"""``progress(done, total)``; may raise :class:`~.errors.Cancelled`."""


class TextStyle:
    """How :func:`iter_text` renders entries (the keyword arguments of format_entry)."""

    __slots__ = ("monotonic_origin", "precision", "relative_to", "show_thread", "show_trace", "utc_offset")

    def __init__(
        self,
        relative_to: float | None = None,
        *,
        utc_offset: UtcOffset = 0,
        precision: int = 3,
        show_thread: bool = False,
        show_trace: bool = True,
        monotonic_origin: float | None = None,
    ) -> None:
        self.relative_to = relative_to
        self.utc_offset = utc_offset
        self.precision = precision
        self.show_thread = show_thread
        self.show_trace = show_trace
        self.monotonic_origin = monotonic_origin

    def render(self, entry: LogEntry) -> str:
        return format_entry(
            entry,
            self.relative_to,
            utc_offset=self.utc_offset,
            precision=self.precision,
            show_thread=self.show_thread,
            show_trace=self.show_trace,
            monotonic_origin=self.monotonic_origin,
        )


def _checked(entries: Iterable[LogEntry]) -> list[LogEntry]:
    result = []
    for entry in entries:
        if not isinstance(entry, LogEntry):
            raise TypeError(f"expected LogEntry objects, found {type(entry).__name__}")
        result.append(entry)
    return result


def _with_progress(entries: Sequence[LogEntry], progress: Progress | None) -> Iterator[LogEntry]:
    total = len(entries)
    for index, entry in enumerate(entries):
        if progress is not None and index % PROGRESS_EVERY == 0:
            progress(index, total)
        yield entry
    if progress is not None:
        progress(total, total)


def entry_to_dict(entry: LogEntry) -> dict[str, Any]:
    """The JSON object of one entry (keys in a fixed order; optional keys only when set)."""
    result: dict[str, Any] = {
        "timestamp": entry.timestamp,
        "level": entry.level,
        "logger": entry.logger,
        "message": entry.message,
        "session": entry.session,
    }
    if entry.thread is not None:
        result["thread"] = entry.thread
    if entry.sequence is not None:
        result["sequence"] = entry.sequence
    if entry.stack_trace:
        result["stack_trace"] = entry.stack_trace
    return result


def json_line(entry: LogEntry) -> str:
    """One entry as compact single-line JSON (newlines inside strings are escaped)."""
    if not isinstance(entry, LogEntry):
        raise TypeError(f"expected a LogEntry, not {type(entry).__name__}")
    return json.dumps(entry_to_dict(entry), ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def text_header(lines: Iterable[str]) -> str:
    """``#`` comment lines for the top of a text export (each line ends with LF)."""
    result = []
    for line in lines:
        if not isinstance(line, str):
            raise TypeError(f"a header line must be a str, not {type(line).__name__}")
        result.append("# " + " ".join(line.split()) + "\n")
    return "".join(result)


def iter_text(
    entries: Iterable[LogEntry],
    style: TextStyle | None = None,
    *,
    header: Iterable[str] = (),
    progress: Progress | None = None,
) -> Iterator[str]:
    """The text export in pieces: the header, then one record per entry."""
    checked = _checked(entries)
    chosen = style if style is not None else TextStyle()
    head = text_header(header)
    if head:
        yield head
    for entry in _with_progress(checked, progress):
        yield chosen.render(entry) + "\n"


def render_newest(
    entries: Sequence[LogEntry], style: TextStyle, *, max_chars: int, progress: Progress | None = None
) -> tuple[list[str], int]:
    """The text records of the newest ``entries`` that fit in ``max_chars`` characters.

    Entries are rendered newest first until the next record would push the total
    over ``max_chars``; the newest entry is always kept, however long it is.  Returns
    the records in their original order (each ending with LF) and the number of older
    entries left out.  ``progress(done, total)`` is called every
    :data:`PROGRESS_EVERY` entries and may raise :class:`~.errors.Cancelled`.
    """
    total = len(entries)
    pieces: list[str] = []
    used = 0
    for index, entry in enumerate(reversed(entries)):
        if progress is not None and index % PROGRESS_EVERY == 0:
            progress(index, total)
        piece = style.render(entry) + "\n"
        if pieces and used + len(piece) > max_chars:
            break
        pieces.append(piece)
        used += len(piece)
    if progress is not None:
        progress(total, total)
    pieces.reverse()
    return pieces, total - len(pieces)


def to_text(
    entries: Iterable[LogEntry],
    relative_to: float | None = None,
    *,
    utc_offset: UtcOffset = 0,
    precision: int = 3,
    show_thread: bool = False,
    show_trace: bool = True,
    monotonic_origin: float | None = None,
    header: Iterable[str] = (),
) -> str:
    """One formatted entry per line, each line ending with LF; ``""`` for no entries."""
    style = TextStyle(
        relative_to,
        utc_offset=utc_offset,
        precision=precision,
        show_thread=show_thread,
        show_trace=show_trace,
        monotonic_origin=monotonic_origin,
    )
    return "".join(iter_text(entries, style, header=header))


def csv_field(value: str, *, protect_formulas: bool = True) -> str:
    """``value`` as an RFC 4180 field."""
    if not isinstance(value, str):
        raise TypeError(f"a CSV field must be a str, not {type(value).__name__}")
    if protect_formulas and value[:1] in FORMULA_PREFIXES:
        value = "'" + value
    if any(char in _CSV_SPECIAL for char in value):
        return '"' + value.replace('"', '""') + '"'
    return value


def _optional_columns(entries: Sequence[LogEntry], all_columns: bool) -> list[str]:
    if all_columns:
        return list(CSV_OPTIONAL_COLUMNS)
    used = []
    if any(entry.thread is not None for entry in entries):
        used.append("thread")
    if any(entry.sequence is not None for entry in entries):
        used.append("sequence")
    if any(entry.stack_trace for entry in entries):
        used.append("stack_trace")
    return used


def _optional_text(entry: LogEntry, name: str) -> str:
    if name == "stack_trace":
        return entry.stack_trace
    value = entry.thread if name == "thread" else entry.sequence
    return "" if value is None else str(value)


def iter_csv(
    entries: Iterable[LogEntry],
    *,
    protect_formulas: bool = True,
    utc_offset: UtcOffset | None = None,
    precision: int = 6,
    all_columns: bool = False,
    progress: Progress | None = None,
) -> Iterator[str]:
    """The CSV export in pieces: the header row, then one row per entry."""
    checked = _checked(entries)
    optional = _optional_columns(checked, all_columns)
    columns = ["timestamp"] + (["time"] if utc_offset is not None else []) + list(CSV_COLUMNS[1:]) + optional
    yield ",".join(columns) + "\r\n"
    for entry in _with_progress(checked, progress):
        fields = [repr(entry.timestamp)]
        if utc_offset is not None:
            fields.append(format_absolute(entry.timestamp, utc_offset, precision=precision))
        texts = [entry.level, entry.logger, entry.message, entry.session]
        texts.extend(_optional_text(entry, name) for name in optional)
        fields.extend(csv_field(value, protect_formulas=protect_formulas) for value in texts)
        yield ",".join(fields) + "\r\n"


def to_csv(
    entries: Iterable[LogEntry],
    *,
    protect_formulas: bool = True,
    utc_offset: UtcOffset | None = None,
    precision: int = 6,
    all_columns: bool = False,
) -> str:
    """RFC 4180 CSV with the header ``timestamp,level,logger,message,session`` (plus extras)."""
    return "".join(
        iter_csv(
            entries, protect_formulas=protect_formulas, utc_offset=utc_offset, precision=precision, all_columns=all_columns
        )
    )


def _check_indent(indent: object) -> None:
    if indent is not None and (isinstance(indent, bool) or not isinstance(indent, int) or not 0 <= indent <= 8):
        raise ValueError("indent must be None or an int between 0 and 8")


def iter_json(
    entries: Iterable[LogEntry], *, indent: int | None = 2, progress: Progress | None = None
) -> Iterator[str]:
    """The JSON document in pieces; ``"".join`` of them equals :func:`to_json`."""
    _check_indent(indent)
    checked = _checked(entries)
    dump = json.JSONEncoder(ensure_ascii=False, allow_nan=False, indent=indent).encode
    if indent is None:
        yield f'{{"format": {dump(FORMAT_NAME)}, "version": {FORMAT_VERSION}, "entries": ['
        for index, entry in enumerate(_with_progress(checked, progress)):
            yield (", " if index else "") + dump(entry_to_dict(entry))
        yield "]}\n"
        return
    pad = " " * indent
    newline = "\n"
    yield f"{{{newline}{pad}\"format\": {dump(FORMAT_NAME)},{newline}{pad}\"version\": {FORMAT_VERSION},{newline}{pad}\"entries\": "
    if not checked:
        yield f"[]{newline}}}\n"
        return
    yield "["
    for index, entry in enumerate(_with_progress(checked, progress)):
        body = dump(entry_to_dict(entry)).replace(newline, newline + pad * 2)
        yield ("," if index else "") + newline + pad * 2 + body
    yield f"{newline}{pad}]{newline}}}\n"


def to_json(entries: Iterable[LogEntry], *, indent: int | None = 2) -> str:
    """A Log Timeline JSON document (UTF-8 text, ends with a newline)."""
    return "".join(iter_json(entries, indent=indent))


def iter_jsonl(entries: Iterable[LogEntry], *, progress: Progress | None = None) -> Iterator[str]:
    """JSON Lines in pieces: one object per entry, each line ending with LF."""
    for entry in _with_progress(_checked(entries), progress):
        yield json_line(entry) + "\n"


def to_jsonl(entries: Iterable[LogEntry]) -> str:
    """JSON Lines: one object per entry, each line ending with LF."""
    return "".join(iter_jsonl(entries))
