"""Time ranges, several and excluded logger globs, inverted regexes, threads and progress."""

from __future__ import annotations

import pytest

from log_timeline.core.errors import Cancelled, FilterError
from log_timeline.core.filters import (
    MAX_LIST_ITEMS,
    MAX_PATTERN_CHARS,
    AllOf,
    LogFilter,
    TimeBound,
    format_threads,
    parse_globs,
    parse_sessions,
    parse_threads,
    parse_time_bound,
)
from log_timeline.core.models import LEVELS, MAX_TIMESTAMP, MIN_TIMESTAMP, LogEntry

DAY = 86_400
NOW = 1_700_000_000.0  # 2023-11-14T22:13:20Z

ENTRIES = [
    LogEntry(NOW - 600, "info", "BinaryView", "loaded", "0", thread=1),
    LogEntry(NOW - 240, "warn", "BinaryView.PE", "odd section", "1", thread=2),
    LogEntry(NOW - 60, "error", "PluginX", "boom", "1", thread=1, stack_trace="Traceback\nValueError: bad"),
    LogEntry(NOW - 1, "info", "Analysis", "done", "2", thread=3),
]


def messages(entries: list[LogEntry]) -> list[str]:
    return [entry.message for entry in entries]


# ---------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    "spec, kind, value",
    [
        ("-5m", "ago", 300.0),
        ("-30", "ago", 30.0),
        ("- 2 h", "ago", 7200.0),
        ("-1.5MIN", "ago", 90.0),
        ("-250ms", "ago", 0.25),
        ("-1d", "ago", 86400.0),
        ("-.5s", "ago", 0.5),
        ("+12.5s", "origin", 12.5),
        ("+2m", "origin", 120.0),
        ("now", "ago", 0.0),
        ("18:20", "clock", 18 * 3600 + 20 * 60),
        ("7:05:30.25", "clock", 7 * 3600 + 5 * 60 + 30.25),
        ("1970-01-02", "absolute", 86400.0),
        ("1970-01-01T00:00:01Z", "absolute", 1.0),
        ("1970-01-01 01:00:00+01:00", "absolute", 0.0),
        ("1970-01-01T00:00:00.5-0130", "absolute", 5400.5),
        ("1970-01-01t01:00z", "absolute", 3600.0),
    ],
)
def test_parse_time_bound(spec, kind, value):
    bound = parse_time_bound(spec)
    assert bound is not None and (bound.kind, bound.value, bound.text) == (kind, pytest.approx(value), spec.strip())


@pytest.mark.parametrize("spec", [None, "", "  ", "*", "all", "ANY"])
def test_empty_time_bounds(spec):
    assert parse_time_bound(spec) is None


@pytest.mark.parametrize(
    "spec, message",
    [
        ("yesterday", "invalid time"),
        ("-5 weeks", "invalid time"),
        ("25:00", "invalid time of day"),
        ("12:60", "invalid time of day"),
        ("1970-02-30", "invalid date"),
        ("1970-01-01T24:00", "invalid time"),
        ("1970-01-01T00:00+24:00", "invalid UTC offset"),
        ("-99999999999999d", "too long"),
        ("1" * 70, "longer than 64 characters"),
    ],
)
def test_invalid_time_bounds(spec, message):
    with pytest.raises(FilterError, match=message):
        parse_time_bound(spec)
    with pytest.raises(TypeError):
        parse_time_bound(5)  # type: ignore[arg-type]


def test_naive_absolute_times_are_local():
    assert parse_time_bound("1970-01-01T01:00", utc_offset=3600).value == 0.0  # type: ignore[union-attr]
    assert parse_time_bound("1970-01-01T01:00", utc_offset=lambda ts: 3600).value == 0.0  # type: ignore[union-attr]
    assert parse_time_bound("0001-01-01").value == MIN_TIMESTAMP  # type: ignore[union-attr]  # clamped into range


def test_resolving_relative_bounds():
    origin = NOW - 1000
    assert TimeBound("ago", 300, "-5m").resolve(now=NOW, origin=None) == TimeBound("absolute", NOW - 300, "-5m")
    assert TimeBound("origin", 12.5, "+12.5s").resolve(now=NOW, origin=origin).value == origin + 12.5
    with pytest.raises(FilterError, match="time origin"):
        TimeBound("origin", 1, "+1s").resolve(now=NOW, origin=None)
    absolute = TimeBound("absolute", 5.0, "")
    assert absolute.resolve(now=NOW, origin=None) is absolute
    # a time of day is the most recent such time, in local time
    clock = parse_time_bound("22:00")
    assert clock.resolve(now=NOW, origin=None).value == NOW - 13 * 60 - 20  # type: ignore[union-attr]
    later = parse_time_bound("23:00")
    assert later.resolve(now=NOW, origin=None).value == NOW - 13 * 60 - 20 + 3600 - DAY  # type: ignore[union-attr]
    assert later.resolve(now=NOW, origin=None, utc_offset=3600).value == NOW - 13 * 60 - 20  # type: ignore[union-attr]
    assert TimeBound("ago", 1e11, "-x").resolve(now=NOW, origin=None).value == MIN_TIMESTAMP


def test_time_bound_descriptions():
    assert TimeBound("ago", 300, "-5m").describe() == "-5m"
    assert TimeBound("absolute", 0.0, "").describe() == "1970-01-01T00:00:00.000Z"
    assert TimeBound("absolute", 0.0, "-5m").describe(3600) == "-5m (1970-01-01T01:00:00.000+01:00)"
    assert TimeBound("absolute", 1.0, "1970-01-01T00:00:01.000Z").describe() == "1970-01-01T00:00:01.000Z"


def test_parse_threads_and_format_threads():
    assert parse_threads(None) is None and parse_threads(" all ") is None
    assert parse_threads("1234, 0x4D2 T99 t7") == {1234, 99, 7}
    assert format_threads({99, 7, 1234}) == "7,99,1234" and format_threads(None) == ""
    assert parse_threads(format_threads({1, 2**64 - 1})) == {1, 2**64 - 1}
    for bad in ("x", "-1", "0x", "18446744073709551616", "1.5"):
        with pytest.raises(FilterError, match="invalid thread id"):
            parse_threads(bad)
    with pytest.raises(TypeError):
        parse_threads(3)  # type: ignore[arg-type]


def test_parse_globs_and_sessions_with_hashes():
    assert parse_globs(None) == () and parse_globs(" a* , ,b? ") == ("a*", "b?")
    with pytest.raises(FilterError):
        parse_globs("x" * (MAX_PATTERN_CHARS + 1))
    with pytest.raises(FilterError):
        parse_globs(",".join("a" * (MAX_LIST_ITEMS + 1)))
    with pytest.raises(TypeError):
        parse_globs(1)  # type: ignore[arg-type]
    assert parse_sessions("#3, #0 7") == {"3", "0", "7"}


# --------------------------------------------------------------- matching


def test_several_logger_globs_are_ored():
    flt = LogFilter(logger_pattern="Binary*, analysis")
    assert messages(flt.apply(ENTRIES)) == ["loaded", "odd section", "done"]
    assert flt.logger_pattern == "Binary*, analysis"
    assert flt.describe() == "logger 'Binary*' or 'analysis'"


def test_excluded_loggers():
    flt = LogFilter(exclude_loggers="*.PE, Plugin?")
    assert messages(flt.apply(ENTRIES)) == ["loaded", "done"]
    assert flt.exclude_loggers == "*.PE, Plugin?" and not flt.is_empty
    assert flt.describe() == "not logger '*.PE' or 'Plugin?'"
    both = LogFilter(logger_pattern="Binary*", exclude_loggers="*PE")
    assert messages(both.apply(ENTRIES)) == ["loaded"]
    assert messages(LogFilter(exclude_loggers="binaryview", ignore_case=False).apply(ENTRIES)) == messages(ENTRIES)


def test_inverted_message_regex():
    assert LogFilter(message_regex="o", invert_message=True).apply(ENTRIES) == []  # every message has an "o"
    flt = LogFilter(message_regex="^d", invert_message=True)
    assert messages(flt.apply(ENTRIES)) == ["loaded", "odd section", "boom"]
    assert flt.invert_message and flt.describe() == "message not /^d/i"


def test_stack_traces_are_searched_unless_turned_off():
    assert messages(LogFilter(message_regex="ValueError").apply(ENTRIES)) == ["boom"]
    off = LogFilter(message_regex="ValueError", search_traces=False)
    assert off.apply(ENTRIES) == [] and not off.search_traces
    assert off.describe() == "message /ValueError/i (not in stack traces)"
    inverted = LogFilter(message_regex="ValueError", invert_message=True)
    assert "boom" not in messages(inverted.apply(ENTRIES))  # found in the trace: not kept when inverted


def test_thread_filter():
    flt = LogFilter(threads="1")
    assert messages(flt.apply(ENTRIES)) == ["loaded", "boom"] and flt.threads == {1}
    assert LogFilter(threads=[2, 3]).describe() == "threads 2,3"
    assert LogFilter(threads=set()).apply(ENTRIES) == [] and LogFilter(threads=set()).describe() == "threads (none)"
    assert LogFilter(threads="1").apply([LogEntry(0, "info")]) == []  # no thread id: no match
    for bad, error in ((5, TypeError), (["1"], TypeError), ([True], TypeError), ([-1], FilterError), (range(MAX_LIST_ITEMS + 1), FilterError)):
        with pytest.raises(error):
            LogFilter(threads=bad)  # type: ignore[arg-type]


def test_time_range():
    flt = LogFilter(since=NOW - 300, until=NOW - 30)
    assert messages(flt.apply(ENTRIES)) == ["odd section", "boom"]
    assert flt.since == TimeBound("absolute", NOW - 300, "") and not flt.needs_resolution
    inclusive = LogFilter(since=NOW - 60, until=NOW - 60)
    assert messages(inclusive.apply(ENTRIES)) == ["boom"]
    relative = LogFilter(since="-5m")
    assert relative.needs_resolution and not relative.is_empty
    with pytest.raises(FilterError, match="resolved"):
        relative.apply(ENTRIES)
    with pytest.raises(FilterError, match="resolved"):
        relative.matches(ENTRIES[0])
    resolved = relative.resolved(now=NOW)
    assert not resolved.needs_resolution and messages(resolved.apply(ENTRIES)) == ["odd section", "boom", "done"]
    assert resolved.describe().startswith("since -5m (2023-11-14T22:08:20.000Z)")
    assert resolved.resolved(now=0) is resolved
    assert relative == LogFilter(since=parse_time_bound("-5m")) and relative != resolved
    origin = LogFilter(since="+401s").resolved(now=NOW, origin=NOW - 1000)
    assert messages(origin.apply(ENTRIES)) == ["odd section", "boom", "done"]
    for bad in (True, "nonsense", [1]):
        with pytest.raises((TypeError, FilterError)):
            LogFilter(since=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        LogFilter(until=TimeBound("weird", 1, "x"))
    with pytest.raises(TypeError):
        LogFilter(since=float("nan"))
    assert LogFilter(until=MAX_TIMESTAMP * 10).until.value == MAX_TIMESTAMP  # type: ignore[union-attr]


def test_combined_new_criteria_and_composition():
    flt = LogFilter("info+", "Binary*", "o", threads="1,2", since="-11m", exclude_loggers="*PE")
    both = AllOf(flt, LogFilter(sessions="0"))
    assert both.needs_resolution
    resolved = both.resolved(now=NOW)
    assert messages(resolved.apply(ENTRIES)) == ["loaded"]
    with pytest.raises(FilterError):
        both.apply(ENTRIES)
    assert "since -11m" in resolved.describe()


def test_wants_levels():
    assert LogFilter().wants_levels == frozenset(LEVELS)
    assert LogFilter("warning+").wants_levels == {"WARNING", "ERROR", "ALERT"}
    assert AllOf(LogFilter("info+"), LogFilter("debug,info,error")).wants_levels == {"INFO", "ERROR"}


def test_flags_must_be_booleans():
    for name in ("invert_message", "search_traces", "ignore_case"):
        with pytest.raises(TypeError, match=name):
            LogFilter(**{name: 1})  # type: ignore[arg-type]


def test_new_criteria_take_part_in_equality():
    base = LogFilter(message_regex="x")
    assert base != LogFilter(message_regex="x", invert_message=True)
    assert base != LogFilter(message_regex="x", search_traces=False)
    assert LogFilter(threads="1") == LogFilter(threads=[1]) and hash(LogFilter(threads="1")) == hash(LogFilter(threads=[1]))
    assert LogFilter(exclude_loggers="a") != LogFilter(logger_pattern="a")


# --------------------------------------------------------------- progress


def test_apply_reports_progress_and_can_be_cancelled():
    entries = [LogEntry(float(index), "info") for index in range(2500)]
    seen = []
    assert len(LogFilter("info").apply(entries, progress=lambda done, total: seen.append((done, total)))) == 2500
    assert seen == [(0, 2500), (1000, 2500), (2000, 2500), (2500, 2500)]
    seen.clear()
    assert len(AllOf(LogFilter()).apply(iter(entries), progress=lambda done, total: seen.append(total))) == 2500
    assert set(seen) == {0}  # the total of an iterator is unknown

    def stop(done: int, total: int) -> None:
        if done >= 1000:
            raise Cancelled("filtering")

    with pytest.raises(Cancelled):
        LogFilter("info").apply(entries, progress=stop)


def test_until_is_described_and_offsets_are_checked():
    assert LogFilter(until=0.0).describe() == "until 1970-01-01T00:00:00.000Z"
    assert LogFilter(since="-1h", until="now").describe() == "since -1h; until now"
    with pytest.raises(TypeError, match="UTC offset"):
        parse_time_bound("1970-01-01", utc_offset=lambda timestamp: 1.5)  # type: ignore[arg-type,return-value]
