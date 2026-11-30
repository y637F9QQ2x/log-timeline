"""A bounded, thread-safe store of log entries that keeps the newest ones.

When the buffer is full, appending evicts the oldest entry, so :meth:`RingBuffer.entries`
always returns the most recent ``max_size`` entries in the order they were appended.
An optional character budget (``max_chars``) additionally bounds the amount of text
held: the oldest entries are evicted until the total fits, although the newest entry
is always kept.
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Iterable, Iterator

from .models import LogEntry, entry_weight

__all__ = ["LogEntry", "MAX_CAPACITY", "RingBuffer", "check_capacity"]

MAX_CAPACITY = 1_000_000


def check_capacity(value: object) -> int:
    """``value`` if it is an ``int`` between 1 and :data:`MAX_CAPACITY`."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"the capacity must be an int, not {type(value).__name__}")
    if not 1 <= value <= MAX_CAPACITY:
        raise ValueError(f"the capacity must be between 1 and {MAX_CAPACITY}")
    return value


def _check_budget(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"max_chars must be an int or None, not {type(value).__name__}")
    if value < 1:
        raise ValueError("max_chars must be positive")
    return value


def _check_entry(entry: object) -> LogEntry:
    if not isinstance(entry, LogEntry):
        raise TypeError(f"expected a LogEntry, not {type(entry).__name__}")
    return entry


class RingBuffer:
    """Insertion-ordered, capacity-bounded log entry store."""

    __slots__ = ("_chars", "_evicted", "_items", "_lock", "_max_chars", "_max_size", "_total")

    def __init__(self, max_size: int, *, max_chars: int | None = None) -> None:
        self._max_size = check_capacity(max_size)
        self._max_chars = _check_budget(max_chars)
        self._items: deque[LogEntry] = deque()
        self._lock = threading.Lock()
        self._chars = 0
        self._total = 0
        self._evicted = 0

    @property
    def max_size(self) -> int:
        return self._max_size

    @property
    def max_chars(self) -> int | None:
        return self._max_chars

    @property
    def chars(self) -> int:
        """Characters of text currently held (message, logger and session)."""
        return self._chars

    @property
    def total_appended(self) -> int:
        """Entries appended since the buffer was created (evicted and cleared ones included)."""
        return self._total

    @property
    def evicted(self) -> int:
        """Entries dropped to respect the capacity or the character budget."""
        return self._evicted

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[LogEntry]:
        """Iterate over a snapshot, so appends from other threads cannot interfere."""
        return iter(self.entries())

    def append(self, entry: LogEntry) -> None:
        _check_entry(entry)
        with self._lock:
            self._push(entry)

    def extend(self, entries: Iterable[LogEntry]) -> None:
        """Append every entry in order; nothing is appended if one of them is not a LogEntry."""
        batch = [_check_entry(entry) for entry in entries]
        with self._lock:
            for entry in batch:
                self._push(entry)

    def entries(self) -> list[LogEntry]:
        """A copy of the held entries, oldest first."""
        with self._lock:
            return list(self._items)

    def clear(self) -> None:
        """Remove every entry (the statistics are kept; see :meth:`reset_evicted`)."""
        with self._lock:
            self._items.clear()
            self._chars = 0

    def reset_evicted(self) -> None:
        """Start counting evicted entries from zero again."""
        with self._lock:
            self._evicted = 0

    def resize(self, max_size: int) -> None:
        """Change the capacity; shrinking keeps the newest entries."""
        size = check_capacity(max_size)
        with self._lock:
            self._max_size = size
            self._trim()

    def _push(self, entry: LogEntry) -> None:
        self._items.append(entry)
        self._chars += entry_weight(entry)
        self._total += 1
        self._trim()

    def _trim(self) -> None:
        items = self._items
        budget = self._max_chars
        while len(items) > self._max_size or (budget is not None and self._chars > budget and len(items) > 1):
            self._chars -= entry_weight(items.popleft())
            self._evicted += 1
