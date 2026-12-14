"""Rotation that another program blocks, batched writes and the recovery of an interrupted rotation."""

from __future__ import annotations

import os
import sys

import pytest
from timeline_helpers import make_entry

from log_timeline import files as files_module
from log_timeline.core.errors import SinkError
from log_timeline.core.models import LogEntry
from log_timeline.files import MIN_MAX_SIZE, FileSink, load_file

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
        monkeypatch.setattr(files_module.os, "replace", self.replace)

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

    monkeypatch.setattr(files_module.os, "replace", counting)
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

    def broken_copy(source: object, target: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(files_module.shutil, "copyfileobj", broken_copy)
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

    monkeypatch.setattr(files_module.os, "replace", refuse)
    with pytest.raises(SinkError, match="Permission denied"):
        for index in range(9, 20):
            sink.write(entry(index))
    monkeypatch.setattr(files_module.os, "replace", real)
    shifted = []

    def refuse_shift(source: str, target: str) -> None:
        if os.fspath(target) == sink.backup_path(2):
            shifted.append(source)
            raise OSError(5, "I/O error", source)
        real(source, target)

    monkeypatch.setattr(files_module.os, "replace", refuse_shift)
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

    monkeypatch.setattr(files_module.os, "replace", vanished)
    while sink.rotations < 3:
        sink.write(entry(index))
        index += 1
    assert sink.is_open and os.path.exists(sink.backup_path(1)) and sink.rotation_postponed is None
    sink.close()


# ----------------------------------------------- dropping without deleting


def forbid_deletion(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(path: object) -> None:
        raise AssertionError(f"a rotation deleted {path}")

    monkeypatch.setattr(files_module.os, "remove", refuse)
    monkeypatch.setattr(files_module.os, "unlink", refuse)


def test_rotation_drops_the_oldest_backup_without_deleting_any_file(tmp_path, monkeypatch):
    forbid_deletion(monkeypatch)
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    for index in range(80):
        sink.write(entry(index))
    assert sink.rotations >= 6  # every slot was taken several times over
    sink.close()
    assert sorted(os.listdir(tmp_path)) == ["rot.log", "rot.log.1", "rot.log.2", "rot.log.3"]  # nothing left aside
    found = numbers(sink)
    assert found == list(range(found[0], 80))  # the newest entries, in order, without gaps or repeats
    sizes = [os.path.getsize(name) for name in sink.backup_paths()]
    assert all(0 < size <= MIN_MAX_SIZE for size in sizes)


def test_a_single_backup_is_replaced_by_the_next_one(tmp_path, monkeypatch):
    forbid_deletion(monkeypatch)
    path = str(tmp_path / "one.log")
    sink = FileSink(path, MIN_MAX_SIZE, 1)
    for index in range(40):
        sink.write(entry(index))
    sink.close()
    assert sink.rotations >= 3 and sorted(os.listdir(tmp_path)) == ["one.log", "one.log.1"]
    found = numbers(sink)
    assert found == list(range(found[0], 40))


@pytest.mark.parametrize("held", [1, 2, 3])
def test_any_held_backup_postpones_a_full_rotation_and_loses_nothing(tmp_path, monkeypatch, held):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    index = 0
    while sink.rotations < 3:  # every slot is taken
        sink.write(entry(index))
        index += 1
    snapshot = {name: read(tmp_path / name) for name in os.listdir(tmp_path) if name != "rot.log"}
    assert sorted(snapshot) == ["rot.log.1", "rot.log.2", "rot.log.3"]
    blocker = Blocker(monkeypatch, sink.backup_path(held))
    while sink.rotation_postponed is None:
        sink.write(entry(index))
        index += 1
    assert f"rot.log.{held} is in use" in sink.rotation_postponed
    assert {name: read(tmp_path / name) for name in os.listdir(tmp_path) if name != "rot.log"} == snapshot  # the oldest too
    blocker.held.clear()
    while sink.rotation_postponed is not None:
        sink.write(entry(index))
        index += 1
    sink.close()
    assert sorted(os.listdir(tmp_path)) == ["rot.log", "rot.log.1", "rot.log.2", "rot.log.3"]
    assert numbers(sink) == sorted(set(numbers(sink)))


def test_backups_set_aside_by_an_interrupted_shift_go_back_first(tmp_path):
    # A crash after ".2" was set aside: the shift had not replaced anything yet.
    (tmp_path / "rot.log.1").write_bytes(b"A\n")
    (tmp_path / "rot.log.2.shifting").write_bytes(b"B\n")
    (tmp_path / "rot.log.3").write_bytes(b"C\n")
    (tmp_path / "rot.log.rotating").write_bytes(b"S\n")
    with FileSink(tmp_path / "rot.log", MIN_MAX_SIZE, 3) as sink:
        sink.write(make_entry(0))
    assert [read(tmp_path / f"rot.log.{index}") for index in (1, 2, 3)] == [b"S\n", b"A\n", b"B\n"]
    assert sorted(os.listdir(tmp_path)) == ["rot.log", "rot.log.1", "rot.log.2", "rot.log.3"]


def test_a_shift_interrupted_after_replacing_the_oldest_is_finished_in_order(tmp_path):
    # A crash after ".2" (B) replaced the oldest (".3") while ".1" (A) was still set aside.
    (tmp_path / "rot.log.1.shifting").write_bytes(b"A\n")
    (tmp_path / "rot.log.3").write_bytes(b"B\n")
    (tmp_path / "rot.log.rotating").write_bytes(b"S\n")
    with FileSink(tmp_path / "rot.log", MIN_MAX_SIZE, 3) as sink:
        sink.write(make_entry(0))
    assert [read(tmp_path / f"rot.log.{index}") for index in (1, 2, 3)] == [b"S\n", b"A\n", b"B\n"]
    assert sorted(os.listdir(tmp_path)) == ["rot.log", "rot.log.1", "rot.log.2", "rot.log.3"]


def test_a_set_aside_backup_whose_slot_is_taken_is_left_alone(tmp_path, monkeypatch):
    forbid_deletion(monkeypatch)
    (tmp_path / "rot.log.1").write_bytes(b"current\n")
    (tmp_path / "rot.log.1.shifting").write_bytes(b"stray\n")
    with FileSink(tmp_path / "rot.log", MIN_MAX_SIZE, 2) as sink:
        sink.write(make_entry(0))
    assert read(tmp_path / "rot.log.1") == b"current\n" and read(tmp_path / "rot.log.1.shifting") == b"stray\n"


def test_a_backup_set_aside_when_an_undo_failed_goes_back_at_the_next_rotation(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    index = 0
    while sink.rotations < 3:
        sink.write(entry(index))
        index += 1
    real = os.replace
    failures = {"undo": True}

    def failing(source: str, target: str) -> None:
        if os.fspath(source) == sink.backup_path(1):
            raise sharing_violation(os.fspath(source))
        if os.fspath(source) == sink.shifting_path(2) and failures["undo"]:
            failures["undo"] = False
            raise OSError(5, "undo failed")  # ".2" stays set aside
        real(source, target)

    monkeypatch.setattr(files_module.os, "replace", failing)
    while sink.rotation_postponed is None:
        sink.write(entry(index))
        index += 1
    assert os.path.exists(sink.shifting_path(2)) and not os.path.exists(sink.backup_path(2))
    monkeypatch.setattr(files_module.os, "replace", real)
    while sink.rotation_postponed is not None:
        sink.write(entry(index))
        index += 1
    sink.close()
    assert sorted(os.listdir(tmp_path)) == ["rot.log", "rot.log.1", "rot.log.2", "rot.log.3"]
    assert numbers(sink) == sorted(set(numbers(sink)))


def copies(directory: object) -> list[str]:
    return sorted(name for name in os.listdir(directory) if name.endswith(".copying"))  # type: ignore[call-overload]


def test_a_copy_rotation_leaves_files_it_did_not_create_alone(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    stale = [tmp_path / "rot.log.copying", tmp_path / "rot.log.00ff00ff00ff00ff.copying"]  # left by crashes
    for name in stale:
        name.write_bytes(b"partial copy\n")
    sink = FileSink(path, MIN_MAX_SIZE, 2)
    Blocker(monkeypatch, path)
    for index in range(40):
        sink.write(entry(index))
    assert sink.rotations > 0  # copied and truncated, under fresh names
    sink.close()
    assert copies(tmp_path) == sorted(os.path.basename(name) for name in stale)
    assert all(read(name) == b"partial copy\n" for name in stale)
    assert numbers(sink) == sorted(numbers(sink)) and numbers(sink)[-1] == 39


def test_a_copy_that_cannot_be_moved_into_place_is_removed_again(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 2)
    index = 0
    while sink.rotations < 2:
        sink.write(entry(index))
        index += 1
    (tmp_path / "rot.log.copying").write_bytes(b"not ours\n")
    removed = []
    real_remove = os.remove
    monkeypatch.setattr(files_module.os, "remove", lambda name: removed.append(os.fspath(name)) or real_remove(name))
    Blocker(monkeypatch, path, sink.backup_path(1))
    for _ in range(30):
        sink.write(entry(index))
        index += 1
    assert sink.is_open and sink.rotation_postponed is not None
    assert removed and all(name.endswith(".copying") and name != path + ".copying" for name in removed)
    assert copies(tmp_path) == ["rot.log.copying"] and read(tmp_path / "rot.log.copying") == b"not ours\n"
    sink.close()


def test_a_copy_never_writes_through_a_name_that_is_taken(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    taken, free = b"\x00" * 8, b"\x01" * 8
    planted = f"{path}.{taken.hex()}.copying"
    with open(planted, "wb") as handle:
        handle.write(b"someone else's file\n")
    names = [taken, free]
    real_urandom = os.urandom
    monkeypatch.setattr(files_module.os, "urandom", lambda count: names.pop(0) if count == 8 and names else real_urandom(count))
    sink = FileSink(path, MIN_MAX_SIZE, 2)
    Blocker(monkeypatch, path)
    index = 0
    while sink.rotations == 0:
        sink.write(entry(index))
        index += 1
    sink.close()
    assert read(planted) == b"someone else's file\n" and copies(tmp_path) == [os.path.basename(planted)]
    assert numbers(sink) == list(range(index))  # the copy (under the free name) became backup 1


def test_a_copy_fails_when_every_name_is_taken(tmp_path, monkeypatch):
    path = str(tmp_path / "rot.log")
    taken = b"\x00" * 8
    planted = f"{path}.{taken.hex()}.copying"
    with open(planted, "wb") as handle:
        handle.write(b"someone else's file\n")
    real_urandom = os.urandom
    monkeypatch.setattr(files_module.os, "urandom", lambda count: taken if count == 8 else real_urandom(count))
    sink = FileSink(path, MIN_MAX_SIZE, 2)
    Blocker(monkeypatch, path)
    with pytest.raises(SinkError, match="cannot write"):
        for index in range(40):
            sink.write(entry(index))
    assert read(planted) == b"someone else's file\n" and copies(tmp_path) == [os.path.basename(planted)]


def test_a_backup_deleted_while_a_full_set_shifts_is_one_backup_less(tmp_path, monkeypatch):
    path = tmp_path / "rot.log"
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    index = 0
    while sink.rotations < 3:
        sink.write(entry(index))
        index += 1
    real = os.replace

    def vanished(source: str, target: str) -> None:
        if os.fspath(source) == sink.backup_path(1) and os.fspath(target) == sink.shifting_path(1):
            os.remove(source)  # another program deletes it right now
        real(source, target)

    monkeypatch.setattr(files_module.os, "replace", vanished)
    while sink.rotations < 4:
        sink.write(entry(index))
        index += 1
    monkeypatch.setattr(files_module.os, "replace", real)
    sink.close()
    assert sink.rotation_postponed is None
    assert sorted(os.listdir(tmp_path)) == ["rot.log", "rot.log.1", "rot.log.3"]  # ".2" is the gap it left
    assert numbers(sink) == sorted(set(numbers(sink)))


def test_a_set_aside_backup_that_cannot_go_back_at_once_is_retried(tmp_path, monkeypatch):
    (tmp_path / "rot.log.1").write_bytes(b"A\n")
    (tmp_path / "rot.log.2.shifting").write_bytes(b"B\n")
    (tmp_path / "rot.log.3").write_bytes(b"C\n")
    blocker = Blocker(monkeypatch, str(tmp_path / "rot.log.2.shifting"))
    sink = FileSink(tmp_path / "rot.log", MIN_MAX_SIZE, 3)
    sink.write(make_entry(0))  # opening tries to put it back, and cannot yet
    assert os.path.exists(tmp_path / "rot.log.2.shifting")
    blocker.held.clear()
    index = 0
    while sink.rotations == 0:
        sink.write(entry(index))
        index += 1
    sink.close()
    assert sorted(os.listdir(tmp_path)) == ["rot.log", "rot.log.1", "rot.log.2", "rot.log.3"]
    assert read(tmp_path / "rot.log.3") == b"B\n" and read(tmp_path / "rot.log.2") == b"A\n"  # in order; "C" dropped


def test_a_temporary_file_that_cannot_be_opened_is_removed_again(tmp_path, monkeypatch):
    def failing_fdopen(descriptor: int, mode: str) -> None:
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(files_module.os, "fdopen", failing_fdopen)
    with pytest.raises(SinkError, match="Too many open files"):
        files_module.write_text_atomic(tmp_path / "export.txt", "x")
    assert os.listdir(tmp_path) == []  # the file it had just created is gone again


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

    monkeypatch.setattr(files_module.os, "replace", failing)
    while sink.rotation_postponed is None:
        sink.write(entry(index))
        index += 1
    assert "rot.log.1 is in use" in sink.rotation_postponed and sink.is_open
    sink.close()


def access_denied(source: str, target: str) -> PermissionError:
    """What Windows raises when a rename's existing destination is held open by another program."""
    exc = PermissionError(13, "Access is denied", source)
    exc.winerror = 5  # type: ignore[attr-defined]
    exc.filename2 = target
    return exc


class DestinationBlocker:
    """Makes ``os.replace`` onto a held file fail with ERROR_ACCESS_DENIED, as Windows does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *held: str) -> None:
        self.held = set(held)
        self.real = os.replace
        monkeypatch.setattr(files_module.os, "replace", self.replace)

    def replace(self, source: str, target: str) -> None:
        if os.fspath(target) in self.held and os.path.exists(target):
            raise access_denied(os.fspath(source), os.fspath(target))
        self.real(source, target)


@pytest.mark.parametrize("count", [1, 3])
def test_access_denied_on_a_held_destination_postpones_instead_of_stopping(tmp_path, monkeypatch, count):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, count)
    index = 0
    while sink.rotations < count:  # every slot is taken
        sink.write(entry(index))
        index += 1
    blocker = DestinationBlocker(monkeypatch, sink.backup_path(count))
    while sink.rotation_postponed is None:
        sink.write(entry(index))  # pre-fix: SinkError ([WinError 5] Access is denied)
        index += 1
    assert sink.is_open and f"rot.log.{count} is in use" in sink.rotation_postponed
    blocker.held.clear()
    while sink.rotation_postponed is not None:
        sink.write(entry(index))
        index += 1
    sink.close()
    found = numbers(sink)
    assert found == sorted(set(found))


def test_access_denied_on_a_read_only_or_missing_destination_is_not_in_use(tmp_path):
    target = tmp_path / "ro.log.1"
    target.write_bytes(b"x")
    assert files_module._in_use(access_denied(str(tmp_path / "a"), str(target)))
    assert not files_module._in_use(access_denied(str(tmp_path / "a"), str(tmp_path / "missing")))
    assert not files_module._in_use(access_denied(str(tmp_path / "a"), str(tmp_path)))  # a directory
    plain = PermissionError(13, "Access is denied", "a")
    plain.winerror = 5  # type: ignore[attr-defined]
    assert not files_module._in_use(plain)  # no destination
    os.chmod(target, 0o444)
    try:
        if os.access(target, os.W_OK):  # running as root: permission bits do not apply
            pytest.skip("the read-only check needs a non-root user")
        assert not files_module._in_use(access_denied(str(tmp_path / "a"), str(target)))
    finally:
        os.chmod(target, 0o666)


@windows_only
def test_a_backup_held_open_by_a_reader_postpones_the_rotation_on_windows(tmp_path):
    path = str(tmp_path / "rot.log")
    sink = FileSink(path, MIN_MAX_SIZE, 3)
    index = 0
    while sink.rotations < 3:
        sink.write(entry(index))
        index += 1
    with open(sink.backup_path(3), "rb"):  # what Open Log File History does
        while sink.rotation_postponed is None:
            sink.write(entry(index))
            index += 1
        assert sink.is_open
    while sink.rotation_postponed is not None:
        sink.write(entry(index))
        index += 1
    sink.close()
    found = numbers(sink)
    assert found == sorted(set(found))
