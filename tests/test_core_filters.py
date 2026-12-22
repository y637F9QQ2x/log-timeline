"""Level, logger, message and session filters and their composition."""

from __future__ import annotations

import fnmatch
import itertools
import os
import re
import time

import pytest

from log_timeline.core.errors import FilterError
from log_timeline.core.filters import (
    MAX_LIST_ITEMS,
    MAX_PATTERN_CHARS,
    MAX_REGEX_CHARS,
    MAX_SPEC_CHARS,
    AllOf,
    LogFilter,
    format_levels,
    format_sessions,
    glob_match,
    parse_levels,
    parse_sessions,
)
from log_timeline.core.models import LEVELS, LogEntry
from log_timeline.core.ringbuffer import RingBuffer

ENTRIES = [
    LogEntry(1.0, "debug", "BinaryView.PE", "Parsing headers", "1"),
    LogEntry(2.0, "info", "Default", "Loaded 3 plugins", "0"),
    LogEntry(3.0, "warn", "BinaryView.ELF", "Section .text overlaps", "2"),
    LogEntry(4.0, "error", "PluginX", "Traceback (most recent call last)\nValueError: boom", "0"),
    LogEntry(5.0, "alert", "Default", "License expires soon", "0"),
    LogEntry(6.0, "info", "", "no logger", "1"),
]


def stamps(entries: list[LogEntry]) -> list[float]:
    return [entry.timestamp for entry in entries]


def test_level_filter():
    assert stamps(LogFilter({"WARNING", "error"}).apply(ENTRIES)) == [3.0, 4.0]
    assert stamps(LogFilter(["info"]).apply(ENTRIES)) == [2.0, 6.0]
    assert LogFilter({"warn"}).levels == {"WARNING"}


def test_levels_given_as_text_use_the_list_syntax():
    assert stamps(LogFilter("warning+").apply(ENTRIES)) == [3.0, 4.0, 5.0]
    assert stamps(LogFilter("debug, alert").apply(ENTRIES)) == [1.0, 5.0]


def test_regex_filter_searches_the_message():
    assert stamps(LogFilter(message_regex=r"plug").apply(ENTRIES)) == [2.0]
    assert stamps(LogFilter(message_regex=r"^ValueError").apply(ENTRIES)) == []
    assert stamps(LogFilter(message_regex=r"(?m)^ValueError").apply(ENTRIES)) == [4.0]
    assert stamps(LogFilter(message_regex=r"\d+ plugins").apply(ENTRIES)) == [2.0]


def test_regex_is_case_insensitive_by_default():
    assert stamps(LogFilter(message_regex="LICENSE").apply(ENTRIES)) == [5.0]
    assert stamps(LogFilter(message_regex="LICENSE", ignore_case=False).apply(ENTRIES)) == []
    assert stamps(LogFilter(message_regex="License", ignore_case=False).apply(ENTRIES)) == [5.0]


def test_combined_criteria_are_anded():
    flt = LogFilter("info+", "default", "e")
    assert stamps(flt.apply(ENTRIES)) == [2.0, 5.0]
    assert stamps(LogFilter("info+", "default", "e", sessions={"0"}).apply(ENTRIES)) == [2.0, 5.0]
    assert stamps(LogFilter("alert", "default", "plugins").apply(ENTRIES)) == []


def test_logger_glob():
    assert stamps(LogFilter(logger_pattern="BinaryView.*").apply(ENTRIES)) == [1.0, 3.0]
    assert stamps(LogFilter(logger_pattern="binaryview.p?").apply(ENTRIES)) == [1.0]
    assert stamps(LogFilter(logger_pattern="*view*").apply(ENTRIES)) == [1.0, 3.0]
    assert stamps(LogFilter(logger_pattern="Default").apply(ENTRIES)) == [2.0, 5.0]
    assert stamps(LogFilter(logger_pattern="Def").apply(ENTRIES)) == []  # globs match whole names


def test_logger_glob_can_be_case_sensitive():
    assert stamps(LogFilter(logger_pattern="default", ignore_case=False).apply(ENTRIES)) == []
    assert stamps(LogFilter(logger_pattern="Default", ignore_case=False).apply(ENTRIES)) == [2.0, 5.0]


def test_logger_glob_uses_unicode_case_folding():
    entries = [LogEntry(0, "info", "Stra\xdfe"), LogEntry(1, "info", "STRASSE")]
    assert stamps(LogFilter(logger_pattern="strasse").apply(entries)) == [0.0, 1.0]


def test_session_filter():
    assert stamps(LogFilter(sessions={"0"}).apply(ENTRIES)) == [2.0, 4.0, 5.0]
    assert stamps(LogFilter(sessions=[1, "2"]).apply(ENTRIES)) == [1.0, 3.0, 6.0]
    assert stamps(LogFilter(sessions="1, 2").apply(ENTRIES)) == [1.0, 3.0, 6.0]
    assert LogFilter(sessions=[1]).sessions == {"1"}


def test_empty_filter_matches_everything():
    flt = LogFilter()
    assert flt.is_empty
    assert flt.apply(ENTRIES) == ENTRIES
    assert flt.describe() == "none"


def test_blank_inputs_mean_no_restriction():
    flt = LogFilter(None, "   ", "", sessions="")
    assert flt.is_empty
    assert LogFilter("all").is_empty and LogFilter("*").is_empty


def test_empty_sets_match_nothing():
    assert LogFilter(set()).apply(ENTRIES) == []
    assert LogFilter(sessions=set()).apply(ENTRIES) == []
    assert LogFilter("none").levels == frozenset()


def test_a_compiled_pattern_is_used_as_is():
    flt = LogFilter(message_regex=re.compile("LOADED"))
    assert flt.apply(ENTRIES) == []  # the pattern's own flags win over ignore_case
    assert stamps(LogFilter(message_regex=re.compile("LOADED", re.I)).apply(ENTRIES)) == [2.0]
    with pytest.raises(TypeError):
        LogFilter(message_regex=re.compile(b"bytes"))
    with pytest.raises(FilterError):
        LogFilter(message_regex=re.compile("a" * (MAX_REGEX_CHARS + 1)))


@pytest.mark.parametrize(
    "regex",
    ["(", "[a-", "a{2,1}", "*", "\\", "(?P<x>a)(?P<x>b)", "(?<=a+)b", "a{4294967296}", "(" * 500 + ")" * 500],
)
def test_invalid_regexes_are_filter_errors(regex):
    with pytest.raises(FilterError, match="invalid message regex"):
        LogFilter(message_regex=regex)


def test_size_limits():
    LogFilter(logger_pattern="a" * MAX_PATTERN_CHARS)
    LogFilter(message_regex="a" * MAX_REGEX_CHARS)
    with pytest.raises(FilterError):
        LogFilter(logger_pattern="a" * (MAX_PATTERN_CHARS + 1))
    with pytest.raises(FilterError):
        LogFilter(message_regex="a" * (MAX_REGEX_CHARS + 1))
    with pytest.raises(FilterError):
        LogFilter(["info"] * (MAX_LIST_ITEMS + 1))
    with pytest.raises(FilterError):
        LogFilter(sessions=[str(n) for n in range(MAX_LIST_ITEMS + 1)])
    with pytest.raises(FilterError):
        LogFilter(sessions=["x" * 65])


@pytest.mark.parametrize(
    "kwargs, error",
    [
        ({"levels": 5}, TypeError),
        ({"levels": [1]}, TypeError),
        ({"levels": ["loud"]}, FilterError),
        ({"logger_pattern": 3}, TypeError),
        ({"message_regex": 4}, TypeError),
        ({"ignore_case": "yes"}, TypeError),
        ({"sessions": 1.5}, TypeError),
        ({"sessions": [None]}, TypeError),
        ({"sessions": [True]}, TypeError),
    ],
)
def test_invalid_arguments(kwargs, error):
    with pytest.raises(error):
        LogFilter(**kwargs)


def test_apply_keeps_order_and_accepts_any_iterable():
    buffer = RingBuffer(10)
    buffer.extend(ENTRIES)
    flt = LogFilter("info")
    assert flt.apply(buffer) == flt.apply(iter(ENTRIES)) == [ENTRIES[1], ENTRIES[5]]


def test_matching_requires_entries():
    with pytest.raises(TypeError):
        LogFilter().matches("entry")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        AllOf().matches(None)  # type: ignore[arg-type]


def test_composition_with_and():
    by_level = LogFilter("info+")
    by_logger = LogFilter(logger_pattern="Default")
    both = by_level & by_logger
    assert isinstance(both, AllOf)
    assert stamps(both.apply(ENTRIES)) == [2.0, 5.0]
    three = both & LogFilter(message_regex="license")
    assert len(three.filters) == 3  # nested compositions are flattened
    assert stamps(three.apply(ENTRIES)) == [5.0]
    assert (by_level & three).filters[0] is by_level
    assert AllOf().apply(ENTRIES) == ENTRIES and AllOf().is_empty
    assert AllOf(LogFilter(), LogFilter()).is_empty
    with pytest.raises(TypeError):
        AllOf("filter")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        by_level & 1  # type: ignore[operator]
    with pytest.raises(TypeError):
        both & "x"  # type: ignore[operator]


def test_describe():
    assert LogFilter("warning+").describe() == "levels WARNING, ERROR, ALERT"
    assert LogFilter(set()).describe() == "levels (none)"
    assert LogFilter(logger_pattern="Binary*").describe() == "logger 'Binary*'"
    assert LogFilter(message_regex="a+b").describe() == "message /a+b/i"
    assert LogFilter(message_regex="a+b", ignore_case=False).describe() == "message /a+b/; case-sensitive"
    assert LogFilter(sessions=["10", "2", "x"]).describe() == "sessions 2,10,x"
    assert LogFilter(sessions=set()).describe() == "sessions (none)"
    assert LogFilter(ignore_case=False).describe() == "none"
    combined = LogFilter("error") & LogFilter(sessions={"0"})
    assert combined.describe() == "(levels ERROR) AND (sessions 0)"
    assert (LogFilter() & LogFilter("error")).describe() == "levels ERROR"
    assert AllOf().describe() == "none"
    assert repr(LogFilter("error")) == "LogFilter(levels ERROR)"
    assert repr(AllOf(LogFilter("error"))) == "AllOf(levels ERROR)"


def test_equality_and_hashing():
    one = LogFilter({"error", "warn"}, " Default ", "x+", sessions=[0])
    two = LogFilter("warning,error", "Default", "x+", sessions="0")
    assert one == two and hash(one) == hash(two)
    assert one != LogFilter("error")
    assert LogFilter(message_regex="x") != LogFilter(message_regex="x", ignore_case=False)
    assert LogFilter() != "filter"
    assert one.logger_pattern == "Default" and one.message_regex == "x+" and one.ignore_case


@pytest.mark.parametrize(
    "spec, expected",
    [
        (None, None),
        ("", None),
        ("  ", None),
        ("*", None),
        ("ALL", None),
        ("any", None),
        ("none", frozenset()),
        ("info", {"INFO"}),
        ("warn", {"WARNING"}),
        ("warning+", {"WARNING", "ERROR", "ALERT"}),
        ("debug+", set(LEVELS)),
        ("alert+", {"ALERT"}),
        ("info,error", {"INFO", "ERROR"}),
        ("info; error  alert", {"INFO", "ERROR", "ALERT"}),
        (" Info , ErrorLog ", {"INFO", "ERROR"}),
        ("error+, debug", {"DEBUG", "ERROR", "ALERT"}),
    ],
)
def test_parse_levels(spec, expected):
    assert parse_levels(spec) == (None if expected is None else frozenset(expected))


@pytest.mark.parametrize("spec", ["loud", "+", "info++", "none,info", "warning-", "info," + "x" * 10])
def test_parse_levels_rejects_unknown_names(spec):
    with pytest.raises(FilterError, match="unknown level"):
        parse_levels(spec)


def test_parse_levels_limits_and_types():
    with pytest.raises(FilterError, match="longer"):
        parse_levels("info," * (MAX_SPEC_CHARS // 5 + 1))
    with pytest.raises(FilterError, match="more than"):
        parse_levels(" ".join(["info"] * (MAX_LIST_ITEMS + 1)))
    with pytest.raises(TypeError):
        parse_levels(5)  # type: ignore[arg-type]


def test_format_levels_round_trips_every_subset():
    for size in range(len(LEVELS) + 1):
        for subset in itertools.combinations(LEVELS, size):
            levels = frozenset(subset)
            assert parse_levels(format_levels(levels)) == levels
    assert parse_levels(format_levels(None)) is None


def test_format_levels_known_answers():
    assert format_levels(None) == ""
    assert format_levels(set()) == "none"
    assert format_levels({"WARNING", "ERROR", "ALERT"}) == "warning+"
    assert format_levels(LEVELS) == "debug+"
    assert format_levels({"error", "info"}) == "info,error"


def test_parse_and_format_sessions():
    assert parse_sessions(None) is None
    assert parse_sessions(" all ") is None
    assert parse_sessions("0, 3 ;10") == {"0", "3", "10"}
    assert format_sessions(None) == ""
    assert format_sessions({"10", "2", "b", "a", "\xb2"}) == "2,10,a,b,\xb2"
    assert parse_sessions(format_sessions({"7", "12"})) == {"7", "12"}
    with pytest.raises(FilterError, match="longer than"):
        parse_sessions("y" * 65)
    with pytest.raises(FilterError, match="more than"):
        parse_sessions(",".join(str(n) for n in range(MAX_LIST_ITEMS + 1)))
    with pytest.raises(TypeError):
        parse_sessions(3)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "pattern, text, expected",
    [
        ("", "", True),
        ("", "a", False),
        ("*", "", True),
        ("*", "anything", True),
        ("?", "", False),
        ("?", "x", True),
        ("a*", "abc", True),
        ("*c", "abc", True),
        ("a*c", "ac", True),
        ("a*c", "abxc", True),
        ("a*c", "abcd", False),
        ("a?c", "abc", True),
        ("a?c", "ac", False),
        ("**a**", "bab", True),
        ("*a*b*c*", "xaybzc", True),
        ("*a*b*c*", "xaybz", False),
        ("Binary*.PE", "BinaryView.PE", True),
        ("[ab]", "[ab]", True),  # no character classes: brackets are literal
        ("[ab]", "a", False),
    ],
)
def test_glob_match_known_answers(pattern, text, expected):
    assert glob_match(pattern, text) is expected


def test_glob_match_agrees_with_fnmatch_on_star_and_question():
    patterns = ["".join(chars) for size in range(5) for chars in itertools.product("ab*?", repeat=size)]
    texts = ["".join(chars) for size in range(5) for chars in itertools.product("ab", repeat=size)]
    for pattern in patterns:
        for text in texts:
            assert glob_match(pattern, text) == fnmatch.fnmatchcase(text, pattern), (pattern, text)


def test_glob_match_has_no_exponential_backtracking():
    pattern = "*a" * 60 + "b"
    started = time.perf_counter()
    assert not glob_match(pattern, "a" * 256)
    assert not LogFilter(logger_pattern=pattern).matches(LogEntry(0, "info", "a" * 256))
    if os.environ.get("LOG_TIMELINE_PERF"):  # opt-in: a wall-clock bound is machine-dependent
        assert time.perf_counter() - started < 30.0  # generous: only catches algorithmic regressions on slow shared runners
