"""Everything the plugin can write stays inside what the readers accept."""

from __future__ import annotations

import functools
import io
import json
import os
import time
import tracemalloc
from typing import Callable

import pytest

from log_timeline.core import importers
from log_timeline.core.config import MEMORY_BUDGET_CHARS
from log_timeline.core.errors import Cancelled, LimitError, ParseError
from log_timeline.core.exporters import json_line, to_csv, to_json
from log_timeline.core.formatter import format_entry
from log_timeline.core.importers import from_csv, from_json, from_jsonl, from_text
from log_timeline.core.logrecords import MAX_MAX_SIZE
from log_timeline.core.models import MAX_LOGGER_CHARS, MAX_MESSAGE_CHARS, MAX_SESSION_CHARS, MAX_THREAD_ID, LogEntry
from log_timeline.core.ringbuffer import MAX_CAPACITY
from log_timeline.core.stream import LineSource
from log_timeline.files import load_file

ALGORITHMIC_BOUND = 30.0
"""Seconds: generous enough for any machine, far below the minutes a quadratic regression takes."""
MIB = 1 << 20
ENTRY = json.dumps({"timestamp": 1, "level": "info", "message": "m"})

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
    for char in (CONTROL, TAG, QUOTE, "\xe9"):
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


# ------------------------------------------------------- lenient CSV resync


def test_a_lenient_csv_resync_over_a_million_lines_is_linear_and_can_be_cancelled():
    # A stray quote swallows a million empty lines; the resync reads them all again.
    data = b'timestamp,level,message\n1,info,"\n' + b"\n" * 1_000_000 + b'"x\n2,info,ok\n'
    started = time.monotonic()
    result = importers.read_csv(data, lenient=True)
    if os.environ.get("LOG_TIMELINE_PERF"):  # opt-in: a wall-clock bound is machine-dependent
        assert time.monotonic() - started < ALGORITHMIC_BOUND  # list.pop(0) took minutes here
    assert [entry.message for entry in result.entries] == ["ok"] and result.skipped >= 1

    def stop(done: int, total: int) -> None:
        raise Cancelled("reading")

    with pytest.raises(Cancelled):
        importers.read_csv(data, lenient=True, progress=stop)  # empty lines report progress too


# ------------------------------------------------------- line breaks in CSV


@pytest.mark.parametrize("newline", [b"\n", b"\r"], ids=["LF", "CR"])
def test_csv_with_lf_or_cr_line_breaks_is_read_in_linear_time(newline):
    rows = 200_000
    data = newline.join([b"timestamp,level,message"] + [b"%d,info,m%d" % (index, index) for index in range(rows)]) + newline
    started = time.monotonic()
    entries = importers.read_csv(data).entries
    if os.environ.get("LOG_TIMELINE_PERF"):  # opt-in: a wall-clock bound is machine-dependent
        assert time.monotonic() - started < ALGORITHMIC_BOUND  # each line used to scan 8 MiB for the other break
    assert len(entries) == rows and entries[-1].message == f"m{rows - 1}"


# ------------------------------------------------------- streamed JSON documents


def write_streamed(tmp_path, monkeypatch, text: str, name: str = "big.json"):
    """A JSON file that load_file reads entry by entry (the whole-document limit is lowered)."""
    monkeypatch.setattr(importers, "MAX_INPUT_BYTES", 16)
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_a_streamed_document_may_have_at_most_1024_top_level_members(tmp_path, monkeypatch):
    members = ", ".join(f'"m{index}": {index}' for index in range(importers.MAX_JSON_MEMBERS - 1))
    fits = write_streamed(tmp_path, monkeypatch, "{" + members + f', "entries": [{ENTRY}]' + "}", "fits.json")
    assert [entry.message for entry in load_file(fits).entries] == ["m"]  # 1,023 others and "entries"
    members = ", ".join(f'"m{index}": {index}' for index in range(1025))
    path = write_streamed(tmp_path, monkeypatch, "{" + members + f', "entries": [{ENTRY}]' + "}")
    with pytest.raises(LimitError, match="more than 1,024 top-level members"):
        load_file(path)


def test_the_member_names_of_a_streamed_document_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(importers, "MAX_VALUE_CHARS", 100)
    text = "{" + ", ".join(f'"{name * 60}": 1' for name in "ab") + f', "entries": [{ENTRY}]' + "}"
    with pytest.raises(LimitError, match="names of the JSON document's members are longer than 100 characters"):
        load_file(write_streamed(tmp_path, monkeypatch, text))


def test_a_streamed_document_does_not_keep_its_unknown_members(tmp_path, monkeypatch):
    member = "[" + ",".join(["0"] * 200_000) + "]"

    def peak(count: int) -> int:
        text = "{" + ",".join(f'"a{index}": {member}' for index in range(count)) + f', "entries": [{ENTRY}]' + "}"
        path = write_streamed(tmp_path, monkeypatch, text, f"members{count}.json")
        del text
        tracemalloc.start()
        try:
            result = load_file(path)
            highest = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert [entry.message for entry in result.entries] == ["m"]
        return highest

    one = peak(1)
    assert peak(50) < 2.5 * one  # every member used to be kept: about 50 times as much


def test_unknown_members_still_pass_and_duplicate_keys_still_fail(tmp_path, monkeypatch):
    text = '{"note": {"a": [1, 2]}, "format": "log-timeline", "version": 1, "entries": [' + ENTRY + '], "x": "y"}'
    assert [entry.message for entry in load_file(write_streamed(tmp_path, monkeypatch, text)).entries] == ["m"]
    duplicate = '{"note": 1, "entries": [], "note": 2}'
    with pytest.raises(ParseError, match="duplicate key 'note'"):
        load_file(write_streamed(tmp_path, monkeypatch, duplicate, "duplicate.json"))
    with pytest.raises(ParseError, match="'entries' must be an array, found an object"):
        load_file(write_streamed(tmp_path, monkeypatch, '{"entries": {"a": 1}}', "object.json"))


def test_a_streamed_value_is_at_most_max_value_chars_long(tmp_path, monkeypatch):
    monkeypatch.setattr(importers, "MAX_VALUE_CHARS", 1 << 20)
    short = json.dumps([{"timestamp": 1, "level": "info", "message": "x" * (9 * (1 << 20) // 10)}])
    assert len(load_file(write_streamed(tmp_path, monkeypatch, short, "short.json")).entries) == 1
    long = json.dumps([{"timestamp": 1, "level": "info", "message": "x" * (3 * (1 << 20) // 2)}])
    with pytest.raises(LimitError, match="a JSON value is longer than 1048576 characters"):
        load_file(write_streamed(tmp_path, monkeypatch, long, "long.json"))


def test_running_out_of_memory_is_a_limit_error(monkeypatch):
    def exhausted(text: str) -> int:
        raise MemoryError

    monkeypatch.setattr(importers, "_parse_int", exhausted)
    with pytest.raises(LimitError, match="too large to read"):
        importers.read_json(b"[1]")
    collector = importers._Collector(max_entries=10, max_chars=100, lenient=False, progress=None)
    with pytest.raises(LimitError, match="a JSON value is too large to read"):
        importers._stream_json(LineSource(io.BytesIO(b'[{"timestamp": 1}]'), max_bytes=100), collector)
    monkeypatch.setattr(importers, "_read_stream", lambda *args, **kwargs: (_ for _ in ()).throw(MemoryError()))
    with pytest.raises(LimitError, match="needs more memory than is available"):
        importers.read_stream("jsonl", io.BytesIO(b""), 0)
    with pytest.raises(ValueError, match="unknown format"):
        importers.read_stream("xml", io.BytesIO(b""), 0)


def test_running_out_of_memory_while_counting_containers_is_a_limit_error(monkeypatch):
    def exhausted(text: str, limit: int) -> int:
        raise MemoryError

    monkeypatch.setattr(importers, "_count_containers", exhausted)
    with pytest.raises(LimitError, match="too large to read"):
        importers.read_json(b"[1]")


# ------------------------------------------------------- escapes cost bounded memory


def peak_while(call: Callable[[], object]) -> tuple[object, int]:
    """What ``call()`` returned (or the ParseError it raised) and the peak of traced memory meanwhile."""
    tracemalloc.start()
    try:
        try:
            outcome = call()
        except ParseError as exc:
            outcome = exc
        return outcome, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def quoted_record(unit: bytes) -> bytes:
    """A CSV record whose last field repeats ``unit`` (escaped quotes) to just under MAX_RECORD_BYTES."""
    record = b'0,info,"' + unit * ((importers.MAX_RECORD_BYTES - 16) // len(unit)) + b'"\n'
    assert importers.MAX_RECORD_BYTES - 16 <= len(record) <= importers.MAX_RECORD_BYTES
    return record


@pytest.mark.parametrize("unit", [b'""', b'""a'], ids=["doubled-quotes", "doubled-quotes-and-text"])
def test_a_quoted_csv_field_of_escapes_is_refused_in_bounded_memory(unit):
    data = b"timestamp,level,message\n" + quoted_record(unit)
    started = time.monotonic()
    outcome, peak = peak_while(lambda: importers.read_csv(data))
    if os.environ.get("LOG_TIMELINE_PERF"):  # opt-in: a wall-clock bound is machine-dependent
        assert time.monotonic() - started < ALGORITHMIC_BOUND
    assert isinstance(outcome, ParseError), outcome
    assert f"a field is longer than {importers.MAX_FIELD_BYTES} bytes" in str(outcome) and outcome.line == 2
    assert peak < 64 * MIB  # the backtracking regular expression used 450 to 700 MiB here


def test_lenient_csv_skips_records_of_escapes_in_bounded_memory():
    data = b"timestamp,level,message\n" + quoted_record(b'""') * 3 + b"1,info,ok\n"
    started = time.monotonic()
    result, peak = peak_while(lambda: importers.read_csv(data, lenient=True))
    if os.environ.get("LOG_TIMELINE_PERF"):  # opt-in: a wall-clock bound is machine-dependent
        assert time.monotonic() - started < ALGORITHMIC_BOUND
    assert isinstance(result, importers.ReadResult), result
    assert [entry.message for entry in result.entries] == ["ok"] and result.skipped == 3
    assert f"longer than {importers.MAX_FIELD_BYTES} bytes" in (result.first_problem or "")
    assert peak < 64 * MIB


def test_an_accepted_field_of_doubled_quotes_is_read_in_bounded_memory():
    data = b'"' + b'""' * importers.MAX_FIELD_BYTES + b'"'
    result, peak = peak_while(lambda: importers.parse_csv_records(data))
    assert peak < 64 * MIB  # 150 to 190 MiB with the backtracking regular expression
    assert result == [(1, ['"' * importers.MAX_FIELD_BYTES])]
    with pytest.raises(ParseError, match=f"longer than {importers.MAX_FIELD_BYTES} bytes"):
        importers.parse_csv_records(b'"' + b'""' * (importers.MAX_FIELD_BYTES + 1) + b'"')


def test_counting_containers_past_a_string_of_escapes_needs_little_memory():
    escapes = "\\\\" * 2_000_000
    for text, expected in (('["' + escapes + '"' + "[" * 20, 11), ('["' + escapes + "[" * 20 + '"', 1)):
        count, peak = peak_while(functools.partial(importers._count_containers, text, 10))
        assert count == expected
        assert peak < 32 * MIB  # one match per string kept about 150 bytes per escape: 290 MiB here


ESCAPES = "\\\\" * 5000  # more escape sequences than one match of the container scan takes
EMPTIES = ",".join(["[]"] * 2000)  # more arrays than max_entries=1 allows (4 * 1 + 1024)


def test_brackets_after_a_string_of_escapes_still_count():
    outside = '[{"timestamp": 1, "level": "info", "message": "' + ESCAPES + '", "extra": [' + EMPTIES + "]}]"
    with pytest.raises(ParseError, match="more than 1028 arrays and objects"):
        from_json(outside, max_entries=1)
    inside = '[{"timestamp": 1, "level": "info", "message": "' + ESCAPES + EMPTIES + '"}]'
    (entry,) = from_json(inside, max_entries=1)
    assert entry.message == "\\" * 5000 + EMPTIES


@pytest.mark.parametrize("chunk", [1, 7, 1 << 16])
def test_streamed_members_with_strings_of_escapes_count_only_real_containers(chunk):
    def stream(text: str) -> list[str]:
        collector = importers._Collector(max_entries=1, max_chars=10**6, lenient=False, progress=None)
        source = LineSource(io.BytesIO(text.encode("utf-8")), max_bytes=10**6, chunk_size=chunk)
        importers._stream_json(source, collector)
        return [entry.message for entry in collector.entries]

    inside = '{"note": ["' + ESCAPES + EMPTIES + '"], "entries": [' + ENTRY + "]}"
    assert stream(inside) == ["m"]
    outside = '{"note": ["' + ESCAPES + '", ' + EMPTIES + '], "entries": [' + ENTRY + "]}"
    with pytest.raises(ParseError, match="more than 1028 arrays and objects"):
        stream(outside)


# ------------------------------------------------------- progress and Cancel


def stop(done: int, total: int) -> None:
    raise Cancelled("reading")


@pytest.mark.parametrize(
    "reader, data",
    [
        (importers.read_jsonl, b"\n" * 5000),
        (importers.read_text, b"\n" * 5000),
        (importers.read_csv, b"timestamp,level,message\n" + b"\n" * 5000),
    ],
    ids=["jsonl", "text", "csv"],
)
def test_lines_without_records_still_report_progress(reader, data):
    with pytest.raises(Cancelled):
        reader(data, progress=stop)  # blank lines used to never poll the progress callback


def test_whitespace_in_a_streamed_document_reports_progress(tmp_path, monkeypatch):
    path = write_streamed(tmp_path, monkeypatch, "[" + " " * (20 << 20) + "]", "spaces.json")
    assert load_file(path).entries == []
    with pytest.raises(Cancelled):
        load_file(path, progress=stop)  # reported at least every 8 MiB read
