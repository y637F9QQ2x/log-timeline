"""The rotating file sink and atomic text writes."""

from __future__ import annotations

import os
import sys
import threading

import pytest
from timeline_helpers import make_entry

from log_timeline import files as files_module
from log_timeline.core.errors import SinkError
from log_timeline.core.formatter import format_entry
from log_timeline.core.importers import from_jsonl
from log_timeline.core.models import LogEntry
from log_timeline.files import (
    MAX_MAX_SIZE,
    MAX_ROTATION_COUNT,
    MIN_MAX_SIZE,
    FileSink,
    write_text_atomic,
)


def record_size(sink: FileSink, entry: LogEntry) -> int:
    return len(sink.render(entry))


def read(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def test_text_records_are_formatted_entries_with_lf(tmp_path):
    path = tmp_path / "timeline.log"
    entry = LogEntry(1_234_567_890, "warn", "x", "first\nsecond", "1")
    with FileSink(path, 4096, 2) as sink:
        sink.write(entry)
        assert sink.written == 1 and sink.is_open
    assert not sink.is_open
    assert read(str(path)) == (format_entry(entry) + "\n").encode("utf-8")
    assert b"\r\n" not in read(str(path))


def test_jsonl_records_round_trip(tmp_path):
    path = tmp_path / "timeline.jsonl"
    entries = [make_entry(index, message=f"line\n{index} \xe9") for index in range(5)]
    with FileSink(path, 4096, 2, line_format="jsonl") as sink:
        for entry in entries:
            sink.write(entry)
    assert from_jsonl(read(str(path))) == entries


def test_text_records_use_the_utc_offset(tmp_path):
    path = tmp_path / "t.log"
    with FileSink(path, 4096, 0, utc_offset=lambda timestamp: 3600) as sink:
        sink.write(LogEntry(0, "info"))
    assert read(str(path)).startswith(b"1970-01-01T01:00:00.000+01:00 INFO")


def test_the_file_and_its_directories_are_created_lazily(tmp_path):
    path = tmp_path / "a" / "b" / "timeline.log"
    sink = FileSink(path, 4096, 1)
    assert not path.exists() and not sink.is_open
    sink.write(make_entry(0))
    assert path.exists()
    sink.close()
    sink.close()  # closing twice is harmless


def test_appends_to_an_existing_file_and_counts_its_size(tmp_path):
    path = tmp_path / "timeline.log"
    path.write_bytes(b"x" * 999 + b"\n")  # a complete existing file is appended to unchanged
    sink = FileSink(path, 1024, 1)
    entry = make_entry(0)
    sink.write(entry)  # 1000 + record > 1024: rotates first
    assert read(str(path)) == sink.render(entry)
    assert read(sink.backup_path(1)) == b"x" * 999 + b"\n"
    assert sink.repaired is None
    sink.close()


def test_rotation_creates_numbered_backups(tmp_path):
    path = tmp_path / "timeline.log"
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    size = record_size(sink, make_entry(0, message="0000"))
    assert {record_size(sink, make_entry(index, message=f"{index:04d}")) for index in range(500)} == {size}
    per_file = MIN_MAX_SIZE // size
    written = [make_entry(index, message=f"{index:04d}") for index in range(per_file * 5)]
    for item in written:
        sink.write(item)
    sink.close()
    assert sink.rotations == 4
    backups = [sink.backup_path(index) for index in (1, 2, 3)]
    assert sink.backup_paths() == backups
    assert all(os.path.getsize(name) <= MIN_MAX_SIZE for name in backups + [str(path)])
    assert not os.path.exists(f"{path}.4")
    # newest data in the file, then .1, .2, .3; the oldest chunk was discarded
    chunks = [read(name) for name in [*reversed(backups), str(path)]]
    expected = [b"".join(sink.render(item) for item in written[start : start + per_file]) for start in range(per_file, per_file * 5, per_file)]
    assert chunks == expected


def test_rotation_round_trips_through_jsonl(tmp_path):
    path = tmp_path / "timeline.jsonl"
    sink = FileSink(path, 2048, 50, line_format="jsonl")
    written = [make_entry(index, message="m" * (index % 40)) for index in range(200)]
    for entry in written:
        sink.write(entry)
    sink.close()
    files = [name for name in reversed(sink.backup_paths()) if os.path.exists(name)] + [str(path)]
    assert len(files) == sink.rotations + 1
    recovered = [entry for name in files for entry in from_jsonl(read(name))]
    assert recovered == written


def test_without_backups_the_file_is_truncated(tmp_path):
    path = tmp_path / "timeline.log"
    sink = FileSink(path, MIN_MAX_SIZE, 0)
    for index in range(200):
        sink.write(make_entry(index))
    sink.close()
    assert os.path.getsize(path) <= MIN_MAX_SIZE
    assert sink.rotations > 0
    assert sorted(os.listdir(tmp_path)) == ["timeline.log"]
    assert read(str(path)).endswith(sink.render(make_entry(199)))
    assert sink.backup_paths() == []


def test_a_record_larger_than_the_limit_gets_a_file_of_its_own(tmp_path):
    path = tmp_path / "timeline.log"
    sink = FileSink(path, MIN_MAX_SIZE, 2)
    small, big = make_entry(0), make_entry(1, message="x" * 5000)
    sink.write(small)
    sink.write(big)
    sink.write(small)
    sink.close()
    assert read(str(path)) == sink.render(small)
    assert read(sink.backup_path(1)) == sink.render(big)
    assert read(sink.backup_path(2)) == sink.render(small)


def test_writing_after_close_reopens_the_file(tmp_path):
    path = tmp_path / "timeline.log"
    sink = FileSink(path, 4096, 1)
    sink.write(make_entry(0))
    sink.close()
    sink.write(make_entry(1))
    sink.flush()
    sink.close()
    sink.flush()  # nothing open: a no-op
    assert read(str(path)) == sink.render(make_entry(0)) + sink.render(make_entry(1))


def test_properties(tmp_path):
    sink = FileSink(str(tmp_path / "x.log"), 2048, 4, line_format="jsonl")
    assert sink.path == os.path.abspath(str(tmp_path / "x.log"))
    assert (sink.max_size, sink.rotation_count, sink.line_format) == (2048, 4, "jsonl")
    assert (sink.written, sink.rotations) == (0, 0)
    assert FileSink("relative.log", 2048, 0).path == os.path.abspath("relative.log")


@pytest.mark.parametrize(
    "kwargs, error",
    [
        ({"path": ""}, ValueError),
        ({"path": "a\x00b"}, ValueError),
        ({"path": b"x.log"}, TypeError),
        ({"path": 3}, TypeError),
        ({"max_size": MIN_MAX_SIZE - 1}, ValueError),
        ({"max_size": MAX_MAX_SIZE + 1}, ValueError),
        ({"max_size": 4096.0}, TypeError),
        ({"max_size": True}, TypeError),
        ({"rotation_count": -1}, ValueError),
        ({"rotation_count": MAX_ROTATION_COUNT + 1}, ValueError),
        ({"rotation_count": "1"}, TypeError),
        ({"line_format": "csv"}, ValueError),
    ],
)
def test_arguments_are_validated(tmp_path, kwargs, error):
    arguments = {"path": str(tmp_path / "x.log"), "max_size": 4096, "rotation_count": 1, **kwargs}
    line_format = arguments.pop("line_format", "text")
    with pytest.raises(error):
        FileSink(arguments["path"], arguments["max_size"], arguments["rotation_count"], line_format=line_format)


def test_backup_index_is_validated(tmp_path):
    sink = FileSink(tmp_path / "x.log", 4096, 1)
    with pytest.raises(ValueError):
        sink.backup_path(0)
    with pytest.raises(TypeError):
        sink.write("entry")  # type: ignore[arg-type]


def test_a_directory_in_place_of_the_file_is_a_sink_error(tmp_path):
    (tmp_path / "taken").mkdir()
    sink = FileSink(tmp_path / "taken", 4096, 1)
    with pytest.raises(SinkError, match="cannot write"):
        sink.write(make_entry(0))
    assert not sink.is_open and sink.written == 0


def test_a_failed_rotation_is_a_sink_error_and_the_sink_can_retry(tmp_path):
    path = tmp_path / "timeline.log"
    sink = FileSink(path, MIN_MAX_SIZE, 1)
    entry = make_entry(0, message="y" * 600)
    sink.write(entry)
    (tmp_path / "timeline.log.1").mkdir()  # the backup name is taken by a directory
    with pytest.raises(SinkError) as caught:
        sink.write(entry)
    assert isinstance(caught.value.__cause__, OSError)
    assert not sink.is_open
    assert read(str(path)) == sink.render(entry)  # nothing was lost
    os.rmdir(tmp_path / "timeline.log.1")
    sink.write(entry)  # retries: rotates and writes
    sink.close()
    assert read(sink.backup_path(1)) == sink.render(entry) and sink.written == 2


def test_errors_while_flushing_and_closing(tmp_path, monkeypatch):
    sink = FileSink(tmp_path / "x.log", 4096, 1)
    sink.write(make_entry(0))
    sink.close()

    class Broken:
        def flush(self) -> None:
            raise OSError("disk full")

        def close(self) -> None:
            raise OSError("cannot close")

    sink._file = Broken()  # type: ignore[assignment]
    with pytest.raises(SinkError, match="cannot flush"):
        sink.flush()
    assert not sink.is_open
    sink._file = Broken()  # type: ignore[assignment]
    with pytest.raises(SinkError, match="cannot close"):
        sink.close()
    assert not sink.is_open


def test_write_failures_close_the_file_quietly(tmp_path):
    sink = FileSink(tmp_path / "x.log", 4096, 1)

    class Broken:
        def write(self, data: bytes) -> int:
            raise OSError("disk full")

        def close(self) -> None:
            raise OSError("also broken")

    sink._file = Broken()  # type: ignore[assignment]
    with pytest.raises(SinkError, match="disk full"):
        sink.write(make_entry(0))
    assert not sink.is_open


def test_a_file_that_cannot_be_positioned_is_closed_again(tmp_path, monkeypatch):
    closed = []

    class Unseekable:
        def seek(self, offset: int, whence: int) -> int:
            raise OSError("cannot seek")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(files_module, "open", lambda path, mode: Unseekable(), raising=False)
    sink = FileSink(tmp_path / "x.log", 4096, 1)
    with pytest.raises(SinkError, match="cannot seek"):
        sink.write(make_entry(0))
    assert closed == [True] and not sink.is_open


def test_concurrent_writers_never_interleave_records(tmp_path):
    path = tmp_path / "timeline.jsonl"
    sink = FileSink(path, 8192, 100, line_format="jsonl")

    def produce(thread: int) -> None:
        for index in range(150):
            sink.write(LogEntry(float(index), "info", session=str(thread), message="z" * (index % 50)))

    threads = [threading.Thread(target=produce, args=(number,)) for number in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    sink.close()
    files = [name for name in sink.backup_paths() if os.path.exists(name)] + [str(path)]
    entries = [entry for name in files for entry in from_jsonl(read(name))]
    assert len(entries) == sink.written == 900
    assert all(os.path.getsize(name) <= 8192 for name in files)


def test_write_text_atomic(tmp_path):
    path = tmp_path / "export.txt"
    assert write_text_atomic(path, "h\xe9llo\n") == len("h\xe9llo\n".encode("utf-8"))
    assert read(str(path)) == "h\xe9llo\n".encode("utf-8")
    write_text_atomic(str(path), "replaced")
    assert read(str(path)) == b"replaced"
    assert sorted(os.listdir(tmp_path)) == ["export.txt"]  # no temporary file is left behind


def test_write_text_atomic_failures(tmp_path):
    with pytest.raises(SinkError, match="cannot write"):
        write_text_atomic(tmp_path / "missing" / "export.txt", "x")
    (tmp_path / "dir").mkdir()
    with pytest.raises(SinkError):
        write_text_atomic(tmp_path / "dir", "x")
    assert sorted(os.listdir(tmp_path)) == ["dir"]
    with pytest.raises(TypeError):
        write_text_atomic(tmp_path / "x.txt", b"bytes")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        write_text_atomic("", "x")


REAL_URANDOM = os.urandom


class Names:
    """Replaces ``os.urandom`` so the temporary file names are known in advance."""

    def __init__(self, *values: bytes) -> None:
        self.values = list(values)

    def __call__(self, count: int) -> bytes:
        if count != 8:
            return REAL_URANDOM(count)  # not a name: something else asked for random bytes
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]

    @staticmethod
    def temporary(target: object, value: bytes) -> str:
        return f"{os.path.abspath(os.fspath(target))}.{value.hex()}.tmp"  # type: ignore[call-overload]


TAKEN = b"\x00" * 8
FREE = b"\x01" * 8


def test_an_export_never_writes_through_a_name_that_is_taken(tmp_path, monkeypatch):
    target = tmp_path / "export.txt"
    target.write_bytes(b"old")
    planted = Names.temporary(target, TAKEN)
    with open(planted, "wb") as handle:
        handle.write(b"someone else's file")
    monkeypatch.setattr(files_module.os, "urandom", Names(TAKEN, FREE))
    assert write_text_atomic(target, "new") == 3  # after a retry under another name
    assert read(str(target)) == b"new" and read(planted) == b"someone else's file"  # left alone, not removed
    assert sorted(os.listdir(tmp_path)) == sorted(["export.txt", os.path.basename(planted)])  # nothing else left


def test_an_export_fails_when_every_name_is_taken(tmp_path, monkeypatch):
    target = tmp_path / "export.txt"
    target.write_bytes(b"old")
    planted = Names.temporary(target, TAKEN)
    with open(planted, "wb") as handle:
        handle.write(b"someone else's file")
    monkeypatch.setattr(files_module.os, "urandom", Names(TAKEN))
    with pytest.raises(SinkError, match="cannot write"):
        write_text_atomic(target, "new")
    assert read(str(target)) == b"old" and read(planted) == b"someone else's file"


@pytest.mark.skipif(sys.platform == "win32", reason="creating symbolic links needs a privilege on Windows")
def test_an_export_never_follows_a_planted_symbolic_link(tmp_path, monkeypatch):
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"precious")
    target = tmp_path / "export.txt"
    planted = Names.temporary(target, TAKEN)
    os.symlink(str(victim), planted)
    monkeypatch.setattr(files_module.os, "urandom", Names(TAKEN, FREE))
    write_text_atomic(target, "new")
    assert read(str(victim)) == b"precious" and read(str(target)) == b"new"
    assert os.path.islink(planted) and not os.path.islink(target)  # the link is neither used nor removed
    monkeypatch.setattr(files_module.os, "urandom", Names(TAKEN))
    with pytest.raises(SinkError):
        write_text_atomic(target, "newer")
    assert read(str(victim)) == b"precious" and read(str(target)) == b"new"


def test_write_text_atomic_tolerates_file_systems_without_fsync(tmp_path, monkeypatch):
    def no_sync(descriptor: int) -> None:
        raise OSError("not supported")

    monkeypatch.setattr(os, "fsync", no_sync)
    write_text_atomic(tmp_path / "x.txt", "data")
    assert read(str(tmp_path / "x.txt")) == b"data"
