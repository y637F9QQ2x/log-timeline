"""Streaming file reads, leniency, incomplete last records, limits and progress."""

from __future__ import annotations

import io
import json
import os
import random
import sys
import threading

import pytest
from timeline_helpers import random_entries

from log_timeline import files as files_module
from log_timeline.core import importers
from log_timeline.core.errors import Cancelled, LimitError, ParseError
from log_timeline.core.exporters import to_csv, to_json, to_jsonl, to_text
from log_timeline.core.importers import (
    MAX_ENTRIES,
    MAX_TEXT_CHARS,
    ReadResult,
    from_csv,
    from_json,
    from_jsonl,
    read_csv,
    read_json,
    read_jsonl,
)
from log_timeline.core.models import LogEntry
from log_timeline.core.stream import LineSource
from log_timeline.files import detect_file_format, load_file, read_file

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="FIFOs, /dev and unprivileged symbolic links are POSIX")

ENTRIES = [
    LogEntry(1.5, "info", "a", "one", "0", thread=7, sequence=1),
    LogEntry(2.5, "error", "b", "two\nlines", "3", stack_trace="Traceback\n  x", sequence=2),
    LogEntry(3.5, "warn", "", "=formula", ""),
]


def stream_json(text: str, *, chunk: int = 5, max_entries: int = MAX_ENTRIES) -> list[LogEntry]:
    collector = importers._Collector(max_entries=max_entries, max_chars=MAX_TEXT_CHARS, lenient=False, progress=None)
    importers._stream_json(LineSource(io.BytesIO(text.encode("utf-8")), max_bytes=1 << 30, chunk_size=chunk), collector)
    return collector.entries


# ------------------------------------------------------------ optional fields


def test_optional_fields_round_trip_in_every_structured_format():
    assert from_json(to_json(ENTRIES)) == ENTRIES
    assert from_jsonl(to_jsonl(ENTRIES)) == ENTRIES
    assert from_csv(to_csv(ENTRIES)) == ENTRIES
    assert from_csv(to_csv(ENTRIES, utc_offset=3600, all_columns=True)) == ENTRIES
    assert from_csv(to_csv(ENTRIES[2:], all_columns=True)) == ENTRIES[2:]


def test_version_1_files_without_optional_fields_still_read():
    line = '{"timestamp": 1, "level": "info", "message": "m"}'
    assert from_jsonl(line) == [LogEntry(1.0, "info", message="m")]
    assert from_jsonl('{"timestamp": 1, "level": "info", "message": "m", "thread": null, "sequence": null}')[0].thread is None


@pytest.mark.parametrize(
    "extra, message",
    [
        ({"thread": -1}, "between 0 and"),
        ({"thread": "1"}, "'thread' must be a non-negative integer or null, found a string"),
        ({"thread": True}, "found a boolean"),
        ({"sequence": 1.5}, "'sequence' must be a non-negative integer"),
        ({"sequence": 2**64}, "between 0 and"),
        ({"stack_trace": 1}, "'stack_trace' must be a string"),
    ],
)
def test_optional_field_errors(extra, message):
    item = {"timestamp": 1, "level": "info", "message": "m", **extra}
    with pytest.raises(ParseError, match=message):
        from_jsonl(json.dumps(item))


@pytest.mark.parametrize(
    "row, message",
    [("1,info,m,x,", "invalid thread id 'x'"), ("1,info,m,,-2", "invalid sequence number '-2'"), ("1,info,m,99999999999999999999,", "thread")],
)
def test_csv_optional_column_errors(row, message):
    with pytest.raises(ParseError, match=message):
        from_csv("timestamp,level,message,thread,sequence\r\n" + row + "\r\n")


def test_csv_time_column_is_informational():
    text = "timestamp,time,level,message\r\n1.5,not even a time,info,m\r\n"
    assert from_csv(text) == [LogEntry(1.5, "info", message="m")]


# ----------------------------------------------------------- streaming JSON


def test_streamed_json_equals_the_whole_document_parser():
    rng = random.Random(42)
    for _ in range(300):
        entries = random_entries(rng, 5)
        for indent in (None, 0, 2):
            text = to_json(entries, indent=indent)
            assert stream_json(text, chunk=rng.randrange(1, 40)) == from_json(text) == entries


@pytest.mark.parametrize(
    "text",
    [
        "[]",
        '{"entries": []}',
        '{"meta": {"a": [1, 2]}, "format": "log-timeline", "version": 1, "entries": [], "x": 12345678901234567890}',
        '  [ {"timestamp": 1e3, "level": "info", "message": "m"} ]  ',
        '{"entries": [{"timestamp": 1, "level": "info", "message": "m", "n": 1234567890123}]}',
    ],
)
def test_streamed_json_accepts_what_the_document_parser_accepts(text):
    for chunk in (1, 3, 64):
        assert stream_json(text, chunk=chunk) == from_json(text)


@pytest.mark.parametrize(
    "text, message",
    [
        ("", "Expecting value"),
        ("3", "found a number"),
        ('"x"', "found a string"),
        ("[1]", "entry 1: expected an object"),
        ('{"entries": {}}', "'entries' must be an array"),
        ('{"format": "other", "entries": []}', "not a Log Timeline document"),
        ('{"entries": [], "version": 2}', "unsupported document version"),
        ('{"version": 1}', "missing 'entries'"),
        ("{}", "missing 'entries'"),
        ('{"entries": [], "entries": []}', "duplicate key 'entries'"),
        ("{1: 2}", "Expecting property name"),
        ('{"entries" []}', "Expecting ':' delimiter"),
        ('{"entries": [] "x": 1}', "Expecting ',' delimiter"),
        ('[{"timestamp": 1, "level": "info", "message": "m"}', "Expecting ',' delimiter"),
        ('[{"timestamp": NaN, "level": "info", "message": "m"}]', "NaN"),
        ('[{"timestamp": 1, "level": "info", "message": "m"}] x', "Extra data"),
        ("[[" + "[" * 70 + "]" * 70 + "]]", "deeper than 64"),
        ('[{"timestamp": 1, "level": "info", "message": "unterminated', "invalid JSON"),
        ("[1" + "0" * 80 + "]", "integer literal is longer"),
    ],
)
def test_streamed_json_errors(text, message):
    for chunk in (1, 7, 1 << 16):
        with pytest.raises(ParseError, match=message):
            stream_json(text, chunk=chunk)


def test_streamed_json_limits_and_positions():
    many = "[" + ", ".join(json.dumps({"timestamp": 1, "level": "info", "message": "m"}) for _ in range(3)) + "]"
    assert len(stream_json(many, max_entries=3)) == 3
    with pytest.raises(LimitError, match="more than 2 entries"):
        stream_json(many, max_entries=2)
    with pytest.raises(ParseError, match="more than 1028 arrays and objects"):
        stream_json('{"meta": [' + ",".join(["[]"] * 1100) + '], "entries": []}', max_entries=1)
    with pytest.raises(ParseError) as caught:
        stream_json('[\n{"timestamp": 1, "level": "info", "message": "m"},\n x]', chunk=3)
    assert caught.value.line == 3 and caught.value.offset is not None
    with pytest.raises(ParseError, match="invalid UTF-8"):
        collector = importers._Collector(max_entries=10, max_chars=100, lenient=False, progress=None)
        importers._stream_json(LineSource(io.BytesIO(b'["\xff"]'), max_bytes=100), collector)


def test_streamed_json_values_are_bounded(monkeypatch):
    monkeypatch.setattr(importers, "MAX_VALUE_CHARS", 100)
    with pytest.raises(ParseError, match="longer than 100 characters"):
        stream_json('{"note": "' + "x" * 1000 + '", "entries": []}', chunk=10)


def test_a_streamed_syntax_error_is_not_reported_as_a_value_too_long(monkeypatch):
    # A real syntax error well inside the buffered text must not grow the buffer past the value limit.
    monkeypatch.setattr(importers, "MAX_VALUE_CHARS", 100)
    good = '{"timestamp": 1, "level": "info", "message": "m"}'
    text = "[\n" + good + ',\n{"timestamp": 1,, "level": "info"},\n' + ",\n".join([good] * 200) + "\n]"
    for chunk in (7, 1 << 16):
        with pytest.raises(ParseError, match="invalid JSON: Expecting property name") as caught:
            stream_json(text, chunk=chunk)
        assert not isinstance(caught.value, LimitError) and caught.value.line == 3
    # A value cut by the end of the buffer still grows: an open string and a number across chunks.
    assert [entry.message for entry in stream_json("[" + good.replace('"m"', '"' + "y" * 30 + '"') + "]", chunk=3)] == [
        "y" * 30
    ]
    assert [entry.timestamp for entry in stream_json('[{"timestamp": 12345.25, "level": "info", "message": "m"}]', chunk=2)] == [
        12345.25
    ]


def test_a_large_json_file_is_streamed(tmp_path, monkeypatch):
    monkeypatch.setattr(importers, "MAX_INPUT_BYTES", 50)
    path = tmp_path / "big.json"
    path.write_text(to_json(ENTRIES), encoding="utf-8")
    called = []
    monkeypatch.setattr(importers, "_stream_json", lambda source, collector: called.append(True) or collector.add(ENTRIES[0]))
    assert load_file(path).entries == [ENTRIES[0]] and called


# --------------------------------------------------------------- load_file


@pytest.mark.parametrize(
    "name, writer, fmt",
    [
        ("t.json", to_json, "json"),
        ("t.jsonl", to_jsonl, "jsonl"),
        ("t.csv", to_csv, "csv"),
        ("t.txt", to_text, "text"),
        ("timeline.log.3", to_text, "text"),
        ("timeline.jsonl.1", to_jsonl, "jsonl"),
    ],
)
def test_load_file_reads_every_format(tmp_path, name, writer, fmt):
    path = tmp_path / name
    path.write_text(writer(ENTRIES), encoding="utf-8", newline="")
    result = load_file(path)
    assert isinstance(result, ReadResult) and result.format == fmt
    assert detect_file_format(path) == fmt
    if fmt == "text":
        assert [entry.message for entry in result.entries] == [entry.message for entry in ENTRIES]
    else:
        assert result.entries == ENTRIES
    assert (result.skipped, result.first_problem, result.incomplete_tail) == (0, None, False)


def test_load_file_validates_its_arguments(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_bytes(b"")
    assert load_file(path, "jsonl").entries == []
    with pytest.raises(ValueError, match="unknown format"):
        load_file(path, "xml")
    with pytest.raises(LimitError, match="larger than 0 bytes"):
        path.write_bytes(b"\n")
        load_file(path, max_bytes=0)
    with pytest.raises(OSError):
        load_file(tmp_path / "missing.jsonl")


def test_only_regular_files_are_read(tmp_path):
    folder = tmp_path / "folder.jsonl"
    folder.mkdir()
    for reader in (load_file, detect_file_format, read_file):
        with pytest.raises(ParseError, match="folder.jsonl is not a regular file"):
            reader(folder)


def test_a_name_swapped_for_something_else_after_the_check_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    path.write_bytes(b"")
    answers = [True, False]  # a regular file when checked by name, something else once opened
    real = files_module.stat.S_ISREG
    monkeypatch.setattr(files_module.stat, "S_ISREG", lambda mode: answers.pop(0) if answers else real(mode))
    with pytest.raises(ParseError, match="is not a regular file"):
        load_file(path)
    assert not answers


@posix_only
def test_a_fifo_is_refused_without_waiting_for_a_writer(tmp_path):
    fifo = tmp_path / "pipe.jsonl"
    os.mkfifo(fifo)
    outcome: list[object] = []

    def run() -> None:
        try:
            load_file(fifo)
        except ParseError as exc:
            outcome.append(exc)

    reader = threading.Thread(target=run, daemon=True)
    reader.start()
    reader.join(10)
    try:
        assert not reader.is_alive(), "opening the FIFO waited for a writer"
        assert outcome and "is not a regular file" in str(outcome[0])
    finally:
        if reader.is_alive():  # never leave a thread blocked in open()
            try:
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
            reader.join(10)


@posix_only
def test_devices_and_links_to_devices_are_refused(tmp_path):
    with pytest.raises(ParseError, match="is not a regular file"):
        load_file("/dev/null")
    link = tmp_path / "x.jsonl"
    os.symlink("/dev/zero", link)
    with pytest.raises(ParseError, match="is not a regular file"):
        load_file(link)  # a device has size 0 and would be read up to the limit


def test_load_file_reads_large_files_as_a_stream(tmp_path):
    entries = [LogEntry(float(index), "info", "big", "m" * 200, "1", sequence=index + 1) for index in range(20_000)]
    path = tmp_path / "big.jsonl"
    path.write_text(to_jsonl(entries), encoding="utf-8")
    assert path.stat().st_size > 4 * 1024 * 1024
    seen = []
    result = load_file(path, progress=lambda done, total: seen.append((done, total)))
    assert result.entries == entries
    assert seen and all(total == path.stat().st_size and 0 <= done <= total for done, total in seen)
    assert [done for done, _ in seen] == sorted(done for done, _ in seen)


def test_reading_can_be_cancelled(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text(to_jsonl([LogEntry(float(index), "info") for index in range(5000)]), encoding="utf-8")

    def stop(done: int, total: int) -> None:
        raise Cancelled("reading")

    with pytest.raises(Cancelled):
        load_file(path, progress=stop)
    with pytest.raises(Cancelled):
        read_json(to_json([LogEntry(float(index), "info") for index in range(1500)]), progress=stop)


def test_entry_and_character_budgets(tmp_path):
    path = tmp_path / "t.csv"
    path.write_text(to_csv(ENTRIES), encoding="utf-8", newline="")
    with pytest.raises(LimitError, match="more than 3 records"):
        load_file(path, max_entries=2)
    with pytest.raises(LimitError, match="characters of text"):
        load_file(path, max_chars=5)
    with pytest.raises(LimitError):
        read_json(to_json(ENTRIES), max_chars=5)
    with pytest.raises(LimitError, match="3 entries exceed the limit of 2"):
        read_json(to_json(ENTRIES), max_entries=2)


# ------------------------------------------------- incomplete last records


def test_an_incomplete_last_json_line_is_ignored_and_reported():
    data = to_jsonl(ENTRIES)
    torn = data[: len(data) - 9]
    with pytest.raises(ParseError, match="line 3: invalid JSON"):
        from_jsonl(torn)
    result = read_jsonl(torn, allow_incomplete_tail=True)
    assert result.entries == ENTRIES[:2] and result.incomplete_tail and result.skipped == 0
    utf8 = to_jsonl(ENTRIES[:1]).encode() + '{"message": "\xe9'.encode()[:-1]
    assert read_jsonl(utf8, allow_incomplete_tail=True).incomplete_tail
    # only a truncated last line is forgiven: complete lines with bad content still fail
    with pytest.raises(ParseError, match="missing 'timestamp'"):
        read_jsonl(data + '{"level": "info", "message": "m"}', allow_incomplete_tail=True)
    with pytest.raises(ParseError, match="invalid JSON"):
        read_jsonl('{"broken\n' + data, allow_incomplete_tail=True)


def test_an_incomplete_last_csv_record_is_ignored_and_reported():
    data = to_csv(ENTRIES)
    for torn in (data[: data.rindex("\r\n", 0, len(data) - 2) + 2] + '3.5,WARNING,,"unterminated', data[:-6]):
        with pytest.raises(ParseError):
            from_csv(torn)
        result = read_csv(torn, allow_incomplete_tail=True)
        assert result.entries == ENTRIES[:2] and result.incomplete_tail
    with pytest.raises(ParseError, match="no header row|missing column"):
        read_csv("timest", allow_incomplete_tail=True)


def test_lenient_json_lines():
    good = [json.dumps({"timestamp": 1, "level": "info", "message": "a"}), json.dumps({"timestamp": 2, "level": "info", "message": "b"})]
    data = "\n".join([good[0], "{bad", "[1]", "x" * 100, good[1]])
    with pytest.raises(ParseError, match="line 2"):
        read_jsonl(data)
    with pytest.raises(ParseError, match="line 2: a line is longer than 60 bytes"):
        read_jsonl(good[0] + "\n" + "x" * 100, max_line_bytes=60)
    result = read_jsonl(data, lenient=True, max_line_bytes=60)
    assert [entry.message for entry in result.entries] == ["a", "b"]
    assert result.skipped == 3 and result.first_problem.startswith("line 2: invalid JSON")


def test_lenient_csv():
    header = "timestamp,level,message\r\n"
    data = header + '1,info,a\r\n2,loud,b\r\nx"y,info,c\r\n3,info\r\n4,info,d\r\n'
    with pytest.raises(ParseError, match="unknown log level"):
        read_csv(data)
    result = read_csv(data, lenient=True)
    assert [entry.message for entry in result.entries] == ["a", "d"]
    assert result.skipped == 3 and result.first_problem.startswith("line 3: unknown log level")
    with pytest.raises(ParseError, match="quote character"):
        read_csv('a"b,c\r\n1,info,x\r\n', lenient=True)  # a broken header row is never skipped


def test_csv_records_spanning_lines_from_a_file(tmp_path):
    entries = [LogEntry(1.0, "info", message='multi\r\nline, with "quotes"\nand more'), LogEntry(2.0, "info", message="next")]
    path = tmp_path / "t.csv"
    path.write_text(to_csv(entries), encoding="utf-8", newline="")
    with open(path, "rb") as handle:
        assert read_csv(handle).entries == entries


def test_csv_record_size_limit(monkeypatch):
    monkeypatch.setattr(importers, "MAX_RECORD_BYTES", 30)
    with pytest.raises(ParseError, match="a record is longer than 30 bytes") as caught:
        read_csv('timestamp,level,message\r\n1,info,"' + "x\n" * 20 + '"\r\n')
    assert caught.value.line == 2
    with pytest.raises(ParseError, match="a record is longer than 30 bytes"):
        read_csv("timestamp,level,message\r\n1,info," + "y" * 40 + "\r\n")


def test_lenient_csv_resynchronises_after_a_broken_multi_line_record():
    data = 'timestamp,level,message\r\n1,info,"open\r\n2,info,b\r\n3,info,c"x\r\n4,info,d\r\n'
    result = read_csv(data, lenient=True)
    assert [entry.message for entry in result.entries] == ["b", "d"] and result.skipped == 2


def test_streamed_json_positions_stay_right_after_the_buffer_is_trimmed():
    entries = [LogEntry(float(index), "info", "x", "m" * 300) for index in range(5000)]
    text = to_json(entries)
    assert len(text) > 1.5 * (1 << 20)
    cut = text.rindex('"session": ""')
    broken = text[:cut] + '"session" ""' + text[cut + len('"session": ""') :]  # a missing colon near the end
    with pytest.raises(ParseError) as whole:
        from_json(broken)
    with pytest.raises(ParseError) as streamed:
        stream_json(broken, chunk=1 << 16)
    assert (streamed.value.line, streamed.value.offset) == (whole.value.line, whole.value.offset)
    assert stream_json(text, chunk=1 << 16) == entries


def test_streamed_json_survives_nesting_beyond_the_recursion_limit():
    deep = '[{"timestamp": 1, "level": "info", "message": "m", "x": ' + "[" * 200_000 + "]" * 200_000 + "}]"
    with pytest.raises(ParseError, match="deeper than 64"):
        stream_json(deep, chunk=1 << 20)


def test_lenient_csv_drops_a_record_that_grows_past_the_size_limit(monkeypatch):
    monkeypatch.setattr(importers, "MAX_RECORD_BYTES", 60)
    rows = "".join(f"{index}.0,info,row {index}\r\n" for index in range(1, 9))
    data = "timestamp,level,message\r\n" + '0.5,info,"broken\r\n' + rows
    with pytest.raises(ParseError, match="a record is longer than 60 bytes"):
        read_csv(data)
    result = read_csv(data, lenient=True)
    assert [entry.message for entry in result.entries] == [f"row {index}" for index in range(1, 9)]
    assert result.skipped == 1 and "a record is longer than 60 bytes" in (result.first_problem or "")


@pytest.mark.parametrize("end", ["\r", "\n", "\r\n"])
def test_lenient_csv_skips_a_single_line_longer_than_the_record_limit(monkeypatch, end):
    monkeypatch.setattr(importers, "MAX_RECORD_BYTES", 60)
    data = "timestamp,level,message\r\n1.0,info,a\r\n" + "x" * 200 + end + "2.0,info,b\n3.0,info,c\r\n"
    with pytest.raises(ParseError, match="a record is longer than 60 bytes"):
        read_csv(data)
    for source in (data, io.BytesIO(data.encode("utf-8"))):
        result = read_csv(source, lenient=True)
        assert [entry.message for entry in result.entries] == ["a", "b", "c"]
        assert result.skipped == 1


def test_lenient_csv_long_line_inside_an_open_quote(monkeypatch):
    monkeypatch.setattr(importers, "MAX_RECORD_BYTES", 60)
    data = 'timestamp,level,message\r\n0.5,info,"open\r\n' + "y" * 200 + "\r\n1.0,info,a\r\n"
    result = read_csv(data, lenient=True)
    assert [entry.message for entry in result.entries] == ["a"]
    assert result.skipped == 2  # the broken first line, then the over-long one


@pytest.mark.parametrize("fmt", ["jsonl", "text"])
def test_skipping_a_very_long_line_reports_progress_and_can_be_cancelled(fmt):
    entry = LogEntry(1.0, "info", "lg", "a")
    first = (to_jsonl([entry]) if fmt == "jsonl" else to_text([entry])).encode("utf-8")
    data = first + b"x" * (40 << 20) + b"\n"
    seen: list[int] = []

    def progress(done: int, total: int) -> None:
        seen.append(done)
        if (8 << 20) <= done < len(data) - (1 << 20):  # only while the long line is skipped
            raise Cancelled("cancelled")

    with pytest.raises(Cancelled):
        importers.read_stream(fmt, io.BytesIO(data), len(data), lenient=True, progress=progress)


class _FailsOnce(io.RawIOBase):
    """A file whose third read fails, as a device that goes away would."""

    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)
        self._reads = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        self._reads += 1
        if self._reads == 3:
            raise OSError("device gone")
        return self._data.read(50 if size < 0 else min(size, 50))


@pytest.mark.parametrize("lenient", [False, True])
def test_a_csv_reading_error_is_raised_not_skipped_as_a_long_record(monkeypatch, lenient):
    monkeypatch.setattr(importers, "MAX_RECORD_BYTES", 60)
    data = b"timestamp,level,message\r\n" + b"".join(b"%d.0,info,m%d\r\n" % (index, index) for index in range(400))
    with pytest.raises(ParseError, match="cannot read the input: device gone"):
        importers.read_stream("csv", _FailsOnce(data), len(data), lenient=lenient)


class _Trickle(io.RawIOBase):
    """A file that hands out at most 50 bytes per read."""

    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        return self._data.read(50 if size < 0 else min(size, 50))


@pytest.mark.parametrize("fmt", ["jsonl", "text"])
def test_a_lenient_line_reader_raises_a_reading_problem_instead_of_skipping_lines(fmt):
    if fmt == "jsonl":
        data = b"".join(b'{"timestamp": %d, "level": "info", "message": "m%d"}\n' % (index, index) for index in range(40))
        reader = read_jsonl
    else:
        data = b"".join(b"1970-01-01T00:00:%02d.000Z INFO    #0 [a] m%d\n" % (index, index) for index in range(40))
        reader = importers.read_text
    with pytest.raises(ParseError, match="cannot read the input: device gone"):
        reader(_FailsOnce(data), lenient=True)
    with pytest.raises(ParseError, match="the input is longer than the limit of 200 bytes"):
        reader(_Trickle(data), lenient=True, max_bytes=200)
    assert len(reader(_Trickle(data), lenient=True).entries) == 40  # a whole read still skips nothing
