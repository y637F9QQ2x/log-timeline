"""Pure-Python core of Log Timeline.

Standard library only: nothing in this package imports ``binaryninja``, keeps
module-level mutable state, does file I/O (the plugin's ``files`` module does), or
reads the clock or the time zone on its own.
"""

from __future__ import annotations

from .errors import FilterError, LogTimelineError, ParseError, SinkError
from .exporters import to_csv, to_json, to_jsonl, to_text
from .filters import AllOf, LogFilter
from .formatter import format_entry, format_timestamp
from .importers import from_csv, from_json, from_jsonl, load_entries
from .models import LEVELS, LogEntry
from .ringbuffer import RingBuffer

__all__ = [
    "AllOf",
    "FilterError",
    "LEVELS",
    "LogEntry",
    "LogFilter",
    "LogTimelineError",
    "ParseError",
    "RingBuffer",
    "SinkError",
    "format_entry",
    "format_timestamp",
    "from_csv",
    "from_json",
    "from_jsonl",
    "load_entries",
    "to_csv",
    "to_json",
    "to_jsonl",
    "to_text",
]
