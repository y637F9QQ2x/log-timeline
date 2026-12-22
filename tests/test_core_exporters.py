"""The text, CSV, JSON and JSON Lines writers, and read-back round trips."""

from __future__ import annotations

import json
import random

import pytest
from timeline_helpers import TRICKY, make_entry, random_entries

from log_timeline.core.exporters import (
    CSV_COLUMNS,
    FORMAT_NAME,
    FORMAT_VERSION,
    FORMULA_PREFIXES,
    TextStyle,
    csv_field,
    entry_to_dict,
    json_line,
    render_newest,
    to_csv,
    to_json,
    to_jsonl,
    to_text,
)
from log_timeline.core.formatter import format_entry
from log_timeline.core.importers import from_csv, from_json, from_jsonl, load_entries
from log_timeline.core.models import MAX_TIMESTAMP, MIN_TIMESTAMP, LogEntry
from log_timeline.core.ringbuffer import RingBuffer

SAMPLE = [
    LogEntry(1_234_567_890.25, "info", "Default", "Loaded", "0"),
    LogEntry(1_234_567_891.5, "warn", "BinaryView.PE", 'two\nlines, "quoted"', "3"),
]

EDGE_CASES = [
    LogEntry(0.0, "debug"),
    LogEntry(MIN_TIMESTAMP, "alert", "", "", ""),
    LogEntry(MAX_TIMESTAMP, "error", "x", "y", "z"),
    LogEntry(-1.5, "info", "neg", "before 1970", "0"),
    LogEntry(1e-05, "info", "tiny", "repr uses an exponent", "0"),
    LogEntry(0.1 + 0.2, "info", "float", "0.30000000000000004", "0"),
    LogEntry(1.0, "info", "=cmd|' /C calc'!A0", "=1+1", "+1"),
    LogEntry(2.0, "info", "-2", "@SUM(A1)", "'quoted"),
    LogEntry(3.0, "info", "\tlead", "\rlead", "'=x"),
    LogEntry(4.0, "info", "", "'", "''"),
    LogEntry(5.0, "info", "comma,logger", 'quote " inside', "a\"b"),
    LogEntry(6.0, "info", "", "line\r\nbreaks\rand\nmore\n", ""),
    LogEntry(7.0, "info", "", "\x00\x01\x1b[0m\x7f\x85\u2028\u2029\u202e\ufeff", ""),
    LogEntry(8.0, "info", "unicode \xe9\u4e2d\U0001f600", "\U00010348 \xdf \ud800 lone surrogate", "s\U0001f600"),
    LogEntry(9.0, "info", "", " leading and trailing spaces ", " "),
    LogEntry(10.0, "info", "", "".join(TRICKY), ""),
    LogEntry(11.0, "info", "", "x" * 70_000, ""),
]


# ---------------------------------------------------------------- text


def test_text_is_one_formatted_entry_per_line():
    text = to_text(SAMPLE)
    assert text == format_entry(SAMPLE[0]) + "\n" + format_entry(SAMPLE[1]) + "\n"
    assert text.splitlines()[0] == "2009-02-13T23:31:30.250Z INFO    #0 [Default] Loaded"
    assert text.splitlines()[2] == "    lines, \"quoted\""


def test_text_with_relative_times_and_offsets():
    assert to_text(SAMPLE, SAMPLE[0].timestamp).splitlines()[1].startswith("    +1.250s WARNING")
    assert to_text(SAMPLE[:1], utc_offset=3600).startswith("2009-02-14T00:31:30.250+01:00")


def test_text_of_nothing_is_empty():
    assert to_text([]) == ""


# ----------------------------------------------------------------- CSV


def test_csv_layout_follows_rfc_4180():
    text = to_csv(SAMPLE)
    assert text == (
        "timestamp,level,logger,message,session\r\n"
        "1234567890.25,INFO,Default,Loaded,0\r\n"
        '1234567891.5,WARNING,BinaryView.PE,"two\nlines, ""quoted""",3\r\n'
    )
    assert to_csv([]) == ",".join(CSV_COLUMNS) + "\r\n"


@pytest.mark.parametrize(
    "value, field",
    [
        ("plain", "plain"),
        ("", ""),
        ("a,b", '"a,b"'),
        ('a"b', '"a""b"'),
        ("a\nb", '"a\nb"'),
        ("a\rb", '"a\rb"'),
        ("=1+1", "'=1+1"),
        ("+1", "'+1"),
        ("-1", "'-1"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("\tx", "'\tx"),
        ("\rx", "\"'\rx\""),
        ("'x", "''x"),
        ("x=1", "x=1"),
        ("=a,b", "\"'=a,b\""),
    ],
)
def test_csv_fields_and_formula_protection(value, field):
    assert csv_field(value) == field


def test_csv_formula_protection_can_be_turned_off():
    assert csv_field("=1+1", protect_formulas=False) == "=1+1"
    assert to_csv([LogEntry(0, "info", message="=1")], protect_formulas=False).endswith(",=1,\r\n")
    with pytest.raises(TypeError):
        csv_field(1)  # type: ignore[arg-type]


def test_formula_prefixes_cover_the_owasp_list():
    assert {"=", "+", "-", "@", "\t", "\r"} <= FORMULA_PREFIXES


# ---------------------------------------------------------------- JSON


def test_json_document_layout():
    document = json.loads(to_json(SAMPLE))
    assert list(document) == ["format", "version", "entries"]
    assert document["format"] == FORMAT_NAME and document["version"] == FORMAT_VERSION
    assert document["entries"][1] == {
        "timestamp": 1_234_567_891.5,
        "level": "WARNING",
        "logger": "BinaryView.PE",
        "message": 'two\nlines, "quoted"',
        "session": "3",
    }
    assert list(document["entries"][0]) == ["timestamp", "level", "logger", "message", "session"]


def test_json_is_deterministic_utf8_text():
    text = to_json(EDGE_CASES)
    assert text == to_json(list(EDGE_CASES))
    assert text.endswith("\n")
    assert "\xe9\u4e2d\U0001f600" in text  # not \\u-escaped
    text.encode("utf-8")
    assert to_json(SAMPLE, indent=None).count("\n") == 1
    assert json.loads(to_json([])) == {"format": "log-timeline", "version": 1, "entries": []}


@pytest.mark.parametrize("indent", [-1, 9, True, 1.5, "2"])
def test_json_indent_is_validated(indent):
    with pytest.raises(ValueError):
        to_json(SAMPLE, indent=indent)


def test_json_lines_layout():
    text = to_jsonl(SAMPLE)
    lines = text.split("\n")
    assert lines[-1] == "" and len(lines) == 3
    assert lines[0] == '{"timestamp":1234567890.25,"level":"INFO","logger":"Default","message":"Loaded","session":"0"}'
    assert json_line(SAMPLE[1]) == lines[1]
    assert "\n" not in json_line(LogEntry(0, "info", message="a\nb\u2028c"))
    assert to_jsonl([]) == ""


def test_entry_to_dict():
    assert entry_to_dict(SAMPLE[0]) == {
        "timestamp": 1_234_567_890.25,
        "level": "INFO",
        "logger": "Default",
        "message": "Loaded",
        "session": "0",
    }


@pytest.mark.parametrize("writer", [to_text, to_csv, to_json, to_jsonl])
def test_writers_reject_non_entries(writer):
    with pytest.raises(TypeError):
        writer([SAMPLE[0], {"timestamp": 1}])


def test_writers_accept_any_iterable():
    buffer = RingBuffer(5)
    buffer.extend(SAMPLE)
    assert to_json(buffer) == to_json(SAMPLE) == to_json(iter(SAMPLE))
    with pytest.raises(TypeError):
        json_line("entry")  # type: ignore[arg-type]


# --------------------------------------------------------- round trips


def test_json_round_trip():
    assert from_json(to_json(EDGE_CASES)) == EDGE_CASES
    assert from_json(to_json(EDGE_CASES).encode("utf-8")) == EDGE_CASES
    assert from_json(to_json(EDGE_CASES, indent=None)) == EDGE_CASES


def test_json_lines_round_trip():
    assert from_jsonl(to_jsonl(EDGE_CASES)) == EDGE_CASES
    assert from_jsonl(to_jsonl(EDGE_CASES).encode("utf-8")) == EDGE_CASES


@pytest.mark.parametrize("protect", [True, False])
def test_csv_round_trip(protect):
    text = to_csv(EDGE_CASES, protect_formulas=protect)
    assert from_csv(text, protect_formulas=protect) == EDGE_CASES
    assert from_csv(text.encode("utf-8"), protect_formulas=protect) == EDGE_CASES


def test_timestamps_round_trip_bit_for_bit():
    rng = random.Random(42)
    entries = [LogEntry(rng.uniform(MIN_TIMESTAMP, MAX_TIMESTAMP), "info") for _ in range(500)]
    entries += [LogEntry(1_700_000_000 + rng.random(), "info") for _ in range(500)]
    for reader, writer in ((from_json, to_json), (from_jsonl, to_jsonl), (from_csv, to_csv)):
        assert [entry.timestamp for entry in reader(writer(entries))] == [entry.timestamp for entry in entries]


def test_random_round_trips():
    rng = random.Random(42)
    for _ in range(300):
        entries = random_entries(rng, 5)
        assert from_json(to_json(entries)) == entries
        assert from_jsonl(to_jsonl(entries)) == entries
        assert from_csv(to_csv(entries)) == entries


@pytest.mark.parametrize("fmt, writer", [("json", to_json), ("jsonl", to_jsonl), ("csv", to_csv)])
def test_load_entries_detects_every_export(fmt, writer):
    entries = [make_entry(index) for index in range(4)]
    result = load_entries(writer(entries).encode("utf-8"))
    assert result.format == fmt and result.entries == entries


def test_render_newest_keeps_the_newest_entries_within_the_budget():
    entries = [LogEntry(float(index), "info", "a", f"{index:04d}" + "x" * 96) for index in range(2500)]
    style = TextStyle()
    records = [style.render(entry) + "\n" for entry in entries]
    assert len(set(map(len, records))) == 1
    size = len(records[0])
    seen = []
    pieces, left_out = render_newest(entries, style, max_chars=10 * size + size // 2, progress=lambda d, t: seen.append((d, t)))
    assert pieces == records[-10:] and left_out == 2490  # the newest ten, in their original order
    assert seen == [(0, 2500), (2500, 2500)]
    pieces, left_out = render_newest(entries, style, max_chars=10**9)
    assert pieces == records and left_out == 0
    seen.clear()
    render_newest(entries, style, max_chars=10**9, progress=lambda d, t: seen.append(d))
    assert seen == [0, 1000, 2000, 2500]


def test_render_newest_always_keeps_one_entry():
    entries = [LogEntry(0.0, "info", message="old"), LogEntry(1.0, "info", message="n" * 5000)]
    pieces, left_out = render_newest(entries, TextStyle(), max_chars=10)
    assert len(pieces) == 1 and "n" * 5000 in pieces[0] and left_out == 1
    assert render_newest([], TextStyle(), max_chars=10) == ([], 0)
