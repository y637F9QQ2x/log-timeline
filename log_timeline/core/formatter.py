"""Human-readable rendering of timestamps and log entries.

Absolute timestamps are ISO 8601 / RFC 3339 with millisecond precision (or
microseconds with ``precision=6``), either in UTC (``2026-11-29T17:21:03.123Z``) or
with an explicit offset (``2026-11-29T18:21:03.123+01:00``).  A time is rounded to
the nearest microsecond, as :meth:`datetime.datetime.fromtimestamp` does, and then
truncated to the precision, so ``.9996`` seconds is shown as ``.999``.  The date
arithmetic is done with :class:`datetime.timedelta` from the epoch, which works the
same on every platform (``datetime.fromtimestamp`` rejects negative values on
Windows).

Relative timestamps are signed seconds with three (or six) decimals: ``+12.345s``.

The output is deterministic: local time is supported by passing the UTC offset (a
number of seconds, or a function of the timestamp that returns one); the core never
consults the machine's time zone itself.

Entry text is passed through :func:`escape_text`, which is reversible
(:func:`unescape_text`), and the record layout produced by :func:`format_entry` is
unambiguous, so :mod:`.textformat` can read text exports and log files back.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Callable, Mapping, Union

from .models import MAX_TIMESTAMP, MIN_TIMESTAMP, LogEntry

__all__ = [
    "CONTINUATION_INDENT",
    "MAX_RELATIVE_SECONDS",
    "MAX_UTC_OFFSET",
    "PRECISIONS",
    "RECORD_START",
    "RELATIVE_WIDTH",
    "TRACE_PREFIX",
    "UtcOffset",
    "escape_text",
    "format_absolute",
    "format_entry",
    "format_relative",
    "format_timestamp",
    "split_lines",
    "unescape_text",
]

UtcOffset = Union[int, Callable[[float], int]]
"""Seconds east of UTC, or a function mapping a timestamp to that number."""

MAX_UTC_OFFSET = 86_340
"""The largest accepted UTC offset magnitude: 23:59."""
MAX_RELATIVE_SECONDS = 1e13
RELATIVE_WIDTH = 11
"""Relative timestamps are right-aligned to this width by :func:`format_entry`."""
CONTINUATION_INDENT = "    "
TRACE_PREFIX = CONTINUATION_INDENT + "|"
"""Stack trace lines start with this prefix (followed by a space and the text)."""
PRECISIONS = (3, 6)
"""Supported numbers of decimals: milliseconds and microseconds."""

_EPOCH = datetime(1970, 1, 1)
_LINE_BREAKS = re.compile(r"\r\n|\r|\n")
# Every control (Cc) and format (Cf) character except TAB, the line and paragraph
# separators, the "invisible" Hangul fillers and the other default-ignorable code
# points (the combining grapheme joiner, the Khmer inherent vowels, the Mongolian
# free variation selectors, the variation selectors U+FE00-FE0F, the unassigned
# U+FFF0-FFF8 and the whole block U+E0000-E0FFF with the tag characters and the
# variation selectors U+E0100-E01EF): they can move, hide or fake text.
_INVISIBLE = (
    "\x00-\x08\x0a-\x1f\x7f-\x9f\xad\u034f\u0600-\u0605\u061c\u06dd\u070f\u0890-\u0891\u08e2"
    "\u115f-\u1160\u17b4-\u17b5\u180b-\u180f\u200b-\u200f\u2028-\u202e\u2060-\u206f\u3164"
    "\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufff8\ufff9-\ufffb"
    "\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a"
    "\U000e0000-\U000e0fff"
)
_HEX_ESCAPE = r"x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}"
_UNESCAPE = re.compile(r"\\(\\|" + _HEX_ESCAPE + ")")

_STAMP = r"(?:\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)|[+-]\d+(?:\.\d+)?s)"
RECORD_START = re.compile(r" *" + _STAMP + r" (?:DEBUG|INFO|WARNING|ERROR|ALERT) +#\S* (?:T\d+ )?\[", re.ASCII)
"""What every record's first line starts with.  Continuation lines never match it."""


def _compile_escaper(extra: str) -> re.Pattern[str]:
    chars = _INVISIBLE + re.escape(extra)
    # A backslash is doubled only where it would otherwise start an escape sequence:
    # before another backslash, before a character that is escaped, or before text
    # that looks like an escape.  Every other backslash (as in Windows paths) stays as is.
    return re.compile(f"(?P<char>[{chars}])|\\\\(?=\\\\|[{chars}]|{_HEX_ESCAPE})")


_ESCAPERS: Mapping[str, re.Pattern[str]] = MappingProxyType({extra: _compile_escaper(extra) for extra in ("", " ", "]")})
"""The patterns for the ``extra`` characters the formatter itself uses, compiled once."""


def _escaper(extra: str) -> re.Pattern[str]:
    found = _ESCAPERS.get(extra)
    return found if found is not None else _compile_escaper(extra)


def _escape_char(char: str) -> str:
    code = ord(char)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def _substitute(found: re.Match[str]) -> str:
    char = found.group("char")
    return "\\\\" if char is None else _escape_char(char)


def _real(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be an int or float, not {type(value).__name__}")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{name} is out of range") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _check_precision(precision: object) -> int:
    if precision not in PRECISIONS or isinstance(precision, bool):
        raise ValueError(f"precision must be one of {', '.join(map(str, PRECISIONS))}")
    return precision  # type: ignore[return-value]


def _units(seconds: float, precision: int) -> int:
    """Whole units (10**-precision s) of ``seconds``: rounded to the microsecond, then floored.

    The fraction is separated first (exactly, for a binary float), so the microsecond
    rounding is correct at every magnitude and agrees with ``datetime.fromtimestamp``.
    """
    whole = math.floor(seconds)
    micros = round((seconds - whole) * 1_000_000)
    return whole * 10**precision + micros // 10 ** (6 - precision)


def _offset_seconds(utc_offset: UtcOffset, timestamp: float) -> int:
    value = utc_offset(timestamp) if callable(utc_offset) else utc_offset
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"a UTC offset must be an int number of seconds, not {type(value).__name__}")
    if value % 60 or abs(value) > MAX_UTC_OFFSET:
        raise ValueError("a UTC offset must be a whole number of minutes between -23:59 and +23:59")
    return value


def format_absolute(timestamp: float, utc_offset: UtcOffset = 0, *, precision: int = 3) -> str:
    """``timestamp`` as ``YYYY-MM-DDTHH:MM:SS.mmm`` followed by ``Z`` or ``+HH:MM``."""
    digits = _check_precision(precision)
    seconds = _real(timestamp, "timestamp")
    if not MIN_TIMESTAMP <= seconds <= MAX_TIMESTAMP:
        raise ValueError(f"timestamp {seconds!r} is outside the supported range")
    offset = _offset_seconds(utc_offset, seconds)
    moment = _EPOCH + timedelta(microseconds=_units(seconds, 6) // 10 ** (6 - digits) * 10 ** (6 - digits), seconds=offset)
    fraction = f"{moment.microsecond // 10 ** (6 - digits):0{digits}d}"
    text = (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"
        f"T{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}.{fraction}"
    )
    if offset == 0:
        return text + "Z"
    hours, minutes = divmod(abs(offset) // 60, 60)
    return f"{text}{'+' if offset > 0 else '-'}{hours:02d}:{minutes:02d}"


def format_relative(seconds: float, *, precision: int = 3) -> str:
    """A signed duration such as ``+1.500s`` or ``-0.250s``.

    Like absolute times, the magnitude is rounded to the microsecond and truncated to
    the precision; a value that shows as zero is always ``+0.000s``.
    """
    digits = _check_precision(precision)
    delta = _real(seconds, "seconds")
    if abs(delta) > MAX_RELATIVE_SECONDS:
        raise ValueError(f"a relative time of {delta!r} seconds is outside the supported range")
    units = _units(abs(delta), digits)
    whole, fraction = divmod(units, 10**digits)
    sign = "-" if delta < 0 and units else "+"
    return f"{sign}{whole}.{fraction:0{digits}d}s"


def format_timestamp(
    timestamp: float, relative_to: float | None = None, *, utc_offset: UtcOffset = 0, precision: int = 3
) -> str:
    """Absolute time when ``relative_to`` is ``None``, otherwise ``"+Ns"`` since ``relative_to``."""
    if relative_to is None:
        return format_absolute(timestamp, utc_offset, precision=precision)
    return format_relative(_real(timestamp, "timestamp") - _real(relative_to, "relative_to"), precision=precision)


def escape_text(text: str, extra: str = "") -> str:
    """Make ``text`` safe to show on one line, reversibly.

    Control and format characters other than TAB (including CR, LF, DEL, C1
    controls, zero-width and bidirectional formatting characters, the soft hyphen,
    U+FEFF and the tag characters U+E0000 to U+E007F), Unicode line and paragraph
    separators, the Hangul filler characters and the other default-ignorable code
    points (variation selectors U+FE00 to U+FE0F and U+E0100 to U+E01EF, the
    combining grapheme joiner, the Khmer inherent vowels, the Mongolian free
    variation selectors and U+FFF0 to U+FFF8) are replaced by ``\\xNN``,
    ``\\uNNNN`` or ``\\UNNNNNNNN`` escapes, so terminal escape sequences, "Trojan
    Source" reordering and invisible "ASCII smuggling" cannot affect what is shown.
    Characters in ``extra`` are escaped too.  A backslash is doubled only where it
    would otherwise be read as the start of an escape, so :func:`unescape_text`
    restores the original exactly while ordinary backslashes stay readable.
    """
    if not isinstance(text, str):
        raise TypeError(f"expected a str, not {type(text).__name__}")
    if not isinstance(extra, str):
        raise TypeError(f"extra must be a str, not {type(extra).__name__}")
    return _escaper(extra).sub(_substitute, text)


def _restore(found: re.Match[str]) -> str:
    code = found.group(1)
    if code == "\\":
        return "\\"
    value = int(code[1:], 16)
    return chr(value) if value <= 0x10FFFF else found.group()


def unescape_text(text: str) -> str:
    """The inverse of :func:`escape_text` (for any ``extra``)."""
    if not isinstance(text, str):
        raise TypeError(f"expected a str, not {type(text).__name__}")
    return _UNESCAPE.sub(_restore, text) if "\\" in text else text


def split_lines(text: str) -> list[str]:
    """Split on CRLF, CR and LF (and nothing else)."""
    return _LINE_BREAKS.split(text)


def _label(text: str, extra: str) -> str:
    """A session or logger name: escaped, ``-`` when empty, and a literal ``-`` escaped."""
    if not text:
        return "-"
    if text == "-":
        return "\\x2d"
    return escape_text(text, extra)


def _continuation(line: str) -> str:
    text = escape_text(line)
    if not text:
        return ""
    # Keep continuation lines distinguishable from record starts and trace lines.
    if text[0] == "|" or RECORD_START.match(CONTINUATION_INDENT + text) is not None:
        text = _escape_char(text[0]) + text[1:]
    return CONTINUATION_INDENT + text


def format_entry(
    entry: LogEntry,
    relative_to: float | None = None,
    *,
    utc_offset: UtcOffset = 0,
    precision: int = 3,
    show_thread: bool = False,
    show_trace: bool = True,
    monotonic_origin: float | None = None,
) -> str:
    """One entry as ``<time> <LEVEL> #<session> [T<thread> ][<logger>] <message>``.

    The level is padded to seven characters and relative times are right-aligned to
    :data:`RELATIVE_WIDTH`.  A relative time is measured on the monotonic clock when
    both ``monotonic_origin`` and the entry's ``monotonic`` reading are known, so a
    change of the wall clock cannot make it jump.  An empty session or logger is
    shown as ``-``.  Trailing line breaks of the message are dropped; further message
    lines follow on their own lines, indented by :data:`CONTINUATION_INDENT`, and the
    stack trace (with ``show_trace``) follows on lines that start with
    :data:`TRACE_PREFIX`.  The thread id is shown with ``show_thread``.  Every part is
    passed through :func:`escape_text`.
    """
    if not isinstance(entry, LogEntry):
        raise TypeError(f"expected a LogEntry, not {type(entry).__name__}")
    if relative_to is None:
        stamp = format_absolute(entry.timestamp, utc_offset, precision=precision)
    else:
        if monotonic_origin is not None and entry.monotonic is not None:
            delta = entry.monotonic - _real(monotonic_origin, "monotonic_origin")
        else:
            delta = entry.timestamp - _real(relative_to, "relative_to")
        stamp = format_relative(delta, precision=precision).rjust(RELATIVE_WIDTH)
    thread = f"T{entry.thread} " if show_thread and entry.thread is not None else ""
    head = f"{stamp} {entry.level:<7} #{_label(entry.session, ' ')} {thread}[{_label(entry.logger, ']')}]"
    lines = split_lines(entry.message.rstrip("\r\n"))
    first = escape_text(lines[0])
    rendered = [f"{head} {first}" if first else head]
    rendered.extend(_continuation(line) for line in lines[1:])
    trace = entry.stack_trace.rstrip("\r\n") if show_trace else ""
    if trace:
        rendered.extend(TRACE_PREFIX + (" " + escape_text(line) if line else "") for line in split_lines(trace))
    return "\n".join(rendered)
