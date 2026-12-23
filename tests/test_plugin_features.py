"""The commands and behaviour added on top of the basic timeline (driven through the fake API)."""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

import binaryninja as bn
import pytest

from log_timeline import bn_adapter as adapter
from log_timeline import files as files_module
from log_timeline import plugin
from log_timeline.core.config import GROUP, GROUP_TITLE, SETTINGS
from log_timeline.core.exporters import to_csv, to_json, to_jsonl, to_text
from log_timeline.core.filters import LogFilter
from log_timeline.core.importers import from_csv, from_json, from_jsonl
from log_timeline.core.models import LogEntry, entry_weight
from log_timeline.core.ringbuffer import RingBuffer

pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")

HOUR = 3600
YES = bn.MessageBoxButtonResult.YesButton
NO = bn.MessageBoxButtonResult.NoButton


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

    def make(**settings: object) -> plugin.Controller:
        register_settings()
        for name, value in settings.items():
            set_setting(name, value)
        controller = plugin.Controller(
            clock=clock, monotonic=type(clock)(start=500.0, step=clock.step), local_offset=lambda timestamp: HOUR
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


def header(report: dict) -> list[str]:
    return report["contents"].split("\n\n")[0].splitlines()


def body(report: dict) -> list[str]:
    return report["contents"].split("\n\n", 1)[1].splitlines()


def messages(report: dict) -> list[str]:
    return [line.split("] ", 1)[1] for line in body(report) if "] " in line]


def last_prompt(kind: str) -> tuple:
    return [details for name, details in bn.prompts if name == kind][-1]


# --------------------------------------------------------------- new entries


def test_show_new_entries(controller):
    assert not controller.has_new_entries()
    controller.show_new_entries()
    assert bn.message_boxes[-1]["text"] == "No new entries were captured since the last timeline report."
    bn.log_info("first")
    controller.show_timeline()
    assert not controller.has_new_entries()
    bn.log_info("second")
    bn.log_warn("third")
    assert controller.has_new_entries()
    controller.show_new_entries()
    report = last_report()
    assert report["title"] == "Log Timeline (new entries)"
    assert header(report)[0] == "2 new entries (no filter)" and messages(report) == ["second", "third"]
    assert not controller.has_new_entries()
    bn.log_info("fourth")
    controller.filter = LogFilter("warning+")
    controller.show_new_entries()
    assert header(last_report())[0] == "0 of 1 new entries match the filter: levels WARNING, ERROR, ALERT"


# ------------------------------------------------------------ pause markers


def test_pauses_are_recorded_whatever_the_minimum_level(make_controller):
    controller = make_controller(minimumLevel="error")
    bn.log_info("ignored")
    controller.pause()
    controller.resume()
    assert [entry.message for entry in controller.buffer.entries()] == ["Capture paused", "Capture resumed"]
    assert bn.log.find("info", "Capture paused") == ["Capture paused"]  # logged once, recorded once
    assert len(controller.pauses) == 1 and controller.pauses[0][1] is not None
    controller.pause()
    controller.show_timeline()
    line = [text for text in header(last_report()) if text.startswith("Capture was paused")]
    assert line and line[0].endswith("to now") and "; " in line[0]


def test_pause_history_is_bounded(controller):
    for _ in range(plugin.MAX_PAUSES + 5):
        controller.pause()
        controller.resume()
    assert len(controller.pauses) == plugin.MAX_PAUSES


# -------------------------------------------------------------------- clear


def test_clear_asks_first_and_can_be_declined(controller):
    bn.log_info("keep me")
    bn.queue_answers("show_message_box", NO)
    controller.clear_entries()
    assert [entry.message for entry in controller.buffer.entries()] == ["keep me"]


def test_clear_resets_the_statistics_and_the_origin(make_controller, clock):
    controller = make_controller(capacity=100, timestampFormat="relative")
    for index in range(120):
        bn.log_info(f"m{index}")
    assert controller.buffer.evicted == 20
    bn.queue_answers("show_message_box", YES)
    controller.clear_entries()
    assert controller.buffer.evicted == 0 and controller.origin_reason == "when the entries were cleared"
    assert not controller.has_new_entries() or controller.capture.sequence == controller.cursor + 1
    controller.show_timeline()
    report = last_report()
    assert "0 evicted" in header(report)[1]
    assert any(text.startswith("Relative times count from") and "cleared" in text for text in header(report))
    assert body(report)[0].lstrip().startswith("+0.250s")  # counted from the clear


def test_clearing_an_empty_timeline_says_so(controller):
    controller.clear_entries()
    assert bn.message_boxes[-1]["text"] == "There are no captured entries to clear."
    assert [entry.message for entry in controller.buffer.entries()] == ["There are no captured entries to clear."]


def test_clear_without_a_ui_needs_no_confirmation(controller):
    bn.log_info("x")
    bn.set_ui_enabled(False)
    controller.clear_entries()
    assert [entry.message for entry in controller.buffer.entries()] == ["Cleared 1 captured entry"]


# ------------------------------------------------------------ report header


def test_level_note_when_the_filter_wants_uncaptured_levels(controller):
    controller.filter = LogFilter("debug,error")
    controller.show_timeline()
    assert "Note: DEBUG messages are not captured (log_timeline.minimumLevel is info)." in header(last_report())
    controller.filter = LogFilter("error")
    controller.show_timeline()
    assert not any(text.startswith("Note:") for text in header(last_report()))
    controller.filter = LogFilter(message_regex="x")
    controller.show_timeline()
    assert not any(text.startswith("Note:") for text in header(last_report()))


def test_session_names_come_from_view_events(controller, tmp_path):
    view = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "target.exe")))
    adapter.register_view_listener(controller.note_view)
    bn.BinaryViewEvent.notify(view)
    session = str(view.file.session_id)
    assert controller.sessions == {session: "target.exe"}
    bn.log.Logger(view.file.session_id, "Analysis").log_info("analysed")
    controller.show_timeline()
    assert f"Sessions: #{session} target.exe" in header(last_report())
    assert controller.session_label("0") == "#0 (global)" and controller.session_label("99") == "#99"
    controller.note_view(object())  # views without a session or a name are ignored
    assert len(controller.sessions) == 1


def test_known_sessions_are_bounded_and_listed_briefly(controller):
    for number in range(plugin.MAX_KNOWN_SESSIONS + 3):
        controller.note_view(type("V", (), {"file": type("F", (), {"session_id": number + 1, "filename": f"f{number}.bin"})()})())
    assert len(controller.sessions) == plugin.MAX_KNOWN_SESSIONS
    for number in range(12):
        bn.log.Logger(200 + number, "x").log_info("m")
    controller.show_timeline()
    line = [text for text in header(last_report()) if text.startswith("Sessions:")][0]
    assert line.endswith("and 2 more")


def test_one_matching_entry_is_singular(controller):
    bn.log_error("only")
    controller.filter = LogFilter("error")
    controller.show_timeline()
    assert header(last_report())[0] == "1 of 1 entries matches the filter: levels ERROR"
    controller.filter = LogFilter()
    controller.show_timeline()
    assert header(last_report())[0] == "1 entry (no filter)"


def test_microseconds_and_threads_in_reports(make_controller):
    controller = make_controller(timestampPrecision="microseconds", showThreads=True)
    bn.log_info("x", "A")
    controller.show_timeline()
    assert body(last_report())[0] == f"2023-11-14T23:13:20.250000+01:00 INFO    #0 T{threading.get_ident()} [A] x"


def test_stack_traces_can_be_hidden_in_reports(make_controller):
    controller = make_controller(includeStackTraces=False)
    bn.log.log_with_traceback(bn.LogLevel.ErrorLog, "boom", "x", stack_trace="Trace\n")
    controller.show_timeline()
    assert body(last_report()) == ["2023-11-14T23:13:20.250+01:00 ERROR   #0 [x] boom"]
    set_setting("includeStackTraces", True)
    controller.show_timeline()
    assert body(last_report())[1:2] == ["    | Trace"]  # captured all along


# ---------------------------------------------------------------- settings


def test_changed_settings_are_announced_but_not_at_load(make_controller):
    controller = make_controller(capacity=500)
    assert not bn.log.find("info", "Settings applied")
    set_setting("minimumLevel", "warning")
    set_setting("showThreads", True)
    controller.refresh_settings()
    assert bn.log.find("info", "Settings applied") == [
        'Settings applied: log_timeline.minimumLevel = "WARNING", log_timeline.showThreads = true'
    ]
    controller.refresh_settings()
    assert len(bn.log.find("info", "Settings applied")) == 1


def test_settings_are_applied_only_once_they_settle(make_controller):
    controller = make_controller()
    for _ in range(3):
        bn.log_info("keep")
    set_setting("capacity", 1)  # on the way to 1000 while the number is typed
    controller.poll_settings()
    assert controller.buffer.max_size == 10_000 and len(controller.buffer) == 3
    set_setting("capacity", 1000)
    controller.poll_settings()
    assert controller.buffer.max_size == 10_000
    controller.poll_settings()
    assert controller.buffer.max_size == 1000
    assert [entry.message for entry in controller.buffer.entries()].count("keep") == 3  # nothing was evicted
    assert bn.log.find("info", "Settings applied: log_timeline.capacity = 1000")
    controller.poll_settings()  # nothing changed since: nothing to do
    assert len(bn.log.find("info", "Settings applied")) == 1


def test_settings_are_applied_without_a_command(make_controller):
    controller = make_controller()
    controller.start_watching(0.01)
    controller.start_watching(0.01)  # only one watcher
    set_setting("capacity", 777)
    deadline = time.monotonic() + 5
    while controller.buffer.max_size != 777 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert controller.buffer.max_size == 777
    watcher = controller._watcher
    controller.shutdown()
    assert controller._watcher is None and watcher is not None and not watcher.running


# ----------------------------------------------------------------- log file


def test_restart_log_file(make_controller, tmp_path):
    target = tmp_path / "taken"
    target.mkdir()
    controller = make_controller(**{"fileSink.enabled": True, "fileSink.path": str(target)})
    bn.log_info("fails")
    controller.capture.flush_sink()
    assert controller.sink_stopped()
    assert "use Log Timeline > Restart Log File" in controller.status_lines()[-1]
    bn.run_pending_jobs()
    assert "Restart Log File" in bn.log.find("warn", "The log file was stopped")[0]
    controller.restart_log_file()
    bn.log_info("fails again")
    controller.capture.flush_sink()
    assert controller.sink_stopped()
    os.rmdir(target)
    controller.restart_log_file()
    assert not controller.sink_stopped() and controller.capture.sink is not None
    assert bn.log.find("info", f"Writing the log file again: {target}")
    set_setting("fileSink.enabled", False)
    controller.restart_log_file()
    assert bn.message_boxes[-1]["text"].startswith("The log file is off.")


def test_resume_retries_a_stopped_log_file(make_controller, tmp_path):
    target = tmp_path / "taken"
    target.mkdir()
    controller = make_controller(**{"fileSink.enabled": True, "fileSink.path": str(target)})
    bn.log_info("fails")
    controller.capture.flush_sink()
    assert controller.sink_stopped()
    controller.pause()
    os.rmdir(target)
    controller.resume()
    assert controller.capture.sink is not None and not controller.sink_stopped()


def test_log_file_status_mentions_a_lock_fallback_and_a_repair(make_controller, tmp_path):
    path = tmp_path / "shared.jsonl"
    path.write_bytes(b'{"timestamp":1,"lev')
    other = plugin.FileSink(path, 4096, 1, line_format="jsonl", lock=True)
    other.write(LogEntry(0, "info"))  # another "process" holds the lock
    controller = make_controller(**{"fileSink.enabled": True, "fileSink.path": str(path), "fileSink.format": "jsonl"})
    bn.log_info("x")
    assert controller.capture.flush_sink()
    status = controller.status_lines()[-1]
    assert f"shared.{os.getpid()}.jsonl" in status and "another process is writing shared.jsonl" in status
    other.close()
    assert other.repaired is not None and "removed an incomplete last record" in other.repaired


# ------------------------------------------------------------------ exports


def test_nothing_to_export(controller, tmp_path):
    controller.export("csv")
    assert bn.message_boxes[-1]["text"] == "Nothing to export: no entries have been captured yet."
    bn.log_info("x")
    controller.filter = LogFilter("error")
    controller.export("csv")
    assert bn.message_boxes[-1]["text"] == "Nothing to export: 0 of 2 entries match the filter (levels ERROR)."
    assert not any(kind == "get_save_filename_input" for kind, _ in bn.prompts)


def test_export_without_a_filter_names_the_count(controller, tmp_path):
    bn.log_info("a")
    bn.log_info("b")
    path = str(tmp_path / "x.jsonl")
    bn.queue_answers("get_save_filename_input", path)
    controller.export("jsonl")
    assert last_prompt("get_save_filename_input")[0] == "Export 2 entries as JSON Lines"
    assert len(from_jsonl(open(path, "rb").read())) == 2


def test_csv_exports_have_readable_times_and_every_column(controller, tmp_path):
    bn.log_info("a", "L")
    path = str(tmp_path / "x.csv")
    bn.queue_answers("get_save_filename_input", path)
    controller.export("csv")
    with open(path, encoding="utf-8", newline="") as handle:
        lines = handle.read().split("\r\n")
    assert lines[0] == "timestamp,time,level,logger,message,session,thread,sequence,stack_trace"
    assert lines[1].startswith("1700000000.25,2023-11-14T23:13:20.250000+01:00,INFO,L,a,0,")
    assert from_csv(open(path, "rb").read())[0].sequence == 1


def test_export_can_be_cancelled_while_writing(controller, tmp_path, monkeypatch):
    for index in range(1500):
        bn.log_info(f"m{index}")
    path = tmp_path / "x.json"
    bn.queue_answers("get_save_filename_input", str(path))
    real_progress = adapter.progress_reporter

    def cancelling(task, label):
        report = real_progress(task, label)
        if "exporting" in label:
            task.cancel()
        return report

    monkeypatch.setattr(adapter, "progress_reporter", cancelling)
    controller.export("json")
    assert not path.exists() and not [name for name in os.listdir(tmp_path) if name.startswith("x.json")]
    assert bn.log.find("info", "Cancelled: Log Timeline: exporting JSON")


def test_export_the_opened_timeline(controller, tmp_path):
    saved = [LogEntry(10.0, "info", "S", "saved one"), LogEntry(11.0, "error", "S", "saved two")]
    source = tmp_path / "saved.jsonl"
    source.write_text(to_jsonl(saved), encoding="utf-8")
    bn.queue_answers("get_open_filename_input", str(source))
    controller.open_saved()
    bn.log_info("captured")
    out = tmp_path / "out.json"
    bn.queue_answers("get_form_input", {"Entries to export": 1})
    bn.queue_answers("get_save_filename_input", str(out))
    controller.export("json")
    kind, (title, fields) = [prompt for prompt in bn.prompts if prompt[0] == "get_form_input"][-1]
    assert title == "Export as JSON" and fields == [("ChoiceField", "Entries to export", 1)]  # the last report showed it
    assert from_json(out.read_bytes()) == saved
    bn.queue_answers("get_form_input", {"Entries to export": 0})
    bn.queue_answers("get_save_filename_input", str(out))
    controller.export("json")
    exported = [entry.message for entry in from_json(out.read_bytes()) if entry.logger != "Log Timeline"]
    assert exported == ["captured"]
    before = out.read_bytes()
    controller.export("json")  # the form is cancelled
    assert out.read_bytes() == before
    controller.show_timeline()
    controller.export("json")
    assert [prompt for prompt in bn.prompts if prompt[0] == "get_form_input"][-1][1][1][0][2] == 0


def test_nothing_to_export_from_an_empty_opened_timeline_or_view(controller, tmp_path):
    empty = tmp_path / "empty.jsonl"
    empty.write_bytes(b"")
    bn.queue_answers("get_open_filename_input", str(empty))
    controller.open_saved()
    bn.queue_answers("get_form_input", {"Entries to export": 1})
    controller.export("csv")
    assert bn.message_boxes[-1]["text"] == "Nothing to export: empty.jsonl has no entries."
    bn.reset()
    register_settings()
    fresh = plugin.Controller(local_offset=lambda timestamp: HOUR)
    view = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "quiet.bin")))
    fresh.export_view("csv", view)
    assert bn.message_boxes[-1]["text"] == "Nothing to export: no entries of quiet.bin have been captured yet."
    fresh.shutdown()


def test_the_filter_form_lists_recent_sessions_only(controller, monkeypatch):
    notes = []
    monkeypatch.setattr(adapter, "ask_filter", lambda defaults, *, note="": notes.append(note))
    controller.edit_filter()
    assert notes[-1] == "Known sessions: #0 (global)"
    for number in range(1, 15):
        controller.note_view(type("V", (), {"file": type("F", (), {"session_id": number, "filename": f"f{number}.bin"})()})())
    controller.edit_filter()
    assert notes[-1].startswith("Known sessions: #0 (global), #6 f6.bin, #7 f7.bin")
    assert notes[-1].endswith("#14 f14.bin (and 5 older)")


def test_history_files_when_the_folder_cannot_be_listed(make_controller, tmp_path):
    controller = make_controller(**{"fileSink.path": str(tmp_path / "missing" / "timeline.log")})
    assert controller.history_files() == [] and not controller.has_history()


def test_export_for_the_current_view(controller, tmp_path):
    view = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "app.bin")))
    other = bn.FakeBinaryView(b"")
    bn.log.Logger(view.file.session_id, "A").log_info("mine")
    bn.log.Logger(other.file.session_id, "A").log_info("other")
    bn.log_info("global")
    out = tmp_path / "view.txt"
    bn.queue_answers("get_save_filename_input", str(out))
    controller.export_view("text", view)
    prompt = last_prompt("get_save_filename_input")
    assert prompt[0] == "Export 2 of 3 entries from app.bin and global messages as Text" and prompt[2] == "log-timeline-app.txt"
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# Log Timeline export of the captured entries of app.bin\n")
    assert "mine" in text and "global" in text and "other" not in text
    assert "\n# 2 of 3 entries from app.bin and global messages; no filter\n" in text
    controller.filter = LogFilter("error")
    controller.export_view("csv", view)
    assert bn.message_boxes[-1]["text"].startswith("Nothing to export: 0 of ")
    assert "entries from app.bin and global messages match the filter (levels ERROR)." in bn.message_boxes[-1]["text"]
    controller.filter = LogFilter()
    lonely = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "lonely.bin")))
    controller.buffer.clear()
    bn.log.Logger(other.file.session_id, "A").log_info("only another session")
    controller.export_view("csv", lonely)
    assert bn.message_boxes[-1]["text"] == "Nothing to export: the 1 entry is not from lonely.bin and global messages."
    controller.export_view("csv", object())
    assert bn.message_boxes[-1]["text"] == "This view has no log session."


def test_view_file_names_are_shown_escaped(controller, tmp_path, monkeypatch):
    raw = "invoice\u202efdp.exe"  # a right-to-left override that disguises the extension
    shown = "invoice\\u202efdp.exe"
    view = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / raw)))
    session = str(view.file.session_id)
    controller.note_view(view)
    assert controller.sessions == {session: shown}
    bn.log.Logger(view.file.session_id, "A").log_info("mine")
    controller.show_timeline(view)
    report = last_report()
    assert report["title"] == f"Log Timeline: {shown}"
    lines = header(report)
    assert lines[0] == f"1 of 1 entries are from {shown} and global messages (no filter)"
    assert f"Sessions: #{session} {shown}" in lines
    assert all("\u202e" not in text for text in [report["title"], *lines])
    out = tmp_path / "view.txt"
    bn.queue_answers("get_save_filename_input", str(out))
    controller.export_view("text", view)
    prompt = last_prompt("get_save_filename_input")
    assert prompt[0] == f"Export 1 of 1 entries from {shown} and global messages as Text"
    assert prompt[2] == "log-timeline-invoice\u202efdp.txt"  # the suggested file name keeps the real name
    text = out.read_text(encoding="utf-8")
    assert text.startswith(f"# Log Timeline export of the captured entries of {shown}\n")
    assert "\u202e" not in text
    notes = []
    monkeypatch.setattr(adapter, "ask_filter", lambda defaults, *, note="": notes.append(note))
    controller.edit_filter()
    assert notes == [f"Known sessions: #0 (global), #{session} {shown}"]


def test_relative_filter_bounds_without_an_origin_are_reported(controller, tmp_path):
    path = tmp_path / "empty.jsonl"
    path.write_bytes(b"")
    controller.filter = LogFilter(since="+5s")
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    assert bn.message_boxes[-1]["text"].startswith("The filter cannot be applied: +5s counts from the time origin")


# ---------------------------------------------------------------- filtering


def test_filter_form_with_the_new_fields(controller, tmp_path):
    view = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "lib.dll")))
    controller.note_view(view)
    bn.log_info("old", "Keep")
    bn.log_info("noise", "Noisy")
    prompts = dict(adapter.FILTER_FIELDS)
    flags = {key: prompt for key, prompt, _ in adapter.FILTER_FLAGS}
    bn.queue_answers(
        "get_form_input",
        {prompts["exclude"]: "Noisy", prompts["since"]: "-1m", prompts["threads"]: str(threading.get_ident()), flags["invert"]: False},
    )
    controller.edit_filter()
    _, (_, fields) = [prompt for prompt in bn.prompts if prompt[0] == "get_form_input"][-1]
    assert controller.filter.exclude_loggers == "Noisy" and controller.filter.since.text == "-1m"  # type: ignore[union-attr]
    assert messages(last_report())[0] == "old" and "noise" not in messages(last_report())
    assert "since -1m (" in header(last_report())[0]
    bn.queue_answers("get_form_input", None)
    controller.edit_filter()
    note = [prompt for prompt in bn.prompts if prompt[0] == "get_form_input"][-1]
    assert note[1][1][6][2] == "-1m"  # the current filter is the default
    assert f"#{view.file.session_id} lib.dll" in plugin.Controller.session_label(controller, str(view.file.session_id))


def test_invalid_times_in_the_form_are_refused(controller):
    prompts = dict(adapter.FILTER_FIELDS)
    bn.queue_answers("get_form_input", {prompts["since"]: "last tuesday"})
    controller.edit_filter()
    assert controller.filter.is_empty and bn.message_boxes[-1]["text"].startswith("The filter was not changed: invalid time")


def test_absolute_bounds_are_shown_in_the_form(controller):
    controller.filter = LogFilter(since=0.0)
    controller.edit_filter()
    defaults = [default for _, _, default in [prompt for prompt in bn.prompts if prompt[0] == "get_form_input"][-1][1][1]]
    assert defaults[6] == "1970-01-01T01:00:00.000+01:00"


def test_filter_changes_reshow_the_opened_timeline(controller, tmp_path):
    path = tmp_path / "saved.jsonl"
    path.write_text(to_jsonl([LogEntry(1.0, "info", message="a"), LogEntry(2.0, "error", message="b")]), encoding="utf-8")
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    bn.queue_answers("get_form_input", {dict(adapter.FILTER_FIELDS)["levels"]: "error"})
    controller.edit_filter()
    assert last_report()["title"] == "Log Timeline: saved.jsonl" and messages(last_report()) == ["b"]
    controller.clear_filter()
    assert last_report()["title"] == "Log Timeline: saved.jsonl" and len(messages(last_report())) == 2
    controller.show_timeline()
    controller.clear_filter()
    assert last_report()["title"] == "Log Timeline"


def test_filter_changes_reshow_the_view_timeline(controller, tmp_path):
    view = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "v.bin")))
    controller.show_timeline(view)
    controller.clear_filter()
    assert last_report()["title"] == "Log Timeline: v.bin"


def test_show_opened_without_a_timeline(controller):
    controller.show_opened()
    assert bn.message_boxes[-1]["text"] == "No saved timeline is open."


# ---------------------------------------------------------- opening files


def test_open_a_text_export_and_a_text_log_file(make_controller, tmp_path):
    controller = make_controller(timestampFormat="relative")
    entries = [LogEntry(100.5, "info", "a", "one"), LogEntry(101.0, "warn", "b", "two\nlines")]
    path = tmp_path / "export.txt"
    path.write_text(to_text(entries, 100.0, header=["Time origin: 1970-01-01T00:01:40.000000Z"]), encoding="utf-8")
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    report = last_report()
    assert header(report)[:3] == [
        "2 entries (no filter)",
        f"Source: {path} (text)",
        "Text files keep the times with the precision they were written with.",
    ]
    assert body(report)[0] == "    +0.500s INFO    #- [a] one"
    assert "Relative times count from 1970-01-01T01:01:40.000+01:00." in header(report)


def test_open_offers_to_skip_unreadable_records(controller, tmp_path):
    path = tmp_path / "broken.jsonl"
    good = to_jsonl([LogEntry(1.0, "info", message="a")])
    path.write_text(good + "{oops\n" + good, encoding="utf-8")
    bn.queue_answers("get_open_filename_input", str(path), str(path))
    bn.queue_answers("show_message_box", YES)
    controller.open_saved()
    question = [box for box in bn.message_boxes if box["buttons"] == bn.MessageBoxButtonSet.YesNoButtonSet][-1]
    assert "line 2: invalid JSON" in question["text"] and question["text"].endswith("skip the records that cannot be read?")
    report = last_report()
    assert header(report)[0] == "2 entries (no filter)"
    assert header(report)[2].startswith("Skipped 1 record that could not be read (first problem: line 2: invalid JSON")
    reports = len(bn.reports)
    bn.queue_answers("show_message_box", NO)
    controller.open_saved()
    assert len(bn.reports) == reports and bn.log.find("error", f"Cannot open {path}: line 2")


def test_open_reports_an_incomplete_last_record(controller, tmp_path):
    path = tmp_path / "torn.jsonl"
    path.write_text(to_jsonl([LogEntry(1.0, "info", message="a")]) + '{"timestamp": 2, "lev', encoding="utf-8")
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    assert "Ignored an incomplete last record" in header(last_report())[2]


def test_limits_are_not_offered_a_lenient_retry(controller, tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    path.write_text(to_jsonl([LogEntry(1.0, "info"), LogEntry(2.0, "info")]), encoding="utf-8")
    real = plugin.load_file
    monkeypatch.setattr(plugin, "load_file", lambda name, **options: real(name, **{**options, "max_bytes": 16}))
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    assert bn.message_boxes[-1]["text"] == f"Cannot open {path}: the file is larger than 16 bytes"
    assert bn.message_boxes[-1]["buttons"] == bn.MessageBoxButtonSet.OKButtonSet


@pytest.mark.parametrize("name", ["t.jsonl", "t.json", "t.csv", "t.log"])
def test_a_saved_timeline_with_too_many_entries_shows_the_newest(controller, tmp_path, monkeypatch, name):
    entries = [LogEntry(float(index), "info", "a", f"m{index}") for index in range(5)]
    writers = {".jsonl": to_jsonl, ".json": to_json, ".csv": to_csv, ".log": lambda items: to_text(items, precision=6)}
    path = tmp_path / name
    path.write_text(writers[path.suffix](entries), encoding="utf-8", newline="")
    real = plugin.load_file
    monkeypatch.setattr(plugin, "load_file", lambda file, **options: real(file, **{**options, "max_entries": 2}))
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    report = last_report()
    assert messages(report) == ["m3", "m4"]
    note = "Loaded only the newest 2 entries: the file holds more than 2 entries, so the 3 oldest entries were left out."
    assert note in header(report)
    assert not bn.message_boxes  # neither an error nor a question


def test_a_saved_timeline_over_the_text_budget_shows_the_newest(controller, tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    entries = [LogEntry(float(index), "info", "", "x" * 10 + str(index)) for index in range(4)]
    path.write_text(to_jsonl(entries), encoding="utf-8")
    budget = 2 * entry_weight(entries[0]) + 1
    real = plugin.load_file
    monkeypatch.setattr(plugin, "load_file", lambda file, **options: real(file, **{**options, "max_chars": budget}))
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    report = last_report()
    assert messages(report) == ["x" * 10 + "2", "x" * 10 + "3"]
    note = (
        f"Loaded only the newest 2 entries: the file holds more than {budget} characters of text, "
        "so the 2 oldest entries were left out."
    )
    assert note in header(report)


def test_a_failing_lenient_retry_is_reported(controller, tmp_path, monkeypatch):
    path = tmp_path / "t.csv"
    path.write_text("timestamp,level,message\r\n1,loud,x\r\n", encoding="utf-8", newline="")
    real = plugin.load_file

    def flaky(name, **options):
        if options.get("lenient"):
            raise OSError("vanished")
        return real(name, **options)

    monkeypatch.setattr(plugin, "load_file", flaky)
    bn.queue_answers("get_open_filename_input", str(path))
    bn.queue_answers("show_message_box", YES)
    controller.open_saved()
    assert bn.message_boxes[-1]["text"] == f"Cannot open {path}: vanished"


def test_unreadable_files_get_no_lenient_offer(controller, tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    path.write_text("{bad\n", encoding="utf-8")
    monkeypatch.setattr(plugin, "detect_file_format", lambda name: (_ for _ in ()).throw(OSError("gone")))
    bn.queue_answers("get_open_filename_input", str(path))
    controller.open_saved()
    assert bn.message_boxes[-1]["buttons"] == bn.MessageBoxButtonSet.OKButtonSet


# ---------------------------------------------------------- log file history


def test_open_log_file_history(make_controller, tmp_path):
    path = tmp_path / "logs" / "timeline.jsonl"
    controller = make_controller(
        **{"fileSink.enabled": True, "fileSink.path": str(path), "fileSink.format": "jsonl", "fileSink.maxBytes": 1024, "fileSink.rotationCount": 5}
    )
    for index in range(30):
        bn.log_info(f"message {index:02d} " + "x" * 40)
    assert controller.capture.flush_sink()
    assert controller.has_history() and len(controller.history_files()) > 2
    files = controller.history_files()
    assert files[-1] == str(path) and files[0].endswith(f".{len(files) - 1}")
    controller.open_history()
    report = last_report()
    assert report["title"] == "Log Timeline: timeline.jsonl history"
    assert header(report)[1] == f"Source: {path} and its backups (log file history)"
    assert header(report)[2].startswith("Files (oldest first): timeline.jsonl.")
    shown = [text.split("] ", 1)[1][:10] for text in body(report)]
    assert shown == sorted(shown) and shown[-1] == "message 29"


def test_history_with_torn_and_unreadable_files(make_controller, tmp_path):
    path = tmp_path / "timeline.log"
    controller = make_controller(**{"fileSink.path": str(path)})
    (tmp_path / "timeline.log.1").write_text("1970-01-01T00:00:00.000Z INFO    #0 [a] old\ngarbage line\n", encoding="utf-8")
    path.write_text("1970-01-01T00:00:01.000Z INFO    #0 [a] new\n1970-01-01T00:0", encoding="utf-8")
    controller.open_history()
    report = last_report()
    assert messages(report) == ["old", "new"]
    assert any("timeline.log.1: Skipped 1 record" in text for text in header(report))
    assert any("timeline.log: Ignored an incomplete last record" in text for text in header(report))


@pytest.mark.parametrize("line_format, name", [("jsonl", "timeline.json"), ("jsonl", "timeline.csv"), ("text", "timeline.csv"), ("text", "timeline.jsonl")])
def test_history_reads_the_log_file_by_content_whatever_its_extension(make_controller, tmp_path, line_format, name):
    path = tmp_path / name
    controller = make_controller(
        **{"fileSink.enabled": True, "fileSink.path": str(path), "fileSink.format": line_format, "fileSink.maxBytes": 1024, "fileSink.rotationCount": 3}
    )
    for index in range(20):
        bn.log_info(f"message {index:02d} " + "x" * 40)
    assert controller.capture.flush_sink()
    files = controller.history_files()
    assert len(files) > 1 and files[-1] == str(path)
    controller.open_history()
    report = last_report()
    assert report["title"] == f"Log Timeline: {name} history"
    assert not any("Skipped" in text for text in header(report))
    shown = [text[:10] for text in messages(report)]
    assert shown == sorted(shown) and shown[-1] == "message 19"


def test_history_reads_backups_written_before_a_format_change(make_controller, tmp_path):
    path = tmp_path / "timeline.log"
    (tmp_path / "timeline.log.2").write_text("1970-01-01T00:00:01.000Z INFO    #0 [a] oldest\n", encoding="utf-8")
    (tmp_path / "timeline.log.1").write_text(to_jsonl([LogEntry(2.0, "info", "a", "older")]), encoding="utf-8")
    path.write_text(to_jsonl([LogEntry(3.0, "info", "a", "newest")]), encoding="utf-8")
    controller = make_controller(**{"fileSink.path": str(path), "fileSink.format": "jsonl"})
    controller.open_history()
    report = last_report()
    assert messages(report) == ["oldest", "older", "newest"]
    assert not any("Skipped" in text for text in header(report))


def test_history_falls_back_to_the_configured_format_for_unrecognized_content(make_controller, tmp_path):
    path = tmp_path / "timeline.json"
    good = to_jsonl([LogEntry(2.0, "info", "a", "kept")])
    path.write_text("not a record\n" + good, encoding="utf-8")  # a damaged first line
    controller = make_controller(**{"fileSink.path": str(path), "fileSink.format": "jsonl"})
    controller.open_history()
    report = last_report()
    assert messages(report) == ["kept"]
    assert any("timeline.json: Skipped 1 record" in text for text in header(report))


def test_detect_log_file_format(tmp_path):
    cases = {
        b"1970-01-01T00:00:01.000Z INFO    #0 [a] m\n": "text",
        to_jsonl([LogEntry(1.0, "info")]).encode("utf-8"): "jsonl",
        b"": "jsonl",
        b"[]": "text",  # a JSON document is not a log file: the configured format
        b"timestamp,level,message\n": "text",
        b"garbage\n": "text",
    }
    for data, expected in cases.items():
        name = tmp_path / "probe"
        name.write_bytes(data)
        with open(name, "rb") as handle:
            assert files_module.detect_log_file_format(handle, "text") == expected, data
            assert handle.tell() == 0
    with open(name, "rb") as handle:
        assert files_module.detect_log_file_format(handle, "jsonl") == "jsonl"
        with pytest.raises(ValueError):
            files_module.detect_log_file_format(handle, "csv")


def test_detect_log_file_format_looks_past_a_damaged_first_line(tmp_path):
    text = b"1970-01-01T00:00:01.000Z INFO    #0 [a] m\n"
    jsonl = to_jsonl([LogEntry(1.0, "info", "a", "m")]).encode("utf-8")
    cases = [
        (b"{broken\n" + jsonl, "text", "jsonl"),  # a JSON Lines file under a text sink
        (b"garbage\n\n" + text, "jsonl", "text"),  # a text file under a JSON Lines sink
        (b"garbage\n" + b"   " + jsonl, "text", "text"),  # an indented line is no JSON Lines record
        (b"garbage\nmore garbage\n", "jsonl", "jsonl"),  # nothing recognizable: the configured format
    ]
    for data, configured, expected in cases:
        name = tmp_path / "probe"
        name.write_bytes(data)
        with open(name, "rb") as handle:
            assert files_module.detect_log_file_format(handle, configured) == expected, data
            assert handle.tell() == 0


def test_detect_log_file_format_ignores_a_line_cut_by_the_sniff_limit(tmp_path, monkeypatch):
    jsonl = to_jsonl([LogEntry(1.0, "info", "a", "m")]).encode("utf-8")
    data = b"{broken\n" + jsonl
    monkeypatch.setattr(files_module, "SNIFF_BYTES", len(data) - 1)  # the record loses its line break
    name = tmp_path / "probe"
    name.write_bytes(data)
    with open(name, "rb") as handle:
        assert files_module.detect_log_file_format(handle, "text") == "text"
    monkeypatch.setattr(files_module, "SNIFF_BYTES", len(data))
    with open(name, "rb") as handle:
        assert files_module.detect_log_file_format(handle, "text") == "jsonl"


def test_history_reads_a_backup_in_the_other_format_with_a_damaged_first_line(make_controller, tmp_path):
    path = tmp_path / "timeline.log"
    good = to_jsonl([LogEntry(1.0, "info", "a", "first"), LogEntry(2.0, "info", "a", "second")])
    (tmp_path / "timeline.log.1").write_text("{torn\n" + good, encoding="utf-8")
    path.write_text("1970-01-01T00:00:03.000Z INFO    #0 [a] newest\n", encoding="utf-8")
    controller = make_controller(**{"fileSink.path": str(path), "fileSink.format": "text"})
    controller.open_history()
    report = last_report()
    assert messages(report) == ["first", "second", "newest"]
    assert any("timeline.log.1: Skipped 1 record" in text for text in header(report))


def history_entry(file: int, item: int, files: int) -> LogEntry:
    return LogEntry(float(100 * (files - file) + item), "info", "", f"f{file}e{item}")


def write_history(tmp_path: Any, *counts: int) -> Any:
    """timeline.jsonl and its backups .1, .2, ...: ``counts[i]`` entries in file ``i`` (0 is the newest)."""
    path = tmp_path / "timeline.jsonl"
    for index, count in enumerate(counts):
        name = path if index == 0 else tmp_path / f"timeline.jsonl.{index}"
        name.write_text(to_jsonl([history_entry(index, item, len(counts)) for item in range(count)]), encoding="utf-8")
    return path


def test_history_keeps_the_newest_entries_of_the_file_that_crosses_the_limit(make_controller, tmp_path, monkeypatch):
    path = write_history(tmp_path, 2, 3, 2)
    controller = make_controller(**{"fileSink.path": str(path), "fileSink.format": "jsonl"})
    monkeypatch.setattr(plugin, "MAX_ENTRIES", 4)
    controller.open_history()
    report = last_report()
    assert messages(report) == ["f1e1", "f1e2", "f0e0", "f0e1"]
    lines = header(report)
    assert "Files (oldest first): timeline.jsonl.1 2 entries; timeline.jsonl 2 entries" in lines
    assert (
        "timeline.jsonl.1: Loaded only the newest 2 entries; the 1 older entry was left out, "
        "because the timeline would exceed 4 entries."
    ) in lines
    assert "Not loaded: the 1 oldest file, because the timeline would exceed 4 entries." in lines


def test_history_when_the_newest_file_alone_exceeds_the_limit(make_controller, tmp_path, monkeypatch):
    path = write_history(tmp_path, 5, 3, 3)
    controller = make_controller(**{"fileSink.path": str(path), "fileSink.format": "jsonl"})
    monkeypatch.setattr(plugin, "MAX_ENTRIES", 2)
    controller.open_history()
    report = last_report()
    assert messages(report) == ["f0e3", "f0e4"]
    lines = header(report)
    assert lines[0] == "2 entries (no filter)"
    assert "Files (oldest first): timeline.jsonl 2 entries" in lines
    assert (
        "timeline.jsonl: Loaded only the newest 2 entries; the 3 older entries were left out, "
        "because the timeline would exceed 2 entries."
    ) in lines
    assert "Not loaded: the 2 oldest files, because the timeline would exceed 2 entries." in lines


def test_history_that_fills_the_limit_exactly(make_controller, tmp_path, monkeypatch):
    path = write_history(tmp_path, 2, 2, 1)
    controller = make_controller(**{"fileSink.path": str(path), "fileSink.format": "jsonl"})
    monkeypatch.setattr(plugin, "MAX_ENTRIES", 4)
    controller.open_history()
    lines = header(last_report())
    assert messages(last_report()) == ["f1e0", "f1e1", "f0e0", "f0e1"]
    assert not any("Loaded only" in line for line in lines)
    assert "Not loaded: the 1 oldest file, because the timeline would exceed 4 entries." in lines


def test_history_shares_one_character_budget_across_files(make_controller, tmp_path, monkeypatch):
    path = write_history(tmp_path, 2, 2, 2)
    weight = entry_weight(history_entry(0, 0, 3))
    budget = 3 * weight + 2
    controller = make_controller(**{"fileSink.path": str(path), "fileSink.format": "jsonl"})
    budgets = []
    real = plugin.load_file

    def recording(name: str, **options: Any) -> Any:
        budgets.append(options["max_chars"])
        return real(name, **options)

    monkeypatch.setattr(plugin, "load_file", recording)
    monkeypatch.setattr(plugin, "MAX_TEXT_CHARS", budget)
    controller.open_history()
    report = last_report()
    assert budgets == [budget, weight + 2]  # the second file only gets what the newest one left
    assert messages(report) == ["f1e1", "f0e0", "f0e1"]
    lines = header(report)
    limit = f"{budget} characters of text"
    assert (
        f"timeline.jsonl.1: Loaded only the newest 1 entry; the 1 older entry was left out, because the timeline would exceed {limit}."
    ) in lines
    assert f"Not loaded: the 1 oldest file, because the timeline would exceed {limit}." in lines


def test_history_within_the_limits_loads_every_file(make_controller, tmp_path):
    path = write_history(tmp_path, 1, 1, 1)
    controller = make_controller(**{"fileSink.path": str(path), "fileSink.format": "jsonl"})
    controller.open_history()
    lines = header(last_report())
    assert messages(last_report()) == ["f2e0", "f1e0", "f0e0"]
    assert not any(line.startswith("Not loaded") or "Loaded only" in line for line in lines)


def test_history_without_any_file(controller, tmp_path):
    assert not controller.has_history()
    controller.open_history()
    assert bn.message_boxes[-1]["text"].startswith("There is no log file yet (")
    bn.set_user_directory(None)
    assert controller.history_files() == []
    controller.open_history()
    assert "the path in log_timeline.fileSink.path" in bn.message_boxes[-1]["text"]


def test_history_read_errors_are_shown(make_controller, tmp_path, monkeypatch):
    path = tmp_path / "timeline.jsonl"
    path.write_text(to_jsonl([LogEntry(1.0, "info")]), encoding="utf-8")
    controller = make_controller(**{"fileSink.path": str(path), "fileSink.format": "jsonl"})
    monkeypatch.setattr(plugin, "load_file", lambda name, **options: (_ for _ in ()).throw(OSError("denied")))
    controller.open_history()
    assert bn.message_boxes[-1]["text"] == f"Cannot read {path}: denied"


def test_history_flushes_the_live_log_file(make_controller, tmp_path, monkeypatch):
    path = tmp_path / "timeline.jsonl"
    controller = make_controller(**{"fileSink.enabled": True, "fileSink.path": str(path), "fileSink.format": "jsonl"})
    bn.log_info("live")
    sink = controller.capture.sink
    assert sink is not None
    monkeypatch.setattr(sink, "flush", lambda: (_ for _ in ()).throw(plugin.SinkError("disk gone")))
    controller.open_history()
    assert messages(last_report()) == ["live"]


# ----------------------------------------------------------- registration


def test_register_listens_for_views_and_watches_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(plugin, "_REGISTERED", False)
    monkeypatch.setattr(plugin, "_CONTROLLER", None)
    monkeypatch.setattr(plugin.atexit, "register", lambda func: None)
    monkeypatch.setattr(plugin, "SETTINGS_POLL_SECONDS", 0.01)
    assert plugin.register()
    target = plugin.controller()
    try:
        assert target is not None and target._watcher is not None and target._watcher.running
        view = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "seen.bin")))
        bn.BinaryViewEvent.notify(view)
        assert target.sessions[str(view.file.session_id)] == "seen.bin"
        assert bn.PluginCommand.valid("Log Timeline\\Clear Captured Entries...") is False
        bn.log_info("x")
        assert bn.PluginCommand.valid("Log Timeline\\Clear Captured Entries...") is True
        assert bn.PluginCommand.valid("Log Timeline\\Restart Log File") is False
        assert bn.PluginCommand.valid("Log Timeline\\Show New Entries") is True
        assert bn.PluginCommand.valid("Log Timeline\\Export for Current View\\CSV...", view) is True
        assert bn.PluginCommand.valid("Log Timeline\\Open Log File History") is False
    finally:
        target.shutdown()  # type: ignore[union-attr]


# ------------------------------------------------- races, log file status, wording


def test_an_entry_captured_while_a_report_is_prepared_is_a_new_entry_afterwards(controller, monkeypatch):
    bn.log_info("before")
    real = RingBuffer.entries
    racers = []

    def entries_while_another_thread_logs(buffer: RingBuffer) -> list[LogEntry]:
        if not racers:
            racer = threading.Thread(target=bn.log_info, args=("racing",))
            racer.start()
            racer.join(0.1)  # recording waits for the snapshot, so "racing" is not in it
            racers.append(racer)
        return real(buffer)

    monkeypatch.setattr(RingBuffer, "entries", entries_while_another_thread_logs)
    controller.show_timeline()
    monkeypatch.setattr(RingBuffer, "entries", real)
    racers[0].join(10)
    assert messages(last_report()) == ["before"]
    assert controller.has_new_entries()  # the cursor does not cover what the report did not show
    controller.show_new_entries()
    assert messages(last_report()) == ["racing"]
    assert not controller.has_new_entries()


def test_clearing_and_a_racing_entry_keep_the_cursor_consistent(controller, monkeypatch):
    bn.log_info("old")
    bn.queue_answers("show_message_box", YES)
    real = RingBuffer.clear
    racers = []

    def clear_while_another_thread_logs(buffer: RingBuffer) -> None:
        if not racers:
            racer = threading.Thread(target=bn.log_info, args=("racing",))
            racer.start()
            racer.join(0.1)
            racers.append(racer)
        real(buffer)

    monkeypatch.setattr(RingBuffer, "clear", clear_while_another_thread_logs)
    controller.clear_entries()
    monkeypatch.setattr(RingBuffer, "clear", real)
    racers[0].join(10)
    assert not racers[0].is_alive()
    remaining = [entry.message for entry in controller.buffer.entries()]
    # The marker is always the first entry after a clear; "racing" waited for it.
    assert remaining == ["Cleared 1 captured entry", "racing"]
    sequences = [entry.sequence for entry in controller.buffer.entries()]
    assert sequences == [2, 3] and controller.cursor == 1  # both recorded after the clear ...
    controller.show_new_entries()
    assert messages(last_report()) == ["Cleared 1 captured entry", "racing"]  # ... so both are new
    assert not controller.has_new_entries()


def test_the_clear_marker_comes_first_even_when_a_racing_entry_is_woken_first(controller, monkeypatch):
    # Regression: the marker used to be recorded after the clear had let waiting threads in,
    # so which came first depended on the scheduler (on Linux the status line could win).
    # Here the racing thread gets every chance to run before the announcement is logged.
    bn.log_info("old")
    bn.queue_answers("show_message_box", YES)
    real_clear = RingBuffer.clear
    real_log_info = adapter.log_info
    racers: list[threading.Thread] = []

    def clear_while_another_thread_logs(buffer: RingBuffer) -> None:
        if not racers:
            racer = threading.Thread(target=bn.log_info, args=("racing",))
            racer.start()
            racers.append(racer)
        real_clear(buffer)

    def log_info_after_the_racer(text: str) -> None:
        if racers:
            racers[0].join(10)  # the racer is no longer kept waiting: it records now
        real_log_info(text)

    monkeypatch.setattr(RingBuffer, "clear", clear_while_another_thread_logs)
    monkeypatch.setattr(plugin.adapter, "log_info", log_info_after_the_racer)
    controller.clear_entries()
    monkeypatch.setattr(RingBuffer, "clear", real_clear)
    monkeypatch.setattr(plugin.adapter, "log_info", real_log_info)
    racers[0].join(10)
    assert [entry.message for entry in controller.buffer.entries()] == ["Cleared 1 captured entry", "racing"]


def test_the_status_names_a_postponed_rotation_and_entries_left_out(make_controller, tmp_path, monkeypatch):
    controller = make_controller(**{"fileSink.enabled": True, "fileSink.path": str(tmp_path / "t.log")})
    sink = controller.capture.sink
    assert sink is not None
    monkeypatch.setattr(sink, "_postponed", "rotation postponed because t.log is in use (busy); retrying")
    monkeypatch.setattr(controller.capture._writer, "_dropped", 1)
    assert controller.status_lines()[-1] == (
        f"Log file: {sink.path} (text); rotation postponed because t.log is in use (busy); retrying; "
        "1 entry left out because the disk did not keep up"
    )


def test_a_rotation_blocked_by_a_reader_keeps_the_log_file_running(make_controller, tmp_path, monkeypatch):
    path = tmp_path / "t.log"
    controller = make_controller(
        **{"fileSink.enabled": True, "fileSink.path": str(path), "fileSink.maxBytes": 1024, "fileSink.rotationCount": 2}
    )
    real = os.replace

    def held(source: str, target: str) -> None:
        if os.fspath(source) == str(path):
            exc = PermissionError(13, "in use by another process", str(path))
            exc.winerror = 32  # type: ignore[attr-defined]
            raise exc
        real(source, target)

    monkeypatch.setattr(files_module.os, "replace", held)
    for index in range(12):
        bn.log_info(f"message {index:02d} " + "x" * 60)
    assert controller.capture.flush_sink()
    assert not controller.sink_stopped() and controller.capture.sink is not None
    assert "rotation postponed because t.log is in use" in controller.status_lines()[-1]
    monkeypatch.setattr(files_module.os, "replace", real)
    for index in range(12, 40):
        bn.log_info(f"message {index:02d} " + "x" * 60)
    assert controller.capture.flush_sink() and controller.capture.sink.rotations > 0
    controller.open_history()
    shown = [text[:10] for text in messages(last_report()) if text.startswith("message")]
    assert shown == sorted(shown) and shown[-1] == "message 39"


def test_a_report_holds_a_bounded_number_of_characters(controller, monkeypatch):
    monkeypatch.setattr(plugin, "MAX_REPORT_CHARS", 1 << 20)
    for index in range(200):
        bn.log_info(f"{index:03d}" + "x" * 65_533)
    controller.show_timeline()
    report = last_report()
    lines = header(report)
    shown = messages(report)
    assert 0 < len(shown) < 200
    assert [text[:3] for text in shown] == [f"{index:03d}" for index in range(200 - len(shown), 200)]  # the newest
    assert f"Showing the newest {len(shown):,} (a report holds at most 1,048,576 characters); export the timeline to see all." in lines
    assert len(report["contents"].split("\n\n", 1)[1]) <= 1 << 20


def test_a_relative_log_file_path_is_in_the_user_folder(make_controller):
    controller = make_controller(**{"fileSink.enabled": True, "fileSink.path": "sub/t.log"})
    user = bn.user_directory()
    assert user is not None
    expected = os.path.abspath(os.path.join(user, "sub", "t.log"))
    sink = controller.capture.sink
    assert sink is not None and sink.path == expected
    assert controller.log_file_path() == expected
    set_setting("fileSink.enabled", False)
    controller.refresh_settings()
    assert controller.capture.sink is None
    assert os.path.abspath(controller.log_file_path()) == expected  # also while no file is written
    bn.set_user_directory(None)
    assert controller.log_file_path() is None  # relative to nothing: unknown


def _case_insensitive(folder: Any) -> bool:
    probe = folder / "case-probe"
    probe.write_bytes(b"")
    try:
        return (folder / "CASE-PROBE").exists()
    finally:
        probe.unlink()


def test_history_finds_files_whose_name_differs_in_case(make_controller, tmp_path):
    if not _case_insensitive(tmp_path):
        pytest.skip("the file system is case-sensitive")
    (tmp_path / "timeline.log").write_text("1970-01-01T00:00:01.000Z INFO    #0 [a] new\n", encoding="utf-8")
    (tmp_path / "timeline.log.1").write_text("1970-01-01T00:00:00.000Z INFO    #0 [a] old\n", encoding="utf-8")
    controller = make_controller(**{"fileSink.path": str(tmp_path / "Timeline.log")})
    files = controller.history_files()
    assert [os.path.basename(name).lower() for name in files] == ["timeline.log.1", "timeline.log"]
    assert controller.has_history()
    controller.open_history()
    assert messages(last_report()) == ["old", "new"]


def test_a_rotation_during_the_history_read_shows_no_entry_twice(make_controller, tmp_path, monkeypatch):
    path = write_history(tmp_path, 2, 2, 2)
    controller = make_controller(**{"fileSink.path": str(path), "fileSink.format": "jsonl"})
    opened: list[str] = []

    def opening(name: str, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        opened.append(os.path.basename(name))
        if len(opened) == 2:  # the newest file was read and closed: now the writer rotates
            with files_module.FileSink(path, files_module.MIN_MAX_SIZE, 5, line_format="jsonl") as sink:
                sink.write(LogEntry(1000.0, "info", "", "r" * 2000))  # too large to fit: rotates first
            assert (tmp_path / "timeline.jsonl.3").exists()
        return open(name, mode, *args, **kwargs)

    monkeypatch.setattr(plugin, "open", opening, raising=False)
    controller.open_history()
    shown = messages(last_report())
    assert len(shown) == len(set(shown))  # the newest file, now named .1, is not read again
    assert shown.count("f0e0") == 1 and shown.count("f0e1") == 1
    assert opened[:2] == ["timeline.jsonl", "timeline.jsonl.1"]


def test_nothing_to_export_for_one_entry_is_worded_for_one(controller, tmp_path):
    bn.log_info("lonely")
    controller.filter = LogFilter("error")
    controller.export("csv")
    assert bn.message_boxes[-1]["text"] == "Nothing to export: the 1 entry does not match the filter (levels ERROR)."
    bn.log_info("second")
    controller.export("csv")
    assert bn.message_boxes[-1]["text"].startswith("Nothing to export: 0 of ")
    assert bn.message_boxes[-1]["text"].endswith(" entries match the filter (levels ERROR).")
