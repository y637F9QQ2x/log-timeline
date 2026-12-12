"""Reading text timelines (text exports and text log files) back into entries.

The layout is the one :func:`~.formatter.format_entry` writes::

    # optional header lines (text exports), e.g. "# Time origin: <ISO time>"
    <time> <LEVEL> #<session> [T<thread> ][<logger>] <first message line>
        <further message lines, indented by four spaces>
        | <stack trace lines>

Escapes are undone with :func:`~.formatter.unescape_text`, so message text, logger
and session names come back exactly.  Text is still not a lossless format: times
keep only the precision they were written with (milliseconds by default), CR and
CRLF line breaks inside a message come back as LF, trailing line breaks of a
message are gone, and sequence numbers are not written.  Relative times
(``+12.345s``) need the ``# Time origin:`` header line of a text export.
"""

from __future__ import annotations

import math
import re
from datetime import date

from .errors import ParseError
from .formatter import CONTINUATION_INDENT, TRACE_PREFIX, unescape_text
from .models import MAX_MESSAGE_CHARS, MAX_TIMESTAMP, MIN_TIMESTAMP, LogEntry, truncate_message

__all__ = ["ORIGIN_LABEL", "RECORD", "TextRecordBuilder", "parse_iso_time", "parse_record_start"]

ORIGIN_LABEL = "Time origin:"
"""Header line of a text export whose relative times count from the given time."""

RECORD = re.compile(
    r"(?P<pad> *)(?P<time>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)"
    r"|[+-]\d+(?:\.\d{1,9})?s) (?P<level>DEBUG|INFO|WARNING|ERROR|ALERT) +#(?P<session>\S*) "
    r"(?:T(?P<thread>\d{1,20}) )?\[(?P<logger>[^\]]*)\](?: (?P<message>.*))?",
    re.ASCII | re.DOTALL,
)
_ISO = re.compile(
    r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d{1,9}))?(?:(Z)|([+-])(\d\d):(\d\d))", re.ASCII
)
_RELATIVE = re.compile(r"([+-])(\d{1,14})(?:\.(\d{1,9}))?s", re.ASCII)
_EPOCH_DAY = date(1970, 1, 1).toordinal()


def parse_iso_time(text: str) -> float:
    """Seconds since the epoch of an RFC 3339 time such as ``2026-11-29T18:21:03.123+01:00``."""
    found = _ISO.fullmatch(text.strip())
    if found is None:
        raise ParseError(f"invalid time {text[:40]!r}")
    year, month, day, hour, minute, second = (int(found.group(index)) for index in range(1, 7))
    fraction = found.group(7) or ""
    try:
        ordinal = date(year, month, day).toordinal()
    except ValueError as exc:
        raise ParseError(f"invalid time {text[:40]!r}: {exc}") from None
    if hour > 23 or minute > 59 or second > 59:
        raise ParseError(f"invalid time {text[:40]!r}")
    offset = 0
    if found.group(8) is None:
        hours, minutes = int(found.group(10)), int(found.group(11))
        if hours > 23 or minutes > 59:
            raise ParseError(f"invalid UTC offset in {text[:40]!r}")
        offset = (hours * 3600 + minutes * 60) * (-1 if found.group(9) == "-" else 1)
    whole = (ordinal - _EPOCH_DAY) * 86_400 + hour * 3600 + minute * 60 + second - offset
    value = _stable(whole, fraction)
    if not MIN_TIMESTAMP <= value <= MAX_TIMESTAMP:
        raise ParseError(f"the time {text[:40]!r} is outside the supported range")
    return value


def _stable(whole: int, fraction: str) -> float:
    """``whole.fraction`` as the nearest float that is shown with the same digits again.

    Far from 1970 a float cannot hold every microsecond, and the nearest one to a
    shown time can fall just below it; the next larger floats are tried then, so
    reading a text timeline and writing it again never changes a timestamp.
    """
    value = float(whole) + (int(fraction) / 10 ** len(fraction) if fraction else 0.0)
    digits = len(fraction)
    if digits not in (3, 6):
        return value
    wanted = whole * 10**digits + int(fraction)
    for _ in range(64):
        floor = math.floor(value)
        if floor * 10**digits + round((value - floor) * 1_000_000) // 10 ** (6 - digits) >= wanted:
            return value
        value = math.nextafter(value, math.inf)
    return value  # pragma: no cover - a few steps always suffice for representable times


def _parse_relative(text: str, origin: float | None) -> float:
    found = _RELATIVE.fullmatch(text)
    if found is None:  # RECORD allows any number of digits, this at most 14
        raise ParseError(f"invalid relative time {text!r}")
    if origin is None:
        raise ParseError(f"the relative time {text} needs a '# {ORIGIN_LABEL} <time>' header line")
    fraction = found.group(3) or ""
    seconds = int(found.group(2)) + (int(fraction) / 10 ** len(fraction) if fraction else 0.0)
    return origin + (-seconds if found.group(1) == "-" else seconds)


def _label(text: str) -> str:
    return "" if text == "-" else unescape_text(text)


def parse_record_start(line: str, origin: float | None) -> tuple[dict[str, object], str] | None:
    """The fields of a record's first line and its first message line, or ``None``.

    Raises :class:`ParseError` when the line has the shape of a record but a value
    is invalid (for example a date that does not exist).
    """
    found = RECORD.fullmatch(line)
    if found is None:
        return None
    stamp = found.group("time")
    if stamp.endswith("s"):
        timestamp = _parse_relative(stamp, origin)
    else:
        if found.group("pad"):
            return None  # absolute times are never padded: this is not a record start
        timestamp = parse_iso_time(stamp)
    thread = found.group("thread")
    fields: dict[str, object] = {
        "timestamp": timestamp,
        "level": found.group("level"),
        "session": _label(found.group("session")),
        "logger": _label(found.group("logger")),
        "thread": None if thread is None else int(thread),
    }
    return fields, unescape_text(found.group("message") or "")


class TextRecordBuilder:
    """Collects the lines of one record and turns them into a :class:`LogEntry`.

    Only as much text is kept as an entry can hold: once the message (or the stack
    trace) is longer than :data:`~.models.MAX_MESSAGE_CHARS`, further lines are only
    counted.  A record of any size therefore costs bounded memory, and the entry is
    the same as the one built from every line (with the same truncation marker).
    """

    __slots__ = ("_blank", "_fields", "_message", "_message_len", "_trace", "_trace_len", "line")

    def __init__(self, fields: dict[str, object], first: str, line: int) -> None:
        self._fields = fields
        self._message = [first]
        self._message_len = len(first)  # characters of the whole message so far (lines joined with LF)
        self._trace: list[str] = []
        self._trace_len = -1  # no trace line yet
        self._blank = 0
        self.line = line

    def add(self, text: str) -> None:
        """Add a line after the first one; raises :class:`ParseError` for a stray line."""
        if not text:
            self._blank += 1  # kept only when message text follows (formatters drop trailing blanks)
            return
        if text == TRACE_PREFIX or text.startswith(TRACE_PREFIX + " "):
            self._blank = 0
            line = unescape_text(text[len(TRACE_PREFIX) + 1 :])
            if self._trace_len <= MAX_MESSAGE_CHARS:
                self._trace.append(line)
            self._trace_len += 1 + len(line)
            return
        if text.startswith(CONTINUATION_INDENT):
            if self._trace_len >= 0:
                raise ParseError("a message line follows the stack trace")
            if self._blank:
                room = max(0, MAX_MESSAGE_CHARS + 1 - self._message_len)
                self._message.extend([""] * min(self._blank, room))
                self._message_len += self._blank
                self._blank = 0
            line = unescape_text(text[len(CONTINUATION_INDENT) :])
            if self._message_len <= MAX_MESSAGE_CHARS:
                self._message.append(line)
            self._message_len += 1 + len(line)
            return
        raise ParseError("not a timeline record: the line is neither a record start nor indented")

    def build(self) -> LogEntry:
        # What is kept is always at least the first MAX_MESSAGE_CHARS + 1 characters of a
        # longer text, so the marker counts exactly what LogEntry would have dropped.
        message = "\n".join(self._message)
        if self._message_len > MAX_MESSAGE_CHARS:
            message = truncate_message(message, self._message_len)
        trace = "\n".join(self._trace)
        if self._trace_len > MAX_MESSAGE_CHARS:
            trace = truncate_message(trace, self._trace_len)
        try:
            return LogEntry(
                self._fields["timestamp"],  # type: ignore[arg-type]
                self._fields["level"],  # type: ignore[arg-type]
                self._fields["logger"],  # type: ignore[arg-type]
                message,
                self._fields["session"],  # type: ignore[arg-type]
                thread=self._fields["thread"],  # type: ignore[arg-type]
                stack_trace=trace,
            )
        except (TypeError, ValueError) as exc:
            raise ParseError(str(exc), line=self.line) from None
