"""The log entry model and the vocabulary of log levels.

:class:`LogEntry` normalises its fields when it is created, so every entry that
exists is safe to format, export and write to a UTF-8 file:

* the timestamp is a finite ``float`` inside the range :mod:`datetime` can
  represent even after a UTC offset of up to a day is applied;
* the level is one of :data:`LEVELS` (aliases such as ``"warn"`` are accepted);
* unpaired UTF-16 surrogates are replaced by U+FFFD;
* logger and session names are single-line (control characters become spaces)
  and at most :data:`MAX_LOGGER_CHARS` / :data:`MAX_SESSION_CHARS` long;
* messages and stack traces longer than :data:`MAX_MESSAGE_CHARS` are truncated
  with a marker that states how many characters were dropped;
* the optional thread id and sequence number are non-negative integers below
  2**64, and the optional monotonic reading is a finite float.

The thread id, stack trace and sequence number are part of an entry's identity
(they are exported and read back).  ``monotonic`` is a process-local clock reading
used only to show relative times that cannot jump when the wall clock is changed;
it is neither exported nor compared.

Normalisation is idempotent: building an entry from the fields of another entry
yields an equal entry.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

__all__ = [
    "LEVELS",
    "LogEntry",
    "MAX_LOGGER_CHARS",
    "MAX_MESSAGE_CHARS",
    "MAX_SESSION_CHARS",
    "MAX_THREAD_ID",
    "MAX_TIMESTAMP",
    "MIN_TIMESTAMP",
    "check_optional_int",
    "check_timestamp",
    "clean_label",
    "clean_message",
    "entry_weight",
    "level_from_bn",
    "level_rank",
    "level_to_bn",
    "levels_at_or_above",
    "normalize_level",
    "short_repr",
    "truncate_message",
]

LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR", "ALERT")
"""Canonical level names, lowest first.  The index equals Binary Ninja's ``LogLevel`` value."""

_LEVEL_ALIASES: Mapping[str, str] = MappingProxyType({
    "debug": "DEBUG",
    "debuglog": "DEBUG",
    "info": "INFO",
    "infolog": "INFO",
    "warn": "WARNING",
    "warning": "WARNING",
    "warninglog": "WARNING",
    "error": "ERROR",
    "errorlog": "ERROR",
    "alert": "ALERT",
    "alertlog": "ALERT",
})
MAX_LEVEL_NAME_CHARS = 32

MAX_MESSAGE_CHARS = 65_536
MAX_LOGGER_CHARS = 256
MAX_SESSION_CHARS = 64
MAX_THREAD_ID = (1 << 64) - 1
"""Thread ids and sequence numbers are unsigned 64-bit values."""

MIN_TIMESTAMP = -62_135_510_400.0
"""0001-01-02T00:00:00Z: one day after the first instant :mod:`datetime` can represent."""
MAX_TIMESTAMP = 253_402_214_400.0
"""9999-12-31T00:00:00Z: one day before the last instant :mod:`datetime` can represent."""

_TRUNCATION_RESERVE = 64
_TRUNCATION_MARKER = " [truncated: {} more characters]"
_SURROGATES = re.compile("[\ud800-\udfff]")
_LABEL_CONTROLS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def short_repr(value: object, limit: int = 40) -> str:
    """A bounded, printable description of ``value`` for error messages."""
    if isinstance(value, str):
        return repr(value[:limit] + "...") if len(value) > limit else repr(value)
    if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > 128:
        return f"<int of {value.bit_length()} bits>"
    if value is None or isinstance(value, (bool, int, float)):
        text = repr(value)
        return text if len(text) <= limit else text[:limit] + "..."
    return f"<{type(value).__name__}>"


def normalize_level(name: object) -> str:
    """The canonical level for ``name`` (case-insensitive, surrounding blanks ignored).

    Accepted spellings: ``debug``, ``info``, ``warn``/``warning``, ``error``, ``alert``
    and Binary Ninja's enum member names (``DebugLog``, ``InfoLog``, ...).
    """
    if not isinstance(name, str):
        raise TypeError(f"a log level must be a str, not {type(name).__name__}")
    key = name.strip().lower()
    level = _LEVEL_ALIASES.get(key) if len(key) <= MAX_LEVEL_NAME_CHARS else None
    if level is None:
        expected = ", ".join(item.lower() for item in LEVELS)
        raise ValueError(f"unknown log level {short_repr(name)}; expected one of {expected}")
    return level


def level_rank(level: str) -> int:
    """0 for DEBUG up to 4 for ALERT."""
    return LEVELS.index(normalize_level(level))


def levels_at_or_above(level: str) -> frozenset[str]:
    """``level`` and every more severe level."""
    return frozenset(LEVELS[level_rank(level) :])


def level_from_bn(value: int) -> str:
    """Map a Binary Ninja ``LogLevel`` value to a level name.

    Values above ``AlertLog`` (4) are reported as ALERT and negative values as DEBUG,
    so a future core that adds levels can never make an entry unrepresentable.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"a Binary Ninja log level must be an int, not {type(value).__name__}")
    return LEVELS[min(max(value, 0), len(LEVELS) - 1)]


def level_to_bn(level: str) -> int:
    """The Binary Ninja ``LogLevel`` value of ``level``."""
    return level_rank(level)


def check_timestamp(value: object) -> float:
    """``value`` as a float after checking it is a finite, representable timestamp."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"a timestamp must be an int or float, not {type(value).__name__}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("a timestamp must be finite")
    if not MIN_TIMESTAMP <= value <= MAX_TIMESTAMP:
        raise ValueError(f"a timestamp must be between {MIN_TIMESTAMP:.0f} and {MAX_TIMESTAMP:.0f} seconds")
    return float(value)


def check_optional_int(value: object, name: str) -> int | None:
    """``value`` if it is ``None`` or an ``int`` between 0 and :data:`MAX_THREAD_ID`."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int or None, not {type(value).__name__}")
    if not 0 <= value <= MAX_THREAD_ID:
        raise ValueError(f"{name} must be between 0 and {MAX_THREAD_ID}")
    return value


def _check_monotonic(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"monotonic must be a float or None, not {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("monotonic must be finite")
    return number


def _replace_surrogates(text: str) -> str:
    if _SURROGATES.search(text) is None:
        return text
    return _SURROGATES.sub("\ufffd", text)


def clean_label(value: object, limit: int, name: str = "label") -> str:
    """A single-line, UTF-8-safe version of ``value`` cut to ``limit`` characters.

    The value is cut first: both replacements map one character to one character,
    so the result is the same, and a huge value is never scanned as a whole.
    """
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, not {type(value).__name__}")
    text = _replace_surrogates(value[:limit])
    if _LABEL_CONTROLS.search(text) is not None:
        text = _LABEL_CONTROLS.sub(" ", text)
    return text


def truncate_message(prefix: str, total: int) -> str:
    """The stored form of a message of ``total`` characters that starts with ``prefix``.

    ``prefix`` must hold at least the first ``MAX_MESSAGE_CHARS - 64`` characters of
    the message (more are ignored).  They are kept, followed by a marker that says how
    many characters were dropped.
    """
    keep = MAX_MESSAGE_CHARS - _TRUNCATION_RESERVE
    return prefix[:keep] + _TRUNCATION_MARKER.format(total - keep)


def clean_message(value: object, name: str = "message") -> str:
    """A UTF-8-safe version of ``value`` of at most :data:`MAX_MESSAGE_CHARS` characters.

    A long value is cut before it is cleaned (the replacement of surrogates maps one
    character to one character), so only the part that is kept is ever scanned.
    """
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, not {type(value).__name__}")
    if len(value) > MAX_MESSAGE_CHARS:
        return truncate_message(_replace_surrogates(value[: MAX_MESSAGE_CHARS - _TRUNCATION_RESERVE]), len(value))
    return _replace_surrogates(value)


@dataclass(frozen=True, slots=True)
class LogEntry:
    """One captured log message.  Immutable, hashable and validated on creation."""

    timestamp: float
    """Seconds since the Unix epoch (UTC)."""
    level: str
    """One of :data:`LEVELS`."""
    logger: str = ""
    """Logger name, ``""`` when the message was logged without one."""
    message: str = ""
    """Message text; may span several lines."""
    session: str = ""
    """Binary Ninja log session (``"0"`` is the global session)."""
    thread: int | None = None
    """Id of the thread that logged the message, when known."""
    stack_trace: str = ""
    """The stack trace Binary Ninja attached to the message (``""`` for none)."""
    sequence: int | None = None
    """Capture order: 1 for the first message captured, then counting up."""
    monotonic: float | None = field(default=None, compare=False)
    """``time.monotonic()`` when the message was captured (not exported or compared)."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "timestamp", check_timestamp(self.timestamp))
        object.__setattr__(self, "level", normalize_level(self.level))
        object.__setattr__(self, "logger", clean_label(self.logger, MAX_LOGGER_CHARS, "logger"))
        object.__setattr__(self, "message", clean_message(self.message))
        object.__setattr__(self, "session", clean_label(self.session, MAX_SESSION_CHARS, "session"))
        object.__setattr__(self, "thread", check_optional_int(self.thread, "thread"))
        object.__setattr__(self, "stack_trace", clean_message(self.stack_trace, "stack_trace"))
        object.__setattr__(self, "sequence", check_optional_int(self.sequence, "sequence"))
        object.__setattr__(self, "monotonic", _check_monotonic(self.monotonic))

    @property
    def rank(self) -> int:
        """0 for DEBUG up to 4 for ALERT."""
        return LEVELS.index(self.level)


def entry_weight(entry: LogEntry) -> int:
    """Characters of text an entry holds (used for memory budgets)."""
    return len(entry.message) + len(entry.logger) + len(entry.session) + len(entry.stack_trace)
