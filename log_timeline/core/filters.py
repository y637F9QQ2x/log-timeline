"""Entry filters.

A :class:`LogFilter` combines these criteria with AND (an unset criterion does not
restrict anything):

* ``levels`` - a set of level names (``None`` = every level);
* ``logger_pattern`` - globs separated by commas, matched against the whole logger
  name (an entry passes when any of them matches), where ``*`` matches any run of
  characters and ``?`` exactly one (no other wildcards);
* ``exclude_loggers`` - globs of loggers to leave out (any match excludes);
* ``message_regex`` - a Python regular expression searched for in the message (and,
  with ``search_traces``, in the stack trace); ``invert_message`` keeps the entries
  in which it is *not* found;
* ``sessions`` - a set of Binary Ninja session names (``None`` = every session);
* ``threads`` - a set of thread ids (``None`` = every thread);
* ``since`` / ``until`` - a time range (inclusive), see :func:`parse_time_bound`.

Matching is case-insensitive by default (``ignore_case``).  Filters compose with
``&`` (or :class:`AllOf`): an entry passes only when every filter accepts it.

Relative time bounds ("the last five minutes", "12 s after the start") depend on
when and against what they are applied, so a filter that has them must be turned
into an absolute one with :meth:`LogFilter.resolved` before it is applied.

The text forms used by the filter dialog are parsed by :func:`parse_levels`,
:func:`parse_sessions`, :func:`parse_threads` and :func:`parse_time_bound` and
produced by :func:`format_levels`, :func:`format_sessions` and
:func:`format_threads`, which round-trip.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sized
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import Callable, Union

from .errors import FilterError
from .formatter import UtcOffset, format_absolute
from .models import (
    LEVELS,
    MAX_SESSION_CHARS,
    MAX_THREAD_ID,
    MAX_TIMESTAMP,
    MIN_TIMESTAMP,
    LogEntry,
    levels_at_or_above,
    normalize_level,
    short_repr,
)

__all__ = [
    "AllOf",
    "AnyFilter",
    "LogFilter",
    "MAX_LIST_ITEMS",
    "MAX_PATTERN_CHARS",
    "MAX_REGEX_CHARS",
    "MAX_SPEC_CHARS",
    "PROGRESS_EVERY",
    "TimeBound",
    "format_levels",
    "format_sessions",
    "format_threads",
    "glob_match",
    "parse_globs",
    "parse_levels",
    "parse_sessions",
    "parse_threads",
    "parse_time_bound",
]

MAX_PATTERN_CHARS = 512
MAX_REGEX_CHARS = 1024
MAX_SPEC_CHARS = 1024
MAX_LIST_ITEMS = 64
PROGRESS_EVERY = 1000
MAX_TIME_SPEC_CHARS = 64
_MAX_SPAN_SECONDS = 1e11

_SEPARATORS = re.compile(r"[\s,;]+")
_EVERYTHING = frozenset({"", "*", "all", "any"})
_THREAD = re.compile(r"[Tt]?(?:0[xX](?P<hex>[0-9a-fA-F]{1,16})|(?P<dec>[0-9]{1,20}))")
_RELATIVE_TIME = re.compile(r"(?P<sign>[+-])\s*(?P<number>[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\s*(?P<unit>ms|s|sec|m|min|h|d)?", re.I)
_ISO_TIME = re.compile(
    r"(?P<y>[0-9]{4})-(?P<mo>[0-9]{2})-(?P<d>[0-9]{2})"
    r"(?:[T ](?P<h>[0-9]{2}):(?P<mi>[0-9]{2})(?::(?P<s>[0-9]{2})(?:\.(?P<f>[0-9]{1,9}))?)?)?"
    r"\s*(?P<z>Z|[+-][0-9]{2}:?[0-9]{2})?",
    re.I,
)
_CLOCK_TIME = re.compile(r"(?P<h>[0-9]{1,2}):(?P<mi>[0-9]{2})(?::(?P<s>[0-9]{2})(?:\.(?P<f>[0-9]{1,9}))?)?")
_UNITS = MappingProxyType({"ms": 0.001, "s": 1.0, "sec": 1.0, "m": 60.0, "min": 60.0, "h": 3600.0, "d": 86400.0})
_EPOCH_DAY = 719_163  # date(1970, 1, 1).toordinal()

Progress = Callable[[int, int], None]
"""``progress(done, total)``; may raise :class:`~.errors.Cancelled` to stop."""


def glob_match(pattern: str, text: str) -> bool:
    """Whether ``text`` matches ``pattern`` as a whole (case-sensitive).

    ``*`` matches any run of characters (including none) and ``?`` exactly one
    character; every other character matches itself.  The iterative algorithm needs
    at most ``len(pattern) * len(text)`` steps and never recurses or backtracks
    exponentially, unlike a regular expression built from the pattern.
    """
    p_len, t_len = len(pattern), len(text)
    p = t = 0
    star = -1
    resume = 0
    while t < t_len:
        if p < p_len:
            char = pattern[p]
            if char == "*":
                star, resume = p, t
                p += 1
                continue
            if char == "?" or char == text[t]:
                p += 1
                t += 1
                continue
        if star < 0:
            return False
        p = star + 1
        resume += 1
        t = resume
    while p < p_len and pattern[p] == "*":
        p += 1
    return p == p_len


def _tokens(spec: str, what: str) -> list[str]:
    if len(spec) > MAX_SPEC_CHARS:
        raise FilterError(f"the {what} list is longer than {MAX_SPEC_CHARS} characters")
    tokens = [token for token in _SEPARATORS.split(spec) if token]
    if len(tokens) > MAX_LIST_ITEMS:
        raise FilterError(f"the {what} list has more than {MAX_LIST_ITEMS} items")
    return tokens


def parse_levels(spec: str | None) -> frozenset[str] | None:
    """Parse a level list such as ``"warning+"`` or ``"info, error"``.

    Items are separated by commas, semicolons or blanks.  A trailing ``+`` selects
    the level and every more severe one.  ``""``, ``"*"``, ``"all"`` and ``"any"``
    mean "no level restriction" (``None``); ``"none"`` selects no level at all.
    """
    if spec is None:
        return None
    if not isinstance(spec, str):
        raise TypeError(f"a level list must be a str, not {type(spec).__name__}")
    text = spec.strip()
    if text.lower() in _EVERYTHING:
        return None
    if text.lower() == "none":
        return frozenset()
    selected: set[str] = set()
    for token in _tokens(text, "level"):
        at_or_above = token.endswith("+")
        name = token[:-1] if at_or_above else token
        try:
            level = normalize_level(name)
        except ValueError:
            expected = ", ".join(item.lower() for item in LEVELS)
            raise FilterError(f"unknown level {short_repr(token)}; expected {expected}, optionally followed by +") from None
        selected |= levels_at_or_above(level) if at_or_above else {level}
    return frozenset(selected)


def format_levels(levels: Iterable[str] | None) -> str:
    """The shortest text :func:`parse_levels` turns back into ``levels``."""
    if levels is None:
        return ""
    chosen = frozenset(normalize_level(level) for level in levels)
    if not chosen:
        return "none"
    for level in LEVELS:
        if chosen == levels_at_or_above(level):
            return level.lower() + "+"
    return ",".join(level.lower() for level in LEVELS if level in chosen)


def parse_sessions(spec: str | None) -> frozenset[str] | None:
    """Parse a session list such as ``"0, 3"``; ``""``, ``"*"``, ``"all"``, ``"any"`` mean every session."""
    if spec is None:
        return None
    if not isinstance(spec, str):
        raise TypeError(f"a session list must be a str, not {type(spec).__name__}")
    text = spec.strip()
    if text.lower() in _EVERYTHING:
        return None
    sessions = set()
    for token in _tokens(text, "session"):
        token = token[1:] if token.startswith("#") and len(token) > 1 else token
        if len(token) > MAX_SESSION_CHARS:
            raise FilterError(f"session {short_repr(token)} is longer than {MAX_SESSION_CHARS} characters")
        sessions.add(token)
    return frozenset(sessions)


def _session_key(session: str) -> tuple[int, int, str]:
    if session.isascii() and session.isdigit():
        return (0, int(session), session)
    return (1, 0, session)


def format_sessions(sessions: Iterable[str] | None) -> str:
    """Comma-separated sessions, numeric ones first in numeric order."""
    if sessions is None:
        return ""
    return ",".join(sorted(set(sessions), key=_session_key))


def parse_threads(spec: str | None) -> frozenset[int] | None:
    """Parse a thread id list such as ``"1234, 0x4d2, T99"``; empty, ``*``, ``all`` mean every thread."""
    if spec is None:
        return None
    if not isinstance(spec, str):
        raise TypeError(f"a thread list must be a str, not {type(spec).__name__}")
    text = spec.strip()
    if text.lower() in _EVERYTHING:
        return None
    threads = set()
    for token in _tokens(text, "thread"):
        found = _THREAD.fullmatch(token)
        value = None if found is None else int(found["hex"], 16) if found["hex"] else int(found["dec"])
        if value is None or value > MAX_THREAD_ID:
            raise FilterError(f"invalid thread id {short_repr(token)}; use decimal or 0x hexadecimal numbers")
        threads.add(value)
    return frozenset(threads)


def format_threads(threads: Iterable[int] | None) -> str:
    """Comma-separated thread ids in numeric order."""
    if threads is None:
        return ""
    return ",".join(str(thread) for thread in sorted(set(threads)))


def parse_globs(spec: str | None) -> tuple[str, ...]:
    """The globs of a comma-separated pattern list (blank items are dropped)."""
    if spec is None:
        return ()
    if not isinstance(spec, str):
        raise TypeError(f"a logger pattern must be a str or None, not {type(spec).__name__}")
    if len(spec.strip()) > MAX_PATTERN_CHARS:
        raise FilterError(f"the logger pattern is longer than {MAX_PATTERN_CHARS} characters")
    globs = tuple(item.strip() for item in spec.split(",") if item.strip())
    if len(globs) > MAX_LIST_ITEMS:
        raise FilterError(f"the logger pattern has more than {MAX_LIST_ITEMS} globs")
    return globs


# ---------------------------------------------------------------- time bounds


def _offset_at(utc_offset: UtcOffset, timestamp: float) -> int:
    value = utc_offset(timestamp) if callable(utc_offset) else utc_offset
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"a UTC offset must be an int number of seconds, not {type(value).__name__}")
    return value


def _seconds_of(found: re.Match[str]) -> float:
    fraction = found["f"] or ""
    seconds = int(found["h"] or 0) * 3600 + int(found["mi"] or 0) * 60 + int(found["s"] or 0)
    return seconds + (int(fraction) / 10 ** len(fraction) if fraction else 0.0)


@dataclass(frozen=True)
class TimeBound:
    """One end of a time range.

    ``kind`` is ``"absolute"`` (``value`` is a Unix time), ``"ago"`` (``value``
    seconds before "now"), ``"origin"`` (``value`` seconds after the time origin,
    as relative timestamps show it) or ``"clock"`` (``value`` seconds after local
    midnight, on the day of "now").  ``text`` is how it was written.
    """

    kind: str
    value: float
    text: str

    @property
    def is_absolute(self) -> bool:
        return self.kind == "absolute"

    def resolve(self, *, now: float, origin: float | None, utc_offset: UtcOffset = 0) -> TimeBound:
        """The absolute bound this one stands for at ``now``."""
        if self.kind == "absolute":
            return self
        if self.kind == "ago":
            moment = now - self.value
        elif self.kind == "origin":
            if origin is None:
                raise FilterError(f"{self.text} counts from the time origin, which this timeline does not have")
            moment = origin + self.value
        else:
            offset = _offset_at(utc_offset, now)
            midnight = math.floor((now + offset) / 86400) * 86400 - offset
            moment = midnight + self.value
            if moment > now:
                moment -= 86400  # the most recent such time of day
        return TimeBound("absolute", _clamp(moment), self.text)

    def describe(self, utc_offset: UtcOffset = 0) -> str:
        if self.kind != "absolute" or self.text == "":
            return self.text or format_absolute(self.value, utc_offset)
        shown = format_absolute(self.value, utc_offset)
        return self.text if self.text == shown else f"{self.text} ({shown})"


def parse_time_bound(spec: str | None, *, utc_offset: UtcOffset = 0) -> TimeBound | None:
    """Parse a time such as ``-5m``, ``+12.5s``, ``18:20``, ``2026-11-29 18:20`` or ``now``.

    * ``-<number>[unit]`` - that long before "now" (the newest entry of an opened
      timeline); units are ``ms``, ``s`` (the default), ``m``/``min``, ``h``, ``d``;
    * ``+<number>[unit]`` - that long after the time origin, as relative timestamps
      count;
    * ``HH:MM[:SS[.fff]]`` - that time of day (the most recent one);
    * ``YYYY-MM-DD[THH:MM[:SS[.fff]]][Z|+HH:MM]`` - an absolute time, local unless
      it names a UTC offset;
    * ``now``; empty, ``*``, ``all``, ``any`` mean no bound (``None``).
    """
    if spec is None:
        return None
    if not isinstance(spec, str):
        raise TypeError(f"a time must be a str, not {type(spec).__name__}")
    text = spec.strip()
    if text.lower() in _EVERYTHING:
        return None
    if len(text) > MAX_TIME_SPEC_CHARS:
        raise FilterError(f"the time {short_repr(text)} is longer than {MAX_TIME_SPEC_CHARS} characters")
    if text.lower() == "now":
        return TimeBound("ago", 0.0, "now")
    found = _RELATIVE_TIME.fullmatch(text)
    if found is not None:
        seconds = float(found["number"]) * _UNITS[(found["unit"] or "s").lower()]
        if seconds > _MAX_SPAN_SECONDS:
            raise FilterError(f"the time span {short_repr(text)} is too long")
        return TimeBound("ago" if found["sign"] == "-" else "origin", seconds, text)
    found = _CLOCK_TIME.fullmatch(text)
    if found is not None:
        if int(found["h"]) > 23 or int(found["mi"]) > 59 or int(found["s"] or 0) > 59:
            raise FilterError(f"invalid time of day {short_repr(text)}")
        return TimeBound("clock", _seconds_of(found), text)
    found = _ISO_TIME.fullmatch(text)
    if found is not None:
        return TimeBound("absolute", _absolute(found, text, utc_offset), text)
    raise FilterError(
        f"invalid time {short_repr(text)}; use for example -5m, +12.5s, 18:20, 2026-11-29 18:20 or 2026-11-29T18:20:00Z"
    )


def _clamp(moment: float) -> float:
    return min(max(moment, MIN_TIMESTAMP), MAX_TIMESTAMP)


def _absolute(found: re.Match[str], text: str, utc_offset: UtcOffset) -> float:
    try:
        day = date(int(found["y"]), int(found["mo"]), int(found["d"])).toordinal() - _EPOCH_DAY
    except ValueError as exc:
        raise FilterError(f"invalid date {short_repr(text)}: {exc}") from None
    if int(found["h"] or 0) > 23 or int(found["mi"] or 0) > 59 or int(found["s"] or 0) > 59:
        raise FilterError(f"invalid time {short_repr(text)}")
    local = day * 86400 + _seconds_of(found)
    zone = found["z"]
    if zone is None:
        offset = _offset_at(utc_offset, local - _offset_at(utc_offset, local))
    elif zone.upper() == "Z":
        offset = 0
    else:
        digits = zone[1:].replace(":", "")
        hours, minutes = int(digits[:2]), int(digits[2:])
        if hours > 23 or minutes > 59:
            raise FilterError(f"invalid UTC offset in {short_repr(text)}")
        offset = (hours * 3600 + minutes * 60) * (-1 if zone[0] == "-" else 1)
    return _clamp(local - offset)


def _coerce_bound(bound: object, name: str) -> TimeBound | None:
    if bound is None:
        return None
    if isinstance(bound, TimeBound):
        if bound.kind not in ("absolute", "ago", "origin", "clock"):
            raise ValueError(f"unknown time bound kind {bound.kind!r}")
        return bound
    if isinstance(bound, str):
        return parse_time_bound(bound)
    if isinstance(bound, bool) or not isinstance(bound, (int, float)) or not math.isfinite(bound):
        raise TypeError(f"{name} must be a TimeBound, a Unix time, a str or None, not {type(bound).__name__}")
    return TimeBound("absolute", _clamp(float(bound)), "")


# ------------------------------------------------------------------ coercion


def _coerce_levels(levels: object) -> frozenset[str] | None:
    if levels is None:
        return None
    if isinstance(levels, str):
        return parse_levels(levels)
    if not isinstance(levels, Iterable):
        raise TypeError(f"levels must be a set of str, a str or None, not {type(levels).__name__}")
    chosen = set()
    for count, level in enumerate(levels, 1):
        if count > MAX_LIST_ITEMS:
            raise FilterError(f"more than {MAX_LIST_ITEMS} levels")
        try:
            chosen.add(normalize_level(level))
        except ValueError as exc:
            raise FilterError(str(exc)) from None
    return frozenset(chosen)


def _coerce_sessions(sessions: object) -> frozenset[str] | None:
    if sessions is None:
        return None
    if isinstance(sessions, str):
        return parse_sessions(sessions)
    if not isinstance(sessions, Iterable):
        raise TypeError(f"sessions must be a set of str, a str or None, not {type(sessions).__name__}")
    chosen = set()
    for count, session in enumerate(sessions, 1):
        if count > MAX_LIST_ITEMS:
            raise FilterError(f"more than {MAX_LIST_ITEMS} sessions")
        if isinstance(session, int) and not isinstance(session, bool):
            session = str(session)
        if not isinstance(session, str):
            raise TypeError(f"a session must be a str or int, not {type(session).__name__}")
        if len(session) > MAX_SESSION_CHARS:
            raise FilterError(f"session {short_repr(session)} is longer than {MAX_SESSION_CHARS} characters")
        chosen.add(session)
    return frozenset(chosen)


def _coerce_threads(threads: object) -> frozenset[int] | None:
    if threads is None:
        return None
    if isinstance(threads, str):
        return parse_threads(threads)
    if not isinstance(threads, Iterable):
        raise TypeError(f"threads must be a set of int, a str or None, not {type(threads).__name__}")
    chosen = set()
    for count, thread in enumerate(threads, 1):
        if count > MAX_LIST_ITEMS:
            raise FilterError(f"more than {MAX_LIST_ITEMS} threads")
        if isinstance(thread, bool) or not isinstance(thread, int):
            raise TypeError(f"a thread id must be an int, not {type(thread).__name__}")
        if not 0 <= thread <= MAX_THREAD_ID:
            raise FilterError(f"invalid thread id {short_repr(thread)}")
        chosen.add(thread)
    return frozenset(chosen)


def _compile(regex: object, ignore_case: bool) -> re.Pattern[str] | None:
    if regex is None or regex == "":
        return None
    if isinstance(regex, re.Pattern):
        if not isinstance(regex.pattern, str):
            raise TypeError("message_regex must be a str pattern, not a bytes pattern")
        if len(regex.pattern) > MAX_REGEX_CHARS:
            raise FilterError(f"the message regex is longer than {MAX_REGEX_CHARS} characters")
        return regex
    if not isinstance(regex, str):
        raise TypeError(f"message_regex must be a str, a compiled pattern or None, not {type(regex).__name__}")
    if len(regex) > MAX_REGEX_CHARS:
        raise FilterError(f"the message regex is longer than {MAX_REGEX_CHARS} characters")
    try:
        return re.compile(regex, re.IGNORECASE if ignore_case else 0)
    except (re.error, OverflowError, RecursionError, ValueError) as exc:
        raise FilterError(f"invalid message regex: {exc}") from None


def _apply(matches: Callable[[LogEntry], bool], entries: Iterable[LogEntry], progress: Progress | None) -> list[LogEntry]:
    if progress is None:
        return [entry for entry in entries if matches(entry)]
    total = len(entries) if isinstance(entries, Sized) else 0
    result = []
    for index, entry in enumerate(entries):
        if index % PROGRESS_EVERY == 0:
            progress(index, total)
        if matches(entry):
            result.append(entry)
    progress(total, total)
    return result


def _quoted(globs: tuple[str, ...]) -> str:
    return " or ".join(repr(item) for item in globs)


class LogFilter:
    """Accepts the entries that satisfy every configured criterion (AND)."""

    __slots__ = (
        "_exclude",
        "_exclude_keys",
        "_globs",
        "_ignore_case",
        "_invert",
        "_levels",
        "_logger_keys",
        "_regex",
        "_search_traces",
        "_sessions",
        "_since",
        "_threads",
        "_until",
    )

    def __init__(
        self,
        levels: Iterable[str] | str | None = None,
        logger_pattern: str | None = None,
        message_regex: str | re.Pattern[str] | None = None,
        *,
        sessions: Iterable[str] | str | None = None,
        ignore_case: bool = True,
        exclude_loggers: str | None = None,
        invert_message: bool = False,
        search_traces: bool = True,
        threads: Iterable[int] | str | None = None,
        since: TimeBound | float | str | None = None,
        until: TimeBound | float | str | None = None,
    ) -> None:
        for name, flag in (("ignore_case", ignore_case), ("invert_message", invert_message), ("search_traces", search_traces)):
            if not isinstance(flag, bool):
                raise TypeError(f"{name} must be a bool")
        self._ignore_case = ignore_case
        self._invert = invert_message
        self._search_traces = search_traces
        self._levels = _coerce_levels(levels)
        self._sessions = _coerce_sessions(sessions)
        self._threads = _coerce_threads(threads)
        self._globs = parse_globs(logger_pattern)
        self._exclude = parse_globs(exclude_loggers)
        self._logger_keys = tuple(item.casefold() for item in self._globs) if ignore_case else self._globs
        self._exclude_keys = tuple(item.casefold() for item in self._exclude) if ignore_case else self._exclude
        self._regex = _compile(message_regex, ignore_case)
        self._since = _coerce_bound(since, "since")
        self._until = _coerce_bound(until, "until")

    @property
    def levels(self) -> frozenset[str] | None:
        return self._levels

    @property
    def logger_pattern(self) -> str | None:
        """The logger globs as text (``None`` when there are none)."""
        return ", ".join(self._globs) or None

    @property
    def exclude_loggers(self) -> str | None:
        return ", ".join(self._exclude) or None

    @property
    def message_regex(self) -> str | None:
        return None if self._regex is None else self._regex.pattern

    @property
    def invert_message(self) -> bool:
        return self._invert

    @property
    def search_traces(self) -> bool:
        return self._search_traces

    @property
    def sessions(self) -> frozenset[str] | None:
        return self._sessions

    @property
    def threads(self) -> frozenset[int] | None:
        return self._threads

    @property
    def since(self) -> TimeBound | None:
        return self._since

    @property
    def until(self) -> TimeBound | None:
        return self._until

    @property
    def ignore_case(self) -> bool:
        return self._ignore_case

    @property
    def is_empty(self) -> bool:
        """True when the filter accepts every entry because no criterion is set."""
        return (
            self._levels is None
            and self._sessions is None
            and self._threads is None
            and not self._globs
            and not self._exclude
            and self._regex is None
            and self._since is None
            and self._until is None
        )

    @property
    def needs_resolution(self) -> bool:
        """Whether a time bound is relative, so :meth:`resolved` must be applied first."""
        return any(bound is not None and not bound.is_absolute for bound in (self._since, self._until))

    @property
    def wants_levels(self) -> frozenset[str]:
        """The levels this filter can let through (every level when unrestricted)."""
        return frozenset(LEVELS) if self._levels is None else self._levels

    def resolved(self, *, now: float, origin: float | None = None, utc_offset: UtcOffset = 0) -> LogFilter:
        """This filter with relative time bounds replaced by absolute ones."""
        if not self.needs_resolution:
            return self
        copy = object.__new__(LogFilter)
        for name in LogFilter.__slots__:
            object.__setattr__(copy, name, getattr(self, name))
        copy._since = None if self._since is None else self._since.resolve(now=now, origin=origin, utc_offset=utc_offset)
        copy._until = None if self._until is None else self._until.resolve(now=now, origin=origin, utc_offset=utc_offset)
        return copy

    def _found(self, entry: LogEntry) -> bool:
        regex = self._regex
        assert regex is not None
        if regex.search(entry.message) is not None:
            return True
        return self._search_traces and bool(entry.stack_trace) and regex.search(entry.stack_trace) is not None

    def matches(self, entry: LogEntry) -> bool:
        if not isinstance(entry, LogEntry):
            raise TypeError(f"expected a LogEntry, not {type(entry).__name__}")
        if self._levels is not None and entry.level not in self._levels:
            return False
        if self._sessions is not None and entry.session not in self._sessions:
            return False
        if self._threads is not None and entry.thread not in self._threads:
            return False
        if self._since is not None or self._until is not None:
            if self.needs_resolution:
                raise FilterError("the filter has relative times; call resolved() before applying it")
            if self._since is not None and entry.timestamp < self._since.value:
                return False
            if self._until is not None and entry.timestamp > self._until.value:
                return False
        if self._logger_keys or self._exclude_keys:
            name = entry.logger.casefold() if self._ignore_case else entry.logger
            if self._logger_keys and not any(glob_match(key, name) for key in self._logger_keys):
                return False
            if any(glob_match(key, name) for key in self._exclude_keys):
                return False
        return self._regex is None or self._found(entry) != self._invert

    def apply(self, entries: Iterable[LogEntry], *, progress: Progress | None = None) -> list[LogEntry]:
        """The matching entries, in their original order.

        ``progress(done, total)`` is called every :data:`PROGRESS_EVERY` entries and
        may raise :class:`~.errors.Cancelled` to stop.
        """
        if self.needs_resolution:
            raise FilterError("the filter has relative times; call resolved() before applying it")
        return _apply(self.matches, entries, progress)

    def describe(self, utc_offset: UtcOffset = 0) -> str:
        """A one-line human-readable summary; ``"none"`` for an empty filter."""
        parts = []
        if self._levels is not None:
            parts.append("levels " + (", ".join(level for level in LEVELS if level in self._levels) or "(none)"))
        if self._globs:
            parts.append(f"logger {_quoted(self._globs)}")
        if self._exclude:
            parts.append(f"not logger {_quoted(self._exclude)}")
        if self._regex is not None:
            flags = "i" if self._regex.flags & re.IGNORECASE else ""
            where = "" if self._search_traces else " (not in stack traces)"
            parts.append(f"message {'not ' if self._invert else ''}/{self._regex.pattern}/{flags}{where}")
        if self._sessions is not None:
            parts.append("sessions " + (format_sessions(self._sessions) or "(none)"))
        if self._threads is not None:
            parts.append("threads " + (format_threads(self._threads) or "(none)"))
        if self._since is not None:
            parts.append("since " + self._since.describe(utc_offset))
        if self._until is not None:
            parts.append("until " + self._until.describe(utc_offset))
        if parts and not self._ignore_case:
            parts.append("case-sensitive")
        return "; ".join(parts) if parts else "none"

    def _key(self) -> tuple[object, ...]:
        regex = None if self._regex is None else (self._regex.pattern, self._regex.flags)
        since = None if self._since is None else (self._since.kind, self._since.value)
        until = None if self._until is None else (self._until.kind, self._until.value)
        return (
            self._levels,
            self._globs,
            regex,
            self._sessions,
            self._ignore_case,
            self._exclude,
            self._invert,
            self._search_traces,
            self._threads,
            since,
            until,
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, LogFilter):
            return NotImplemented
        return self._key() == other._key()

    def __hash__(self) -> int:
        return hash(self._key())

    def __repr__(self) -> str:
        return f"LogFilter({self.describe()})"

    def __and__(self, other: object) -> AllOf:
        if not isinstance(other, (LogFilter, AllOf)):
            return NotImplemented
        return AllOf(self, other)


class AllOf:
    """The AND composition of several filters (nested compositions are flattened)."""

    __slots__ = ("_filters",)

    def __init__(self, *filters: LogFilter | AllOf) -> None:
        flat: list[LogFilter] = []
        for item in filters:
            if isinstance(item, AllOf):
                flat.extend(item.filters)
            elif isinstance(item, LogFilter):
                flat.append(item)
            else:
                raise TypeError(f"AllOf combines LogFilter objects, not {type(item).__name__}")
        self._filters = tuple(flat)

    @property
    def filters(self) -> tuple[LogFilter, ...]:
        return self._filters

    @property
    def is_empty(self) -> bool:
        return all(item.is_empty for item in self._filters)

    @property
    def needs_resolution(self) -> bool:
        return any(item.needs_resolution for item in self._filters)

    @property
    def wants_levels(self) -> frozenset[str]:
        result = frozenset(LEVELS)
        for item in self._filters:
            result &= item.wants_levels
        return result

    def resolved(self, *, now: float, origin: float | None = None, utc_offset: UtcOffset = 0) -> AllOf:
        return AllOf(*(item.resolved(now=now, origin=origin, utc_offset=utc_offset) for item in self._filters))

    def matches(self, entry: LogEntry) -> bool:
        if not isinstance(entry, LogEntry):
            raise TypeError(f"expected a LogEntry, not {type(entry).__name__}")
        return all(item.matches(entry) for item in self._filters)

    def apply(self, entries: Iterable[LogEntry], *, progress: Progress | None = None) -> list[LogEntry]:
        if self.needs_resolution:
            raise FilterError("the filter has relative times; call resolved() before applying it")
        return _apply(self.matches, entries, progress)

    def describe(self, utc_offset: UtcOffset = 0) -> str:
        parts = [item.describe(utc_offset) for item in self._filters if not item.is_empty]
        return " AND ".join(f"({part})" if len(parts) > 1 else part for part in parts) if parts else "none"

    def __repr__(self) -> str:
        return f"AllOf({self.describe()})"

    def __and__(self, other: object) -> AllOf:
        if not isinstance(other, (LogFilter, AllOf)):
            return NotImplemented
        return AllOf(self, other)


AnyFilter = Union[LogFilter, AllOf]
