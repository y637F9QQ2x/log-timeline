"""Everything the plugin can write stays inside what the readers accept."""

from __future__ import annotations

from log_timeline.core import importers
from log_timeline.core.config import MEMORY_BUDGET_CHARS
from log_timeline.core.exporters import json_line, to_csv, to_json
from log_timeline.core.formatter import format_entry
from log_timeline.core.importers import from_csv, from_json, from_jsonl, from_text
from log_timeline.core.models import MAX_LOGGER_CHARS, MAX_MESSAGE_CHARS, MAX_SESSION_CHARS, MAX_THREAD_ID, LogEntry
from log_timeline.core.ringbuffer import MAX_CAPACITY
from log_timeline.core.sink import MAX_MAX_SIZE

# The characters that cost the most bytes in each format.
CONTROL = "\x01"  # JSON: \u0001 (6 bytes); text: \x01 (4 bytes)
TAG = "\U000e0041"  # text: \U000e0041 (10 bytes); UTF-8: 4 bytes
QUOTE = '"'  # CSV: doubled


def worst(char: str) -> LogEntry:
    return LogEntry(
        -62_135_510_400.0,
        "WARNING",
        char * MAX_LOGGER_CHARS if char != CONTROL else "x" * MAX_LOGGER_CHARS,  # labels turn controls into spaces
        char * MAX_MESSAGE_CHARS,
        "s" * MAX_SESSION_CHARS,
        thread=MAX_THREAD_ID,
        stack_trace=char * MAX_MESSAGE_CHARS,
        sequence=MAX_THREAD_ID,
    )


def test_the_largest_entries_fit_every_reader_limit():
    for char in (CONTROL, TAG, QUOTE, "é"):
        entry = worst(char)
        line = json_line(entry).encode("utf-8")
        assert len(line) <= importers.MAX_LINE_BYTES, char
        assert from_jsonl(line) == [entry]
        assert len(to_json([entry])) <= importers.MAX_VALUE_CHARS
        assert from_json(to_json([entry])) == [entry]
        csv = to_csv([entry], all_columns=True, utc_offset=0).encode("utf-8")
        assert len(csv) <= importers.MAX_RECORD_BYTES
        assert from_csv(csv) == [entry]
        record = format_entry(entry, show_thread=True, precision=6)
        assert all(len(part.encode("utf-8")) <= importers.MAX_LINE_BYTES for part in record.split("\n"))
        (back,) = from_text(record + "\n")
        assert back.message == entry.message and back.stack_trace == entry.stack_trace and back.logger == entry.logger


def test_a_full_timeline_and_any_log_file_can_be_opened_again():
    assert importers.MAX_ENTRIES >= MAX_CAPACITY
    # the live timeline keeps at most MEMORY_BUDGET_CHARS (plus one newest entry beyond it)
    assert importers.MAX_TEXT_CHARS >= MEMORY_BUDGET_CHARS + 3 * MAX_MESSAGE_CHARS
    # worst case: every character of text escaped to six bytes, plus the JSON around each entry
    per_entry = len(json_line(LogEntry(0.0, "WARNING", thread=MAX_THREAD_ID, sequence=MAX_THREAD_ID))) + 8
    assert importers.MAX_FILE_BYTES >= 6 * importers.MAX_TEXT_CHARS + importers.MAX_ENTRIES * per_entry
    # a log file grows to maxBytes, or to one record when that record alone is larger
    assert importers.MAX_FILE_BYTES >= MAX_MAX_SIZE + importers.MAX_LINE_BYTES * 3
    assert importers.MAX_INPUT_BYTES <= importers.MAX_FILE_BYTES
