"""Reading a timeline that exceeds the entry or text limit: keep the newest entries that fit."""

from __future__ import annotations

import io
import json

import pytest

from log_timeline.core import importers
from log_timeline.core.errors import LimitError, ParseError
from log_timeline.core.exporters import to_csv, to_json, to_jsonl, to_text
from log_timeline.core.importers import MAX_TEXT_CHARS, read_csv, read_json, read_jsonl, read_text
from log_timeline.core.models import LogEntry, entry_weight
from log_timeline.files import FileSink, load_file
from log_timeline.core.stream import LineSource

ENTRIES = [LogEntry(float(index), "info", "a", f"m{index}", "0") for index in range(10)]  # text keeps no sequence
WEIGHT = entry_weight(ENTRIES[0])


def text(entries: list[LogEntry]) -> str:
    return to_text(entries, precision=6)


READERS = {
    "json": (read_json, to_json),
    "jsonl": (read_jsonl, to_jsonl),
    "csv": (read_csv, to_csv),
    "text": (read_text, text),
}


@pytest.mark.parametrize("fmt", sorted(READERS))
def test_the_newest_entries_are_kept_when_there_are_too_many(fmt):
    reader, writer = READERS[fmt]
    result = reader(writer(ENTRIES), max_entries=3, keep_newest=True)
    assert result.entries == ENTRIES[-3:]
    assert (result.dropped, result.dropped_reason) == (7, "more than 3 entries")
    assert result.chars == 3 * WEIGHT
    with pytest.raises(LimitError):
        reader(writer(ENTRIES), max_entries=3)  # without keep_newest the limit still fails the read


@pytest.mark.parametrize("fmt", sorted(READERS))
def test_the_newest_entries_are_kept_when_the_text_budget_is_exceeded(fmt):
    reader, writer = READERS[fmt]
    result = reader(writer(ENTRIES), max_chars=4 * WEIGHT + 1, keep_newest=True)
    assert result.entries == ENTRIES[-4:]
    assert (result.dropped, result.dropped_reason) == (6, f"more than {4 * WEIGHT + 1:,} characters of text")
    assert result.chars == 4 * WEIGHT
    with pytest.raises(LimitError, match="characters of text"):
        reader(writer(ENTRIES), max_chars=4 * WEIGHT + 1)


@pytest.mark.parametrize("fmt", sorted(READERS))
def test_within_the_limits_nothing_is_dropped(fmt):
    reader, writer = READERS[fmt]
    exact = reader(writer(ENTRIES), max_entries=len(ENTRIES), max_chars=len(ENTRIES) * WEIGHT, keep_newest=True)
    assert exact.entries == ENTRIES and exact.dropped == 0 and exact.dropped_reason is None
    assert exact.chars == len(ENTRIES) * WEIGHT
    assert reader(writer(ENTRIES), max_entries=len(ENTRIES)).entries == ENTRIES  # the boundary is allowed strictly too
    empty = reader(writer([]), max_entries=1, keep_newest=True) if fmt != "text" else read_text("", keep_newest=True)
    assert empty.entries == [] and empty.dropped == 0


def test_an_entry_larger_than_the_whole_budget_is_dropped_too():
    huge = LogEntry(5.0, "info", "a", "x" * 100)
    result = read_jsonl(to_jsonl([ENTRIES[0], huge]), max_chars=50, keep_newest=True)
    assert result.entries == [] and result.dropped == 2 and result.chars == 0
    assert result.dropped_reason == "more than 50 characters of text"


def test_dropping_works_with_skipped_and_incomplete_records():
    data = to_jsonl(ENTRIES[:3]) + "garbage\n" + to_jsonl(ENTRIES[3:]) + '{"timestamp": 9, "lev'
    result = read_jsonl(data, max_entries=2, lenient=True, allow_incomplete_tail=True, keep_newest=True)
    assert result.entries == ENTRIES[-2:] and result.dropped == 8 and result.skipped == 1 and result.incomplete_tail


def test_a_streamed_json_document_keeps_the_newest_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(importers, "MAX_INPUT_BYTES", 64)  # stream even this small file
    path = tmp_path / "big.json"
    path.write_text(to_json(ENTRIES), encoding="utf-8")
    result = load_file(path, max_entries=2, keep_newest=True)
    assert result.entries == ENTRIES[-2:] and result.dropped == 8 and result.format == "json"
    with pytest.raises(LimitError):
        load_file(path, max_entries=2)


def test_a_streamed_document_counts_only_the_containers_it_keeps(monkeypatch):
    # Every entry carries an extra array: 3 * 10 containers exceed 4 * 2 + 1024 only when all are counted.
    monkeypatch.setattr(importers, "MAX_INPUT_BYTES", 64)
    items = [dict(json.loads(to_jsonl([item])), extra=[[0]] * 60) for item in ENTRIES * 3]
    data = json.dumps({"entries": items})
    source = LineSource(io.BytesIO(data.encode("utf-8")), max_bytes=1 << 30, chunk_size=7)
    collector = importers._Collector(max_entries=2, max_chars=MAX_TEXT_CHARS, lenient=False, progress=None, keep_newest=True)
    importers._stream_json(source, collector)
    assert list(collector.entries) == ENTRIES[-2:] and collector.dropped == 28
    strict = importers._Collector(max_entries=2, max_chars=MAX_TEXT_CHARS, lenient=False, progress=None)
    with pytest.raises(LimitError):
        importers._stream_json(LineSource(io.BytesIO(data.encode("utf-8")), max_bytes=1 << 30), strict)


def test_a_csv_with_more_records_than_entries_allowed_is_read_to_the_end():
    result = read_csv(to_csv(ENTRIES * 30), max_entries=5, keep_newest=True)
    assert result.entries == ENTRIES[-5:] and result.dropped == 295


def test_a_huge_sink_file_opens_with_its_newest_entries(tmp_path):
    path = tmp_path / "timeline.jsonl"
    with FileSink(path, 1 << 20, 0, line_format="jsonl") as sink:
        for item in ENTRIES * 50:
            sink.write(item)
    result = load_file(path, max_entries=7, keep_newest=True)
    assert result.entries == (ENTRIES * 50)[-7:] and result.dropped == 493
    assert result.dropped_reason == "more than 7 entries"


def test_a_whole_json_document_with_more_containers_than_the_entry_limit_allows_keeps_the_newest():
    # 1,100 entry objects plus the array exceed 4 * 2 + 1024 containers: keep_newest must still read it.
    many = [LogEntry(float(index), "info", "a", f"m{index}", "0") for index in range(1100)]
    result = read_json(to_json(many), max_entries=2, keep_newest=True)
    assert result.entries == many[-2:] and result.dropped == 1098
    with pytest.raises(ParseError, match="more than 1032 arrays and objects"):
        read_json(to_json(many), max_entries=2)  # without keep_newest the container bound still applies
