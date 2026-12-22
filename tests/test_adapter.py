"""bn_adapter against the fake Binary Ninja API.

The fake ``_binaryninjacore.BNLogListener`` is a real ctypes structure, so these
tests exercise the genuine callback marshalling (``bytes`` for ``char*``, ``None``
for NULL) that Binary Ninja's core uses.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import types
from typing import Iterable

import binaryninja as bn
import pytest

from log_timeline import bn_adapter as adapter
from log_timeline.core.config import GROUP, GROUP_TITLE, LEGACY_GROUP, SETTINGS
from log_timeline.core.errors import SinkError
from log_timeline.core.models import LogEntry
from log_timeline.core.ringbuffer import RingBuffer
from log_timeline.files import FileSink

core = bn._binaryninjacore

# An exception escaping a ctypes callback cannot propagate; Python reports it as
# "unraisable".  None may happen, so such reports fail these tests.
pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")


@pytest.fixture
def buffer() -> RingBuffer:
    return RingBuffer(100)


@pytest.fixture
def capture(buffer, clock):
    capture = adapter.LogCapture(buffer, clock=clock)
    yield capture
    capture.stop()


# ------------------------------------------------------------ conversion


@pytest.mark.parametrize(
    "value, text",
    [
        (None, ""),
        ("text", "text"),
        (b"caf\xc3\xa9", "caf\xe9"),
        (b"bad\xff", "bad\ufffd"),
        (bytearray(b"ab"), "ab"),
        (memoryview(b"cd"), "cd"),
        (42, "42"),
    ],
)
def test_decode_bn_string(value, text):
    assert adapter.decode_bn_string(value) == text


def test_session_name():
    assert adapter.session_name(0) == "0"
    assert adapter.session_name(2**64 - 1) == str(2**64 - 1)
    assert adapter.session_name(b"7") == "7"
    assert adapter.session_name(None) == ""


def test_entry_from_bn():
    entry = adapter.entry_from_bn(3, 2, b"message", b"Default", timestamp=12.5)
    assert entry == LogEntry(12.5, "WARNING", "Default", "message", "3")
    assert adapter.entry_from_bn(0, 9, None, None, timestamp=0).level == "ALERT"
    assert adapter.entry_from_bn(0, 1, b"\xff", b"", timestamp=0).message == "\ufffd"


def test_stack_traces_are_kept_apart_from_the_message():
    trace = b"Traceback (most recent call last):\n  File x\nValueError\n\n"
    entry = adapter.entry_from_bn(0, 3, b"boom", b"x", timestamp=0, stack_trace=trace)
    assert entry.message == "boom"
    assert entry.stack_trace == "Traceback (most recent call last):\n  File x\nValueError"
    empty = adapter.entry_from_bn(0, 3, b"", b"x", timestamp=0, stack_trace=trace)
    assert empty.message == "" and empty.stack_trace.startswith("Traceback")
    assert adapter.entry_from_bn(0, 3, b"boom", b"x", timestamp=0, stack_trace=b"\n").stack_trace == ""


def test_thread_ids_sequence_and_monotonic_readings():
    entry = adapter.entry_from_bn(0, 1, b"m", b"x", timestamp=0, thread=1234, sequence=7, monotonic=5.5)
    assert (entry.thread, entry.sequence, entry.monotonic) == (1234, 7, 5.5)
    for bad in (-1, 2**64, True, "12", None, 1.5):
        assert adapter.entry_from_bn(0, 1, b"m", b"x", timestamp=0, thread=bad).thread is None


def test_session_and_name_of_views(tmp_path):
    view = bn.FakeBinaryView(b"\x90" * 16, file=bn.FakeFileMetadata(str(tmp_path / "sample.exe")))
    assert adapter.session_of_view(view) == str(view.file.session_id)
    assert adapter.view_name(view) == "sample.exe"
    assert adapter.session_of_view(object()) is None
    assert adapter.view_name(object()) == ""
    for session in ("3", True, None):
        broken = types.SimpleNamespace(file=types.SimpleNamespace(session_id=session, filename=None))
        assert adapter.session_of_view(broken) is None
        assert adapter.view_name(broken) == ""


@pytest.mark.parametrize("filename", ["C:\\work\\sample.exe", "/tmp/x/sample.exe", "D:/mixed\\dirs/sample.exe", "sample.exe"])
def test_view_names_drop_the_directory_on_every_platform(filename):
    view = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(filename))
    assert adapter.view_name(view) == "sample.exe"


# ------------------------------------------------------------- the core API


def test_load_core_returns_the_core_module():
    assert adapter.load_core() is core


def test_load_core_when_the_module_is_missing(monkeypatch):
    monkeypatch.delattr(bn, "_binaryninjacore")
    monkeypatch.setitem(sys.modules, "binaryninja._binaryninjacore", None)
    with pytest.raises(adapter.CaptureUnavailable, match="cannot be imported"):
        adapter.load_core()


def test_check_core_requires_the_listener_api():
    with pytest.raises(adapter.CaptureUnavailable, match="lacks BNLogListener, BNRegisterLogListener"):
        adapter.check_core(types.SimpleNamespace())

    def listener_api(fields: object) -> types.SimpleNamespace:
        structure = type("BNLogListener", (), {"_fields_": fields})
        return types.SimpleNamespace(
            BNLogListener=structure, BNRegisterLogListener=print, BNUnregisterLogListener=print
        )

    with pytest.raises(adapter.CaptureUnavailable, match="unexpected layout"):
        adapter.check_core(listener_api([("context", None)]))
    with pytest.raises(adapter.CaptureUnavailable, match="unexpected layout"):
        adapter.check_core(listener_api(None))
    with pytest.raises(adapter.CaptureUnavailable, match="unexpected layout"):
        adapter.check_core(types.SimpleNamespace(BNLogListener=object, BNRegisterLogListener=1, BNUnregisterLogListener=1))


# ------------------------------------------------------------- the capture


def test_start_registers_one_complete_listener(capture):
    assert not capture.active
    assert capture.start() is True
    assert capture.active
    assert len(core.listeners) == 1
    listener = core.listeners[0]
    assert all(bool(getattr(listener, name)) for name in ("log", "logWithStackTrace", "close", "getLogLevel"))
    assert listener.getLogLevel(None) == 1
    assert capture.start() is False
    assert core.calls["register"] == 1 and core.calls["update"] == 1


def test_messages_logged_through_binary_ninja_are_captured(capture, buffer, clock):
    capture.start()
    bn.log_info("hello", "Plugin")
    bn.log.Logger(5, "Analysis").log_warn("careful")
    bn.log_error("broken")
    me = threading.get_ident()  # the fake core passes the logging thread's id, like the real one
    assert buffer.entries() == [
        LogEntry(1_700_000_000.0, "INFO", "Plugin", "hello", "0", thread=me, sequence=1),
        LogEntry(1_700_000_000.25, "WARNING", "Analysis", "careful", "5", thread=me, sequence=2),
        LogEntry(1_700_000_000.5, "ERROR", "", "broken", "0", thread=me, sequence=3),
    ]
    assert clock.calls == 3 and capture.sequence == 3
    readings = [entry.monotonic for entry in buffer.entries()]
    assert all(isinstance(value, float) for value in readings) and readings == sorted(readings)


def test_raw_callback_arguments_are_decoded(capture, buffer):
    capture.start()
    core.dispatch(7, 1, b"caf\xc3\xa9", tid=1, text=b"bad\xff utf-8")
    core.dispatch(2**63, 1, None, tid=2, text=None)
    assert [(entry.session, entry.logger, entry.message) for entry in buffer.entries()] == [
        ("7", "caf\xe9", "bad\ufffd utf-8"),
        (str(2**63), "", ""),
    ]


def test_minimum_level(capture, buffer):
    capture.start()
    bn.log_debug("hidden")
    assert buffer.entries() == []
    capture.set_min_level("debug")
    assert core.calls["update"] == 2 and capture.min_level == "DEBUG"
    assert core.listeners[0].getLogLevel(None) == 0
    bn.log_debug("shown")
    capture.set_min_level("DEBUG")  # unchanged: the core is not asked again
    assert core.calls["update"] == 2
    capture.set_min_level("error")
    bn.log_warn("hidden too")
    bn.log_alert("alert")
    assert [entry.message for entry in buffer.entries()] == ["shown", "alert"]
    with pytest.raises(ValueError):
        capture.set_min_level("loud")


def test_the_capture_filters_levels_itself_too(capture, buffer):
    capture.start()
    capture.set_min_level("warning")
    listener = core.listeners[0]
    listener.log(None, 0, 1, b"info ignores getLogLevel", b"x", 0)
    listener.log(None, 0, 2, b"warning", b"x", 0)
    assert [entry.message for entry in buffer.entries()] == ["warning"]


def test_set_min_level_while_stopped_does_not_touch_the_core(buffer):
    capture = adapter.LogCapture(buffer)
    capture.set_min_level("error")
    assert core.calls["update"] == 0 and capture.min_level == "ERROR"


def test_stack_traces(capture, buffer):
    capture.start()
    bn.log.log_with_traceback(bn.LogLevel.ErrorLog, "boom", "x", stack_trace="Traceback\nValueError: v\n")
    bn.log.log_with_traceback(bn.LogLevel.ErrorLog, "quiet", "x", stack_trace="Traceback\n")
    assert [(entry.message, entry.stack_trace) for entry in buffer.entries()] == [
        ("boom", "Traceback\nValueError: v"),
        ("quiet", "Traceback"),
    ]


def test_stop_and_restart(capture, buffer):
    capture.start()
    callbacks = capture._callbacks
    assert capture.stop() is True
    assert not capture.active and core.listeners == [] and core.calls["unregister"] == 1
    bn.log_info("while stopped")
    assert capture.stop() is False
    assert capture.start() is True
    assert capture._callbacks is callbacks  # the same structure and callbacks are reused
    bn.log_info("again")
    assert [entry.message for entry in buffer.entries()] == ["again"]


def test_callbacks_arriving_after_stop_are_ignored(capture, buffer):
    capture.start()
    listener = core.listeners[0]
    capture.stop()
    listener.log(None, 0, 1, b"late", b"x", 0)
    listener.logWithStackTrace(None, 0, 3, b"trace", b"late", b"x", 0)
    assert buffer.entries() == []


def test_handle_returns_the_entry(capture, buffer):
    entry = capture.handle(1, 2, b"direct", b"me")
    assert entry == LogEntry(1_700_000_000.0, "WARNING", "me", "direct", "1", sequence=1)
    assert buffer.entries() == [entry]
    assert capture.handle(1, 0, b"debug", b"me") is None
    assert capture.handle(1, 2, b"t", b"me", None, 42).thread == 42 and capture.sequence == 2


def test_failures_are_counted_never_raised(buffer):
    def broken_clock() -> float:
        raise RuntimeError("clock stopped")

    capture = adapter.LogCapture(buffer, clock=broken_clock)
    capture.start()
    bn.log_info("lost")
    assert capture.handle(0, 1, b"lost", b"") is None
    assert capture.handle(0, "nonsense", b"lost", b"") is None
    assert capture.failures == 3
    assert capture.last_failure is not None and "ValueError" in capture.last_failure
    assert buffer.entries() == []
    capture.stop()


def test_reentrant_messages_are_dropped(tmp_path, buffer, clock):
    class Chatty(FileSink):
        def write_many(self, entries: Iterable[LogEntry]) -> int:
            bn.log_warn("logged by the writer thread")  # would loop forever without the guard
            return super().write_many(entries)

    capture = adapter.LogCapture(buffer, clock=clock)
    sink = Chatty(tmp_path / "t.log", 4096, 1)
    capture.attach_sink(sink)
    capture.start()
    bn.log_info("outer")
    assert capture.flush_sink()
    assert [entry.message for entry in buffer.entries()] == ["outer"]
    assert sink.written == 1
    assert bn.log.find("warn") == ["logged by the writer thread"]
    capture.stop()


def test_entries_are_written_to_the_sink(tmp_path, capture, buffer):
    sink = FileSink(tmp_path / "t.jsonl", 4096, 1, line_format="jsonl")
    capture.attach_sink(sink)
    assert capture.sink is sink
    capture.start()
    bn.log_info("to the file")
    assert capture.flush_sink()
    sink.close()
    with open(sink.path, encoding="utf-8") as handle:
        assert '"message":"to the file"' in handle.read()


def test_a_failing_sink_is_detached_and_reported_once(tmp_path, buffer, clock):
    reports = []
    capture = adapter.LogCapture(buffer, clock=clock, on_sink_error=reports.append)
    (tmp_path / "taken").mkdir()
    capture.attach_sink(FileSink(tmp_path / "taken", 4096, 1))
    capture.start()
    bn.log_info("first")
    capture.flush_sink()
    bn.log_info("second")
    capture.flush_sink()
    assert [entry.message for entry in buffer.entries()] == ["first", "second"]
    assert capture.sink is None
    assert capture.sink_error is not None and "cannot write" in capture.sink_error
    assert reports == [capture.sink_error]
    capture.detach_sink()
    assert capture.sink_error is None
    capture.stop()


def test_any_sink_exception_detaches_the_sink(tmp_path, buffer, clock):
    def bad_offset(timestamp: float) -> int:
        raise ValueError("no offset")

    def broken_report(reason: str) -> None:
        raise RuntimeError("the reporter itself fails")

    capture = adapter.LogCapture(buffer, clock=clock, on_sink_error=broken_report)
    capture.attach_sink(FileSink(tmp_path / "t.log", 4096, 1, utc_offset=bad_offset))
    capture.start()
    bn.log_info("still captured")
    capture.flush_sink()
    assert capture.sink is None and capture.sink_error == "no offset"
    assert [entry.message for entry in buffer.entries()] == ["still captured"]
    capture.stop()


def test_attach_and_detach_close_the_previous_sink(tmp_path, capture):
    first = FileSink(tmp_path / "1.log", 4096, 1)
    second = FileSink(tmp_path / "2.log", 4096, 1)
    capture.attach_sink(first)
    first.write(LogEntry(0, "info"))
    assert first.is_open
    capture.attach_sink(second)
    assert not first.is_open and capture.sink is second
    capture.attach_sink(second)  # re-attaching the same sink keeps it open
    second.write(LogEntry(0, "info"))
    capture.attach_sink(second)
    assert second.is_open
    capture.detach_sink()
    assert capture.sink is None and not second.is_open
    capture.detach_sink()
    with pytest.raises(TypeError):
        capture.attach_sink("file.log")  # type: ignore[arg-type]


def test_closing_the_logs_closes_the_sink_file(tmp_path, capture):
    sink = FileSink(tmp_path / "t.log", 4096, 1)
    capture.attach_sink(sink)
    capture.start()
    bn.log_info("open")
    assert capture.flush_sink() and sink.is_open
    bn.log.close_logs()
    assert not sink.is_open and core.calls["close"] == 1
    bn.log_info("reopened")
    assert capture.flush_sink() and sink.is_open and sink.written == 2
    capture.detach_sink()
    bn.log.close_logs()  # no sink: nothing to do


def test_start_failures(buffer):
    def unavailable() -> object:
        raise adapter.CaptureUnavailable("not here")

    capture = adapter.LogCapture(buffer, core_loader=unavailable)
    with pytest.raises(adapter.CaptureUnavailable, match="not here"):
        capture.start()
    assert not capture.active

    class Refusing(types.SimpleNamespace):
        BNLogListener = core.BNLogListener

        @staticmethod
        def BNRegisterLogListener(listener: object) -> None:
            raise OSError("refused")

        @staticmethod
        def BNUnregisterLogListener(listener: object) -> None:
            pass

    capture = adapter.LogCapture(buffer, core_loader=lambda: Refusing())
    with pytest.raises(OSError, match="refused"):
        capture.start()
    assert not capture.active

    class Unbuildable(Refusing):
        @staticmethod
        def BNLogListener() -> object:
            raise TypeError("cannot build")

    Unbuildable.BNLogListener._fields_ = core.BNLogListener._fields_  # type: ignore[attr-defined]
    capture = adapter.LogCapture(buffer, core_loader=lambda: Unbuildable())
    with pytest.raises(adapter.CaptureUnavailable, match="cannot create a log listener"):
        capture.start()


def test_listeners_without_optional_callbacks(buffer, clock):
    class Minimal(types.SimpleNamespace):
        registered: list[object] = []

        class BNLogListener(ctypes.Structure):
            _fields_ = [field for field in core.BNLogListener._fields_ if field[0] in ("context", "log", "getLogLevel")]

        @classmethod
        def BNRegisterLogListener(cls, listener: object) -> None:
            cls.registered.append(listener)

        @classmethod
        def BNUnregisterLogListener(cls, listener: object) -> None:
            cls.registered.remove(listener)

    capture = adapter.LogCapture(buffer, clock=clock, core_loader=lambda: Minimal())
    assert capture.start()
    listener = Minimal.registered[0]
    listener.log(None, 0, 1, b"works", b"x", 0)
    assert len(capture._callbacks) == 2 and [entry.message for entry in buffer.entries()] == ["works"]
    capture.set_min_level("error")  # no BNUpdateLogListeners: nothing to call
    capture.stop()


def test_constructor_validation(buffer):
    with pytest.raises(TypeError):
        adapter.LogCapture([])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        adapter.LogCapture(buffer, min_level="loud")
    assert adapter.LogCapture(buffer).buffer is buffer


def test_concurrent_logging_from_many_threads(capture, buffer):
    capture.start()

    def produce(number: int) -> None:
        for index in range(100):
            bn.log_info(f"{number}:{index}", f"thread{number}")

    threads = [threading.Thread(target=produce, args=(number,)) for number in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert buffer.total_appended == 600 and capture.failures == 0
    for number in range(6):
        indexes = [int(entry.message.split(":")[1]) for entry in buffer.entries() if entry.logger == f"thread{number}"]
        assert indexes == sorted(indexes)


# ------------------------------------------------------ settings and dialogs


def register_specs() -> None:
    settings = bn.Settings()
    settings.register_group(GROUP, GROUP_TITLE)
    for spec in SETTINGS:
        settings.register_setting(spec.key, json.dumps(spec.schema()))


def test_read_settings_returns_typed_values():
    register_specs()
    bn.Settings().set_integer("log_timeline.capacity", 500)
    values = adapter.read_settings(SETTINGS)
    assert values["log_timeline.capacity"] == 500
    assert values["log_timeline.captureOnStartup"] is True
    assert values["log_timeline.minimumLevel"] == "info"
    assert set(values) == {spec.key for spec in SETTINGS}


def test_read_settings_skips_what_cannot_be_read():
    assert adapter.read_settings(SETTINGS) == {}  # nothing registered
    register_specs()
    bn.Settings.values["log_timeline.capacity"] = "not a number"
    assert "log_timeline.capacity" not in adapter.read_settings(SETTINGS)


# ------------------------------------------------- settings of version 1.0.0


def register_old_specs(**values: object) -> None:
    """Register the settings exactly as version 1.0.0 did (group logTimeline) and store user values."""
    settings = bn.Settings()
    settings.register_group(LEGACY_GROUP, GROUP_TITLE)
    for spec in SETTINGS:
        schema = spec.schema()
        del schema["aliases"]
        settings.register_setting(spec.aliases[0], json.dumps(schema))
    for name, value in values.items():
        bn.Settings.values[f"{LEGACY_GROUP}.{name}"] = value


def test_values_saved_under_the_old_keys_are_carried_over_on_registration():
    # A settings file of 1.0.0: values under keys nobody registers any more.
    bn.Settings.values.update({"logTimeline.capacity": 500, "logTimeline.minimumLevel": "warning", "other.key": 1})
    register_specs()  # the "aliases" schema property carries them over, as Binary Ninja does
    values = adapter.read_settings(SETTINGS)
    assert values["log_timeline.capacity"] == 500 and values["log_timeline.minimumLevel"] == "warning"
    assert "logTimeline.capacity" not in bn.Settings.values and bn.Settings.values["other.key"] == 1
    assert adapter.migrate_settings(SETTINGS) == []  # nothing left to do


def test_values_of_old_keys_that_are_still_registered_are_copied_once():
    bn.Settings.honor_aliases = False  # a build that ignores "aliases"
    register_old_specs(capacity=500, minimumLevel=" Warning ", showThreads=True, **{"fileSink.path": "logs/t.log"})
    register_specs()
    assert adapter.read_settings(SETTINGS)["log_timeline.capacity"] == 10_000  # not carried over by the build
    migrated = adapter.migrate_settings(SETTINGS)
    assert migrated == [
        "log_timeline.capacity",
        "log_timeline.minimumLevel",
        "log_timeline.showThreads",
        "log_timeline.fileSink.path",
    ]
    values = adapter.read_settings(SETTINGS)
    assert values["log_timeline.capacity"] == 500
    assert values["log_timeline.minimumLevel"] == "warning"  # spelled as the enum
    assert values["log_timeline.showThreads"] is True
    assert values["log_timeline.fileSink.path"] == "logs/t.log"
    assert values["log_timeline.captureOnStartup"] is True  # never set: still the default
    assert not any(key.startswith(LEGACY_GROUP + ".") for key in bn.Settings.values)  # the old values were reset
    snapshot = dict(bn.Settings.values)
    assert adapter.migrate_settings(SETTINGS) == []  # idempotent
    assert bn.Settings.values == snapshot


def test_a_value_under_the_new_key_is_never_overwritten():
    bn.Settings.honor_aliases = False
    register_old_specs(capacity=500, reportLimit=200)
    register_specs()
    bn.Settings.values["log_timeline.capacity"] = 2000  # the user already chose a value here
    assert adapter.migrate_settings(SETTINGS) == ["log_timeline.reportLimit"]
    assert bn.Settings.values["log_timeline.capacity"] == 2000
    assert bn.Settings.values["logTimeline.capacity"] == 500  # left as it was


def test_unusable_old_values_are_left_alone():
    bn.Settings.honor_aliases = False
    register_old_specs(capacity="many", minimumLevel="verbose", reportLimit=5)
    register_specs()
    assert adapter.migrate_settings(SETTINGS) == ["log_timeline.reportLimit"]
    assert bn.Settings.values["log_timeline.reportLimit"] == 100  # clamped, as reading it did
    assert "log_timeline.capacity" not in bn.Settings.values and "log_timeline.minimumLevel" not in bn.Settings.values


def test_migrate_settings_never_raises(monkeypatch):
    assert adapter.migrate_settings(SETTINGS) == []  # nothing registered at all

    def broken(*args: object) -> None:
        raise RuntimeError("no settings")

    monkeypatch.setattr(bn, "Settings", broken)
    assert adapter.migrate_settings(SETTINGS) == []


def test_user_directory(monkeypatch, tmp_path):
    bn.set_user_directory(str(tmp_path))
    assert adapter.user_directory() == str(tmp_path)
    bn.set_user_directory(None)
    assert adapter.user_directory() is None
    monkeypatch.setattr(bn, "user_directory", lambda: b"/bytes/path")
    assert adapter.user_directory() == "/bytes/path"

    def broken() -> str:
        raise RuntimeError

    monkeypatch.setattr(bn, "user_directory", broken)
    assert adapter.user_directory() is None


def test_ui_enabled(monkeypatch):
    assert adapter.ui_enabled() is True
    bn.set_ui_enabled(False)
    assert adapter.ui_enabled() is False

    def broken() -> bool:
        raise RuntimeError

    monkeypatch.setattr(bn, "core_ui_enabled", broken)
    assert adapter.ui_enabled() is False


def test_log_helpers_use_the_plugin_logger():
    adapter.log_info("i")
    adapter.log_warn("w")
    adapter.log_error("e")
    assert bn.log.messages == [("info", "Log Timeline", "i"), ("warn", "Log Timeline", "w"), ("error", "Log Timeline", "e")]


def test_show_message():
    adapter.show_message("Title", "all good")
    adapter.show_message("Title", "broken", error=True)
    assert [(box["text"], box["icon"]) for box in bn.message_boxes] == [
        ("all good", bn.MessageBoxIcon.InformationIcon),
        ("broken", bn.MessageBoxIcon.ErrorIcon),
    ]
    assert bn.log.find("error") == ["broken"]
    bn.set_ui_enabled(False)
    adapter.show_message("Title", "headless")
    assert len(bn.message_boxes) == 2 and bn.log.find("info", "headless") == ["headless"]


def test_show_text_report():
    adapter.show_text_report("Title", "body")
    assert bn.reports == [{"kind": "plain", "title": "Title", "contents": "body"}]


@pytest.mark.parametrize("answer, result", [("C:/x.json", "C:/x.json"), (b"/tmp/x.json", "/tmp/x.json"), ("", None), (None, None)])
def test_file_dialogs(answer, result):
    bn.queue_answers("get_save_filename_input", answer)
    bn.queue_answers("get_open_filename_input", answer)
    assert adapter.ask_save_path("Save", "*.json", "x.json") == result
    assert adapter.ask_open_path("Open", "*.json") == result
    assert bn.prompts == [("get_save_filename_input", ("Save", "*.json", "x.json")), ("get_open_filename_input", ("Open", "*.json"))]


def test_ask_filter():
    defaults = {"levels": "warning+", "logger": "Bin*", "message": "", "sessions": "0", "ignore_case": False, "invert": True}
    assert adapter.ask_filter(defaults) is None  # cancelled
    kind, (title, fields) = bn.prompts[-1]
    assert kind == "get_form_input" and title == "Log Timeline Filter"
    assert [default for _, _, default in fields] == ["warning+", "Bin*", "", "", "0", "", "", "", True, True, False]
    assert [name for name, _, _ in fields] == ["TextLineField"] * 8 + ["CheckboxField"] * 3
    prompts = dict(adapter.FILTER_FIELDS)
    flags = {key: prompt for key, prompt, _ in adapter.FILTER_FLAGS}
    bn.queue_answers("get_form_input", {prompts["message"]: "boom", adapter.CASE_FIELD: True, flags["traces"]: False})
    assert adapter.ask_filter(defaults) == {
        "levels": "warning+",
        "logger": "Bin*",
        "exclude": "",
        "message": "boom",
        "sessions": "0",
        "threads": "",
        "since": "",
        "until": "",
        "invert": True,
        "traces": False,
        "ignore_case": True,
    }
    bn.queue_answers("get_form_input", [None, b"bytes", "", "m", "s", "1", "-5m", "", None, None, None])
    assert adapter.ask_filter({}) == {
        "levels": "",
        "logger": "bytes",
        "exclude": "",
        "message": "m",
        "sessions": "s",
        "threads": "1",
        "since": "-5m",
        "until": "",
        "invert": False,
        "traces": True,
        "ignore_case": True,
    }


def test_ask_filter_shows_a_note_above_the_fields():
    bn.queue_answers("get_form_input", None)
    adapter.ask_filter({}, note="Known sessions: #0 (global)")
    _, (_, fields) = bn.prompts[-1]
    assert len(fields) == 11  # the label is not an input field
    assert adapter.CASE_FIELD == "Case-insensitive matching"


def test_defer_uses_the_worker_queue():
    ran = []
    adapter.defer(lambda: ran.append("job"))
    assert ran == [] and len(bn.jobs) == 1 and bn.jobs[0][1] == "Log Timeline"
    assert bn.run_pending_jobs() == 1 and ran == ["job"]


def test_defer_without_a_worker_queue_uses_a_thread(monkeypatch):
    monkeypatch.delattr(bn, "worker_enqueue")
    done = threading.Event()
    adapter.defer(done.set)
    assert done.wait(5)


def test_run_in_background():
    seen = []

    def work(task: object) -> None:
        task.progress = "half way"  # type: ignore[attr-defined]
        seen.append(task)

    adapter.run_in_background("Working", work)
    task = bn.BackgroundTaskThread.started[0]
    assert seen == [task] and task.progress == "half way" and task.finished and task.can_cancel


def test_background_failures_are_logged():
    def work(task: object) -> None:
        raise ValueError("deliberate")

    adapter.run_in_background("Failing", work)
    errors = bn.log.find("error")
    assert len(errors) == 1 and "deliberate" in errors[0] and "Traceback" in errors[0]


def test_the_fake_core_rejects_non_listeners():
    with pytest.raises(ctypes.ArgumentError):
        core.BNRegisterLogListener(object())
    with pytest.raises(ctypes.ArgumentError):
        core.BNUnregisterLogListener(None)
    assert os.path.basename(core.__file__) == "_binaryninjacore.py"


def test_sink_failure_bookkeeping_edge_cases(tmp_path, buffer, clock):
    capture = adapter.LogCapture(buffer, clock=clock)  # no on_sink_error callback
    current = FileSink(tmp_path / "current.log", 4096, 1)
    stale = FileSink(tmp_path / "stale.log", 4096, 1)
    capture.attach_sink(current)
    capture._sink_failed(stale, "a sink that is no longer attached")  # e.g. replaced meanwhile
    assert capture.sink is current and capture.sink_error is None
    capture._sink_failed(current, "broken")
    assert capture.sink is None and capture.sink_error == "broken"


def test_sinks_that_fail_to_close_are_detached_quietly(tmp_path, capture):
    class Sticky(FileSink):
        def close(self) -> None:
            raise SinkError("cannot close")

    capture.attach_sink(Sticky(tmp_path / "s.log", 4096, 1))
    capture.detach_sink()
    assert capture.sink is None


# ------------------------------------------------- the background log file writer


def test_logging_threads_only_queue_entries_for_the_log_file(tmp_path, capture, buffer):
    gate = threading.Event()
    writers: set[int] = set()

    class Slow(FileSink):
        def write_many(self, entries: Iterable[LogEntry]) -> int:
            assert gate.wait(10)  # a disk that does not answer
            writers.add(threading.get_ident())
            return super().write_many(entries)

    sink = Slow(tmp_path / "slow.jsonl", 1 << 20, 1, line_format="jsonl")
    capture.attach_sink(sink)
    capture.start()
    for index in range(50):
        bn.log_info(f"m{index}")  # returns at once although the disk is stuck
    assert len(buffer) == 50 and sink.written == 0
    assert capture.flush_sink(timeout=0.01) is False  # not written yet
    gate.set()
    assert capture.flush_sink()
    assert sink.written == 50 and threading.get_ident() not in writers
    capture.detach_sink()
    with open(sink.path, encoding="utf-8") as handle:
        assert [json.loads(line)["message"] for line in handle] == [f"m{index}" for index in range(50)]


def test_swapping_sinks_on_one_path_under_load_never_falls_back(tmp_path, capture):
    path = tmp_path / "swap.log"
    capture.start()
    stop = threading.Event()

    def chatter() -> None:
        while not stop.is_set():
            capture.handle(0, 1, b"busy", b"load")
            stop.wait(0.0002)

    threads = [threading.Thread(target=chatter) for _ in range(4)]
    for thread in threads:
        thread.start()
    try:
        sinks = [FileSink(path, 1 << 28, 1, lock=True) for _ in range(20)]
        for sink in sinks:
            capture.attach_sink(sink)  # e.g. a settings change while other threads log
            for _ in range(1000):
                if capture.flush_sink() and sink.written:
                    break
                stop.wait(0.001)
            assert sink.written  # the other threads kept logging into it
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    assert capture.flush_sink()
    for sink in sinks:
        assert sink.path == str(path) and sink.fallback_reason is None
    assert sorted(os.listdir(tmp_path)) == ["swap.log", "swap.log.lock"]  # no swap.<pid>.log
    assert all(not sink.is_open for sink in sinks[:-1]) and sinks[-1].is_open
    capture.detach_sink()


def test_flushing_without_a_sink_and_closing_without_a_sink(capture):
    assert capture.flush_sink() and capture.sink_dropped == 0
    capture.start()
    bn.log.close_logs()  # no sink: nothing to close
    assert core.calls["close"] == 1


def test_a_sink_failure_seen_by_the_writer_reaches_the_capture(tmp_path, buffer, clock):
    reports = []
    capture = adapter.LogCapture(buffer, clock=clock, on_sink_error=reports.append)
    (tmp_path / "taken").mkdir()
    sink = FileSink(tmp_path / "taken", 4096, 1)
    capture.attach_sink(sink)
    capture.start()
    bn.log_info("x")
    capture.flush_sink()
    assert capture.sink is None and reports == [capture.sink_error] and not sink.is_open
    healthy = FileSink(tmp_path / "fine.log", 4096, 1)
    capture.attach_sink(healthy)  # a new sink after the failure is written again
    bn.log_info("y")
    assert capture.flush_sink() and healthy.written == 1 and capture.sink_error is None
    capture.detach_sink()
    capture.stop()


def test_a_snapshot_reads_the_entries_and_the_sequence_together(capture, buffer):
    capture.start()
    for index in range(3):
        bn.log_info(f"m{index}")
    entries, sequence = capture.snapshot()
    assert [entry.sequence for entry in entries] == [1, 2, 3] and sequence == 3
    recorded = []
    with capture.frozen():
        thread = threading.Thread(target=lambda: recorded.append(capture.handle(0, 1, b"late", b"")))
        thread.start()
        thread.join(0.05)
        assert thread.is_alive() and len(buffer) == 3 and capture.sequence == 3  # recording waits
    thread.join(10)
    assert recorded[0] is not None and recorded[0].sequence == 4 and capture.snapshot()[1] == 4
