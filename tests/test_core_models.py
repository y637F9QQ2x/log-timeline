"""LogEntry normalisation and the log level vocabulary."""

from __future__ import annotations

import dataclasses
import math
import random
import re
from datetime import datetime, timedelta, timezone

import pytest

from log_timeline.core import models
from log_timeline.core.models import (
    LEVELS,
    MAX_LOGGER_CHARS,
    MAX_MESSAGE_CHARS,
    MAX_SESSION_CHARS,
    MAX_TIMESTAMP,
    MIN_TIMESTAMP,
    LogEntry,
    check_timestamp,
    clean_label,
    clean_message,
    entry_weight,
    level_from_bn,
    level_rank,
    level_to_bn,
    levels_at_or_above,
    normalize_level,
    short_repr,
    truncate_message,
)


def test_fields_follow_the_specified_order():
    assert [field.name for field in dataclasses.fields(LogEntry)] == [
        "timestamp",
        "level",
        "logger",
        "message",
        "session",
        "thread",
        "stack_trace",
        "sequence",
        "monotonic",
    ]
    entry = LogEntry(1.5, "INFO", "Default", "hello", "0")
    assert (entry.timestamp, entry.level, entry.logger, entry.message, entry.session) == (1.5, "INFO", "Default", "hello", "0")


def test_optional_fields_default_to_empty_strings():
    entry = LogEntry(0, "info")
    assert (entry.logger, entry.message, entry.session) == ("", "", "")


@pytest.mark.parametrize(
    "alias, level",
    [
        ("debug", "DEBUG"),
        ("DEBUG", "DEBUG"),
        (" Info\t", "INFO"),
        ("warn", "WARNING"),
        ("Warning", "WARNING"),
        ("error", "ERROR"),
        ("ALERT", "ALERT"),
        # Binary Ninja's LogLevel member names
        ("DebugLog", "DEBUG"),
        ("InfoLog", "INFO"),
        ("WarningLog", "WARNING"),
        ("ErrorLog", "ERROR"),
        ("AlertLog", "ALERT"),
    ],
)
def test_level_aliases(alias, level):
    assert normalize_level(alias) == level
    assert LogEntry(0, alias).level == level


@pytest.mark.parametrize("bad", ["", " ", "verbose", "critical", "warn ing", "info+", "x" * 10_000])
def test_unknown_levels_are_value_errors(bad):
    with pytest.raises(ValueError, match="unknown log level"):
        normalize_level(bad)
    with pytest.raises(ValueError):
        LogEntry(0, bad)


def test_unknown_level_message_is_bounded():
    with pytest.raises(ValueError) as caught:
        normalize_level("z" * 100_000)
    assert len(str(caught.value)) < 200


@pytest.mark.parametrize("bad", [None, 1, 1.0, b"info", ["info"]])
def test_level_must_be_text(bad):
    with pytest.raises(TypeError):
        normalize_level(bad)
    with pytest.raises(TypeError):
        LogEntry(0, bad)


def test_int_timestamps_become_plain_floats():
    class Seconds(float):
        pass

    assert type(LogEntry(1, "info").timestamp) is float
    assert LogEntry(1, "info").timestamp == 1.0
    assert type(LogEntry(Seconds(2.5), "info").timestamp) is float


@pytest.mark.parametrize("bad", [True, False, "1", None, b"1", complex(1, 0), [1]])
def test_timestamp_types(bad):
    with pytest.raises(TypeError):
        LogEntry(bad, "info")


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_non_finite_timestamps(bad):
    with pytest.raises(ValueError, match="finite"):
        LogEntry(bad, "info")


@pytest.mark.parametrize("bad", [MAX_TIMESTAMP + 1, MIN_TIMESTAMP - 1, 1e300, -1e300, 10**400, -(10**400)])
def test_out_of_range_timestamps_are_value_errors(bad):
    with pytest.raises(ValueError, match="between"):
        check_timestamp(bad)


def test_timestamp_limits_are_inclusive():
    assert LogEntry(MIN_TIMESTAMP, "info").timestamp == MIN_TIMESTAMP
    assert LogEntry(MAX_TIMESTAMP, "info").timestamp == MAX_TIMESTAMP
    assert LogEntry(int(MAX_TIMESTAMP), "info").timestamp == MAX_TIMESTAMP


def test_timestamp_limits_are_one_day_inside_the_datetime_range():
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    assert epoch + timedelta(seconds=MIN_TIMESTAMP) == datetime(1, 1, 2, tzinfo=timezone.utc)
    assert epoch + timedelta(seconds=MAX_TIMESTAMP) == datetime(9999, 12, 31, tzinfo=timezone.utc)


@pytest.mark.parametrize("field", ["logger", "message", "session"])
@pytest.mark.parametrize("bad", [None, 1, b"text", ["a"]])
def test_text_fields_must_be_str(field, bad):
    with pytest.raises(TypeError, match=field):
        LogEntry(0, "info", **{field: bad})


def test_unpaired_surrogates_are_replaced():
    entry = LogEntry(0, "info", "a\ud800b", "m\udfffx\ud83d", "\udc00")
    assert (entry.logger, entry.message, entry.session) == ("a\ufffdb", "m\ufffdx\ufffd", "\ufffd")
    for text in (entry.logger, entry.message, entry.session):
        text.encode("utf-8")


def test_non_bmp_characters_are_kept():
    entry = LogEntry(0, "info", "\U0001f600", "\U00010348 \u4e2d\u6587", "\xdf")
    assert (entry.logger, entry.message, entry.session) == ("\U0001f600", "\U00010348 \u4e2d\u6587", "\xdf")


def test_control_characters_in_labels_become_spaces():
    text = "a\nb\tc\x00d\x7fe\x85f\u2028g\rh"
    entry = LogEntry(0, "info", logger=text, session=text)
    assert entry.logger == "a b c d e f g h"
    assert entry.session == "a b c d e f g h"


def test_labels_are_truncated():
    entry = LogEntry(0, "info", logger="x" * 1000, session="y" * 1000)
    assert entry.logger == "x" * MAX_LOGGER_CHARS
    assert entry.session == "y" * MAX_SESSION_CHARS


def test_messages_keep_line_breaks_and_controls():
    text = "first\r\nsecond\nthird\x1b[0m\x00"
    assert LogEntry(0, "info", message=text).message == text


def test_long_messages_are_truncated_with_a_marker():
    text = "a" * (MAX_MESSAGE_CHARS + 12_345)
    entry = LogEntry(0, "info", message=text)
    assert len(entry.message) <= MAX_MESSAGE_CHARS
    found = re.search(r" \[truncated: (\d+) more characters\]$", entry.message)
    assert found is not None
    assert found.start() + int(found.group(1)) == len(text)
    assert entry.message[: found.start()] == text[: found.start()]
    assert LogEntry(0, "info", message=entry.message) == entry  # idempotent


def test_message_at_the_limit_is_unchanged():
    text = "b" * MAX_MESSAGE_CHARS
    assert LogEntry(0, "info", message=text).message == text


def test_normalisation_is_idempotent():
    entry = LogEntry(12.5, " warn ", "lo\ngger", "msg\ud800", "s\x00")
    again = LogEntry(entry.timestamp, entry.level, entry.logger, entry.message, entry.session)
    assert again == entry


def test_entries_are_frozen_slotted_and_hashable():
    entry = LogEntry(1.0, "info", "a", "b", "c")
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.level = "ERROR"  # type: ignore[misc]
    assert not hasattr(entry, "__dict__")
    assert entry == LogEntry(1, "INFO", "a", "b", "c")
    assert len({entry, LogEntry(1, "INFO", "a", "b", "c"), LogEntry(2, "INFO", "a", "b", "c")}) == 2


def test_replace_validates_again():
    entry = LogEntry(1.0, "info")
    assert dataclasses.replace(entry, level="warn").level == "WARNING"
    with pytest.raises(ValueError):
        dataclasses.replace(entry, timestamp=math.nan)


def test_rank():
    assert [LogEntry(0, level).rank for level in LEVELS] == [0, 1, 2, 3, 4]


def test_binary_ninja_level_values():
    # Binary Ninja's LogLevel: DebugLog=0, InfoLog=1, WarningLog=2, ErrorLog=3, AlertLog=4.
    for value, name in enumerate(LEVELS):
        assert level_from_bn(value) == name
        assert level_to_bn(name) == value
        assert level_rank(name.lower()) == value


@pytest.mark.parametrize("value, level", [(5, "ALERT"), (255, "ALERT"), (-1, "DEBUG"), (-(2**70), "DEBUG")])
def test_level_from_bn_clamps_unknown_values(value, level):
    assert level_from_bn(value) == level


@pytest.mark.parametrize("bad", [True, 1.0, "1", None])
def test_level_from_bn_needs_an_int(bad):
    with pytest.raises(TypeError):
        level_from_bn(bad)


def test_levels_at_or_above():
    assert levels_at_or_above("warn") == {"WARNING", "ERROR", "ALERT"}
    assert levels_at_or_above("debug") == set(LEVELS)
    assert levels_at_or_above("ALERT") == {"ALERT"}


def test_short_repr():
    assert short_repr("abc") == "'abc'"
    assert short_repr("x" * 100, 5) == "'xxxxx...'"
    assert short_repr(None) == "None"
    assert short_repr(True) == "True"
    assert short_repr(1.5) == "1.5"
    assert short_repr(10**4000) == "<int of 13288 bits>"
    assert short_repr(-(10**30)) == repr(-(10**30))
    assert short_repr(-(10**60)) == "<int of 200 bits>"
    assert short_repr(123456, 3) == "123..."
    assert short_repr([1, 2]) == "<list>"
    assert short_repr({"a": 1}) == "<dict>"


def test_clean_helpers():
    assert clean_label("a\nb", 10) == "a b"
    assert clean_label("abcdef", 3) == "abc"
    assert clean_message("x\ud800") == "x\ufffd"
    with pytest.raises(TypeError, match="label"):
        clean_label(1, 3)
    with pytest.raises(TypeError, match="message"):
        clean_message(1)


def test_entry_weight():
    assert entry_weight(LogEntry(0, "info", "ab", "cde", "f")) == 6


def test_truncate_message():
    keep = MAX_MESSAGE_CHARS - 64
    assert truncate_message("x" * (keep + 10), 100_000) == "x" * keep + f" [truncated: {100_000 - keep} more characters]"


# The implementation before values were cut first, kept to prove the results did not change.


def old_clean_label(value: str, limit: int) -> str:
    text = models._SURROGATES.sub("\ufffd", value)
    return models._LABEL_CONTROLS.sub(" ", text)[:limit]


def old_clean_message(value: str) -> str:
    text = models._SURROGATES.sub("\ufffd", value)
    if len(text) > MAX_MESSAGE_CHARS:
        keep = MAX_MESSAGE_CHARS - 64
        text = text[:keep] + f" [truncated: {len(text) - keep} more characters]"
    return text


TRICKY_CHARS = ["a", "\ud800", "\udfff", "\ud83d", "\x00", "\n", "\x85", "\u2028", "\u2029", "\xe9", "\U0001f600", " "]


def test_cutting_first_gives_exactly_the_old_results():
    rng = random.Random(42)
    keep = MAX_MESSAGE_CHARS - 64
    for _ in range(400):
        limit = rng.choice([1, 5, MAX_SESSION_CHARS, MAX_LOGGER_CHARS])
        size = max(0, limit + rng.randrange(-3, 4))
        label = "".join(rng.choice(TRICKY_CHARS) for _ in range(size))
        assert clean_label(label, limit) == old_clean_label(label, limit), repr(label)
        cut = rng.choice([keep, MAX_MESSAGE_CHARS])
        length = cut + rng.randrange(-3, 4)
        around = "".join(rng.choice(TRICKY_CHARS) for _ in range(10))  # surrogates and controls at the cut
        message = "m" * (cut - 5) + around + "z" * max(0, length - cut - 5)
        message = message[:length]
        assert clean_message(message) == old_clean_message(message), (len(message), repr(around))


class Spy:
    """Wraps a compiled pattern and records the length of every string it is given."""

    def __init__(self, pattern: re.Pattern[str], seen: list[int]) -> None:
        self.pattern = pattern
        self.seen = seen

    def search(self, text: str) -> re.Match[str] | None:
        self.seen.append(len(text))
        return self.pattern.search(text)

    def sub(self, replacement: str, text: str) -> str:
        self.seen.append(len(text))
        return self.pattern.sub(replacement, text)


def test_a_huge_value_is_never_scanned_as_a_whole(monkeypatch):
    seen: list[int] = []
    monkeypatch.setattr(models, "_SURROGATES", Spy(models._SURROGATES, seen))
    monkeypatch.setattr(models, "_LABEL_CONTROLS", Spy(models._LABEL_CONTROLS, seen))
    huge = "x" * 50_000_000
    entry = LogEntry(0, "info", huge, huge, huge, stack_trace=huge)
    assert len(entry.message) <= MAX_MESSAGE_CHARS and entry.logger == "x" * MAX_LOGGER_CHARS
    assert seen and max(seen) <= MAX_MESSAGE_CHARS
