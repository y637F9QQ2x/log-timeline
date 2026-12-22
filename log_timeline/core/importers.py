"""Strict, bounded readers for the CSV, JSON, JSON Lines and text timeline formats.

Every reader takes ``bytes`` (or ``str``) and either returns a list of
:class:`~.models.LogEntry` or raises :class:`~.errors.ParseError`; malformed,
truncated or oversized input never surfaces as another exception type.  Hard
limits bound the work: the input size (:data:`MAX_INPUT_BYTES` for in-memory input,
:data:`MAX_FILE_BYTES` for files, which are read as a stream), the number of entries
(:data:`MAX_ENTRIES`), the characters of text kept (:data:`MAX_TEXT_CHARS`), the
length of a line (:data:`MAX_LINE_BYTES`), CSV fields and records
(:data:`MAX_FIELD_BYTES`, :data:`MAX_RECORD_BYTES`, :data:`MAX_COLUMNS`), number
literals (:data:`MAX_NUMBER_CHARS`), single values and top-level members of a
streamed JSON document (:data:`MAX_VALUE_CHARS`, :data:`MAX_JSON_MEMBERS`).  JSON may
nest at most :data:`MAX_JSON_DEPTH` levels deep on every Python version; the
interpreter's own recursion limit, which differs between versions, never decides the
outcome.

The readers follow RFC 8259 strictly where it leaves room: ``NaN`` and ``Infinity``
are rejected, numbers that overflow a float are rejected, and duplicate object keys
are rejected instead of letting the last one win.  The input must be UTF-8; a UTF-8
byte order mark is accepted, UTF-16 and UTF-32 are refused with a clear message.

Field rules for both JSON flavours: ``timestamp`` (number), ``level`` (string) and
``message`` (string) are required; ``logger`` (string), ``session`` (string or
integer), ``thread`` and ``sequence`` (non-negative integers or null) and
``stack_trace`` (string) are optional; unknown keys are ignored.  CSV needs a header
row naming at least ``timestamp``, ``level`` and ``message`` (in any order,
case-insensitive); the other known columns are optional (``time`` is informational
and ignored) and unknown ones are ignored.

:func:`read_stream` reads a file that is already open in binary mode as a stream and
returns a :class:`ReadResult` (the core does no file I/O itself: the plugin's
``files`` module opens the file).  With ``allow_incomplete_tail`` an unterminated
last line or record that cannot be read (what a crash in the middle of a write
leaves behind) is skipped and reported instead of failing the whole file; with
``lenient`` every record that cannot be read is skipped and counted, and the first
problem is kept for the report.  With ``keep_newest`` the entry and text limits do
not fail the read: the oldest entries are let go so that the newest ones that fit
are kept, and the result says how many were left out (:attr:`ReadResult.dropped`).
Progress is reported every thousand lines or records and at least every 8 MiB of
input, so blank lines, skipped lines and whitespace cannot keep a read from noticing
that it was cancelled.
"""

from __future__ import annotations

import codecs
import json
import math
import os
import re
import sys
from collections import deque
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, BinaryIO, Callable, Mapping, NamedTuple

from .bytereader import BytesLike, ByteReader, check_limit, decode_utf8, open_reader
from .errors import LimitError, ParseError
from .exporters import CSV_COLUMNS, CSV_OPTIONAL_COLUMNS, FORMAT_NAME, FORMAT_VERSION, FORMULA_PREFIXES, Progress
from .formatter import RECORD_START
from .models import LogEntry, entry_weight, short_repr
from .stream import LineSource, LineTooLong, Source
from .textformat import ORIGIN_LABEL, TextRecordBuilder, parse_iso_time, parse_record_start

__all__ = [
    "EXTENSIONS",
    "FORMATS",
    "LoadResult",
    "MAX_COLUMNS",
    "MAX_ENTRIES",
    "MAX_FIELD_BYTES",
    "MAX_FILE_BYTES",
    "MAX_INPUT_BYTES",
    "MAX_JSON_DEPTH",
    "MAX_JSON_MEMBERS",
    "MAX_LINE_BYTES",
    "MAX_NUMBER_CHARS",
    "MAX_RECORD_BYTES",
    "MAX_TEXT_CHARS",
    "MAX_VALUE_CHARS",
    "ReadResult",
    "SNIFF_BYTES",
    "detect_format",
    "from_csv",
    "from_json",
    "from_jsonl",
    "from_text",
    "load_entries",
    "parse_csv_records",
    "read_csv",
    "read_json",
    "read_jsonl",
    "read_stream",
    "read_text",
]

MAX_INPUT_BYTES = 64 * 1024 * 1024
"""Largest in-memory input (``bytes``/``str``) and largest JSON file parsed as a whole."""
MAX_FILE_BYTES = 4 * 1024 * 1024 * 1024
"""Largest file :func:`load_file` reads (as a stream); far above any export or log file."""
MAX_ENTRIES = 1_000_000
MAX_TEXT_CHARS = 512 * 1024 * 1024
"""Characters of text (message, logger, session, stack trace) one read may keep."""
MAX_LINE_BYTES = 1024 * 1024
MAX_FIELD_BYTES = 1024 * 1024
MAX_RECORD_BYTES = 8 * 1024 * 1024
MAX_COLUMNS = 64
MAX_NUMBER_CHARS = 64
MAX_JSON_DEPTH = 64
MAX_VALUE_CHARS = 16 * 1024 * 1024
"""Largest single JSON value (an entry, or another member of the document) of a streamed file.

The names of a streamed document's top-level members may add up to at most this many
characters too."""
MAX_JSON_MEMBERS = 1024
"""Most top-level members of a streamed JSON document (only ``format``, ``version`` and
``entries`` are read; the values of the others are checked and then dropped)."""
SNIFF_BYTES = 1024 * 1024
"""How much of a file's content decides its format when the extension does not."""
FORMATS = ("json", "jsonl", "csv", "text")
EXTENSIONS: Mapping[str, str] = MappingProxyType({".json": "json", ".jsonl": "jsonl", ".ndjson": "jsonl", ".csv": "csv"})
"""Extensions that decide the format; other files (text, rotated backups) are recognised by content."""

_REQUIRED_COLUMNS = ("timestamp", "level", "message")
_KNOWN_COLUMNS = frozenset(CSV_COLUMNS + CSV_OPTIONAL_COLUMNS + ("time",))
_UNQUOTED = re.compile(rb'[^",\r\n]*')
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_DIGITS = re.compile(r"[0-9]{1,20}")
_JSON_WHITESPACE = b" \t\r\n"
_JSON_SPACE = re.compile(r"[ \t\r\n]*")
_PROGRESS_EVERY = 1000
_PROGRESS_BYTES = 8 * 1024 * 1024
"""Progress is reported (and cancellation noticed) at least once per this many bytes read."""


class LoadResult(NamedTuple):
    format: str
    entries: list[LogEntry]


@dataclass(frozen=True)
class ReadResult:
    """What a reader produced, with what it had to skip."""

    format: str
    entries: list[LogEntry]
    skipped: int = 0
    """Records skipped in lenient mode (an incomplete last record not included)."""
    first_problem: str | None = None
    """Why the first skipped record could not be read."""
    incomplete_tail: bool = False
    """An unterminated last line or record could not be read and was ignored."""
    origin: float | None = None
    """The time origin a text export names in its header, if any."""
    dropped: int = 0
    """The oldest entries left out to stay within the limits (only with ``keep_newest``)."""
    dropped_reason: str | None = None
    """Which limit made the read leave out entries, e.g. ``"more than 1,000,000 entries"``."""
    chars: int = 0
    """Characters of text the entries hold (as counted against ``max_chars``)."""


class _Truncated(ParseError):
    """Malformed JSON or UTF-8: what a write that stopped half-way leaves behind."""


class _Collector:
    """Entries of one read, with the limits, lenient-mode bookkeeping and progress."""

    __slots__ = (
        "_polled",
        "_ticks",
        "chars",
        "entries",
        "first_problem",
        "dropped",
        "incomplete_tail",
        "keep_newest",
        "lenient",
        "max_chars",
        "max_entries",
        "progress",
        "skipped",
        "source",
        "total",
    )

    def __init__(
        self,
        *,
        max_entries: int,
        max_chars: int,
        lenient: bool,
        progress: Progress | None,
        source: LineSource | None = None,
        total: int = 0,
        keep_newest: bool = False,
    ) -> None:
        self.max_entries = check_limit(max_entries, "max_entries")
        self.max_chars = check_limit(max_chars, "max_chars")
        self.lenient = bool(lenient)
        self.keep_newest = bool(keep_newest)
        self.progress = progress
        self.source = source
        self.entries: list[LogEntry] | deque[LogEntry] = deque() if self.keep_newest else []
        self.chars = 0
        self.dropped = 0
        self.skipped = 0
        self.first_problem: str | None = None
        self.incomplete_tail = False
        self.total = total
        self._ticks = 0
        self._polled = 0

    @property
    def full(self) -> bool:
        """Whether one more entry would fail the read (never with ``keep_newest``)."""
        return not self.keep_newest and len(self.entries) >= self.max_entries

    @property
    def max_records(self) -> int:
        """The most records worth reading: unbounded with ``keep_newest``."""
        return sys.maxsize if self.keep_newest else self.max_entries + 1

    def add(self, entry: LogEntry, line: int | None = None) -> None:
        if self.full:
            raise LimitError(f"more than {self.max_entries:,} entries", line=line)
        weight = entry_weight(entry)
        if not self.keep_newest and self.chars + weight > self.max_chars:
            raise LimitError(f"the timeline holds more than {self.max_chars:,} characters of text", line=line)
        self.chars += weight
        self.entries.append(entry)
        if self.keep_newest:
            entries = self.entries
            while len(entries) > self.max_entries or self.chars > self.max_chars:
                self.chars -= entry_weight(entries.popleft())  # type: ignore[union-attr]
                self.dropped += 1
        self.tick()

    def skip(self, problem: ParseError) -> None:
        """Skip a record in lenient mode; re-raise the problem otherwise."""
        if not self.lenient:
            raise problem
        self.skipped += 1
        if self.first_problem is None:
            self.first_problem = str(problem)
        self.tick()

    def tick(self) -> None:
        """Count a unit of work (a line, a record, a chunk) and report progress now and then.

        Progress is reported every :data:`_PROGRESS_EVERY` ticks and whenever
        :data:`_PROGRESS_BYTES` more bytes were read since the last report; the callback
        may raise :class:`~.errors.Cancelled`.
        """
        self._ticks += 1
        progress = self.progress
        if progress is None:
            return
        source = self.source
        if self._ticks % _PROGRESS_EVERY == 0 or (
            source is not None and source.bytes_read - self._polled >= _PROGRESS_BYTES
        ):
            done = source.bytes_read if source is not None else len(self.entries)
            if source is not None:
                self._polled = done
            progress(done, max(self.total, done))

    def result(self, fmt: str, origin: float | None = None) -> ReadResult:
        reason = None
        if self.dropped:
            if len(self.entries) >= self.max_entries:
                reason = f"more than {self.max_entries:,} entries"
            else:
                reason = f"more than {self.max_chars:,} characters of text"
        return ReadResult(
            fmt,
            list(self.entries),
            self.skipped,
            self.first_problem,
            self.incomplete_tail,
            origin,
            dropped=self.dropped,
            dropped_reason=reason,
            chars=self.chars,
        )


# --------------------------------------------------------------------- JSON

_TOO_DEEP = f"the JSON nesting is deeper than {MAX_JSON_DEPTH} levels"
# A string literal (the closing quote is optional, so an unterminated string can never
# make the scan restart and go quadratic) or the start of an array or object.  One match
# takes at most _JSON_ESCAPES escape sequences, which bounds the regular expression
# engine's backtracking stack; _JSON_STRING_REST continues a longer string in steps.
_JSON_ESCAPES = 1024
_JSON_SCAN = re.compile(
    r'(?P<string>"[^"\\]*(?:\\.[^"\\]*){0,%d}(?P<close>")?)|(?P<open>[\[{])' % _JSON_ESCAPES, re.DOTALL
)
_JSON_STRING_REST = re.compile(r'[^"\\]*(?:\\.[^"\\]*){0,%d}(?P<close>")?' % _JSON_ESCAPES, re.DOTALL)
_ENTRY_KEYS = frozenset(("timestamp", "level", "logger", "message", "session", "thread", "sequence", "stack_trace"))


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ParseError(f"duplicate key {short_repr(key)}")
        result[key] = value
    return result


def _reject_constant(name: str) -> Any:
    raise ParseError(f"{name} is not a valid JSON number")


def _parse_int(text: str) -> int:
    if len(text) > MAX_NUMBER_CHARS:
        raise ParseError(f"an integer literal is longer than {MAX_NUMBER_CHARS} characters")
    return int(text)


def _parse_float(text: str) -> float:
    if len(text) > MAX_NUMBER_CHARS:
        raise ParseError(f"a number literal is longer than {MAX_NUMBER_CHARS} characters")
    value = float(text)
    if not math.isfinite(value):
        raise ParseError(f"the number {text} is out of range")
    return value


_SCAN_TICK = 1 << 16  # matches between two ``tick`` calls of the container count


def _count_containers(text: str, limit: int, tick: Callable[[int], None] | None = None) -> int:
    """Arrays and objects in ``text`` (brackets inside strings do not count), up to ``limit + 1``.

    Counting brackets is an upper bound that settles almost every document at C
    speed; only when it is exceeded are the brackets inside string literals
    discounted, stopping at the first one too many.  A string with more than
    :data:`_JSON_ESCAPES` escape sequences is skipped in several bounded matches, so
    the memory one match needs does not grow with the escapes in the text.
    ``tick(position)`` is called every :data:`_SCAN_TICK` matches of that slower scan
    (for progress and cancellation; it may raise).
    """
    rough = text.count("[") + text.count("{")
    if rough <= limit:
        return rough
    count = 0
    pos = 0
    size = len(text)
    steps = 0
    escaped = 0
    while True:
        for found in _JSON_SCAN.finditer(text, pos):
            steps += 1
            if tick is not None and steps % _SCAN_TICK == 0:
                tick(found.end())
            if found.lastgroup == "open":
                count += 1
                if count > limit:
                    return count
            elif found.start("close") < 0 and found.end() < size:
                break  # a string with more escape sequences than one match takes
        else:
            return count
        pos = found.end()
        while True:
            start = pos
            rest = _JSON_STRING_REST.match(text, pos)  # never None: it matches the empty string too
            pos = rest.end()  # type: ignore[union-attr]
            escaped += 1  # a match takes up to _JSON_ESCAPES escape sequences: tick more often
            if tick is not None and escaped % 64 == 0:
                tick(pos)
            # Stop at the closing quote, at the end, or at a lone backslash that ends the text.
            if rest.start("close") >= 0 or pos >= size or pos == start:  # type: ignore[union-attr]
                break


def _check_containers(text: str, limit: int, tick: Callable[[int], None] | None = None) -> None:
    """Refuse a document with more than ``limit`` arrays and objects before parsing it.

    Empty containers cost far more memory than the bytes that spell them, so this
    bounds what :func:`json.loads` may allocate.
    """
    count = _count_containers(text, limit) if tick is None else _count_containers(text, limit, tick)
    if count > limit:
        raise ParseError(f"the JSON document has more than {limit} arrays and objects")


def _check_depth(value: Any, level: int = 1) -> None:
    """Reject a parsed value that nests deeper than :data:`MAX_JSON_DEPTH` (iteratively)."""
    pending = [(value, level)]
    while pending:
        item, depth = pending.pop()
        if depth > MAX_JSON_DEPTH:
            raise ParseError(_TOO_DEEP)
        children = item.values() if isinstance(item, dict) else item
        pending.extend((child, depth + 1) for child in children if isinstance(child, (list, dict)))


def _decoder() -> json.JSONDecoder:
    return json.JSONDecoder(
        object_pairs_hook=_object_pairs,
        parse_constant=_reject_constant,
        parse_float=_parse_float,
        parse_int=_parse_int,
    )


def _loads(text: str, *, max_containers: int | None = None, tick: Callable[[int], None] | None = None) -> Any:
    """Parse one JSON text strictly; the nesting limit is checked before anything else.

    ``tick(position)`` is called while the containers are counted and once before the
    text is parsed (for progress and cancellation; it may raise).
    """
    try:
        if max_containers is not None:
            _check_containers(text, max_containers, tick)
        if tick is not None:
            tick(0)
        value = json.loads(
            text,
            object_pairs_hook=_object_pairs,
            parse_constant=_reject_constant,
            parse_float=_parse_float,
            parse_int=_parse_int,
        )
    except ParseError:
        raise
    except RecursionError:
        raise ParseError(_TOO_DEEP) from None
    except MemoryError:
        raise LimitError("the JSON document is too large to read") from None
    except json.JSONDecodeError as exc:
        raise _Truncated(f"invalid JSON: {exc.msg}", line=exc.lineno, offset=exc.pos) from None
    except ValueError as exc:
        raise ParseError(f"invalid JSON: {exc}") from None
    if isinstance(value, (list, dict)):
        _check_depth(value)
    return value


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "an array"
    return "an object"


def _string(item: dict[str, Any], key: str, *, required: bool) -> str:
    if key not in item:
        if required:
            raise ParseError(f"missing {key!r}")
        return ""
    value = item[key]
    if not isinstance(value, str):
        raise ParseError(f"{key!r} must be a string, found {_json_type(value)}")
    return value


def _optional_int(item: dict[str, Any], key: str) -> int | None:
    value = item.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ParseError(f"{key!r} must be a non-negative integer or null, found {_json_type(value)}")
    return value


def _entry_from_object(item: Any) -> LogEntry:
    if not isinstance(item, dict):
        raise ParseError(f"expected an object, found {_json_type(item)}")
    if "timestamp" not in item:
        raise ParseError("missing 'timestamp'")
    timestamp = item["timestamp"]
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        raise ParseError(f"'timestamp' must be a number, found {_json_type(timestamp)}")
    level = _string(item, "level", required=True)
    message = _string(item, "message", required=True)
    logger = _string(item, "logger", required=False)
    session = item.get("session", "")
    if isinstance(session, int) and not isinstance(session, bool):
        session = str(session)
    elif not isinstance(session, str):
        raise ParseError(f"'session' must be a string, found {_json_type(session)}")
    thread = _optional_int(item, "thread")
    sequence = _optional_int(item, "sequence")
    trace = _string(item, "stack_trace", required=False)
    try:
        return LogEntry(timestamp, level, logger, message, session, thread=thread, stack_trace=trace, sequence=sequence)
    except (TypeError, ValueError) as exc:
        raise ParseError(str(exc)) from None


def _document_entries(document: Any) -> list[Any]:
    if isinstance(document, list):
        return document
    if isinstance(document, dict):
        _check_header(document)
        if "entries" not in document:
            raise ParseError("missing 'entries'")
        items = document["entries"]
        if not isinstance(items, list):
            raise ParseError(f"'entries' must be an array, found {_json_type(items)}")
        return items
    raise ParseError(f"the top-level value must be an object or an array, found {_json_type(document)}")


def _check_header(document: Mapping[str, Any]) -> None:
    name = document.get("format", FORMAT_NAME)
    if name != FORMAT_NAME:
        raise ParseError(f"not a Log Timeline document (format {short_repr(name)})")
    version = document.get("version", FORMAT_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) or version != FORMAT_VERSION:
        raise ParseError(f"unsupported document version {short_repr(version)}")


def read_json(
    data: BytesLike | str,
    *,
    max_entries: int = MAX_ENTRIES,
    max_bytes: int = MAX_INPUT_BYTES,
    max_chars: int = MAX_TEXT_CHARS,
    progress: Progress | None = None,
    keep_newest: bool = False,
) -> ReadResult:
    """Read a whole Log Timeline JSON document, or a bare JSON array of entry objects.

    A document's ``format`` must be ``"log-timeline"`` and its ``version`` 1 when
    present.  Besides ``max_entries``, a document may contain at most
    ``4 * max_entries + 1024`` arrays and objects in total (the input size bounds
    them too).  With ``keep_newest`` only the newest entries that fit the limits
    are converted and kept, and the bound is ``4 * max(max_entries, MAX_ENTRIES) + 1024``
    (a document with more entries than are kept must still be readable).
    """
    collector = _Collector(
        max_entries=max_entries, max_chars=max_chars, lenient=False, progress=progress, keep_newest=keep_newest
    )
    text = decode_utf8(data, max_bytes=max_bytes)
    size = len(text)

    def scanning(position: int) -> None:  # a chance to cancel before and while a large document is checked
        progress(position, size)  # type: ignore[misc]

    containers = 4 * (max(max_entries, MAX_ENTRIES) if keep_newest else max_entries) + 1024
    document = _loads(text, max_containers=containers, tick=None if progress is None else scanning)
    del text
    items = _document_entries(document)
    first = 0
    if len(items) > max_entries:
        if not keep_newest:
            raise LimitError(f"{len(items)} entries exceed the limit of {max_entries}")
        first = len(items) - max_entries
        collector.dropped = first
    collector.total = len(items)
    for index, item in enumerate(items[first:], first + 1):
        try:
            entry = _entry_from_object(item)
        except ParseError as exc:
            raise ParseError(f"entry {index}: {exc.reason}") from None
        collector.add(entry)
    return collector.result("json")


def from_json(
    data: BytesLike | str, *, max_entries: int = MAX_ENTRIES, max_bytes: int = MAX_INPUT_BYTES
) -> list[LogEntry]:
    """The entries of a Log Timeline JSON document (see :func:`read_json`)."""
    return read_json(data, max_entries=max_entries, max_bytes=max_bytes).entries


class _JsonStream:
    """Incremental access to the decoded text of a large JSON document."""

    __slots__ = ("_decoder", "_json", "_source", "_tick", "chars_before", "eof", "lines_before", "pos", "text")

    def __init__(self, source: LineSource, tick: Callable[[], None] | None = None) -> None:
        self._source = source
        self._tick = tick
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._json = _decoder()
        self.text = ""
        self.pos = 0
        self.chars_before = 0
        self.lines_before = 0
        self.eof = False

    def more(self, wanted: int) -> bool:
        """Decode more input until ``wanted`` characters are buffered past ``pos``."""
        while len(self.text) - self.pos < wanted and not self.eof:
            raw = self._source.read_chunk(max(wanted, 1 << 16))
            if self._tick is not None:
                self._tick()  # progress, and a chance to notice a cancellation, for every chunk
            try:
                piece = self._decoder.decode(raw, final=not raw)
            except UnicodeDecodeError:
                raise ParseError("invalid UTF-8", offset=self.chars_before + len(self.text)) from None
            if not raw:
                self.eof = True
            if self.pos > (1 << 20):
                self.chars_before += self.pos
                self.lines_before += self.text.count("\n", 0, self.pos)
                self.text = self.text[self.pos :]
                self.pos = 0
            self.text += piece
        return len(self.text) - self.pos >= wanted

    def where(self, pos: int) -> dict[str, int]:
        return {"line": self.lines_before + self.text.count("\n", 0, pos) + 1, "offset": self.chars_before + pos}

    def error(self, reason: str, pos: int | None = None) -> ParseError:
        return ParseError(f"invalid JSON: {reason}", **self.where(self.pos if pos is None else pos))

    def skip_whitespace(self) -> None:
        while True:
            text = self.text
            # One C-level match over the buffered text, which more() keeps bounded.
            pos = _JSON_SPACE.match(text, self.pos).end()  # type: ignore[union-attr]
            self.pos = pos
            if pos < len(text) or not self.more(1):
                return

    def peek(self) -> str:
        self.skip_whitespace()
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def expect(self, chars: str, what: str) -> str:
        char = self.peek()
        if not char or char not in chars:
            raise self.error(f"Expecting {what}")
        self.pos += 1
        return char

    def value(self) -> tuple[Any, str]:
        """The next JSON value and its source text (at most :data:`MAX_VALUE_CHARS` long)."""
        self.skip_whitespace()
        lookahead = MAX_NUMBER_CHARS + 2
        while True:
            start = self.pos
            try:
                value, end = self._json.raw_decode(self.text, start)
            except ParseError:
                raise
            except RecursionError:
                raise ParseError(_TOO_DEEP, **self.where(start)) from None
            except MemoryError:
                raise LimitError("a JSON value is too large to read", **self.where(start)) from None
            except json.JSONDecodeError as exc:
                # Only an error at the end of the buffered text (or a string still open
                # there) may be the buffer's end; any other one is a real syntax error.
                at_end = exc.pos >= len(self.text) - lookahead or exc.msg.startswith("Unterminated string")
                if at_end and self._grow(start):
                    continue
                raise ParseError(f"invalid JSON: {exc.msg}", **self.where(exc.pos)) from None
            except ValueError as exc:  # pragma: no cover - the decoder raises no other ValueError today
                raise ParseError(f"invalid JSON: {exc}", **self.where(start)) from None
            if end + lookahead > len(self.text) and self._grow(start):
                continue  # a number could continue past the buffered text
            if end - start > MAX_VALUE_CHARS:
                raise LimitError(f"a JSON value is longer than {MAX_VALUE_CHARS} characters", **self.where(start))
            self.pos = end
            return value, self.text[start:end]

    def _grow(self, start: int) -> bool:
        buffered = len(self.text) - start
        if self.eof:
            return False
        if buffered > MAX_VALUE_CHARS:
            raise LimitError(f"a JSON value is longer than {MAX_VALUE_CHARS} characters", **self.where(start))
        # Never buffer much more than the longest value allowed (plus a number's look-ahead).
        self.more(min(max(2 * buffered, 1 << 16), MAX_VALUE_CHARS + MAX_NUMBER_CHARS + 3))
        return True


def _stream_json(source: LineSource, collector: _Collector) -> None:
    """Read a JSON document entry by entry (for files too large to parse at once).

    Only the entries and the ``format`` and ``version`` members are kept; any other
    top-level member is parsed (so the document is still checked) and dropped.  At
    most :data:`MAX_JSON_MEMBERS` members whose names add up to at most
    :data:`MAX_VALUE_CHARS` characters are accepted.
    """
    stream = _JsonStream(source, collector.tick)
    limit = 4 * collector.max_entries + 1024
    containers = 1

    def parsed(level: int) -> Any:
        nonlocal containers
        value, text = stream.value()
        if isinstance(value, (list, dict)):
            if collector.keep_newest:
                containers = 1  # only what is kept counts, and that is one value at a time
            containers += _count_containers(text, limit)
            if containers > limit:
                raise ParseError(f"the JSON document has more than {limit} arrays and objects")
            _check_depth(value, level)
        return value

    def entries(level: int, *, counted: bool) -> None:
        nonlocal containers
        stream.expect("[", "'['")
        containers += 0 if counted else 1
        if stream.peek() == "]":
            stream.pos += 1
            return
        index = 0
        while True:
            index += 1
            if collector.full:
                raise LimitError(f"more than {collector.max_entries:,} entries")
            item = parsed(level)
            try:
                entry = _entry_from_object(item)
            except ParseError as exc:
                raise ParseError(f"entry {index}: {exc.reason}") from None
            collector.add(entry)
            if stream.expect(",]", "',' delimiter") == "]":
                return

    first = stream.peek()
    if first == "[":
        entries(2, counted=True)
    elif first == "{":
        stream.pos += 1
        seen: dict[str, Any] = {}  # every member name; a value only for "format" and "version"
        key_chars = 0
        if stream.peek() == "}":
            stream.pos += 1
        else:
            while True:
                if stream.peek() != '"':
                    raise stream.error("Expecting property name enclosed in double quotes")
                key, _ = stream.value()
                if key in seen:
                    raise ParseError(f"duplicate key {short_repr(key)}")
                if len(seen) >= MAX_JSON_MEMBERS:
                    raise LimitError(f"the JSON document has more than {MAX_JSON_MEMBERS:,} top-level members")
                key_chars += len(key)
                if key_chars > MAX_VALUE_CHARS:
                    raise LimitError(f"the names of the JSON document's members are longer than {MAX_VALUE_CHARS} characters")
                stream.expect(":", "':' delimiter")
                if key == "entries" and stream.peek() == "[":
                    seen[key] = None
                    entries(3, counted=False)
                else:
                    value = parsed(2)
                    if key == "entries":
                        raise ParseError(f"'entries' must be an array, found {_json_type(value)}")
                    seen[key] = value if key in ("format", "version") else None
                    del value  # an unknown member is not kept
                if key in ("format", "version"):
                    _check_header(seen)
                if stream.expect(",}", "',' delimiter") == "}":
                    break
        _check_header(seen)
        if "entries" not in seen:
            raise ParseError("missing 'entries'")
    elif not first:
        raise stream.error("Expecting value")
    else:
        value = parsed(1)
        raise ParseError(f"the top-level value must be an object or an array, found {_json_type(value)}")
    if stream.peek():
        raise stream.error("Extra data")


# ----------------------------------------------------------- JSON Lines


def read_jsonl(
    data: Source,
    *,
    max_entries: int = MAX_ENTRIES,
    max_bytes: int = MAX_INPUT_BYTES,
    max_line_bytes: int = MAX_LINE_BYTES,
    max_chars: int = MAX_TEXT_CHARS,
    lenient: bool = False,
    allow_incomplete_tail: bool = False,
    progress: Progress | None = None,
    total: int = 0,
    keep_newest: bool = False,
) -> ReadResult:
    """Read JSON Lines: one entry object per LF-terminated line; blank lines are skipped."""
    check_limit(max_line_bytes, "max_line_bytes")
    source = LineSource(data, max_bytes=max_bytes)
    collector = _Collector(
        max_entries=max_entries,
        max_chars=max_chars,
        lenient=lenient,
        progress=progress,
        source=source,
        total=total,
        keep_newest=keep_newest,
    )
    number = 0
    while True:
        number += 1
        try:
            found = source.read_line(max_length=max_line_bytes)
        except ParseError as exc:
            if not lenient or not isinstance(exc, LineTooLong):  # a reading problem skips no line
                raise ParseError(exc.reason, line=number) from None
            collector.skip(ParseError(exc.reason, line=number))
            source.skip_line(on_chunk=collector.tick)
            continue
        if found is None:
            return collector.result("jsonl")
        collector.tick()  # every line, so a file of blank lines can be cancelled too
        raw, terminator = found
        if not raw.strip(_JSON_WHITESPACE):
            continue
        if collector.full:
            raise LimitError(f"more than {collector.max_entries:,} entries", line=number)
        try:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise _Truncated("invalid UTF-8") from None
            entry = _entry_from_object(_loads(text))
        except ParseError as exc:
            problem = type(exc)(exc.reason, line=number)
            if allow_incomplete_tail and not terminator and isinstance(exc, _Truncated) and source.eof():
                collector.incomplete_tail = True
                continue
            collector.skip(problem)
            continue
        collector.add(entry, number)


def from_jsonl(
    data: Source,
    *,
    max_entries: int = MAX_ENTRIES,
    max_bytes: int = MAX_INPUT_BYTES,
    max_line_bytes: int = MAX_LINE_BYTES,
) -> list[LogEntry]:
    """The entries of JSON Lines input (strict; see :func:`read_jsonl`)."""
    return read_jsonl(data, max_entries=max_entries, max_bytes=max_bytes, max_line_bytes=max_line_bytes).entries


# ---------------------------------------------------------------------- CSV


def _csv_fields(record: bytes, *, base: int, line: int, max_fields: int, max_field_bytes: int) -> tuple[list[str], int, int]:
    """Parse the fields of the record at the start of ``record``.

    Returns ``(fields, bytes used, line after the record)``; ``base`` is the absolute
    offset of ``record`` in the input, for error messages.

    A quoted field is found with ``bytes.find`` and ``bytes.replace`` over a window of
    at most ``2 * max_field_bytes + 2`` bytes (escaped text longer than twice the limit
    cannot unescape to the limit or less), so its cost is bounded by the field limit
    and no regular expression has to backtrack over doubled quotes.
    """
    reader = ByteReader(record)
    data = reader.data
    first_line = line
    fields: list[str] = []
    while True:
        start = reader.pos
        if len(fields) >= max_fields:
            raise ParseError(f"a record has more than {max_fields} fields", line=first_line, offset=base + start)
        if reader.startswith(b'"'):
            begin = start + 1
            limit = min(len(data), begin + 2 * max_field_bytes + 2)
            close = data.find(b'"', begin, limit)
            if 0 <= close < limit - 1 and data[close + 1] == 0x22:
                # Pair doubled quotes left to right with a same-length placeholder, so the
                # indices stay aligned and the first quote left over is the closing one.
                rest = data[close:limit].replace(b'""', b"\0\0").find(b'"')
                close = -1 if rest < 0 else close + rest
            if close < 0 or (close == limit - 1 and limit < len(data) and data[limit] == 0x22):
                # No closing quote in the window, or the window edge cuts a doubled quote.
                if limit < len(data):
                    raise ParseError(f"a field is longer than {max_field_bytes} bytes", line=first_line, offset=base + start)
                raise ParseError("unterminated quoted field", line=line, offset=base + start)
            raw = data[begin:close]
            reader.seek(close + 1)
            line += raw.count(b"\n") + raw.count(b"\r") - raw.count(b"\r\n")
            raw = raw.replace(b'""', b'"')
            if not (reader.eof() or reader.startswith(b",") or reader.startswith(b"\r") or reader.startswith(b"\n")):
                raise ParseError("unexpected character after a closing quote", line=line, offset=base + reader.pos)
        else:
            found = reader.match(_UNQUOTED)
            raw = b"" if found is None else found.group()
            if reader.startswith(b'"'):
                raise ParseError("a quote character inside an unquoted field", line=line, offset=base + reader.pos)
        if len(raw) > max_field_bytes:
            raise ParseError(f"a field is longer than {max_field_bytes} bytes", line=first_line, offset=base + start)
        try:
            fields.append(raw.decode("utf-8"))
        except UnicodeDecodeError:
            raise ParseError("invalid UTF-8 in a field", line=first_line, offset=base + start) from None
        if reader.startswith(b","):
            reader.skip(1)
            continue
        if reader.startswith(b"\r\n"):
            reader.skip(2)
            line += 1
        elif not reader.eof():
            reader.skip(1)
            line += 1
        return fields, reader.pos, line


class _RecordTooLong(ParseError):
    """A CSV record (or one of its lines) longer than the record limit."""


def _iter_csv_records(
    source: LineSource,
    *,
    max_records: int,
    max_fields: int,
    max_field_bytes: int,
    max_record_bytes: int,
    on_error: Callable[[ParseError, bool], None] | None = None,
    resync: bool = False,
    on_line: Callable[[], None] | None = None,
) -> Any:
    """Yield ``(first line, fields, unterminated)`` for every record.

    Records are assembled line by line: a record ends at the first line break
    outside quotes, so only one record is held in memory at a time.
    ``unterminated`` is true for a last record without a line break.
    ``on_error(problem, unterminated)`` is called for a record that cannot be parsed
    (it may re-raise); without it, the problem is raised.  With ``resync`` only the
    first line of a broken record is dropped and reading starts again on the next
    line, so a stray quote cannot swallow the records after it, and a record that
    grows past ``max_record_bytes`` is reported to ``on_error`` and dropped the same
    way (a single line that long is skipped up to its line break).  ``on_line()`` is
    called for every line taken (for progress; it may raise).
    """
    pending: deque[tuple[int, bytes, bytes]] = deque()

    def next_line() -> tuple[int, bytes, bytes] | None:
        if on_line is not None:
            on_line()
        if pending:
            return pending.popleft()
        offset = source.offset
        try:
            found = source.read_line(max_length=max_record_bytes, cr=True)
        except LineTooLong:  # a reading problem is raised as it is: no record is skipped for it
            raise _RecordTooLong(f"a record is longer than {max_record_bytes} bytes", line=line, offset=offset) from None
        return None if found is None else (offset, found[0], found[1])

    skip_long = on_error is not None and resync
    line = 1
    count = 0
    while True:
        try:
            first = next_line()
        except _RecordTooLong as exc:
            if not skip_long:
                raise
            on_error(exc, False)  # type: ignore[misc]
            source.skip_line(cr=True, on_chunk=on_line)
            line += 1
            continue
        if first is None:
            return
        start, content, terminator = first
        if not content:
            line += 1  # an empty line
            continue
        if count >= max_records:
            raise LimitError(f"more than {max_records} records", line=line)
        pieces = [first]
        size = len(content) + len(terminator)
        quotes = content.count(b'"')
        too_long: ParseError | None = None
        while quotes % 2 and terminator:
            try:
                following = next_line()
            except _RecordTooLong as exc:
                too_long = exc  # the line stays unread: it is read again after the resync
                break
            if following is None:
                break
            pieces.append(following)
            _, content, terminator = following
            size += len(content) + len(terminator)
            quotes += content.count(b'"')
            if size > max_record_bytes:
                too_long = ParseError(f"a record is longer than {max_record_bytes} bytes", line=line, offset=start)
                break
        if too_long is not None:
            if not skip_long:
                raise too_long
            on_error(too_long, False)  # type: ignore[misc]
            line += 1  # drop only the first line, as for any other broken record
            pending.extendleft(reversed(pieces[1:]))  # at most max_record_bytes, read again in order
            continue
        record = b"".join(part for _, text, end in pieces for part in (text, end))
        at_end = not terminator and source.eof() and not pending
        used = 0
        while used < len(record):
            try:
                fields, length, after = _csv_fields(
                    record[used:], base=start + used, line=line, max_fields=max_fields, max_field_bytes=max_field_bytes
                )
            except ParseError as exc:
                if on_error is None:
                    raise
                if resync and len(pieces) > 1 and used == 0:
                    on_error(exc, False)
                    line += 1 if pieces[0][2] else 0
                    pending.extendleft(reversed(pieces[1:]))  # read again, in order, in O(1) each
                    break
                line += record.count(b"\n", used) + record.count(b"\r", used) - record.count(b"\r\n", used)
                on_error(exc, at_end)
                break
            count += 1
            yield line, fields, at_end and used + length >= len(record)
            line = after
            used += length
            if used < len(record) and count >= max_records:
                raise LimitError(f"more than {max_records} records", line=line)


def parse_csv_records(
    data: Source,
    *,
    max_records: int = MAX_ENTRIES + 1,
    max_fields: int = MAX_COLUMNS,
    max_field_bytes: int = MAX_FIELD_BYTES,
    max_bytes: int = MAX_INPUT_BYTES,
) -> list[tuple[int, list[str]]]:
    """Split RFC 4180 CSV into records of decoded fields, each with its first line number.

    Records end with CRLF, LF or CR, and the last one needs no line break.  Empty
    lines are skipped.  Quoted fields may contain commas, line breaks and doubled
    quotes.  A quote inside an unquoted field, text after a closing quote, an
    unterminated quote and invalid UTF-8 are errors.
    """
    check_limit(max_records, "max_records")
    check_limit(max_fields, "max_fields")
    check_limit(max_field_bytes, "max_field_bytes")
    source = LineSource(data, max_bytes=max_bytes)
    records = _iter_csv_records(
        source,
        max_records=max_records,
        max_fields=max_fields,
        max_field_bytes=max_field_bytes,
        max_record_bytes=max(MAX_RECORD_BYTES, max_field_bytes * 2 + 16),
    )
    return [(line, fields) for line, fields, _ in records]


def _unprotect(value: str) -> str:
    """Undo :func:`~.exporters.csv_field`'s formula protection prefix."""
    if len(value) >= 2 and value[0] == "'" and value[1] in FORMULA_PREFIXES:
        return value[1:]
    return value


def _csv_timestamp(text: str) -> float:
    value = text.strip()
    if len(value) > MAX_NUMBER_CHARS or _NUMBER.fullmatch(value) is None:
        raise ParseError(f"invalid timestamp {short_repr(text)}")
    number = float(value)
    if not math.isfinite(number):
        raise ParseError(f"the timestamp {short_repr(text)} is out of range")
    return number


def _csv_int(text: str, name: str) -> int | None:
    value = text.strip()
    if not value:
        return None
    if _DIGITS.fullmatch(value) is None:
        raise ParseError(f"invalid {name} {short_repr(text)}")
    return int(value)


def read_csv(
    data: Source,
    *,
    protect_formulas: bool = True,
    max_entries: int = MAX_ENTRIES,
    max_bytes: int = MAX_INPUT_BYTES,
    max_chars: int = MAX_TEXT_CHARS,
    lenient: bool = False,
    allow_incomplete_tail: bool = False,
    progress: Progress | None = None,
    total: int = 0,
    keep_newest: bool = False,
) -> ReadResult:
    """Read CSV written by :func:`~.exporters.to_csv` (or compatible).

    ``protect_formulas`` must match the setting used for writing; with it, a leading
    ``'`` that precedes one of the protected characters is removed.
    """
    source = LineSource(data, max_bytes=max_bytes)
    collector = _Collector(
        max_entries=max_entries,
        max_chars=max_chars,
        lenient=lenient,
        progress=progress,
        source=source,
        total=total,
        keep_newest=keep_newest,
    )
    header: list[str] | None = None

    def on_error(problem: ParseError, unterminated: bool) -> None:
        if header is None:
            raise problem  # without a header row nothing can be read
        if allow_incomplete_tail and unterminated:
            collector.incomplete_tail = True
            return
        collector.skip(problem)

    records = _iter_csv_records(
        source,
        max_records=collector.max_records,
        max_fields=MAX_COLUMNS,
        max_field_bytes=MAX_FIELD_BYTES,
        max_record_bytes=MAX_RECORD_BYTES,
        on_error=on_error if (lenient or allow_incomplete_tail) else None,
        resync=lenient,
        on_line=collector.tick,
    )
    header_line = 0
    for header_line, header, _ in records:
        break
    if header is None:
        raise ParseError("the CSV input has no header row")
    columns: dict[str, int] = {}
    for index, name in enumerate(header):
        key = name.strip().lower()
        if key in _KNOWN_COLUMNS:
            if key in columns:
                raise ParseError(f"duplicate column {key!r}", line=header_line)
            columns[key] = index
    missing = [name for name in _REQUIRED_COLUMNS if name not in columns]
    if missing:
        raise ParseError("missing column(s): " + ", ".join(missing), line=header_line)
    width = len(header)

    def cell(fields: list[str], name: str) -> str:
        if name not in columns:
            return ""
        value = fields[columns[name]]
        return _unprotect(value) if protect_formulas else value

    for line, fields, unterminated in records:
        try:
            if len(fields) != width:
                raise ParseError(f"expected {width} fields, found {len(fields)}", line=line)
            timestamp = _csv_timestamp(fields[columns["timestamp"]])
            entry = LogEntry(
                timestamp,
                cell(fields, "level"),
                cell(fields, "logger"),
                cell(fields, "message"),
                cell(fields, "session"),
                thread=_csv_int(cell(fields, "thread"), "thread id"),
                stack_trace=cell(fields, "stack_trace"),
                sequence=_csv_int(cell(fields, "sequence"), "sequence number"),
            )
        except (ParseError, TypeError, ValueError) as exc:
            reason = exc.reason if isinstance(exc, ParseError) else str(exc)
            on_error(ParseError(reason, line=line), unterminated)
            continue
        collector.add(entry, line)
    return collector.result("csv")


def from_csv(
    data: Source,
    *,
    protect_formulas: bool = True,
    max_entries: int = MAX_ENTRIES,
    max_bytes: int = MAX_INPUT_BYTES,
) -> list[LogEntry]:
    """The entries of CSV input (strict; see :func:`read_csv`)."""
    return read_csv(data, protect_formulas=protect_formulas, max_entries=max_entries, max_bytes=max_bytes).entries


# --------------------------------------------------------------------- text


def read_text(
    data: Source,
    *,
    max_entries: int = MAX_ENTRIES,
    max_bytes: int = MAX_INPUT_BYTES,
    max_line_bytes: int = MAX_LINE_BYTES,
    max_chars: int = MAX_TEXT_CHARS,
    lenient: bool = False,
    allow_incomplete_tail: bool = False,
    progress: Progress | None = None,
    total: int = 0,
    keep_newest: bool = False,
) -> ReadResult:
    """Read a text export or text log file (see :mod:`.textformat`).

    ``#`` lines and blank lines before the first record are a header; a
    ``# Time origin: <time>`` line there sets the origin of relative times.
    """
    check_limit(max_line_bytes, "max_line_bytes")
    source = LineSource(data, max_bytes=max_bytes)
    collector = _Collector(
        max_entries=max_entries,
        max_chars=max_chars,
        lenient=lenient,
        progress=progress,
        source=source,
        total=total,
        keep_newest=keep_newest,
    )
    origin: float | None = None
    builder: TextRecordBuilder | None = None
    started = False
    skipping = False
    number = 0

    def finish() -> None:
        nonlocal builder
        if builder is not None:
            current, builder = builder, None
            try:
                entry = current.build()
            except ParseError as exc:
                collector.skip(exc)
                return
            collector.add(entry, current.line)

    def discard() -> None:
        nonlocal builder
        builder = None  # a record with a line that cannot be read is skipped whole, never kept shortened

    while True:
        number += 1
        try:
            found = source.read_line(max_length=max_line_bytes)
        except ParseError as exc:
            if not isinstance(exc, LineTooLong):  # a reading problem skips no line
                raise ParseError(exc.reason, line=number) from None
            collector.skip(ParseError(exc.reason, line=number))
            source.skip_line(on_chunk=collector.tick)
            discard()  # the record the line belongs to is skipped with it, as are its remaining lines
            skipping = True
            continue
        if found is None:
            break
        collector.tick()  # every line: header, skipped and continuation lines too
        raw, terminator = found
        last = not terminator and source.eof()
        try:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise ParseError("invalid UTF-8") from None
            if not started and (not text.strip() or text.startswith("#")):
                label = text[1:].strip()
                if label.startswith(ORIGIN_LABEL):
                    origin = parse_iso_time(label[len(ORIGIN_LABEL) :].split("(")[0])
                continue
            start = parse_record_start(text, origin) if RECORD_START.match(text) else None
        except ParseError as exc:
            if last and allow_incomplete_tail:
                collector.incomplete_tail = True
                break
            collector.skip(ParseError(exc.reason, line=number))
            if RECORD_START.match(raw.decode("utf-8", "replace")) is not None:
                finish()  # the line starts a new record: the one before it is complete
            else:
                discard()  # a line of the current record: the record is skipped with it
            skipping = True
            continue
        if start is not None:
            finish()
            started, skipping = True, False
            fields, first = start
            builder = TextRecordBuilder(fields, first, number)
            continue
        if skipping:
            continue
        if builder is None:
            if last and allow_incomplete_tail:
                collector.incomplete_tail = True
                break
            collector.skip(ParseError("not a timeline record", line=number))
            skipping = True
            continue
        try:
            builder.add(text)
        except ParseError as exc:
            if last and allow_incomplete_tail:
                collector.incomplete_tail = True
                break
            collector.skip(ParseError(exc.reason, line=number))
            finish()
            skipping = True
    finish()
    return collector.result("text", origin)


def from_text(data: Source, *, max_entries: int = MAX_ENTRIES, max_bytes: int = MAX_INPUT_BYTES) -> list[LogEntry]:
    """The entries of a text timeline (strict; see :func:`read_text`)."""
    return read_text(data, max_entries=max_entries, max_bytes=max_bytes).entries


# ------------------------------------------------------------------ dispatch


def _sniff_object(head: bytes) -> str:
    newline = head.find(b"\n")
    line = (head if newline < 0 else head[:newline]).rstrip(_JSON_WHITESPACE)
    if not line.endswith(b"}"):
        return "json"
    try:
        value = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return "json"
    return "jsonl" if isinstance(value, dict) and "entries" not in value else "json"


def _is_csv_header(line: bytes) -> bool:
    """Whether ``line`` looks like a CSV header row: a comma and a field named ``timestamp``.

    The row also ends at a CR (a CSV file may break its lines with CR alone), and a
    field counts once its spaces and quotes are stripped, case ignored.
    """
    row = line.split(b"\r", 1)[0]
    if b"," not in row or row.startswith(b"#"):
        return False
    text = row.decode("utf-8", "replace")
    return any(field.strip().strip('"').strip().lower() == "timestamp" for field in text.split(","))


def _sniff(head: bytes) -> str:
    head = head.lstrip(_JSON_WHITESPACE)
    if not head:
        return "jsonl"  # JSON Lines is the only format in which an empty file is valid
    if head.startswith(b"["):
        return "json"
    if head.startswith(b"{"):
        return _sniff_object(head)
    lines = head.split(b"\n")
    # A timeline record wins over the CSV rule: a text record (or a text export's
    # "#" header) may itself mention "timestamp" next to a comma.
    for raw in lines:
        text = raw.rstrip(b"\r").decode("utf-8", "replace")
        if not text.strip() or text.startswith("#"):
            continue
        if RECORD_START.match(text) is not None:
            return "text"
        break
    if _is_csv_header(lines[0]):
        return "csv"
    raise ParseError(
        "unrecognized format: expected a JSON document, JSON Lines, CSV with a header row or a Log Timeline text file"
    )


def detect_format(data: BytesLike | str, filename: str | None = None, *, max_bytes: int = MAX_INPUT_BYTES) -> str:
    """``"json"``, ``"jsonl"``, ``"csv"`` or ``"text"``: from the file extension, else from the content.

    Content rules: empty (or blank) input is an empty JSON Lines file; a document
    starting with ``[`` is JSON; one starting with ``{`` is JSON Lines when its first
    line is a complete object without an ``entries`` key, otherwise JSON; one whose
    first line that is neither blank nor a ``#`` comment starts like a timeline record
    is text; one whose first line contains a comma and a field named ``timestamp`` is
    CSV.  Anything else raises :class:`ParseError`.
    """
    extension = _extension_format(filename)
    if extension is not None:
        return extension
    return _sniff(open_reader(data, max_bytes=max_bytes).peek(SNIFF_BYTES))


def _extension_format(filename: str | None) -> str | None:
    if filename is None:
        return None
    if not isinstance(filename, str):
        raise TypeError(f"filename must be a str, not {type(filename).__name__}")
    return EXTENSIONS.get(os.path.splitext(filename)[1].lower())


def load_entries(
    data: BytesLike | str,
    fmt: str | None = None,
    *,
    filename: str | None = None,
    protect_formulas: bool = True,
    max_entries: int = MAX_ENTRIES,
    max_bytes: int = MAX_INPUT_BYTES,
) -> LoadResult:
    """Read entries in ``fmt`` (one of :data:`FORMATS`), detecting it when ``None``."""
    if fmt is None:
        fmt = detect_format(data, filename, max_bytes=max_bytes)
    if fmt == "json":
        entries = from_json(data, max_entries=max_entries, max_bytes=max_bytes)
    elif fmt == "jsonl":
        entries = from_jsonl(data, max_entries=max_entries, max_bytes=max_bytes)
    elif fmt == "csv":
        entries = from_csv(data, protect_formulas=protect_formulas, max_entries=max_entries, max_bytes=max_bytes)
    elif fmt == "text":
        entries = from_text(data, max_entries=max_entries, max_bytes=max_bytes)
    else:
        raise ValueError(f"unknown format {fmt!r}; expected one of {', '.join(FORMATS)}")
    return LoadResult(fmt, entries)


def read_stream(
    fmt: str,
    handle: BinaryIO,
    size: int,
    *,
    lenient: bool = False,
    allow_incomplete_tail: bool = True,
    max_entries: int = MAX_ENTRIES,
    max_chars: int = MAX_TEXT_CHARS,
    max_bytes: int = MAX_FILE_BYTES,
    progress: Progress | None = None,
    keep_newest: bool = False,
) -> ReadResult:
    """Read the timeline in ``handle``, a file opened in binary mode, as a stream.

    ``fmt`` is one of :data:`FORMATS` and ``size`` the file size (for progress
    reports, and to choose how a JSON document is read: one of up to
    :data:`MAX_INPUT_BYTES` is parsed as a whole, a larger one entry by entry).
    ``progress(bytes read, size)`` is called regularly and may raise
    :class:`~.errors.Cancelled`.  With ``keep_newest`` a file with more than
    ``max_entries`` entries or ``max_chars`` characters of text gives its newest
    entries that fit instead of a :class:`LimitError`.  Running out of memory is
    reported as a :class:`LimitError` too.
    """
    if fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}; expected one of {', '.join(FORMATS)}")
    check_limit(size, "size")
    try:
        return _read_stream(
            fmt,
            handle,
            size,
            lenient=lenient,
            allow_incomplete_tail=allow_incomplete_tail,
            max_entries=max_entries,
            max_chars=max_chars,
            max_bytes=max_bytes,
            progress=progress,
            keep_newest=keep_newest,
        )
    except MemoryError:
        raise LimitError("the file needs more memory than is available") from None


def _read_stream(
    fmt: str,
    handle: BinaryIO,
    size: int,
    *,
    lenient: bool,
    allow_incomplete_tail: bool,
    max_entries: int,
    max_chars: int,
    max_bytes: int,
    progress: Progress | None,
    keep_newest: bool,
) -> ReadResult:
    if fmt == "json":
        if size <= MAX_INPUT_BYTES:
            data = handle.read(MAX_INPUT_BYTES + 1)
            return read_json(data, max_entries=max_entries, max_chars=max_chars, progress=progress, keep_newest=keep_newest)
        source = LineSource(handle, max_bytes=max_bytes)
        collector = _Collector(
            max_entries=max_entries,
            max_chars=max_chars,
            lenient=False,
            progress=progress,
            source=source,
            total=size,
            keep_newest=keep_newest,
        )
        _stream_json(source, collector)
        return collector.result("json")
    options: dict[str, Any] = {
        "max_entries": max_entries,
        "max_chars": max_chars,
        "max_bytes": max_bytes,
        "progress": progress,
        "total": size,
        "lenient": lenient,
        "allow_incomplete_tail": allow_incomplete_tail,
        "keep_newest": keep_newest,
    }
    if fmt == "jsonl":
        return read_jsonl(handle, **options)
    if fmt == "csv":
        return read_csv(handle, **options)
    return read_text(handle, **options)
