"""Thread ids, stack traces, sequence numbers, precision and the new settings."""

from __future__ import annotations

import dataclasses
import json
import math

import pytest

from log_timeline.core.config import GROUP, PRECISION_DIGITS, SETTINGS, TIMESTAMP_PRECISIONS, Config
from log_timeline.core.exporters import entry_to_dict, iter_json, iter_jsonl, json_line, to_csv, to_json
from log_timeline.core.formatter import format_absolute, format_entry, format_relative, format_timestamp
from log_timeline.core.models import MAX_MESSAGE_CHARS, MAX_THREAD_ID, LogEntry, check_optional_int, entry_weight
from log_timeline.core.ringbuffer import RingBuffer


# ------------------------------------------------------------------ models


def test_new_fields_default_to_unknown():
    entry = LogEntry(0, "info")
    assert (entry.thread, entry.stack_trace, entry.sequence, entry.monotonic) == (None, "", None, None)


def test_new_fields_are_validated():
    assert LogEntry(0, "info", thread=0, sequence=MAX_THREAD_ID).sequence == MAX_THREAD_ID
    for name in ("thread", "sequence"):
        for bad, error in ((-1, ValueError), (MAX_THREAD_ID + 1, ValueError), (True, TypeError), ("1", TypeError), (1.0, TypeError)):
            with pytest.raises(error, match=name):
                LogEntry(0, "info", **{name: bad})
    with pytest.raises(TypeError, match="stack_trace"):
        LogEntry(0, "info", stack_trace=None)  # type: ignore[arg-type]
    for bad, error in ((math.nan, ValueError), (math.inf, ValueError), ("1", TypeError), (True, TypeError)):
        with pytest.raises(error, match="monotonic"):
            LogEntry(0, "info", monotonic=bad)  # type: ignore[arg-type]
    assert LogEntry(0, "info", monotonic=5).monotonic == 5.0
    assert check_optional_int(None, "x") is None


def test_stack_traces_are_cleaned_and_truncated_like_messages():
    entry = LogEntry(0, "info", stack_trace="a\ud800" + "x" * (MAX_MESSAGE_CHARS + 10))
    assert entry.stack_trace.startswith("a\ufffd") and len(entry.stack_trace) <= MAX_MESSAGE_CHARS
    assert "truncated" in entry.stack_trace
    assert entry_weight(LogEntry(0, "info", "ab", "c", "d", stack_trace="xyz")) == 7


def test_identity_includes_the_new_fields_but_not_the_monotonic_reading():
    base = LogEntry(1.0, "info", "a", "b", "c")
    assert base == dataclasses.replace(base, monotonic=12.0)
    assert hash(base) == hash(dataclasses.replace(base, monotonic=12.0))
    for change in ({"thread": 1}, {"sequence": 1}, {"stack_trace": "t"}):
        assert base != dataclasses.replace(base, **change)


# --------------------------------------------------------------- precision


@pytest.mark.parametrize(
    "timestamp, millis, micros",
    [
        (0.0, "1970-01-01T00:00:00.000Z", "1970-01-01T00:00:00.000000Z"),
        (1.123456, "1970-01-01T00:00:01.123Z", "1970-01-01T00:00:01.123456Z"),
        (1.9999996, "1970-01-01T00:00:02.000Z", "1970-01-01T00:00:02.000000Z"),
        (-0.0000004, "1970-01-01T00:00:00.000Z", "1970-01-01T00:00:00.000000Z"),
        (-0.000001, "1969-12-31T23:59:59.999Z", "1969-12-31T23:59:59.999999Z"),
    ],
)
def test_microsecond_precision(timestamp, millis, micros):
    assert format_absolute(timestamp) == millis
    assert format_absolute(timestamp, precision=6) == micros
    assert format_timestamp(timestamp, precision=6) == micros


def test_relative_microseconds_and_invalid_precisions():
    assert format_relative(1.0000016, precision=6) == "+1.000002s"
    assert format_relative(-0.0000004, precision=6) == "+0.000000s"
    assert format_timestamp(2.5, 1.0, precision=6) == "+1.500000s"
    for bad in (0, 4, True, "3", None):
        with pytest.raises(ValueError):
            format_absolute(0, precision=bad)  # type: ignore[arg-type]


def test_relative_entries_use_the_monotonic_clock_when_they_can():
    entry = LogEntry(1000.0, "info", message="m", monotonic=50.25)
    assert format_entry(entry, 999.0, monotonic_origin=50.0).lstrip().startswith("+0.250s")  # not +1.000s
    assert format_entry(entry, 999.0).lstrip().startswith("+1.000s")
    assert format_entry(LogEntry(1000.0, "info"), 999.0, monotonic_origin=50.0).lstrip().startswith("+1.000s")
    with pytest.raises(TypeError):
        format_entry(entry, 999.0, monotonic_origin="0")  # type: ignore[arg-type]


def test_thread_ids_are_shown_on_request():
    entry = LogEntry(0, "info", "x", "m", "0", thread=4321)
    assert "T4321" not in format_entry(entry)
    assert format_entry(entry, show_thread=True) == "1970-01-01T00:00:00.000Z INFO    #0 T4321 [x] m"
    assert "T" not in format_entry(LogEntry(0, "info", "x", "m", "0"), show_thread=True).split("[")[0][-3:]


# ----------------------------------------------------------------- exports


def test_optional_keys_are_written_only_when_set():
    full = LogEntry(1.0, "info", "a", "b", "c", thread=1, stack_trace="t", sequence=2)
    assert list(entry_to_dict(full)) == ["timestamp", "level", "logger", "message", "session", "thread", "sequence", "stack_trace"]
    assert list(entry_to_dict(LogEntry(1.0, "info"))) == ["timestamp", "level", "logger", "message", "session"]
    assert json.loads(json_line(full))["stack_trace"] == "t"


def test_csv_columns_follow_the_data_or_are_all_present():
    plain = LogEntry(1.0, "info")
    assert to_csv([plain]).split("\r\n")[0] == "timestamp,level,logger,message,session"
    assert to_csv([plain, LogEntry(2.0, "info", thread=3)]).split("\r\n")[0] == "timestamp,level,logger,message,session,thread"
    assert to_csv([plain], all_columns=True).split("\r\n")[0] == "timestamp,level,logger,message,session,thread,sequence,stack_trace"
    with_time = to_csv([LogEntry(0.5, "info")], utc_offset=3600, precision=3).split("\r\n")
    assert with_time[0].startswith("timestamp,time,level") and with_time[1].startswith("0.5,1970-01-01T01:00:00.500+01:00,INFO")


def test_streamed_writers_report_progress():
    entries = [LogEntry(float(index), "info") for index in range(1500)]
    for writer in (iter_json, iter_jsonl):
        seen = []
        text = "".join(writer(entries, progress=lambda done, total: seen.append(done)))  # type: ignore[operator]
        assert text and seen == [0, 1000, 1500]
    assert "".join(iter_json(entries[:2], indent=None)) == to_json(entries[:2], indent=None)


# ---------------------------------------------------------------- settings


def test_new_settings():
    specs = {spec.key: spec for spec in SETTINGS}
    precision = specs[f"{GROUP}.timestampPrecision"]
    assert precision.choices == TIMESTAMP_PRECISIONS and precision.default == "milliseconds"
    assert dict(PRECISION_DIGITS) == {"milliseconds": 3, "microseconds": 6}
    threads = specs[f"{GROUP}.showThreads"]
    assert threads.kind == "boolean" and threads.default is False
    config = Config.from_values({f"{GROUP}.timestampPrecision": "Microseconds", f"{GROUP}.showThreads": True})
    assert (config.timestamp_precision, config.show_threads) == ("microseconds", True)
    assert "always captured" in specs[f"{GROUP}.includeStackTraces"].description
    assert "Both formats can be opened" in specs[f"{GROUP}.fileSink.format"].description


def test_reset_evicted():
    buffer = RingBuffer(2)
    buffer.extend(LogEntry(float(index), "info") for index in range(5))
    assert buffer.evicted == 3
    buffer.reset_evicted()
    assert buffer.evicted == 0 and len(buffer) == 2 and buffer.total_appended == 5
