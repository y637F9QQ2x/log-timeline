"""Timestamp and entry rendering."""

from __future__ import annotations

import math
import random
from datetime import datetime, timezone

import pytest

from log_timeline.core import formatter
from log_timeline.core.formatter import (
    CONTINUATION_INDENT,
    MAX_RELATIVE_SECONDS,
    MAX_UTC_OFFSET,
    RELATIVE_WIDTH,
    escape_text,
    format_absolute,
    format_entry,
    format_relative,
    format_timestamp,
    split_lines,
    unescape_text,
)
from log_timeline.core.models import MAX_TIMESTAMP, MIN_TIMESTAMP, LogEntry

# Unix time checkpoints (POSIX "Seconds Since the Epoch"; the NTP era-0 epoch is from RFC 5905).
KNOWN_UTC = [
    (0, "1970-01-01T00:00:00.000Z"),
    (951_782_400, "2000-02-29T00:00:00.000Z"),  # leap day of a year divisible by 400
    (1_000_000_000, "2001-09-09T01:46:40.000Z"),
    (1_234_567_890, "2009-02-13T23:31:30.000Z"),
    (2_147_483_647, "2038-01-19T03:14:07.000Z"),  # largest signed 32-bit time_t
    (2_147_483_648, "2038-01-19T03:14:08.000Z"),
    (4_102_444_800, "2100-01-01T00:00:00.000Z"),
    (4_107_542_400, "2100-03-01T00:00:00.000Z"),  # 2100 is not a leap year
    (-1, "1969-12-31T23:59:59.000Z"),
    (-86_400, "1969-12-31T00:00:00.000Z"),
    (-2_208_988_800, "1900-01-01T00:00:00.000Z"),
    (MIN_TIMESTAMP, "0001-01-02T00:00:00.000Z"),
    (MAX_TIMESTAMP, "9999-12-31T00:00:00.000Z"),
]


@pytest.mark.parametrize("timestamp, text", KNOWN_UTC)
def test_absolute_known_answers(timestamp, text):
    assert format_absolute(timestamp) == text
    assert format_timestamp(timestamp) == text


# RFC 3339 offsets, including half-hour, 45-minute and the extreme zones.
@pytest.mark.parametrize(
    "offset, text",
    [
        (3600, "2009-02-14T00:31:30.000+01:00"),
        (19_800, "2009-02-14T05:01:30.000+05:30"),
        (20_700, "2009-02-14T05:16:30.000+05:45"),
        (50_400, "2009-02-14T13:31:30.000+14:00"),
        (-12_600, "2009-02-13T20:01:30.000-03:30"),
        (-43_200, "2009-02-13T11:31:30.000-12:00"),
        (0, "2009-02-13T23:31:30.000Z"),
    ],
)
def test_absolute_with_utc_offsets(offset, text):
    assert format_absolute(1_234_567_890, offset) == text
    assert format_timestamp(1_234_567_890, utc_offset=offset) == text


def test_offsets_at_the_range_limits():
    assert format_absolute(MAX_TIMESTAMP, MAX_UTC_OFFSET) == "9999-12-31T23:59:00.000+23:59"
    assert format_absolute(MIN_TIMESTAMP, -MAX_UTC_OFFSET) == "0001-01-01T00:01:00.000-23:59"


def test_offset_functions_are_called_with_the_timestamp():
    seen = []

    def offset(timestamp: float) -> int:
        seen.append(timestamp)
        return 7200 if timestamp > 1e9 else 0

    assert format_absolute(1_234_567_890.5, offset) == "2009-02-14T01:31:30.500+02:00"
    assert format_absolute(0, offset) == "1970-01-01T00:00:00.000Z"
    assert seen == [1_234_567_890.5, 0.0]


@pytest.mark.parametrize("offset, error", [(30, ValueError), (86_400, ValueError), (-86_400, ValueError), (True, TypeError), (3600.0, TypeError), ("1", TypeError)])
def test_invalid_offsets(offset, error):
    with pytest.raises(error):
        format_absolute(0, offset)
    with pytest.raises(error):
        format_absolute(0, lambda timestamp: offset)


def test_offset_function_errors_propagate():
    def broken(timestamp: float) -> int:
        raise ZeroDivisionError

    with pytest.raises(ZeroDivisionError):
        format_absolute(0, broken)


@pytest.mark.parametrize(
    "timestamp, text",
    [
        (0.9999, "1970-01-01T00:00:00.999Z"),  # truncated, never rounded up to the next second
        (1_700_000_000.123, "2023-11-14T22:13:20.123Z"),  # binary floats just below .123 still show .123
        (1_700_000_000.999_999_4, "2023-11-14T22:13:20.999Z"),
        (1_700_000_000.999_999_6, "2023-11-14T22:13:21.000Z"),  # rounded to the microsecond first
        (-0.0005, "1969-12-31T23:59:59.999Z"),
        (-0.0, "1970-01-01T00:00:00.000Z"),
    ],
)
def test_milliseconds_are_truncated(timestamp, text):
    assert format_absolute(timestamp) == text


def test_absolute_agrees_with_datetime_on_random_microsecond_values():
    rng = random.Random(42)
    for _ in range(3000):
        micros = rng.randrange(0, 32_503_680_000 * 1_000_000)  # 1970 .. 3000
        timestamp = micros / 1_000_000
        expected = datetime.fromtimestamp(timestamp, timezone.utc)
        text = f"{expected:%Y-%m-%dT%H:%M:%S}.{expected.microsecond // 1000:03d}Z"
        assert format_absolute(timestamp) == text, timestamp


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, MAX_TIMESTAMP + 1, MIN_TIMESTAMP - 1, 10**400])
def test_absolute_rejects_unrepresentable_timestamps(bad):
    with pytest.raises(ValueError):
        format_absolute(bad)


@pytest.mark.parametrize("bad", [None, "0", True, b"0"])
def test_absolute_rejects_non_numbers(bad):
    with pytest.raises(TypeError):
        format_absolute(bad)


@pytest.mark.parametrize(
    "seconds, text",
    [
        (0, "+0.000s"),
        (0.5, "+0.500s"),
        (1.5, "+1.500s"),
        (-2.25, "-2.250s"),
        (-0.0004, "+0.000s"),  # no negative zero
        (-0.001, "-0.001s"),
        (3723.456, "+3723.456s"),
        (0.0019994, "+0.001s"),
        (0.0019996, "+0.002s"),  # rounded to the microsecond first
        (86_400 * 365, "+31536000.000s"),
        (MAX_RELATIVE_SECONDS, "+10000000000000.000s"),
    ],
)
def test_relative_known_answers(seconds, text):
    assert format_relative(seconds) == text


def test_relative_via_format_timestamp():
    assert format_timestamp(10.5, 10.0) == "+0.500s"
    assert format_timestamp(9.0, 10.0) == "-1.000s"
    assert format_timestamp(10.0, 10.0) == "+0.000s"
    assert format_timestamp(MAX_TIMESTAMP, MIN_TIMESTAMP).startswith("+315537")
    with pytest.raises(TypeError):
        format_timestamp(1.0, "0")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        format_timestamp(1e308, -1e308)


@pytest.mark.parametrize("bad, error", [(math.nan, ValueError), (math.inf, ValueError), (MAX_RELATIVE_SECONDS * 2, ValueError), (True, TypeError), (None, TypeError)])
def test_relative_rejects_bad_values(bad, error):
    with pytest.raises(error):
        format_relative(bad)


@pytest.mark.parametrize(
    "text, escaped",
    [
        ("plain text", "plain text"),
        ("tab\tkept", "tab\tkept"),
        ("\x1b[31mred", "\\x1b[31mred"),
        ("nul\x00", "nul\\x00"),
        ("cr\rlf\n", "cr\\x0dlf\\x0a"),
        ("del\x7f c1\x85\x9b", "del\\x7f c1\\x85\\x9b"),
        ("ls\u2028ps\u2029", "ls\\u2028ps\\u2029"),
        ("bidi\u202e\u2066\u2069\u200e\u200f\u061c", "bidi\\u202e\\u2066\\u2069\\u200e\\u200f\\u061c"),
        ("bom\ufeff", "bom\\ufeff"),
        ("\xe9\u4e2d\U0001f600", "\xe9\u4e2d\U0001f600"),
    ],
)
def test_escape_text(text, escaped):
    assert escape_text(text) == escaped


def test_escape_text_requires_str():
    with pytest.raises(TypeError):
        escape_text(b"bytes")  # type: ignore[arg-type]


def test_split_lines_only_splits_on_cr_and_lf():
    assert split_lines("a\r\nb\rc\nd") == ["a", "b", "c", "d"]
    assert split_lines("a\x0bb\x0cc\u2028d\x85e") == ["a\x0bb\x0cc\u2028d\x85e"]
    assert split_lines("") == [""]


def test_entry_layout():
    entry = LogEntry(1_234_567_890, "warn", "BinaryView", "Hello", "3")
    assert format_entry(entry) == "2009-02-13T23:31:30.000Z WARNING #3 [BinaryView] Hello"
    assert format_entry(LogEntry(0, "info")) == "1970-01-01T00:00:00.000Z INFO    #- [-]"
    assert format_entry(entry, utc_offset=3600) == "2009-02-14T00:31:30.000+01:00 WARNING #3 [BinaryView] Hello"


def test_multi_line_messages_are_indented():
    entry = LogEntry(0, "error", "x", "first\nsecond\r\n\r\nthird\n\n", "0")
    assert format_entry(entry).split("\n") == [
        "1970-01-01T00:00:00.000Z ERROR   #0 [x] first",
        CONTINUATION_INDENT + "second",
        "",
        CONTINUATION_INDENT + "third",
    ]
    assert format_entry(LogEntry(0, "info", message="\nsecond")).split("\n") == [
        "1970-01-01T00:00:00.000Z INFO    #- [-]",
        CONTINUATION_INDENT + "second",
    ]


def test_entry_parts_are_escaped():
    entry = LogEntry(0, "info", "log\u202eger", "msg\x1b[2J", "s\u2066")
    assert format_entry(entry) == "1970-01-01T00:00:00.000Z INFO    #s\\u2066 [log\\u202eger] msg\\x1b[2J"


def test_relative_entries_are_right_aligned():
    entry = LogEntry(101.5, "info", "a", "b", "0")
    line = format_entry(entry, 100.0)
    assert line == "+1.500s".rjust(RELATIVE_WIDTH) + " INFO    #0 [a] b"
    assert format_entry(entry, 101.5 - 123456.0).startswith("+123456.000s INFO")


def test_format_entry_requires_an_entry():
    with pytest.raises(TypeError):
        format_entry("entry")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "text, extra, escaped",
    [
        ("a b]c\x1b" + "\\x41", "", "a b]c" + r"\x1b" + r"\\x41"),
        ("a b]c", " ", "a" + r"\x20" + "b]c"),
        ("a b]c", "]", "a b" + r"\x5d" + "c"),
        ("a|b c", "|", "a" + r"\x7c" + "b c"),  # an extra the formatter never uses itself
        ("x" + "\\" + "|", "|", "x" + r"\\" + r"\x7c"),
    ],
)
def test_escape_text_for_every_extra_without_a_growing_cache(text, extra, escaped):
    for _ in range(2):
        assert escape_text(text, extra) == escaped
        assert unescape_text(escaped) == text
    assert sorted(formatter._ESCAPERS) == ["", " ", "]"]  # unusual extras are compiled, never stored
