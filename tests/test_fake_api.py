"""The fake Binary Ninja API behaves as documented (it is test infrastructure)."""

from __future__ import annotations

import json

import binaryninja as bn
import pytest


def test_binary_view_bytes_are_bounds_checked():
    view = bn.FakeBinaryView(b"\x00\x01\x02\x03", start=0x1000)
    assert (view.start, view.end, view.length, len(view)) == (0x1000, 0x1004, 4, 4)
    assert view.read(0x1001, 2) == b"\x01\x02"
    assert view.read(0x1003, 10) == b"\x03"
    assert view.read(0x0FFF, 2) == b"" and view.read(0x1004, 1) == b"" and view.read(0x1000, 0) == b""
    assert view.write(0x1002, b"\xaa\xbb\xcc") == 2
    assert view.read(0x1000, 4) == b"\x00\x01\xaa\xbb"
    assert view.write(0x2000, b"\x00") == 0
    assert view.is_valid_offset(0x1000) and not view.is_valid_offset(0x1004)


def test_segments_and_sections():
    segments = [bn.Segment(0x1000, 0x10, executable=True), bn.Segment(0x2000, 0x10, writable=True)]
    sections = [bn.Section(".text", 0x1000, 0x10, bn.SectionSemantics.ReadOnlyCodeSectionSemantics)]
    view = bn.FakeBinaryView(b"\x90" * 0x20, start=0x1000, segments=segments, sections=sections)
    assert view.get_segment_at(0x1005) is segments[0] and view.get_segment_at(0x1800) is None
    assert view.segments == segments and view.segments is not view.segments
    assert view.get_section_by_name(".text").end == 0x1010
    assert [section.name for section in view.get_sections_at(0x1001)] == [".text"]
    assert view.get_sections_at(0x2000) == [] and set(view.sections) == {".text"}
    assert bn.FakeBinaryView(b"ab").segments[0].length == 2


def test_functions_symbols_and_comments():
    view = bn.FakeBinaryView(b"\x00" * 64)
    function = view.add_function(0x10)
    assert view.add_function(0x10) is function and function.name == "sub_10"
    assert view.get_function_at(0x10) is function and view.get_functions_at(0x10) == [function]
    assert view.get_functions_at(0x20) == [] and view.functions == [function]
    view.define_user_symbol(bn.Symbol(bn.SymbolType.FunctionSymbol, 0x10, "main"))
    view.define_user_symbol(bn.Symbol("DataSymbol", 0x30, "table"))
    assert function.name == "main" and function.symbol.name == "main"
    assert view.get_symbol_at(0x30).type == bn.SymbolType.DataSymbol
    assert [symbol.address for symbol in view.get_symbols_by_name("table")] == [0x30]
    assert set(view.symbols) == {"main", "table"}
    view.set_comment_at(0x10, "entry")
    function.set_comment_at(0x12, "inside")
    assert view.get_comment_at(0x10) == "entry" and function.get_comment_at(0x12) == "inside"
    view.set_comment_at(0x10, "")
    function.set_comment_at(0x12, "")
    assert view.get_comment_at(0x10) == "" and function.get_comment_at(0x12) == ""


def test_metadata_is_copied_and_validated():
    view = bn.FakeBinaryView(b"")
    value = {"list": [1, 2.5, "x", b"\x00", True], "nested": {"a": []}}
    view.store_metadata("key", value)
    value["list"].append("changed later")
    assert view.query_metadata("key") == {"list": [1, 2.5, "x", b"\x00", True], "nested": {"a": []}}
    with pytest.raises(KeyError):
        view.query_metadata("missing")
    view.remove_metadata("key")
    with pytest.raises(KeyError):
        view.query_metadata("key")
    for bad in (object(), {1: "non-str key"}, [None]):
        with pytest.raises(ValueError):
            view.store_metadata("bad", bad)
    with pytest.raises(TypeError):
        view.store_metadata(1, "x")  # type: ignore[arg-type]
    deep: list = []
    for _ in range(40):
        deep = [deep]
    with pytest.raises(ValueError):
        view.store_metadata("deep", deep)


def test_undoable_transaction_rolls_back_on_error():
    view = bn.FakeBinaryView(b"\x00\x00")
    with view.undoable_transaction():
        view.write(0, b"\x01")
    with pytest.raises(RuntimeError):
        with view.undoable_transaction():
            view.write(1, b"\x02")
            view.set_comment_at(0, "temporary")
            view.store_metadata("k", 1)
            raise RuntimeError
    assert view.read(0, 2) == b"\x01\x00" and view.get_comment_at(0) == ""
    with pytest.raises(KeyError):
        view.query_metadata("k")
    with view.file.undoable_transaction():
        pass


def test_file_metadata_sessions_are_unique():
    first, second = bn.FakeFileMetadata("a.bin"), bn.FakeFileMetadata()
    assert (first.session_id, second.session_id) == (1, 2)
    assert first.filename == first.original_filename == "a.bin" and second.filename == ""


def test_settings_schema_validation():
    settings = bn.Settings()
    settings.register_group("g", "Group")
    good = {"title": "T", "type": "number", "default": 1, "description": "D", "minValue": 0, "maxValue": 5}
    assert settings.register_setting("g.n", json.dumps(good))
    for bad in (
        {**good, "default": "1"},
        {**good, "default": 9},
        {**good, "default": -1},
        {key: value for key, value in good.items() if key != "title"},
        {**good, "unknownKey": 1},
        {"title": "T", "type": "string", "default": "x", "description": "D", "enum": ["a"]},
        {"title": "T", "type": "string", "default": "a", "description": "D", "enum": ["a"], "enumDescriptions": []},
        {"title": "T", "type": "boolean", "default": True, "description": "D", "minValue": 0},
        {**good, "ignore": ["NoSuchScope"]},
    ):
        with pytest.raises(ValueError):
            settings.register_setting("g.bad", json.dumps(bad))
    for key in ("nogroup", "other.n", "g."):
        with pytest.raises(ValueError):
            settings.register_setting(key, json.dumps(good))
    with pytest.raises(ValueError):
        settings.register_setting("g.list", "[]")
    with pytest.raises(TypeError):
        settings.register_setting("g.n", good)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        settings.register_group("a.b", "Dotted")
    with pytest.raises(ValueError):
        settings.register_group("a", "")


def test_settings_values():
    settings = bn.Settings("instance")
    settings.register_group("g", "Group")
    settings.register_setting("g.flag", json.dumps({"title": "F", "type": "boolean", "default": False, "description": "D"}))
    settings.register_setting("g.text", json.dumps({"title": "S", "type": "string", "default": "x", "description": "D"}))
    settings.register_setting("g.num", json.dumps({"title": "N", "type": "number", "default": 2, "description": "D"}))
    settings.register_setting("g.list", json.dumps({"title": "L", "type": "array", "default": ["a"], "description": "D"}))
    assert settings.contains("g.flag") and not settings.contains("g.none") and len(settings.keys()) == 4
    assert (settings.get_bool("g.flag"), settings.get_string("g.text"), settings.get_integer("g.num")) == (False, "x", 2)
    assert settings.set_bool("g.flag", True) and settings.get_bool("g.flag") is True
    assert settings.set_string("g.text", "y") and settings.get_string("g.text") == "y"
    assert settings.set_integer("g.num", 7) and settings.get_integer("g.num") == 7
    assert settings.set_double("g.num", 7.5) and settings.get_double("g.num") == 7.5
    assert settings.set_string_list("g.list", ["b"]) and settings.get_string_list("g.list") == ["b"]
    assert not settings.set_bool("g.text", True) and not settings.set_string("g.none", "x")
    assert settings.reset("g.num") and settings.get_integer("g.num") == 2
    with pytest.raises(KeyError):
        settings.get_bool("g.none")
    with pytest.raises(TypeError):
        settings.get_bool("g.text")


def test_settings_scopes_and_aliases_behave_like_the_core():
    """What Binary Ninja 6.0 does with a schema's ``"aliases"`` (checked against the real core)."""
    bn.Settings.values.update({"old.num": 5, "old.flag": True})  # a settings file with keys nobody registered
    settings = bn.Settings()
    settings.register_group("g", "Group")
    schema = {"title": "N", "type": "number", "default": 2, "description": "D", "aliases": ["old.num"]}
    assert settings.register_setting("g.num", json.dumps(schema))
    assert bn.Settings.values == {"g.num": 5, "old.flag": True}  # carried over and saved under the new key
    assert settings.get_integer_with_scope("g.num") == (5, bn.SettingsScope.SettingsUserScope)
    assert settings.contains("old.num") and settings.get_integer_with_scope("old.num") == (5, bn.SettingsScope.SettingsUserScope)
    plain = {"title": "F", "type": "boolean", "default": False, "description": "D"}
    assert settings.register_setting("g.flag", json.dumps(plain))
    assert settings.get_bool_with_scope("g.flag") == (False, bn.SettingsScope.SettingsDefaultScope)
    assert not settings.contains("old.flag")  # neither registered nor an alias
    text = {"title": "S", "type": "string", "default": "x", "description": "D", "aliases": ["old.text"]}
    assert settings.register_setting("g.text", json.dumps(text))
    assert settings.get_string_with_scope("old.text") == ("x", bn.SettingsScope.SettingsDefaultScope)
    assert settings.set_string("old.text", "y", None, bn.SettingsScope.SettingsUserScope)  # an alias names the new key
    assert bn.Settings.values["g.text"] == "y" and settings.reset("old.text", None, bn.SettingsScope.SettingsUserScope)
    assert "g.text" not in bn.Settings.values
    for bad in ("old.num", ["no-dot"], [1]):
        with pytest.raises(ValueError):
            settings.register_setting("g.bad", json.dumps({**plain, "aliases": bad}))
    bn.Settings.honor_aliases = False  # a build without that support
    bn.Settings.values["old.later"] = 3
    later = {"title": "L", "type": "number", "default": 1, "description": "D", "aliases": ["old.later"]}
    assert settings.register_setting("g.later", json.dumps(later))
    assert settings.get_integer_with_scope("g.later") == (1, bn.SettingsScope.SettingsDefaultScope)
    assert not settings.contains("old.later") and bn.Settings.values["old.later"] == 3


def test_plugin_command_recording_and_validation():
    bn.PluginCommand.register_global("A", "a", lambda: None)
    bn.PluginCommand.register("B", "b", lambda view: None, lambda view: False)
    bn.PluginCommand.register_for_address("C", "c", lambda view, addr: None)
    bn.PluginCommand.register_for_range("D", "d", lambda view, addr, length: None)
    bn.PluginCommand.register_for_function("E", "e", lambda view, func: None)
    assert bn.PluginCommand.names() == ["A", "B", "C", "D", "E"]
    assert [entry["kind"] for entry in bn.PluginCommand.registered] == ["global", "view", "address", "range", "function"]
    assert bn.PluginCommand.valid("A") is True and bn.PluginCommand.valid("B", object()) is False
    with pytest.raises(KeyError):
        bn.PluginCommand.find("missing")
    for args in (("", "d", print), ("n", 1, print), ("n", "d", "not callable"), ("n", "d", print, "not callable")):
        with pytest.raises(TypeError):
            bn.PluginCommand.register_global(*args)


def test_background_tasks_run_synchronously():
    ran = []

    class Task(bn.BackgroundTaskThread):
        def run(self) -> None:
            ran.append(self.progress)
            self.progress = "done"

    task = Task("working", True)
    task.start()
    task.join()
    assert ran == ["working"] and task.progress == "done" and task.finished and task.can_cancel
    assert bn.BackgroundTaskThread.started == [task]
    task.cancelled = True
    assert task.cancelled
    plain = bn.BackgroundTask("x")
    plain.finished = True
    assert plain.finished and not plain.cancelled
    bn.BackgroundTaskThread().start()  # the default run does nothing


def test_interaction_answers_and_prompts():
    assert bn.get_text_line_input("p", "t") is None
    bn.queue_answers("get_text_line_input", "\xe9")
    assert bn.get_text_line_input("p", "t") == "\xe9".encode("utf-8")  # undecoded bytes, like the real one
    bn.queue_answers("get_choice_input", 1)
    assert bn.get_choice_input("p", "t", ["a", "b"]) == 1
    with pytest.raises(UnicodeEncodeError):
        bn.get_choice_input("p", "t", ["\u4e2d"])  # the real function encodes choices with charmap
    bn.queue_answers("get_int_input", 5)
    bn.queue_answers("get_directory_name_input", "/d")
    bn.queue_answers("get_checkbox_input", True)
    assert bn.get_int_input("p", "t") == 5 and bn.get_directory_name_input("p") == "/d" and bn.get_checkbox_input("p", "t")
    assert bn.show_message_box("t", "x") == bn.MessageBoxButtonResult.OKButton
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
    assert bn.show_message_box("t", "y", bn.MessageBoxButtonSet.YesNoButtonSet) == bn.MessageBoxButtonResult.YesButton
    bn.show_markdown_report("m", "# x")
    bn.show_html_report("h", "<b>x</b>")
    assert [report["kind"] for report in bn.reports] == ["markdown", "html"]
    assert [kind for kind, _ in bn.prompts][:2] == ["get_text_line_input", "get_text_line_input"]


def test_form_input():
    fields = [
        "label",
        None,
        bn.LabelField("x"),
        bn.SeparatorField(),
        bn.TextLineField("name", "default"),
        bn.IntegerField("count"),
        bn.ChoiceField("pick", ["a", "b"], 1),
        bn.AddressField("addr"),
        bn.MultilineTextField("body"),
        bn.OpenFileNameField("open"),
        bn.SaveFileNameField("save"),
        bn.DirectoryNameField("dir"),
        bn.CheckboxField("check", True),
    ]
    bn.queue_answers("get_form_input", {"name": "typed"})
    assert bn.get_form_input(fields, "Form")
    assert fields[4].result == "typed" and fields[6].result == 1 and fields[12].result is True
    bn.queue_answers("get_form_input", ["n", 1, 0, 2, "b", "o", "s", "d", False])
    assert bn.get_form_input(fields, "Form") and fields[12].result is False
    bn.queue_answers("get_form_input", ["too few"])
    with pytest.raises(ValueError):
        bn.get_form_input(fields, "Form")
    bn.queue_answers("get_form_input", {"no such prompt": 1})
    with pytest.raises(KeyError):
        bn.get_form_input(fields, "Form")
    with pytest.raises(TypeError):
        bn.get_form_input([object()], "Form")
    assert bn.get_form_input(fields, "Form") is False  # nothing queued: cancelled


def test_main_thread_and_worker_queue():
    ran = []
    bn.execute_on_main_thread(lambda: ran.append("main"))
    bn.execute_on_main_thread_and_wait(lambda: ran.append("wait"))
    bn.worker_priority_enqueue(lambda: ran.append("priority"))
    bn.worker_interactive_enqueue(lambda: bn.worker_enqueue(lambda: ran.append("nested")))
    assert bn.is_main_thread() and ran == ["main", "wait"]
    assert bn.run_pending_jobs() == 3 and ran == ["main", "wait", "priority", "nested"]
    with pytest.raises(TypeError):
        bn.worker_enqueue("not callable")  # type: ignore[arg-type]


def test_logging_reaches_registered_listeners_and_records_messages():
    bn.log_debug("d")
    bn.log_alert("a", "L")
    bn.log.log(bn.LogLevel.ErrorLog, 42)
    bn.log.Logger(3, "N").log(bn.LogLevel.InfoLog, "x")
    logger = bn.log.Logger(3, "N")
    for method in ("log_debug", "log_info", "log_warn", "log_error", "log_alert"):
        getattr(logger, method)(method)
    bn.log.log_with_traceback(bn.LogLevel.WarningLog, 7)
    assert bn.log.messages[:3] == [("debug", "", "d"), ("alert", "L", "a"), ("error", "", "42")]
    assert bn.log.find("warn") == ["log_warn", "7"]
    assert bn.core.dispatch(0, 1, "x", 0, "no listeners") == 0
