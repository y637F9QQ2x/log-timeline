"""Rotation that another program blocks, batched writes and the recovery of an interrupted rotation."""

from __future__ import annotations

import os
import sys

import pytest
from timeline_helpers import make_entry

from log_timeline.core import sink as sink_module
from log_timeline.core.errors import SinkError
from log_timeline.core.importers import load_file
from log_timeline.core.models import LogEntry
from log_timeline.core.sink import MIN_MAX_SIZE, FileSink

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to rename an open file")


def read(path: object) -> bytes:
    with open(path, "rb") as handle:  # type: ignore[call-overload]
        return handle.read()


def entry(index: int) -> LogEntry:
    return LogEntry(float(index), "info", "a", f"m{index:04d} " + "x" * 100)


def numbers(sink: FileSink) -> list[int]:
    """The entry numbers in every file of ``sink``, oldest file first."""
    found = []
    for name in [*reversed(sink.backup_paths()), sink.path]:
        if os.path.exists(name):
            found.extend(int(item.message[1:5]) for item in load_file(name).entries)
    return found


def sharing_violation(name: str) -> PermissionError:
    """What Windows raises when another program has ``name`` open (on every platform)."""
    exc = PermissionError(13, "The process cannot access the file because it is being used by another process", name)
    exc.winerror = 32  # type: ignore[attr-defined]
    return exc


class Blocker:
    """Makes ``os.replace`` fail like Windows while a file is held open by another program."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *held: str) -> None:
        self.held = set(held)
        self.real = os.replace
        monkeypatch.setattr(sink_module.os, "replace", self.replace)

    def replace(self, source: str, target: str) -> None:
        for name in (source, target):
            if os.fspath(name) in self.held:
                raise sharing_violation(os.fspath(name))
        self.real(source, target)


# ------------------------------------------------------- postponed rotation


def test_a_held_log_file_postpones_the_rotation_instead_of_stopping_the_sink(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    for index in range(9):
        sink.write(entry(index))  # one rotation so far
    assert sink.rotations == 1 and sink.rotation_postponed is None
    backups = {name: read(name) for name in sink.backup_paths() if os.path.exists(name)}
    blocker = Blocker(monkeypatch, path)
    index = 9
    while sink.rotation_postponed is None and index < 20:
        sink.write(entry(index))  # raised SinkError and stopped the sink before
        index += 1
    sink.write(entry(index))  # written to the current file
    assert sink.rotations == 1 and sink.is_open and sink.written == index + 1
    assert sink.rotation_postponed == (
        "rotation postponed because rot.log is in use "
        "(The process cannot access the file because it is being used by another process); retrying"
    )
    assert {name: read(name) for name in sink.backup_paths() if os.path.exists(name)} == backups  # nothing moved
    assert sorted(os.listdir(tmp_path)) == ["rot.log", "rot.log.1"]  # no .rotating, .1 is not missing
    assert os.path.getsize(path) > MIN_MAX_SIZE
    blocker.held.clear()  # the other program closed the file
    for later in range(index + 1, 40):
        sink.write(entry(later))
    assert sink.rotation_postponed is None and sink.rotations > 1
    sink.close()
    assert numbers(sink)[-1] == 39 and numbers(sink) == sorted(set(numbers(sink)))


def test_a_postponed_rotation_is_retried_after_more_data_not_on_every_write(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, 32 * MIN_MAX_SIZE, 2)  # retried every 2 KiB
    record = len(sink.render(entry(0)))
    attempts = []
    blocker = Blocker(monkeypatch, path)
    original = blocker.replace

    def counting(source: str, target: str) -> None:
        if os.fspath(source) == path:
            attempts.append(os.path.getsize(path))
        original(source, target)

    monkeypatch.setattr(sink_module.os, "replace", counting)
    index = 0
    while len(attempts) < 4:
        sink.write(entry(index))
        index += 1
    assert attempts[0] + record > sink.max_size  # the first attempt when it was due
    assert [later - earlier for earlier, later in zip(attempts, attempts[1:])] == [2048 + record - (2048 % record)] * 3
    assert sink.rotations == 0 and sink.is_open
    sink.close()


def test_a_file_held_for_too_long_is_copied_and_truncated(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 2)
    Blocker(monkeypatch, path)
    for index in range(40):
        sink.write(entry(index))
        assert os.path.getsize(path) <= 2 * MIN_MAX_SIZE + len(sink.render(entry(index)))  # bounded
    assert sink.rotations > 0
    sink.close()
    assert numbers(sink) == sorted(numbers(sink)) and numbers(sink)[-1] == 39
    assert os.path.exists(sink.backup_path(1)) and os.path.exists(sink.backup_path(2))


def test_a_held_backup_postpones_the_rotation_and_moves_nothing(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    index = 0
    while sink.rotations < 3:
        sink.write(entry(index))
        index += 1
    snapshot = {name: read(tmp_path / name) for name in os.listdir(tmp_path)}
    blocker = Blocker(monkeypatch, sink.backup_path(1))
    while sink.rotation_postponed is None:
        sink.write(entry(index))
        index += 1
    assert "rot.log.1 is in use" in sink.rotation_postponed
    for name, content in snapshot.items():
        if name != "rot.log":
            assert read(tmp_path / name) == content  # every backup is where it was
    assert not os.path.exists(path + ".rotating")
    blocker.held.clear()
    for _ in range(20):
        sink.write(entry(index))
        index += 1
    sink.close()
    assert sink.rotation_postponed is None and numbers(sink) == sorted(numbers(sink))


def test_a_copy_that_meets_a_held_backup_is_postponed_too(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 2)
    index = 0
    while sink.rotations < 2:
        sink.write(entry(index))
        index += 1
    Blocker(monkeypatch, path, sink.backup_path(1))
    for _ in range(30):
        sink.write(entry(index))
        index += 1
    assert sink.is_open and sink.rotation_postponed is not None  # still writing, never stopped
    sink.close()


def test_a_copy_that_fails_for_another_reason_is_a_sink_error(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 1)
    Blocker(monkeypatch, path)

    def broken_copy(source: str, target: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(sink_module.shutil, "copyfile", broken_copy)
    with pytest.raises(SinkError, match="No space left"):
        for index in range(40):
            sink.write(entry(index))
    assert not sink.is_open


def test_other_rename_errors_still_stop_the_sink(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 2)
    for index in range(9):
        sink.write(entry(index))
    real = os.replace

    def refuse(source: str, target: str) -> None:
        if os.fspath(source) == path:
            raise PermissionError(13, "Permission denied", path)  # not a sharing violation
        real(source, target)

    monkeypatch.setattr(sink_module.os, "replace", refuse)
    with pytest.raises(SinkError, match="Permission denied"):
        for index in range(9, 20):
            sink.write(entry(index))
    monkeypatch.setattr(sink_module.os, "replace", real)
    shifted = []

    def refuse_shift(source: str, target: str) -> None:
        if os.fspath(target) == sink.backup_path(2):
            shifted.append(source)
            raise OSError(5, "I/O error", source)
        real(source, target)

    monkeypatch.setattr(sink_module.os, "replace", refuse_shift)
    with pytest.raises(SinkError, match="I/O error"):
        for index in range(20, 40):
            sink.write(entry(index))
    assert shifted and os.path.exists(path) and not os.path.exists(path + ".rotating")  # put back


def test_missing_backups_are_filled_before_the_oldest_is_dropped(tmp_path):
    path = tmp_path / "rot.log"
    (tmp_path / "rot.log.2").write_bytes(b"two\n")
    (tmp_path / "rot.log.3").write_bytes(b"three\n")
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    while sink.rotations == 0:
        sink.write(entry(0))
    sink.close()
    assert read(tmp_path / "rot.log.2") == b"two\n" and read(tmp_path / "rot.log.3") == b"three\n"
    assert os.path.exists(tmp_path / "rot.log.1")
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    while sink.rotations == 0:
        sink.write(entry(1))
    sink.close()
    assert read(tmp_path / "rot.log.3") == b"two\n"  # the oldest ("three") is dropped only now


def test_an_interrupted_rotation_is_finished_when_the_file_is_opened(tmp_path):
    path = tmp_path / "rot.log"
    (tmp_path / "rot.log.1").write_bytes(b"older\n")
    (tmp_path / "rot.log.rotating").write_bytes(b"newer\n")  # a crash after the first rename
    with FileSink(path, MIN_MAX_SIZE, 2) as sink:
        sink.write(make_entry(0))
    assert read(tmp_path / "rot.log.1") == b"newer\n" and read(tmp_path / "rot.log.2") == b"older\n"
    assert not os.path.exists(tmp_path / "rot.log.rotating")


def test_an_interrupted_rotation_that_cannot_be_finished_is_left_alone(tmp_path, monkeypatch):
    path = tmp_path / "rot.log"
    (tmp_path / "rot.log.rotating").write_bytes(b"newer\n")
    Blocker(monkeypatch, str(tmp_path / "rot.log.rotating"))
    with FileSink(path, MIN_MAX_SIZE, 2) as sink:
        sink.write(make_entry(0))  # the sink still works
    assert read(tmp_path / "rot.log.rotating") == b"newer\n"
    without = tmp_path / "solo.log"
    (tmp_path / "solo.log.rotating").write_bytes(b"x\n")
    with FileSink(without, MIN_MAX_SIZE, 0) as sink:
        sink.write(make_entry(0))  # without backups there is nothing to finish
    assert os.path.exists(tmp_path / "solo.log.rotating")


@windows_only
def test_a_reader_holding_the_log_file_no_longer_stops_it_on_windows(tmp_path):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    for index in range(10):
        sink.write(entry(index))
    with open(path, "rb"):  # a reader: Python does not share the file for deletion
        for index in range(10, 17):
            sink.write(entry(index))  # raised SinkError before
        assert sink.is_open and sink.rotation_postponed is not None
        assert sorted(os.listdir(tmp_path)) == ["rot.log", "rot.log.1"]  # .1 is not missing
    for index in range(17, 40):
        sink.write(entry(index))
    assert sink.rotation_postponed is None
    sink.close()
    assert numbers(sink) == sorted(numbers(sink)) and numbers(sink)[-1] == 39


@windows_only
def test_a_reader_holding_a_file_without_backups_does_not_stop_the_truncation(tmp_path):
    path = str(tmp_path / "solo.log")
    sink = FileSink(path, MIN_MAX_SIZE, 0)
    with open(path, "a+b"), open(path, "rb"):
        for index in range(30):
            sink.write(entry(index))
    assert sink.rotations > 0 and os.path.getsize(path) <= MIN_MAX_SIZE
    sink.close()


# ------------------------------------------------------------- batched writes


def test_write_many_writes_a_batch_in_order_across_rotations(tmp_path):
    sink = FileSink(tmp_path / "batch.log", MIN_MAX_SIZE, 5)
    assert sink.write_many([]) == 0 and not sink.is_open
    assert sink.write_many(entry(index) for index in range(30)) == 30
    assert sink.written == 30 and sink.rotations >= 2
    sink.close()
    assert numbers(sink) == list(range(30))
    for name in sink.backup_paths():
        if os.path.exists(name):
            assert os.path.getsize(name) <= MIN_MAX_SIZE


def test_write_many_writes_nothing_when_an_entry_cannot_be_rendered(tmp_path):
    sink = FileSink(tmp_path / "batch.jsonl", MIN_MAX_SIZE, 1, line_format="jsonl")
    with pytest.raises(TypeError):
        sink.write_many([entry(0), "not an entry"])  # type: ignore[list-item]
    assert sink.written == 0 and not os.path.exists(tmp_path / "batch.jsonl")


def test_a_backup_deleted_during_the_rotation_is_a_gap_more(tmp_path, monkeypatch):
    path = tmp_path / "rot.log"
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    index = 0
    while sink.rotations < 2:
        sink.write(entry(index))
        index += 1
    real = os.replace

    def vanished(source: str, target: str) -> None:
        if os.fspath(source) == sink.backup_path(1):
            os.remove(source)  # another program deletes it right now
        real(source, target)

    monkeypatch.setattr(sink_module.os, "replace", vanished)
    while sink.rotations < 3:
        sink.write(entry(index))
        index += 1
    assert sink.is_open and os.path.exists(sink.backup_path(1)) and sink.rotation_postponed is None
    sink.close()


def test_a_rotation_whose_undo_fails_still_reports_the_first_error(tmp_path, monkeypatch):
    path = tmp_path / "rot.log"
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    index = 0
    while sink.rotations < 3:
        sink.write(entry(index))
        index += 1
    real = os.replace
    calls = []

    def failing(source: str, target: str) -> None:
        calls.append((os.fspath(source), os.fspath(target)))
        if os.fspath(source) == sink.backup_path(1):
            raise sharing_violation(os.fspath(source))
        if os.fspath(target) == sink.backup_path(2) and len(calls) > 3:
            raise OSError(5, "undo failed")  # undoing the shift of .2 fails too
        real(source, target)

    monkeypatch.setattr(sink_module.os, "replace", failing)
    while sink.rotation_postponed is None:
        sink.write(entry(index))
        index += 1
    assert "rot.log.1 is in use" in sink.rotation_postponed and sink.is_open
    sink.close()
