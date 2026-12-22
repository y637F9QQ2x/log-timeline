"""The background writer: queued, batched, ordered writes off the logging threads."""

from __future__ import annotations

import os
import threading
import time
from typing import Iterable

import pytest

from log_timeline.core.errors import SinkError
from log_timeline.core.models import LogEntry
from log_timeline.files import MAX_BATCH, FileSink, SinkWriter, load_file

TIMEOUT = 10.0


def entry(index: int) -> LogEntry:
    return LogEntry(float(index), "info", "a", f"m{index}")


def until(condition: object) -> None:
    for _ in range(1000):
        if condition():  # type: ignore[operator]
            return
        threading.Event().wait(0.01)
    raise AssertionError("timed out")


def messages(path: object) -> list[str]:
    return [item.message for item in load_file(path).entries]  # type: ignore[arg-type]


class Recording(FileSink):
    """Remembers the size of every batch and on which thread it was written."""

    def __init__(self, *args: object, gate: threading.Event | None = None, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.batches: list[int] = []
        self.threads: set[int] = set()
        self.gate = gate

    def write_many(self, entries: Iterable[LogEntry]) -> int:
        if self.gate is not None:
            assert self.gate.wait(TIMEOUT)
        items = list(entries)
        self.batches.append(len(items))
        self.threads.add(threading.get_ident())
        return super().write_many(items)


def test_entries_are_written_in_order_on_the_writer_thread(tmp_path):
    sink = Recording(tmp_path / "w.log", 1 << 20, 1)
    writer = SinkWriter()
    writer.set_sink(sink)
    for index in range(500):
        assert writer.submit(entry(index))
    assert writer.wait(writer.barrier(), TIMEOUT)
    assert sink.written == 500 and writer.pending == 0 and writer.sink is sink
    assert threading.get_ident() not in sink.threads  # the submitting thread never wrote
    writer.wait(writer.set_sink(None), TIMEOUT)
    assert not sink.is_open and messages(sink.path) == [f"m{index}" for index in range(500)]


def test_entries_that_queue_up_are_written_in_batches(tmp_path):
    gate = threading.Event()
    sink = Recording(tmp_path / "w.log", 1 << 20, 1, gate=gate)
    writer = SinkWriter()
    writer.set_sink(sink)
    writer.submit(entry(0))  # the writer thread takes it and waits at the gate
    until(lambda: writer.pending == 0)
    for index in range(1, MAX_BATCH + 101):
        writer.submit(entry(index))
    gate.set()
    assert writer.wait(writer.barrier(), TIMEOUT)
    assert sink.batches == [1, MAX_BATCH, 100]
    writer.wait(writer.set_sink(None), TIMEOUT)


def test_switching_sinks_closes_the_previous_one_before_the_next_is_written(tmp_path):
    path = tmp_path / "swap.log"
    first = FileSink(path, 1 << 20, 1, lock=True)
    second = FileSink(path, 1 << 20, 1, lock=True)  # the same file: it needs the same lock
    writer = SinkWriter()
    writer.set_sink(first)
    writer.submit(entry(0))
    writer.set_sink(second)
    writer.submit(entry(1))
    assert writer.wait(writer.barrier(), TIMEOUT)
    assert not first.is_open and second.is_open
    assert second.path == str(path) and second.fallback_reason is None  # no per-process fallback file
    writer.wait(writer.set_sink(None), TIMEOUT)
    assert messages(path) == ["m0", "m1"] and sorted(os.listdir(tmp_path)) == ["swap.log", "swap.log.lock"]


def test_setting_the_same_sink_again_keeps_it_open_and_close_files_reopens_later(tmp_path):
    sink = FileSink(tmp_path / "w.log", 1 << 20, 1)
    writer = SinkWriter()
    writer.set_sink(sink)
    writer.submit(entry(0))
    assert writer.wait(writer.set_sink(sink), TIMEOUT) and sink.is_open
    assert writer.wait(writer.close_files(), TIMEOUT) and not sink.is_open
    writer.submit(entry(1))
    assert writer.wait(writer.barrier(), TIMEOUT) and sink.is_open and sink.written == 2
    writer.wait(writer.set_sink(None), TIMEOUT)
    assert writer.wait(writer.close_files(), TIMEOUT)  # without a sink there is nothing to close


def test_a_failing_sink_is_reported_and_closed_and_later_entries_are_discarded(tmp_path):
    (tmp_path / "taken").mkdir()
    reports = []
    writer = SinkWriter(on_error=lambda sink, reason: reports.append((sink, reason)))
    broken = FileSink(tmp_path / "taken", 4096, 1)
    writer.set_sink(broken)
    writer.submit(entry(0))
    writer.submit(entry(1))
    assert writer.wait(writer.barrier(), TIMEOUT)
    assert writer.sink is None and len(reports) == 1
    assert reports[0][0] is broken and "cannot write" in reports[0][1]
    healthy = FileSink(tmp_path / "fine.log", 4096, 1)
    writer.set_sink(healthy)
    writer.submit(entry(2))
    assert writer.wait(writer.set_sink(None), TIMEOUT)
    assert messages(healthy.path) == ["m2"]


def test_an_error_report_that_raises_does_not_stop_the_writer(tmp_path):
    def offset(timestamp: float) -> int:
        raise ValueError("no offset")

    def report(sink: FileSink, reason: str) -> None:
        raise RuntimeError("the reporter fails too")

    writer = SinkWriter(on_error=report)
    writer.set_sink(FileSink(tmp_path / "w.log", 4096, 1, utc_offset=offset))
    writer.submit(entry(0))
    assert writer.wait(writer.barrier(), TIMEOUT) and writer.sink is None
    fine = FileSink(tmp_path / "fine.log", 4096, 1)
    writer.set_sink(fine)
    writer.submit(entry(1))
    assert writer.wait(writer.set_sink(None), TIMEOUT) and fine.written == 1


def test_a_full_queue_makes_the_logging_thread_wait_and_then_leaves_entries_out(tmp_path):
    gate = threading.Event()
    sink = Recording(tmp_path / "w.log", 1 << 20, 1, gate=gate)
    writer = SinkWriter(max_pending=2, wait=0.05)
    writer.set_sink(sink)
    writer.submit(entry(0))  # taken by the writer thread, which waits at the gate
    until(lambda: writer.pending == 0)
    assert writer.wait(writer.barrier(), 0.05) is False
    assert writer.submit(entry(1)) and writer.submit(entry(2))
    assert writer.pending == 2
    assert writer.submit(entry(3)) is False and writer.dropped == 1  # waited 50 ms, then left out
    gate.set()
    assert writer.wait(writer.barrier(), TIMEOUT)
    assert writer.submit(entry(4))  # room again
    assert writer.wait(writer.set_sink(None), TIMEOUT)
    assert messages(sink.path) == ["m0", "m1", "m2", "m4"] and writer.dropped == 1


def test_a_stalled_disk_makes_only_the_first_logging_call_wait(tmp_path):
    gate = threading.Event()
    sink = Recording(tmp_path / "w.log", 1 << 20, 1, gate=gate)
    writer = SinkWriter(max_pending=1, wait=2.0)
    writer.set_sink(sink)
    writer.submit(entry(0))  # taken by the writer thread, which waits at the gate (the stalled disk)
    until(lambda: writer.pending == 0)
    assert writer.submit(entry(1))  # fills the queue
    waits: list[object] = []  # the timed waits of this (the logging) thread, counted instead of clocked
    timed_wait = writer._cond.wait_for
    logging_thread = threading.current_thread()

    def counting_wait(predicate, timeout=None):
        if threading.current_thread() is logging_thread:
            waits.append(timeout)
        return timed_wait(predicate, timeout)

    writer._cond.wait_for = counting_wait  # type: ignore[method-assign]
    started = time.monotonic()
    assert writer.submit(entry(2)) is False
    assert waits == [2.0]  # the first call met a full queue: it waited, once, for the whole wait
    if os.environ.get("LOG_TIMELINE_PERF"):  # opt-in: a wall-clock bound is machine-dependent
        assert time.monotonic() - started >= 1.5
    started = time.monotonic()
    assert writer.submit(entry(3)) is False
    assert waits == [2.0]  # still stalled: left out at once, no second wait
    if os.environ.get("LOG_TIMELINE_PERF"):  # opt-in: a wall-clock bound is machine-dependent
        assert time.monotonic() - started < 1.0
    assert writer.dropped == 2 and writer.pending == 1  # both left out; the queue still holds entry 1
    gate.set()
    assert writer.wait(writer.barrier(), TIMEOUT)  # the queue drains
    assert writer.submit(entry(4))  # and entries are queued again
    assert writer.wait(writer.set_sink(None), TIMEOUT)
    assert messages(sink.path) == ["m0", "m1", "m4"] and writer.dropped == 2


def test_a_waiting_logging_thread_continues_as_soon_as_there_is_room(tmp_path):
    gate = threading.Event()
    sink = Recording(tmp_path / "w.log", 1 << 20, 1, gate=gate)
    writer = SinkWriter(max_pending=1, wait=TIMEOUT)
    writer.set_sink(sink)
    writer.submit(entry(0))
    until(lambda: writer.pending == 0)
    writer.submit(entry(1))  # fills the queue
    results = []
    waiting = threading.Thread(target=lambda: results.append(writer.submit(entry(2))))
    waiting.start()
    waiting.join(0.05)
    assert waiting.is_alive()  # back-pressure: it waits for the disk
    gate.set()
    waiting.join(TIMEOUT)
    assert results == [True] and writer.dropped == 0
    assert writer.wait(writer.set_sink(None), TIMEOUT)
    assert messages(sink.path) == ["m0", "m1", "m2"]


def test_the_writer_thread_never_waits_for_itself(tmp_path):
    started = []
    calls = []

    class Reentrant(FileSink):
        def write_many(self, entries: Iterable[LogEntry]) -> int:
            items = list(entries)
            if not calls:
                calls.append(writer.submit(entry(99)))  # e.g. a message logged by the writer thread
                calls.append(writer.wait(writer.barrier(), TIMEOUT))
            return super().write_many(items)

    writer = SinkWriter(max_pending=1, wait=TIMEOUT, on_thread_start=lambda: started.append(threading.get_ident()))
    sink = Reentrant(tmp_path / "w.log", 1 << 20, 1)
    writer.set_sink(sink)
    writer.submit(entry(0))
    assert writer.wait(writer.barrier(), TIMEOUT)
    assert calls == [True, False]  # queued beyond the limit without waiting; wait() returned at once
    assert writer.wait(writer.set_sink(None), TIMEOUT)
    assert messages(sink.path) == ["m0", "m99"] and len(started) >= 1


def test_the_thread_ends_without_a_sink_and_starts_again_when_needed(tmp_path):
    writer = SinkWriter(on_thread_start=lambda: (_ for _ in ()).throw(RuntimeError("hook fails")))
    assert not writer.running
    writer.submit(entry(0))  # no sink: discarded
    assert writer.wait(writer.barrier(), TIMEOUT)
    until(lambda: not writer.running)
    sink = FileSink(tmp_path / "w.log", 4096, 1)
    writer.set_sink(sink)
    writer.submit(entry(1))
    assert writer.wait(writer.barrier(), TIMEOUT) and writer.running and sink.written == 1
    assert writer.wait(writer.set_sink(None), TIMEOUT)


def test_a_thread_that_cannot_be_started_is_tried_again(tmp_path, monkeypatch):
    writer = SinkWriter()
    real = threading.Thread.start
    monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("can't start new thread")))
    sink = FileSink(tmp_path / "w.log", 4096, 1)
    ticket = writer.set_sink(sink)
    assert not writer.running and writer.wait(ticket, 0.01) is False
    monkeypatch.setattr(threading.Thread, "start", real)
    writer.submit(entry(0))  # starts the thread, which also carries out the earlier command
    assert writer.wait(writer.barrier(), TIMEOUT) and sink.written == 1
    assert writer.wait(writer.set_sink(None), TIMEOUT)


def test_arguments_are_checked(tmp_path):
    writer = SinkWriter()
    with pytest.raises(TypeError):
        writer.submit("not an entry")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        writer.set_sink("w.log")  # type: ignore[arg-type]
    for bad in (0, True, 1.5):
        with pytest.raises((TypeError, ValueError)):
            SinkWriter(max_pending=bad)  # type: ignore[arg-type]
    for bad in (-1, 3601, True, "1"):
        with pytest.raises(ValueError):
            SinkWriter(wait=bad)  # type: ignore[arg-type]


def test_closing_a_sink_that_fails_to_close_is_quiet(tmp_path):
    class Sticky(FileSink):
        def close(self) -> None:
            raise SinkError("cannot close")

    writer = SinkWriter()
    writer.set_sink(Sticky(tmp_path / "s.log", 4096, 1))
    writer.submit(entry(0))
    assert writer.wait(writer.set_sink(None), TIMEOUT) and writer.sink is None


def test_a_failure_without_an_error_callback_only_stops_writing(tmp_path):
    (tmp_path / "taken").mkdir()
    writer = SinkWriter()
    writer.set_sink(FileSink(tmp_path / "taken", 4096, 1))
    writer.submit(entry(0))
    assert writer.wait(writer.barrier(), TIMEOUT) and writer.sink is None
