"""The sink repairs a torn last record, locks its file and writes exports piece by piece."""

from __future__ import annotations

import os

import pytest
from timeline_helpers import make_entry

from log_timeline import files as files_module
from log_timeline.core.errors import Cancelled, SinkError
from log_timeline.core.importers import from_jsonl, from_text
from log_timeline.core.models import LogEntry
from log_timeline.files import MAX_TAIL_SCAN, FileSink, load_file, write_chunks_atomic


def read(path: object) -> bytes:
    with open(path, "rb") as handle:  # type: ignore[call-overload]
        return handle.read()


# ------------------------------------------------------------- torn records


def test_a_torn_json_line_is_cut_away_before_appending(tmp_path):
    path = tmp_path / "timeline.jsonl"
    path.write_bytes(b'{"timestamp":1,"level":"INFO","message":"ok"}\n{"timestamp":2,"lev')
    sink = FileSink(path, 4096, 1, line_format="jsonl")
    sink.write(LogEntry(3.0, "info", message="new"))
    sink.close()
    assert [entry.message for entry in from_jsonl(read(path))] == ["ok", "new"]
    assert sink.repaired == f"removed an incomplete last record (19 bytes) from {path}"


def test_a_file_that_is_one_torn_json_line_is_emptied(tmp_path):
    path = tmp_path / "timeline.jsonl"
    path.write_bytes(b'{"timestamp":2,"lev')
    with FileSink(path, 4096, 1, line_format="jsonl") as sink:
        sink.write(LogEntry(3.0, "info", message="new"))
    assert [entry.message for entry in from_jsonl(read(path))] == ["new"]


def test_a_complete_json_line_without_its_line_break_is_kept(tmp_path):
    path = tmp_path / "timeline.jsonl"
    path.write_bytes(b'{"timestamp":1,"level":"INFO","message":"kept"}')
    with FileSink(path, 4096, 1, line_format="jsonl") as sink:
        sink.write(LogEntry(3.0, "info", message="new"))
        assert sink.repaired == f"completed an unterminated last line of {path}"
    assert [entry.message for entry in from_jsonl(read(path))] == ["kept", "new"]


COMPLETE = b"1970-01-01T00:00:00.000Z INFO    #0 [a] complete\n"


@pytest.mark.parametrize(
    "torn",
    [
        b"1970-01-01T00:00:01.000Z INFO    #0 [a] tor",  # inside the message
        b"2023-11-14T22:13:20.000000Z ERR",  # inside the start line, before the level is complete
        b"2023-11-14T22:13:20.000000+01:00 ERROR   #0 [",  # local time, inside the logger
        b"2",  # the first byte of a record
        b"1970-01-01T00:00:01.000Z INFO    #0 [a] multi\n    line two\n    | Trac",  # inside a stack trace line
        b"1970-01-01T00:00:01.000Z INFO    #0 [a] multi\n  ",  # inside the indentation of a continuation line
    ],
)
def test_a_torn_text_record_is_cut_away_with_all_its_lines(tmp_path, torn):
    path = tmp_path / "timeline.log"
    path.write_bytes(COMPLETE + torn)
    with FileSink(path, 4096, 1) as sink:
        sink.write(LogEntry(3.0, "info", "a", "new"))
        assert sink.repaired == f"removed an incomplete last record ({len(torn)} bytes) from {path}"
    assert read(path) == COMPLETE + sink.render(LogEntry(3.0, "info", "a", "new"))
    assert [entry.message for entry in load_file(path).entries] == ["complete", "new"]  # strict read: no skip prompt


@pytest.mark.parametrize(
    "shortened",
    [
        b"1970-01-01T00:00:01.000Z INFO    #0 [a] multi\n",  # cut after the first line of "multi\nline two"
        b"1970-01-01T00:00:01.000Z INFO    #0 [a] multi\n    line two\n",  # cut before the stack trace
        b"1970-01-01T00:00:01.000Z INFO    #0 [a] multi\n    | Trace one\n",  # cut inside the stack trace
    ],
)
def test_a_text_record_cut_at_a_line_boundary_is_kept_as_a_shorter_record(tmp_path, shortened):
    # The text format has no end-of-record marker: a record that ends with a line
    # break is complete as far as the file shows, so nothing may be cut from it.
    path = tmp_path / "timeline.log"
    path.write_bytes(COMPLETE + shortened)
    with FileSink(path, 4096, 1) as sink:
        sink.write(LogEntry(3.0, "info", "a", "new"))
        assert sink.repaired is None
    assert read(path) == COMPLETE + shortened + sink.render(LogEntry(3.0, "info", "a", "new"))
    entries = load_file(path).entries  # strict read: the shortened record is a valid one
    assert [entry.message for entry in entries][::2] == ["complete", "new"]
    assert entries[1].message.startswith("multi") and len(entries) == 3


def test_a_json_line_cut_at_its_line_break_is_a_complete_record(tmp_path):
    path = tmp_path / "timeline.jsonl"
    path.write_bytes(b'{"timestamp":1,"level":"INFO","message":"one\\ntwo"}\n')
    with FileSink(path, 4096, 1, line_format="jsonl") as sink:
        sink.write(LogEntry(3.0, "info", message="new"))
        assert sink.repaired is None
    assert [entry.message for entry in from_jsonl(read(path))] == ["one\ntwo", "new"]


def test_a_file_that_is_one_torn_text_record_is_emptied(tmp_path):
    path = tmp_path / "timeline.log"
    path.write_bytes(b"1970-01-01T00:00:01.000Z INFO    #0 [a] first line\n    second li")
    with FileSink(path, 4096, 1) as sink:
        sink.write(LogEntry(3.0, "info", "a", "new"))
    assert [entry.message for entry in from_text(read(path))] == ["new"]


@pytest.mark.parametrize(
    "content",
    [
        COMPLETE + b"not a record",  # an unterminated line the sink did not write
        b"    an indented line\n    torn continuation",  # continuation lines without any record start
        COMPLETE + b"plain text\n    torn continuation",  # the line before is neither a record start nor indented
    ],
)
def test_text_that_does_not_look_like_a_torn_record_is_only_completed(tmp_path, content):
    path = tmp_path / "timeline.log"
    path.write_bytes(content)
    with FileSink(path, 4096, 1) as sink:
        sink.write(LogEntry(3.0, "info", "a", "new"))
        assert sink.repaired == f"completed an unterminated last line of {path}"
    assert read(path).startswith(content + b"\n")


def test_a_torn_text_record_whose_start_is_beyond_the_scanned_tail_is_only_completed(tmp_path, monkeypatch):
    monkeypatch.setattr(files_module, "MAX_TAIL_SCAN", 32)
    path = tmp_path / "timeline.log"
    torn = b"1970-01-01T00:00:01.000Z INFO    #0 [a] start\n" + b"    continuation\n" * 4 + b"    tor"
    path.write_bytes(COMPLETE + torn)
    with FileSink(path, 4096, 1) as sink:
        sink.write(LogEntry(3.0, "info", "a", "new"))
        assert sink.repaired == f"completed an unterminated last line of {path}"
    path.write_bytes(COMPLETE + b"x" * 40 + b"1970-01-01T00:00:01.000Z INFO")  # the last line starts before the tail
    with FileSink(path, 4096, 1) as sink:
        sink.write(LogEntry(3.0, "info", "a", "new"))
        assert sink.repaired == f"completed an unterminated last line of {path}"


def test_a_huge_torn_tail_without_any_line_break_is_completed(tmp_path, monkeypatch):
    monkeypatch.setattr(files_module, "MAX_TAIL_SCAN", 16)
    path = tmp_path / "timeline.jsonl"
    path.write_bytes(b"x" * 64)  # no line break within the scanned tail: keep it, end the line
    with FileSink(path, 4096, 1, line_format="jsonl") as sink:
        sink.write(LogEntry(3.0, "info", message="new"))
    assert read(path).startswith(b"x" * 64 + b"\n")
    assert MAX_TAIL_SCAN == 4 * 1024 * 1024


def test_reopening_a_healthy_file_changes_nothing(tmp_path):
    path = tmp_path / "timeline.jsonl"
    with FileSink(path, 4096, 1, line_format="jsonl") as sink:
        sink.write(make_entry(0))
    before = read(path)
    with FileSink(path, 4096, 1, line_format="jsonl") as again:
        again.write(make_entry(1))
        assert again.repaired is None
    assert read(path).startswith(before)


# ------------------------------------------------------------------ locking


def test_a_second_sink_on_the_same_file_falls_back_to_its_own_file(tmp_path):
    path = tmp_path / "timeline.log"
    first = FileSink(path, 4096, 1, lock=True)
    second = FileSink(path, 4096, 1, lock=True)
    first.write(make_entry(0))
    second.write(make_entry(1))
    assert first.path == str(path) and first.fallback_reason is None
    expected = str(tmp_path / f"timeline.{os.getpid()}.log")
    assert second.path == expected and second.requested_path == str(path)
    assert second.fallback_reason == "another process is writing timeline.log"
    assert read(path) == first.render(make_entry(0)) and read(expected) == second.render(make_entry(1))
    first.close()
    second.close()
    third = FileSink(path, 4096, 1, lock=True)
    third.write(make_entry(2))  # the lock is free again
    assert third.path == str(path) and third.fallback_reason is None
    third.close()


def test_when_both_files_are_locked_the_write_fails(tmp_path):
    path = tmp_path / "timeline.log"
    holders = [FileSink(path, 4096, 1, lock=True) for _ in range(2)]
    for holder in holders:
        holder.write(make_entry(0))
    third = FileSink(path, 4096, 1, lock=True)
    with pytest.raises(SinkError, match="locked by other processes"):
        third.write(make_entry(1))
    for holder in holders:
        holder.close()


def test_the_lock_is_released_when_a_write_fails(tmp_path):
    (tmp_path / "taken").mkdir()
    blocked = FileSink(tmp_path / "taken", 4096, 1, lock=True)
    with pytest.raises(SinkError):
        blocked.write(make_entry(0))
    assert not blocked.is_open and blocked._lock_file is None  # type: ignore[attr-defined]


def test_rotation_keeps_the_lock(tmp_path):
    path = tmp_path / "timeline.log"
    sink = FileSink(path, 1024, 2, lock=True)
    for index in range(40):
        sink.write(make_entry(index, message="m" * 60))
    assert sink.rotations > 0 and os.path.exists(f"{path}.lock")
    other = FileSink(path, 1024, 2, lock=True)
    other.write(make_entry(99))
    assert other.fallback_reason is not None
    other.close()
    sink.close()


def test_lock_helpers_tolerate_os_errors(tmp_path, monkeypatch):
    handle = files_module._try_lock(str(tmp_path / "x.lock"))
    assert handle is not None

    class Unclosable:
        def __init__(self, real: object) -> None:
            self.real = real

        def fileno(self) -> int:
            return self.real.fileno()  # type: ignore[attr-defined]

        def seek(self, offset: int) -> int:
            return self.real.seek(offset)  # type: ignore[attr-defined]

        def close(self) -> None:
            self.real.close()  # type: ignore[attr-defined]
            raise OSError("cannot close")

    files_module._unlock(Unclosable(handle))  # type: ignore[arg-type]

    class Broken:
        def fileno(self) -> int:
            raise OSError("gone")

        def seek(self, offset: int) -> int:
            raise OSError("gone")

        def close(self) -> None:
            pass

    files_module._unlock(Broken())  # type: ignore[arg-type]


def test_render_options(tmp_path):
    entry = LogEntry(0, "error", "x", "boom", "0", thread=5, stack_trace="Trace")
    plain = FileSink(tmp_path / "a.log", 4096, 1)
    assert plain.render(entry) == b"1970-01-01T00:00:00.000Z ERROR   #0 [x] boom\n    | Trace\n"
    detailed = FileSink(tmp_path / "b.log", 4096, 1, precision=6, show_thread=True, show_trace=False)
    assert detailed.render(entry) == b"1970-01-01T00:00:00.000000Z ERROR   #0 T5 [x] boom\n"
    with pytest.raises(ValueError):
        FileSink(tmp_path / "c.log", 4096, 1, precision=4)


def test_a_text_log_file_opens_again(tmp_path):
    path = tmp_path / "timeline.log"
    entries = [LogEntry(1.5, "info", "a", "one\ntwo", "0", thread=1), LogEntry(2.0, "error", "b", "x", "3", stack_trace="T")]
    with FileSink(path, 4096, 1, show_thread=True) as sink:
        for entry in entries:
            sink.write(entry)
    assert load_file(path).entries == entries


# ------------------------------------------------------------ chunked writes


def test_write_chunks_atomic(tmp_path):
    path = tmp_path / "export.txt"
    assert write_chunks_atomic(path, iter(["a", "\xe9", ""])) == 3
    assert read(path) == "a\xe9".encode("utf-8")


def test_a_cancelled_or_failing_producer_leaves_nothing_behind(tmp_path):
    path = tmp_path / "export.txt"
    path.write_bytes(b"old")

    def cancelled():
        yield "partial"
        raise Cancelled("exporting")

    with pytest.raises(Cancelled):
        write_chunks_atomic(path, cancelled())
    assert read(path) == b"old" and sorted(os.listdir(tmp_path)) == ["export.txt"]
    with pytest.raises(TypeError):
        write_chunks_atomic(path, [b"bytes"])  # type: ignore[list-item]
    assert read(path) == b"old" and sorted(os.listdir(tmp_path)) == ["export.txt"]

    def interrupted():
        yield "x"
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        write_chunks_atomic(path, interrupted())
    assert sorted(os.listdir(tmp_path)) == ["export.txt"]


def test_write_chunks_atomic_tolerates_a_missing_temporary_file(tmp_path, monkeypatch):
    removed = []
    monkeypatch.setattr(files_module.os, "remove", lambda name: removed.append(name) or (_ for _ in ()).throw(OSError("gone")))
    with pytest.raises(SinkError):
        write_chunks_atomic(tmp_path / "missing" / "x.txt", ["x"])
    assert removed == []  # no temporary file was created, so nothing is removed
    real_replace = os.replace

    def failing_replace(source: str, target: str) -> None:
        raise OSError(5, "I/O error", source)

    monkeypatch.setattr(files_module.os, "replace", failing_replace)
    with pytest.raises(SinkError, match="I/O error"):
        write_chunks_atomic(tmp_path / "x.txt", ["x"])
    monkeypatch.setattr(files_module.os, "replace", real_replace)
    (created,) = removed  # the temporary file this call created, and only that one
    assert created.startswith(str(tmp_path / "x.txt") + ".") and created.endswith(".tmp")
    assert os.path.exists(created)  # the (patched) removal failed: the error is ignored, not raised
