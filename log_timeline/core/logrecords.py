"""The records of a log file: their formats, the size limits and the shape of a torn record.

These pure helpers are shared by the settings and by the file sink, which lives in the
plugin's ``files`` module because it does the file I/O (the core never touches the
disk).  :func:`render_record` turns an entry into the bytes the sink appends;
:func:`last_text_record` and :func:`is_json_object` tell, from the end of an existing
file, where an incomplete last record (what a crash during a write leaves behind)
starts, so that only what the sink itself wrote is ever cut away.
"""

from __future__ import annotations

import json
import re

from .exporters import json_line
from .formatter import RECORD_START, UtcOffset, format_entry
from .models import LogEntry

__all__ = [
    "LINE_FORMATS",
    "MAX_MAX_SIZE",
    "MAX_ROTATION_COUNT",
    "MIN_MAX_SIZE",
    "is_json_object",
    "last_text_record",
    "render_record",
]

LINE_FORMATS = ("text", "jsonl")
MIN_MAX_SIZE = 1024
MAX_MAX_SIZE = 1 << 30
MAX_ROTATION_COUNT = 100

# Any prefix of the start line of a record a sink writes (its time is absolute):
# what a write that stopped inside the first line of a record leaves behind.
_TORN_RECORD_START = re.compile(
    r"\d{1,4}(?:-\d{0,2}(?:-\d{0,2}(?:T\d{0,2}(?::\d{0,2}(?::\d{0,2}(?:\.\d*)?(?:[Z+-].*)?)?)?)?)?)?",
    re.ASCII | re.DOTALL,
)


def render_record(
    entry: LogEntry,
    line_format: str = "text",
    *,
    utc_offset: UtcOffset = 0,
    precision: int = 3,
    show_thread: bool = False,
    show_trace: bool = True,
) -> bytes:
    """The UTF-8 record a log file holds for ``entry`` (always ends with LF).

    ``"text"`` is a :func:`~.formatter.format_entry` block, ``"jsonl"`` a
    :func:`~.exporters.json_line` line.
    """
    if not isinstance(entry, LogEntry):
        raise TypeError(f"expected a LogEntry, not {type(entry).__name__}")
    if line_format not in LINE_FORMATS:
        raise ValueError(f"line_format must be one of {', '.join(LINE_FORMATS)}")
    if line_format == "jsonl":
        text = json_line(entry)
    else:
        text = format_entry(
            entry, utc_offset=utc_offset, precision=precision, show_thread=show_thread, show_trace=show_trace
        )
    return (text + "\n").encode("utf-8")


def is_json_object(fragment: bytes) -> bool:
    """Whether ``fragment`` is a complete JSON object (a whole JSON Lines record)."""
    try:
        return isinstance(json.loads(fragment.decode("utf-8")), dict)
    except (ValueError, RecursionError):
        return False


def last_text_record(tail: bytes, *, whole: bool) -> int | None:
    """Where the incomplete last record of a text log file starts in ``tail``.

    ``tail`` is the end of the file and does not end with a line break; ``whole``
    says it is the whole file.  A sink's record is a start line (an absolute time,
    the level, the session and the logger) followed by continuation lines that
    start with a space.  When the unterminated last line is the start line (or a
    piece of it), the record starts there; when it is a continuation line, the
    record starts at the nearest start line before it.  ``None`` when that line is
    not within ``tail`` or the text does not look like a log file record, so
    nothing is cut that the sink did not write.
    """
    begin = tail.rfind(b"\n") + 1
    if begin == 0 and not whole:
        return None  # the line may start before the scanned tail
    if not tail.startswith(b" ", begin):
        torn = tail[begin:].decode("utf-8", "replace")
        return begin if _TORN_RECORD_START.fullmatch(torn) is not None else None
    while begin > 0:
        start = tail.rfind(b"\n", 0, begin - 1) + 1
        if start == 0 and not whole:
            return None
        line = tail[start : begin - 1].decode("utf-8", "replace")
        if RECORD_START.match(line) is not None and not line.startswith(" "):
            return start
        if line and not line.startswith(" "):
            return None  # neither a start line nor a continuation line (a blank message line is one)
        begin = start
    return None
