"""The controller behind the commands, driven through the fake Binary Ninja API."""

from __future__ import annotations

import json
import os
import threading
import time
import types

import binaryninja as bn
import pytest

from log_timeline import bn_adapter as adapter
from log_timeline import plugin
from log_timeline.core.config import GROUP, GROUP_TITLE, SETTINGS
from log_timeline.core.exporters import to_csv, to_json, to_jsonl, to_text
from log_timeline.core.filters import LogFilter
from log_timeline.core.importers import from_csv, from_json, from_jsonl, from_text
from log_timeline.core.models import LogEntry

pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")

HOUR = 3600


def register_settings() -> None:
    settings = bn.Settings()
    settings.register_group(GROUP, GROUP_TITLE)
    for spec in SETTINGS:
        settings.register_setting(spec.key, json.dumps(spec.schema()))


def set_setting(name: str, value: object) -> None:
    bn.Settings.values[f"{GROUP}.{name}"] = value


@pytest.fixture
def make_controller(clock):
    created: list[plugin.Controller] = []

    def make(core_loader=adapter.load_core, **settings: object) -> plugin.Controller:
        register_settings()
        for name, value in settings.items():
            set_setting(name, value)
        controller = plugin.Controller(
            clock=clock,
            monotonic=type(clock)(start=500.0, step=clock.step),  # in step with the wall clock
            local_offset=lambda timestamp: HOUR,
            core_loader=core_loader,
        )
        controller.startup()
        created.append(controller)
        return controller

    yield make
    for controller in created:
        controller.shutdown()


@pytest.fixture
def controller(make_controller) -> plugin.Controller:
    return make_controller()


def last_report() -> dict:
    assert bn.reports, "no report was shown"
    return bn.reports[-1]


def body_lines(report: dict) -> list[str]:
    header, _, body = report["contents"].partition("\n\n")
    return body.splitlines()


# ------------------------------------------------------------- capture


def test_startup_starts_capturing(controller):
    assert controller.capture.active and controller.can_pause() and not controller.can_resume()
    bn.log_info("hello", "Test")
    me = threading.get_ident()
    assert controller.buffer.entries() == [LogEntry(1_700_000_000.25, "INFO", "Test", "hello", "0", thread=me, sequence=1)]
    assert controller.origin == 1_700_000_000.0


def test_capture_on_startup_can_be_turned_off(make_controller):
    controller = make_controller(captureOnStartup=False)
    assert not controller.capture.active and controller.can_resume()
    bn.log_info("not captured")
    assert controller.resume() is True
    assert [entry.message for entry in controller.buffer.entries()] == ["Capture resumed"]
    assert controller.resume() is False


def test_pause_and_resume(controller):
    bn.log_info("before")
    assert controller.pause() is True
    assert not controller.capture.active and controller.can_resume() and not controller.can_pause()
    bn.log_info("while paused")
    assert controller.pause() is False
    controller.resume()
    bn.log_info("after")
    assert [entry.message for entry in controller.buffer.entries()] == ["before", "Capture paused", "Capture resumed", "after"]


def test_capture_unavailable(make_controller):
    def unavailable():
        raise adapter.CaptureUnavailable("no listener API")

    controller = make_controller(core_loader=unavailable)
    assert controller.unavailable == "no listener API"
    assert not controller.can_resume() and not controller.can_pause()
    assert bn.log.find("warn", "Log capture is unavailable: no listener API")
    assert controller.status_lines()[0].startswith("Capture: unavailable (no listener API)")


def test_clear_entries(controller):
    for index in range(3):
        bn.log_info(f"m{index}")
    assert controller.has_entries()
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
    controller.clear_entries()
    assert [entry.message for entry in controller.buffer.entries()] == ["Cleared 3 captured entries"]
    question = bn.message_boxes[-1]
    assert question["buttons"] == bn.MessageBoxButtonSet.YesNoButtonSet
    assert question["text"].startswith("Remove all 3 captured entries from the timeline?")
    assert "cannot be undone" in question["text"]


# ------------------------------------------------------------- settings


def test_settings_are_applied(controller):
    set_setting("capacity", 250)
    set_setting("minimumLevel", "error")
    set_setting("includeStackTraces", False)
    config = controller.refresh_settings()
    assert config.capacity == 250 and controller.buffer.max_size == 250
    assert controller.capture.min_level == "ERROR" and controller.config.include_stack_traces is False


def test_invalid_settings_are_reported_once(controller):
    set_setting("capacity", 5)
    set_setting("minimumLevel", "verbose")
    controller.refresh_settings()
    controller.refresh_settings()
    warnings = bn.log.find("warn", "Invalid setting")
    assert warnings == [
        "Invalid setting: log_timeline.capacity: 5 is out of range, using 100",
        "Invalid setting: log_timeline.minimumLevel: unknown value 'verbose', using 'info'",
    ]
    assert controller.buffer.max_size == 100


# ---------------------------------------------------------------- reports


def test_show_timeline_report(controller):
    bn.log_info("first", "A")
    bn.log.Logger(3, "B").log_error("second\nline two")
    controller.show_timeline()
    report = last_report()
    assert report["title"] == "Log Timeline"
    header = report["contents"].split("\n\n")[0].splitlines()
    assert header == [
        "2 entries (no filter)",
        "Capture: running; minimum level INFO; capacity 10000; 0 evicted",
        "Log file: off",
    ]
    assert body_lines(report) == [
        "2023-11-14T23:13:20.250+01:00 INFO    #0 [A] first",
        "2023-11-14T23:13:20.500+01:00 ERROR   #3 [B] second",
        "    line two",
    ]
    assert bn.BackgroundTaskThread.started  # the rendering ran in a background task


@pytest.mark.parametrize(
    "style, first",
    [
        ("utc", "2023-11-14T22:13:20.250Z INFO    #0 [A] first"),
        ("relative", "    +0.250s INFO    #0 [A] first"),
        ("local", "2023-11-14T23:13:20.250+01:00 INFO    #0 [A] first"),
    ],
)
def test_timestamp_styles(make_controller, style, first):
    controller = make_controller(timestampFormat=style)
    bn.log_info("first", "A")
    controller.show_timeline()
    assert body_lines(last_report())[0] == first


def test_empty_timeline(controller):
    controller.show_timeline()
    assert last_report()["contents"].endswith("\n\nNo entries.\n")
    assert last_report()["contents"].startswith("0 entries (no filter)\n")


def test_report_limit_shows_the_newest_entries(make_controller):
    controller = make_controller(reportLimit=100)
    for index in range(150):
        bn.log_info(f"message {index}")
    controller.show_timeline()
    contents = last_report()["contents"]
    assert contents.startswith("150 entries (no filter)\nShowing the newest 100;")
    lines = body_lines(last_report())
    assert len(lines) == 100 and lines[0].endswith("message 50") and lines[-1].endswith("message 149")


def test_status_lines_report_evictions_and_failures(make_controller, monkeypatch):
    controller = make_controller(capacity=100)
    for index in range(130):
        bn.log_info(f"m{index}")
    monkeypatch.setattr(controller.capture, "_clock", lambda: float("nan"))
    bn.log_info("lost")
    status = controller.status_lines()
    assert status[0] == "Capture: running; minimum level INFO; capacity 100; 30 evicted"
    assert status[1].startswith("Messages not recorded: 1 (last error: ValueError: a timestamp must be finite)")


def test_timeline_for_the_current_view(controller, tmp_path):
    view = bn.FakeBinaryView(b"\x00" * 8, file=bn.FakeFileMetadata(str(tmp_path / "sample.bin")))
    other = bn.FakeBinaryView(b"\x00" * 8)
    bn.log.Logger(view.file.session_id, "Analysis").log_info("mine")
    bn.log.Logger(other.file.session_id, "Analysis").log_info("other view")
    bn.log_warn("global")
    assert controller.has_session(view)
    controller.show_timeline(view)
    report = last_report()
    assert report["title"] == "Log Timeline: sample.bin"
    assert [line.split("] ")[1] for line in body_lines(report)] == ["mine", "global"]
    # the view restriction is named as such, not presented as the user's filter
    assert report["contents"].startswith("2 of 3 entries are from sample.bin and global messages (no filter)\n")
    controller.filter = LogFilter("warning")
    controller.show_timeline(view)
    assert last_report()["contents"].startswith("1 of 3 entries from sample.bin and global messages matches the filter: levels WARNING\n")
    assert f"Sessions: #0 (global), #{view.file.session_id} sample.bin" not in report["contents"]  # #0 has no file
    assert f"Sessions: #{view.file.session_id} sample.bin" in report["contents"]


def test_timeline_for_a_view_without_a_session(controller):
    broken = types.SimpleNamespace()
    assert not controller.has_session(broken)
    controller.show_timeline(broken)
    assert bn.reports == []
    assert bn.message_boxes[-1]["text"] == "This view has no log session."
    unnamed = types.SimpleNamespace(file=types.SimpleNamespace(session_id=4, filename=""))
    controller.show_timeline(unnamed)
    assert last_report()["title"] == "Log Timeline"


# ---------------------------------------------------------------- filters


def form_answer(
    levels: str = "",
    logger: str = "",
    message: str = "",
    sessions: str = "",
    ignore_case: bool = True,
    **extra: object,
) -> dict:
    prompts = dict(adapter.FILTER_FIELDS)
    flags = {key: prompt for key, prompt, _ in adapter.FILTER_FLAGS}
    answer = {
        prompts["levels"]: levels,
        prompts["logger"]: logger,
        prompts["message"]: message,
        prompts["sessions"]: sessions,
        adapter.CASE_FIELD: ignore_case,
    }
    for key, value in extra.items():
        answer[prompts[key] if key in prompts else flags[key]] = value
    return answer


def test_set_filter_and_show_the_matching_entries(controller):
    bn.log_info("disk ok")
    bn.log_warn("Disk almost full")
    bn.log_error("network down")
    bn.queue_answers("get_form_input", form_answer(levels="warning+", message="disk"))
    controller.edit_filter()
    assert controller.has_filter()
    assert controller.filter.levels == {"WARNING", "ERROR", "ALERT"} and controller.filter.message_regex == "disk"
    report = last_report()
    assert report["contents"].startswith("1 of 4 entries matches the filter: levels WARNING, ERROR, ALERT; message /disk/i")
    assert [line.split("] ")[1] for line in body_lines(report)] == ["Disk almost full"]
    controller.clear_filter()
    assert not controller.has_filter() and controller.filter.is_empty
    assert bn.log.find("info", "Filter cleared")
    assert last_report()["contents"].startswith("5 entries (no filter)")  # Clear Filter shows the timeline again too


def test_the_filter_form_shows_the_current_filter(controller):
    bn.queue_answers("get_form_input", form_answer(levels="info,error", logger="Bin*", sessions="3, 1", ignore_case=False))
    controller.edit_filter()
    controller.edit_filter()  # cancelled
    _, (_, fields) = bn.prompts[-1]
    assert [default for _, _, default in fields] == ["info,error", "Bin*", "", "", "1,3", "", "", "", False, True, False]
    assert not controller.filter.ignore_case


def test_an_invalid_filter_is_refused(controller):
    bn.queue_answers("get_form_input", form_answer(levels="loud"))
    controller.edit_filter()
    assert controller.filter.is_empty and bn.reports == []
    assert bn.message_boxes[-1]["text"].startswith("The filter was not changed: unknown level 'loud'")
    bn.queue_answers("get_form_input", form_answer(message="(unclosed"))
    controller.edit_filter()
    assert "invalid message regex" in bn.message_boxes[-1]["text"]


def test_cancelling_the_filter_form_changes_nothing(controller):
    controller.edit_filter()
    assert controller.filter.is_empty and bn.reports == [] and bn.message_boxes == []


# ----------------------------------------------------------------- exports


@pytest.mark.parametrize(
    "fmt, reader",
    [("json", from_json), ("jsonl", from_jsonl), ("csv", from_csv), ("text", None)],
)
def test_export_writes_the_filtered_timeline(controller, tmp_path, fmt, reader):
    bn.log_info("kept? no")
    bn.log_error("=1+1 kept")
    bn.log_alert("also kept")
    controller.filter = LogFilter("error+")
    expected = controller.filter.apply(controller.buffer.entries())
    path = str(tmp_path / f"export.{fmt}")
    bn.queue_answers("get_save_filename_input", path)
    controller.export(fmt)
    with open(path, "rb") as handle:
        data = handle.read()
    if reader is None:
        text = data.decode("utf-8")
        header, body = text.split("\n", 4)[:4], text.split("\n", 4)[4]
        assert header == [
            "# Log Timeline export of the captured entries",
            "# Exported: 2023-11-14T23:13:21.250+01:00",
            "# 2 of 3 entries; filter: levels ERROR, ALERT",
            "2023-11-14T23:13:20.500+01:00 ERROR   #0 [-] =1+1 kept",
        ][:3] + [header[3]]
        assert text.endswith(to_text(expected, utc_offset=lambda timestamp: HOUR))
        # thread ids are not shown by default, so the text has none; everything else comes back
        assert from_text(data) == [LogEntry(e.timestamp, e.level, e.logger, e.message, e.session) for e in expected]
    else:
        assert reader(data) == expected
    label = plugin.EXPORTS[fmt][0]
    what = "2 of 3 entries (filter: levels ERROR, ALERT)"
    assert bn.prompts[0] == ("get_save_filename_input", (f"Export {what} as {label}", plugin.EXPORTS[fmt][1], f"log-timeline.{plugin.EXPORTS[fmt][2]}"))
    done = f"Exported {what} to {path} ({len(data):,} bytes)."
    assert bn.log.find("info", done) and bn.message_boxes[-1]["text"] == done


def test_text_exports_use_the_timestamp_style(make_controller, tmp_path):
    controller = make_controller(timestampFormat="relative")
    bn.log_info("x")
    path = str(tmp_path / "t.txt")
    bn.queue_answers("get_save_filename_input", path)
    controller.export("text")
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    assert text.endswith("\n    +0.250s INFO    #0 [-] x\n")
    assert "# Time origin: 2023-11-14T22:13:20.000000Z (relative times count from here)\n" in text
    assert from_text(text)[0].timestamp == 1_700_000_000.25  # the origin makes relative times absolute again


def test_relative_text_exports_round_trip_after_the_wall_clock_jumps(make_controller, clock, tmp_path):
    controller = make_controller(timestampFormat="relative")
    bn.log_info("before")
    clock.now += 8 * HOUR  # the wall clock is adjusted; the monotonic clock is not
    bn.log_info("after")
    captured = [entry.timestamp for entry in controller.buffer.entries()]
    path = str(tmp_path / "t.txt")
    bn.queue_answers("get_save_filename_input", path)
    controller.export("text")
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    # The header origin plus each written offset gives back every captured timestamp.
    assert [entry.timestamp for entry in from_text(text)] == captured


def test_export_can_be_cancelled(controller, tmp_path):
    bn.log_info("something to export")
    controller.export("json")  # the save dialog is cancelled
    assert bn.prompts[-1][0] == "get_save_filename_input"
    assert not any(name.startswith("export") for name in os.listdir(tmp_path))
    assert bn.message_boxes == []


def test_export_failures_are_shown(controller, tmp_path):
    bn.log_info("something to export")
    path = str(tmp_path / "missing" / "export.json")
    bn.queue_answers("get_save_filename_input", path)
    controller.export("json")
    assert bn.message_boxes[-1]["text"].startswith("The export failed: cannot write")
    assert bn.message_boxes[-1]["icon"] == bn.MessageBoxIcon.ErrorIcon


# ------------------------------------------------------------ saved files

SAVED = [
    LogEntry(1_000_000_000.0, "info", "Saved", "first", "1"),
    LogEntry(1_000_000_001.5, "error", "Saved", "second", "1"),
]


@pytest.mark.parametrize(
    "name, writer, label",
    [("t.json", to_json, "JSON"), ("t.jsonl", to_jsonl, "JSON Lines"), ("t.csv", to_csv, "CSV"), ("timeline.log.1", to_jsonl, "JSON Lines")],
)
def test_open_saved_timeline(make_controller, tmp_path, name, writer, label):
    controller = make_controller(timestampFormat="relative")
    path = tmp_path / name
    path.write_text(writer(SAVED), encoding="utf-8", newline="")
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    report = last_report()
    assert report["title"] == f"Log Timeline: {name}"
    assert report["contents"].splitlines()[:2] == ["2 entries (no filter)", f"Source: {path} ({label})"]
    assert body_lines(report) == ["    +0.000s INFO    #1 [Saved] first", "    +1.500s ERROR   #1 [Saved] second"]
    assert bn.prompts[0] == ("get_open_filename_input", ("Open a saved log timeline", plugin.OPEN_FILTER))


def test_open_saved_applies_the_filter(controller, tmp_path):
    path = tmp_path / "t.json"
    path.write_text(to_json(SAVED), encoding="utf-8")
    controller.filter = LogFilter("error")
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    assert last_report()["contents"].startswith("1 of 2 entries matches the filter: levels ERROR")


def test_open_saved_empty_file(controller, tmp_path):
    path = tmp_path / "empty.jsonl"
    path.write_bytes(b"")
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    assert last_report()["contents"].endswith("No entries.\n")


@pytest.mark.parametrize(
    "content, message",
    [
        (b"not a timeline", "unrecognized format"),
        (b'{"format": "log-timeline", "entries": [{"level": "info"}]}', "entry 1: missing 'timestamp'"),
        (b"\xff\xfe[\x00]\x00", "UTF-16"),
    ],
)
def test_open_saved_reports_parse_errors(controller, tmp_path, content, message):
    path = tmp_path / "bad.txt"
    path.write_bytes(content)
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    assert bn.reports == []
    text = bn.message_boxes[-1]["text"]
    assert text.startswith(f"Cannot open {path}: ") and message in text


def test_open_saved_missing_and_oversized_files(controller, tmp_path, monkeypatch):
    bn.queue_answers("get_open_filename_input", str(tmp_path / "missing.json"))
    controller.open_saved()
    assert bn.message_boxes[-1]["text"].startswith(f"Cannot open {tmp_path / 'missing.json'}")
    path = tmp_path / "big.json"
    path.write_text(to_json(SAVED), encoding="utf-8")
    monkeypatch.setattr(plugin, "MAX_OPEN_BYTES", 10)
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    assert "larger than 10 bytes" in bn.message_boxes[-1]["text"]


def test_open_saved_can_be_cancelled(controller):
    controller.open_saved()
    assert bn.reports == [] and bn.BackgroundTaskThread.started == []


# ---------------------------------------------------------------- log file


def test_log_file_in_the_user_folder(make_controller, tmp_path):
    controller = make_controller(**{"fileSink.enabled": True})
    bn.log_info("to the file", "F")
    sink = controller.capture.sink
    assert sink is not None
    assert sink.path == os.path.join(str(tmp_path / "bn-user"), "log-timeline", "timeline.log")
    assert controller.capture.flush_sink()
    with open(sink.path, encoding="utf-8") as handle:
        assert handle.read() == "2023-11-14T23:13:20.250000+01:00 INFO    #0 [F] to the file\n"  # log files keep microseconds
    assert controller.status_lines()[-1] == f"Log file: {sink.path} (text)"


def test_log_file_follows_the_settings(make_controller, tmp_path):
    controller = make_controller(**{"fileSink.enabled": True, "fileSink.format": "jsonl", "timestampFormat": "utc"})
    first = controller.capture.sink
    assert first is not None and first.path.endswith(os.path.join("log-timeline", "timeline.jsonl"))
    controller.refresh_settings()
    assert controller.capture.sink is first  # unchanged settings keep the sink
    custom = str(tmp_path / "custom" / "my.log")
    set_setting("fileSink.path", custom)
    set_setting("fileSink.format", "text")
    set_setting("fileSink.maxBytes", 4096)
    set_setting("fileSink.rotationCount", 0)
    controller.refresh_settings()
    second = controller.capture.sink
    assert second is not first and second.path == os.path.abspath(custom)
    assert (second.max_size, second.rotation_count, second.line_format) == (4096, 0, "text")
    bn.log_info("utc")
    assert controller.capture.flush_sink()
    with open(second.path, encoding="utf-8") as handle:
        assert "\n2023-11-14T22:13:20.500000Z INFO    #0 [-] utc\n" in handle.read()  # UTC, as configured
    set_setting("fileSink.enabled", False)
    controller.refresh_settings()
    assert controller.capture.sink is None and not second.is_open
    assert controller.status_lines()[-1] == "Log file: off"
    controller.refresh_settings()


def test_a_failing_log_file_is_reported_later(make_controller, tmp_path):
    target = tmp_path / "taken"
    target.mkdir()
    controller = make_controller(**{"fileSink.enabled": True, "fileSink.path": str(target)})
    bn.log_info("triggers the failure")
    controller.capture.flush_sink()  # the writer thread meets the failure
    assert controller.capture.sink is None
    assert controller.status_lines()[-1].startswith("Log file: stopped (cannot write")
    assert not bn.log.find("warn", "The log file was stopped")  # not from inside the log callback
    assert bn.run_pending_jobs() == 1
    warning = bn.log.find("warn", "The log file was stopped")
    assert len(warning) == 1 and "cannot write" in warning[0]
    assert controller.buffer.entries()[-1].message == warning[0]  # captured like any message
    controller.refresh_settings()
    assert controller.capture.sink is None  # not retried until the settings change
    set_setting("fileSink.path", str(tmp_path / "fine.log"))
    controller.refresh_settings()
    assert controller.capture.sink is not None


def test_log_file_without_a_user_folder(make_controller):
    bn.set_user_directory(None)
    controller = make_controller(**{"fileSink.enabled": True})
    assert controller.capture.sink is None
    assert bn.log.find("warn", "The log file is off: no user folder is known")


def test_log_file_settings_rejected_by_the_sink(make_controller, monkeypatch):
    def refuse(*args: object, **kwargs: object) -> None:
        raise ValueError("refused path")

    monkeypatch.setattr(plugin, "FileSink", refuse)
    controller = make_controller(**{"fileSink.enabled": True})
    assert controller.capture.sink is None
    assert bn.log.find("warn", "The log file is off: refused path")


def test_shutdown_stops_everything(make_controller, monkeypatch):
    controller = make_controller(**{"fileSink.enabled": True})
    bn.log_info("x")
    sink = controller.capture.sink
    controller.shutdown()
    assert not controller.capture.active and controller.capture.sink is None and not sink.is_open
    controller.shutdown()

    def broken() -> bool:
        raise RuntimeError("cannot stop")

    monkeypatch.setattr(controller.capture, "stop", broken)
    controller.shutdown()  # errors are swallowed at exit


# ------------------------------------------------------------- helpers


def test_local_utc_offset(monkeypatch):
    offset = plugin.local_utc_offset(time.time())
    assert isinstance(offset, int) and offset % 60 == 0 and abs(offset) <= 86_340

    def fake_localtime(gmtoff: object):
        return lambda timestamp: types.SimpleNamespace(tm_gmtoff=gmtoff)

    for gmtoff, expected in [(3601, 3600), (-3601, -3600), (19_800, 19_800), (None, 0), (True, 0), (90_000, 0)]:
        monkeypatch.setattr(time, "localtime", fake_localtime(gmtoff))
        assert plugin.local_utc_offset(0) == expected, gmtoff
    for error in (OverflowError, OSError, ValueError):

        def failing(timestamp: float, error: type = error) -> None:
            raise error

        monkeypatch.setattr(time, "localtime", failing)
        assert plugin.local_utc_offset(-1e12) == 0


def test_guards():
    def broken(*args: object) -> None:
        raise RuntimeError("deliberate")

    guarded = plugin._guard(broken)
    assert guarded.__wrapped__ is broken
    assert guarded(1, 2) is None
    errors = bn.log.find("error")
    assert len(errors) == 1 and errors[0].startswith("Unexpected error:\nTraceback") and "deliberate" in errors[0]
    assert plugin._guard_valid(broken)(object()) is False
    assert plugin._guard_valid(lambda: 1)() is True


def test_global_commands_fall_back_to_view_commands(monkeypatch):
    monkeypatch.delattr(bn.PluginCommand, "register_global")
    calls = []
    plugin._register_command("global", "X\\Y", "d", lambda: calls.append("run"), lambda: False)
    plugin._register_command("global", "X\\Z", "d", lambda: calls.append("other"), None)
    entry = bn.PluginCommand.find("X\\Y")
    assert entry["kind"] == "view"
    entry["action"](object())
    assert calls == ["run"] and entry["is_valid"](object()) is False
    assert bn.PluginCommand.find("X\\Z")["is_valid"] is None


def test_register_and_run_every_command(monkeypatch, tmp_path):
    monkeypatch.setattr(plugin, "_REGISTERED", False)
    monkeypatch.setattr(plugin, "_CONTROLLER", None)
    exits = []
    monkeypatch.setattr(plugin.atexit, "register", exits.append)
    assert plugin.controller() is None
    assert plugin.register() is True
    target = plugin.controller()
    assert target is not None and target.capture.active
    assert exits == [target.shutdown]
    names = bn.PluginCommand.names()
    assert names == [plugin.MENU + name for _, name, _, _, _ in plugin.COMMANDS]
    assert plugin.register() is False and bn.PluginCommand.names() == names
    bn.log_info("hello")
    bn.PluginCommand.run("Log Timeline\\Show Timeline")
    assert last_report()["title"] == "Log Timeline"
    path = str(tmp_path / "x.csv")
    bn.queue_answers("get_save_filename_input", path)
    bn.PluginCommand.run("Log Timeline\\Export\\CSV...")
    assert os.path.exists(path)
    assert bn.PluginCommand.valid("Log Timeline\\Pause Capture") is True
    assert bn.PluginCommand.valid("Log Timeline\\Resume Capture") is False
    assert bn.PluginCommand.valid("Log Timeline\\Clear Filter") is False
    view = bn.FakeBinaryView(b"")
    assert bn.PluginCommand.valid("Log Timeline\\Show Timeline for Current View", view) is True
    assert bn.PluginCommand.valid("Log Timeline\\Show Timeline for Current View", object()) is False
    bn.PluginCommand.run("Log Timeline\\Pause Capture")
    assert not target.capture.active
    bn.PluginCommand.run("Log Timeline\\Resume Capture")
    assert target.capture.active
    assert not bn.log.find("error")
    target.shutdown()


def test_register_survives_a_failing_startup(monkeypatch):
    monkeypatch.setattr(plugin, "_REGISTERED", False)
    monkeypatch.setattr(plugin, "_CONTROLLER", None)
    monkeypatch.setattr(plugin.atexit, "register", lambda func: None)

    def broken(self: plugin.Controller) -> None:
        raise RuntimeError("startup failed")

    monkeypatch.setattr(plugin.Controller, "startup", broken)
    assert plugin.register() is True
    assert len(bn.PluginCommand.registered) == len(plugin.COMMANDS)
    assert "startup failed" in bn.log.find("error")[0]


@pytest.mark.parametrize("command", plugin.COMMANDS, ids=[name for _, name, _, _, _ in plugin.COMMANDS])
def test_every_command_reads_the_settings_first(controller, command):
    kind, _, _, method, _ = command
    set_setting("capacity", 321)
    action = plugin._method(controller, method)
    if kind == "view":
        action(bn.FakeBinaryView(b""))
    else:
        action()
    assert controller.buffer.max_size == 321 and controller.config.capacity == 321


def test_the_timeline_has_a_memory_budget(controller):
    from log_timeline.core.config import MEMORY_BUDGET_CHARS

    assert controller.buffer.max_chars == MEMORY_BUDGET_CHARS == 256 * 1024 * 1024


def test_status_of_a_paused_capture(controller):
    controller.pause()
    assert controller.status_lines()[0] == "Capture: paused; minimum level INFO; capacity 10000; 0 evicted"
