"""The adapter helpers added for markers, view events, dialogs, progress and polling."""

from __future__ import annotations

import threading
import time
import types

import binaryninja as bn
import pytest

from log_timeline import bn_adapter as adapter
from log_timeline.core.errors import Cancelled
from log_timeline.core.ringbuffer import RingBuffer

pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")


@pytest.fixture
def capture(clock):
    capture = adapter.LogCapture(RingBuffer(100), clock=clock, monotonic=lambda: 7.0)
    yield capture
    capture.stop()


def test_markers_bypass_the_minimum_level(capture):
    capture.start()
    capture.set_min_level("error")
    bn.log_info("not captured")
    marker = capture.add_marker("Capture paused")
    assert marker is not None and capture.buffer.entries() == [marker]
    assert (marker.logger, marker.level, marker.session, marker.sequence, marker.monotonic) == ("Log Timeline", "INFO", "0", 1, 7.0)
    assert marker.thread == threading.get_ident()


def test_marker_failures_are_counted(capture, monkeypatch):
    monkeypatch.setattr(capture, "_clock", lambda: float("nan"))
    assert capture.add_marker("x") is None and capture.failures == 1


def test_a_marker_recorded_while_frozen_comes_before_waiting_entries(capture):
    capture.start()
    with capture.frozen() as mark:
        racer = threading.Thread(target=bn.log_info, args=("waiting",))
        racer.start()
        racer.join(0.05)
        marker = mark("Cleared")
        assert marker is not None and marker.sequence == 1 and marker.logger == "Log Timeline"
    racer.join(10)
    assert [entry.message for entry in capture.buffer.entries()] == ["Cleared", "waiting"]
    assert [entry.sequence for entry in capture.buffer.entries()] == [1, 2]


def test_frozen_marker_failures_are_counted(capture, monkeypatch):
    monkeypatch.setattr(capture, "_clock", lambda: float("nan"))
    with capture.frozen() as mark:
        assert mark("x") is None
    assert capture.failures == 1 and capture.sequence == 0 and len(capture.buffer) == 0


def test_suppressed_messages_are_not_captured(capture):
    capture.start()
    with capture.suppressed():
        bn.log_info("hidden")
        with capture.suppressed():
            bn.log_info("still hidden")
        bn.log_info("hidden too")
    bn.log_info("visible")
    assert [entry.message for entry in capture.buffer.entries()] == ["visible"]


def test_thread_ids_are_interned_up_to_a_limit(capture, monkeypatch):
    big = 2**40 + 12345
    first = capture.handle(0, 1, b"a", b"x", None, big)
    second = capture.handle(0, 1, b"b", b"x", None, int(str(big)))
    assert first is not None and second is not None and first.thread is second.thread
    monkeypatch.setattr(adapter, "_MAX_INTERNED_THREADS", 1)
    assert capture.handle(0, 1, b"c", b"x", None, 2**41).thread == 2**41
    assert capture.handle(0, 1, b"d", b"x", None, -5).thread is None


def test_register_view_listener():
    seen = []
    assert adapter.register_view_listener(seen.append) is True
    view = bn.FakeBinaryView(b"")
    assert bn.BinaryViewEvent.notify(view) == 1 and seen == [view]


def test_register_view_listener_without_view_events(monkeypatch):
    monkeypatch.delattr(bn, "BinaryViewEvent")
    assert adapter.register_view_listener(lambda view: None) is False


def test_ask_yes_no():
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton, bn.MessageBoxButtonResult.NoButton)
    assert adapter.ask_yes_no("T", "Sure?", default=False) is True
    assert adapter.ask_yes_no("T", "Sure?", default=True) is False
    box = bn.message_boxes[-1]
    assert box["buttons"] == bn.MessageBoxButtonSet.YesNoButtonSet and box["icon"] == bn.MessageBoxIcon.QuestionIcon
    bn.set_ui_enabled(False)
    assert adapter.ask_yes_no("T", "Sure?", default=True) is True and len(bn.message_boxes) == 2


def test_ask_choice_form():
    assert adapter.ask_choice_form("T") == (0, False)  # nothing to ask
    assert adapter.ask_choice_form("T", ["only one"]) == (0, False)
    assert adapter.ask_choice_form("T", ["a", "b"]) is None  # cancelled
    kind, (title, fields) = bn.prompts[-1]
    assert title == "T" and fields == [("ChoiceField", "Entries", 0)]
    bn.queue_answers("get_form_input", {"Entries to export": 1, "Apply": False})
    assert adapter.ask_choice_form("T", ["a", "b"], "Apply", choice_prompt="Entries to export") == (1, False)
    bn.queue_answers("get_form_input", [None, None])
    assert adapter.ask_choice_form("T", ["a", "b"], "Apply") == (0, True)
    bn.queue_answers("get_form_input", [7])
    assert adapter.ask_choice_form("T", ["a", "b"]) == (1, False)  # out-of-range answers are clamped
    bn.queue_answers("get_form_input", [0])
    assert adapter.ask_choice_form("T", ["timeline \u4e2d.jsonl", "b"]) == (0, False)  # labels Latin-1 cannot hold are fine


def test_progress_reporter():
    task = types.SimpleNamespace(cancelled=False, progress="")
    report = adapter.progress_reporter(task, "Reading")
    report(50, 200)
    assert task.progress == "Reading 25%"
    report(5000, 0)
    assert task.progress == "Reading 5,000"
    report(300, 200)
    assert task.progress == "Reading 100%"
    task.cancelled = True
    with pytest.raises(Cancelled, match="Reading"):
        report(1, 2)

    class Odd:
        @property
        def cancelled(self) -> bool:
            raise RuntimeError("no handle")

        @property
        def progress(self) -> str:
            return ""

        @progress.setter
        def progress(self, value: str) -> None:
            raise RuntimeError("no handle")

    adapter.progress_reporter(Odd(), "x")(1, 2)  # a broken task object never stops the work


def test_cancelled_tasks_log_a_line():
    def work(task: object) -> None:
        raise Cancelled("Log Timeline: exporting CSV")

    adapter.run_in_background("Log Timeline: exporting CSV", work)
    assert bn.log.find("info", "Cancelled: Log Timeline: exporting CSV") and not bn.log.find("error")


def test_periodic_calls_and_stops():
    calls = []
    done = threading.Event()

    def tick() -> None:
        calls.append(time.monotonic())
        if len(calls) >= 3:
            done.set()

    periodic = adapter.Periodic(0.01, tick)
    assert not periodic.running
    periodic.start()
    assert done.wait(5) and periodic.running
    periodic.stop()
    assert not periodic.running
    count = len(calls)
    time.sleep(0.05)
    assert len(calls) == count
    with pytest.raises(ValueError):
        adapter.Periodic(0, tick)


def test_periodic_logs_each_distinct_error_once():
    errors = threading.Event()
    calls = []

    def broken() -> None:
        calls.append(1)
        if len(calls) >= 4:
            errors.set()
        raise RuntimeError("same problem")

    periodic = adapter.Periodic(0.01, broken)
    periodic.start()
    assert errors.wait(5)
    periodic.stop()
    logged = bn.log.find("error", "could not apply the settings")
    assert len(logged) == 1 and "same problem" in logged[0]


def test_periodic_stop_from_its_own_thread_does_not_deadlock():
    holder: list[adapter.Periodic] = []
    stopped = threading.Event()

    def stop_self() -> None:
        holder[0].stop()
        stopped.set()

    periodic = adapter.Periodic(0.01, stop_self)
    holder.append(periodic)
    periodic.start()
    assert stopped.wait(5)
    periodic._thread.join(5)  # type: ignore[attr-defined]
    assert not periodic.running
