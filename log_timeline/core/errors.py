"""Exceptions raised on purpose by the Log Timeline core."""

from __future__ import annotations

__all__ = ["Cancelled", "FilterError", "LimitError", "LogTimelineError", "ParseError", "SinkError"]


class LogTimelineError(Exception):
    """Base class of every error the core raises on purpose."""


class ParseError(LogTimelineError, ValueError):
    """Malformed, truncated or oversized input.

    ``line`` (1-based) and ``offset`` (0-based position in the input) locate the
    problem when they are known; both are also part of the message.  ``reason`` is
    the message without the location.
    """

    def __init__(self, reason: str, *, line: int | None = None, offset: int | None = None) -> None:
        self.reason = reason
        self.line = line
        self.offset = offset
        where = []
        if line is not None:
            where.append(f"line {line}")
        if offset is not None:
            where.append(f"offset {offset}")
        super().__init__(f"{', '.join(where)}: {reason}" if where else reason)


class LimitError(ParseError):
    """The input is valid as far as it was read but exceeds a size or count limit.

    Skipping unreadable records cannot help with such input, unlike other parse errors.
    """


class FilterError(LogTimelineError, ValueError):
    """An invalid filter specification: unknown level, bad regular expression, ..."""


class SinkError(LogTimelineError):
    """The file sink (or an export) could not create, write or rotate a file."""


class Cancelled(LogTimelineError):
    """Long-running work (filtering, an export, reading a file) was cancelled by its caller."""
