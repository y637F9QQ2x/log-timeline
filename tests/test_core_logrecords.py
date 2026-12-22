"""The pure side of the log file: record rendering and the shape of a torn last record."""

from __future__ import annotations

import pytest

from log_timeline.core.exporters import json_line
from log_timeline.core.formatter import format_entry
from log_timeline.core.logrecords import LINE_FORMATS, is_json_object, last_text_record, render_record
from log_timeline.core.models import LogEntry

ENTRY = LogEntry(1_234_567_890.5, "warn", "x", "first\nsecond", "1", thread=7, stack_trace="Trace")


def test_render_record_in_both_formats():
    assert LINE_FORMATS == ("text", "jsonl")
    assert render_record(ENTRY) == (format_entry(ENTRY) + "\n").encode("utf-8")
    text = render_record(ENTRY, "text", utc_offset=3600, precision=6, show_thread=True, show_trace=False)
    assert text == (format_entry(ENTRY, utc_offset=3600, precision=6, show_thread=True, show_trace=False) + "\n").encode()
    assert render_record(ENTRY, "jsonl") == (json_line(ENTRY) + "\n").encode("utf-8")


def test_render_record_checks_its_arguments():
    with pytest.raises(TypeError, match="expected a LogEntry"):
        render_record("entry")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="line_format must be one of text, jsonl"):
        render_record(ENTRY, "csv")
    with pytest.raises(ValueError):
        render_record(ENTRY, precision=4)


def test_is_json_object():
    assert is_json_object(b'{"a": 1}')
    assert not is_json_object(b"[1]") and not is_json_object(b'{"a": ') and not is_json_object(b"\xff")
    assert not is_json_object(b"[" * 100_000)  # too deep is not an object either


def test_last_text_record():
    start = b"2026-11-29T18:21:03.123456Z INFO    #0 [a] m"
    assert last_text_record(b"older\n" + start, whole=True) == 6  # the unterminated start line
    assert last_text_record(b"older\n2026-11-2", whole=True) == 6  # a piece of a start line
    assert last_text_record(start + b"\n    continued", whole=True) == 0  # a continuation line: its record
    assert last_text_record(b"not a record", whole=True) is None
    assert last_text_record(b"x\n    continued", whole=True) is None  # no start line above it
    assert last_text_record(b"2026-11-2", whole=False) is None  # the line may start before the tail


def test_last_text_record_walks_past_blank_message_lines():
    start = b"2026-11-29T18:21:03.123456Z INFO    #0 [a] m"
    assert last_text_record(b"older\n" + start + b"\n\n    b\n    cc", whole=True) == 6
    assert last_text_record(start + b"\n\n\n    cc", whole=True) == 0
    assert last_text_record(b"x\n\n    cc", whole=True) is None  # still no start line above it
    # What the sink really writes: an empty interior message line renders as an empty line.
    record = render_record(LogEntry(1_234_567_890.5, "info", "x", "a\n\nb\ncc", "1"))
    assert b"\n\n" in record
    torn = record[: record.rindex(b"cc") + 1]
    assert last_text_record(b"older\n" + torn, whole=True) == 6
