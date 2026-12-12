"""Compare the fake API and the plugin's call sites with the real Binary Ninja API.

The real ``binaryninja`` package is never imported (it needs the licensed native
core); its Python sources are parsed with :mod:`ast`.  The module is skipped when no
installation is found.  Set ``BN_API_PATH`` to the directory that contains the
``binaryninja`` package to check a specific installation.
"""

from __future__ import annotations

import ast
import inspect
import os
from typing import Any

import binaryninja as fake
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE_CORE_SOURCE = os.path.join(ROOT, "tests", "fake_binaryninja", "binaryninja", "_binaryninjacore.py")


def _candidates():
    configured = os.environ.get("BN_API_PATH")
    if configured:
        yield configured
    local = os.environ.get("LOCALAPPDATA")
    if local:
        yield os.path.join(local, "Programs", "Vector35", "BinaryNinja", "python")
    yield os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Vector35", "BinaryNinja", "python")
    yield "/Applications/Binary Ninja.app/Contents/Resources/python"
    yield os.path.expanduser("~/binaryninja/python")
    yield "/opt/binaryninja/python"


def _find_api() -> str | None:
    for base in _candidates():
        package = os.path.join(base, "binaryninja")
        if os.path.isfile(os.path.join(package, "log.py")) and os.path.isfile(os.path.join(package, "_binaryninjacore.py")):
            return package
    return None


API = _find_api()
pytestmark = pytest.mark.skipif(API is None, reason="Binary Ninja's Python API sources were not found")

_TREES: dict[str, ast.Module] = {}


def _parse(path: str) -> ast.Module:
    if path not in _TREES:
        with open(path, encoding="utf-8") as handle:
            _TREES[path] = ast.parse(handle.read())
    return _TREES[path]


def _module(name: str) -> ast.Module:
    assert API is not None
    return _parse(os.path.join(API, name + ".py"))


def _definition(module: str, qualname: str) -> ast.AST:
    scope: list[ast.stmt] = _module(module).body
    node: ast.AST | None = None
    for part in qualname.split("."):
        matches = [n for n in scope if isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name == part]
        assert matches, f"{module}.{qualname} does not exist in the real API"
        node = matches[-1]
        scope = node.body  # type: ignore[attr-defined]
    assert node is not None
    return node


def _real_parameters(module: str, qualname: str) -> list[str]:
    func = _definition(module, qualname)
    assert isinstance(func, ast.FunctionDef), qualname
    args = func.args
    names = [arg.arg for arg in args.posonlyargs + args.args]
    if names and names[0] in ("self", "cls"):
        names = names[1:]
    return names + [arg.arg for arg in args.kwonlyargs]


def _is_property(node: ast.AST) -> bool:
    return isinstance(node, ast.FunctionDef) and any(
        isinstance(decorator, ast.Name) and decorator.id == "property" for decorator in node.decorator_list
    )


# (real module, qualified name, fake object): every API function the plugin calls.
FUNCTIONS: list[tuple[str, str, Any]] = [
    ("plugin", "PluginCommand.register_global", fake.PluginCommand.register_global),
    ("plugin", "PluginCommand.register", fake.PluginCommand.register),
    ("plugin", "BackgroundTask.__init__", fake.BackgroundTask.__init__),
    ("plugin", "BackgroundTaskThread.__init__", fake.BackgroundTaskThread.__init__),
    ("plugin", "BackgroundTaskThread.start", fake.BackgroundTaskThread.start),
    ("settings", "Settings.__init__", fake.Settings.__init__),
    ("settings", "Settings.register_group", fake.Settings.register_group),
    ("settings", "Settings.register_setting", fake.Settings.register_setting),
    ("settings", "Settings.get_bool", fake.Settings.get_bool),
    ("settings", "Settings.get_integer", fake.Settings.get_integer),
    ("settings", "Settings.get_string", fake.Settings.get_string),
    ("settings", "Settings.set_bool", fake.Settings.set_bool),
    ("settings", "Settings.set_integer", fake.Settings.set_integer),
    ("settings", "Settings.set_string", fake.Settings.set_string),
    ("settings", "Settings.contains", fake.Settings.contains),
    ("settings", "Settings.get_bool_with_scope", fake.Settings.get_bool_with_scope),
    ("settings", "Settings.get_integer_with_scope", fake.Settings.get_integer_with_scope),
    ("settings", "Settings.get_string_with_scope", fake.Settings.get_string_with_scope),
    ("settings", "Settings.reset", fake.Settings.reset),
    ("interaction", "show_plain_text_report", fake.show_plain_text_report),
    ("interaction", "show_message_box", fake.show_message_box),
    ("interaction", "get_save_filename_input", fake.get_save_filename_input),
    ("interaction", "get_open_filename_input", fake.get_open_filename_input),
    ("interaction", "get_form_input", fake.get_form_input),
    ("interaction", "TextLineField.__init__", fake.TextLineField.__init__),
    ("interaction", "CheckboxField.__init__", fake.CheckboxField.__init__),
    ("interaction", "LabelField.__init__", fake.LabelField.__init__),
    ("interaction", "ChoiceField.__init__", fake.ChoiceField.__init__),
    ("binaryview", "BinaryViewEvent.register", fake.BinaryViewEvent.register),
    ("mainthread", "worker_enqueue", fake.worker_enqueue),
    ("mainthread", "execute_on_main_thread", fake.execute_on_main_thread),
    ("log", "log_debug", fake.log_debug),
    ("log", "log_info", fake.log_info),
    ("log", "log_warn", fake.log_warn),
    ("log", "log_error", fake.log_error),
    ("log", "log_alert", fake.log_alert),
    ("log", "log", fake.log.log),
    ("log", "log_with_traceback", fake.log.log_with_traceback),
    ("log", "close_logs", fake.log.close_logs),
    ("log", "Logger.__init__", fake.log.Logger.__init__),
    ("log", "Logger.log_info", fake.log.Logger.log_info),
    ("log", "Logger.log_warn", fake.log.Logger.log_warn),
    ("log", "Logger.log_error", fake.log.Logger.log_error),
    ("__init__", "user_directory", fake.user_directory),
    ("__init__", "core_ui_enabled", fake.core_ui_enabled),
    ("_binaryninjacore", "BNRegisterLogListener", fake.core.BNRegisterLogListener),
    ("_binaryninjacore", "BNUnregisterLogListener", fake.core.BNUnregisterLogListener),
    ("_binaryninjacore", "BNUpdateLogListeners", fake.core.BNUpdateLogListeners),
    ("_binaryninjacore", "BNCloseLogs", fake.core.BNCloseLogs),
    ("_binaryninjacore", "BNLogString", fake.core.BNLogString),
    ("_binaryninjacore", "BNLogStringWithStackTrace", fake.core.BNLogStringWithStackTrace),
]

PROPERTIES = [
    ("filemetadata", "FileMetadata", ["session_id", "filename"]),
    ("binaryview", "BinaryView", ["file"]),
    ("plugin", "BackgroundTask", ["progress", "cancelled", "can_cancel", "finished"]),
    ("interaction", "TextLineField", ["prompt", "result"]),
    ("interaction", "CheckboxField", ["prompt", "result", "default"]),
    ("interaction", "ChoiceField", ["prompt", "result"]),
]

ENUMS = {
    "LogLevel": fake.LogLevel,
    "MessageBoxButtonSet": fake.MessageBoxButtonSet,
    "MessageBoxIcon": fake.MessageBoxIcon,
    "MessageBoxButtonResult": fake.MessageBoxButtonResult,
    "SettingsScope": fake.SettingsScope,
    "SymbolType": fake.SymbolType,
    "SymbolBinding": fake.SymbolBinding,
    "HighlightStandardColor": fake.HighlightStandardColor,
    "FormInputFieldType": fake.FormInputFieldType,
    "PluginCommandType": fake.PluginCommandType,
    "BinaryViewEventType": fake.BinaryViewEventType,
    "SegmentFlag": fake.SegmentFlag,
    "SectionSemantics": fake.SectionSemantics,
}


@pytest.mark.parametrize("module, qualname, fake_object", FUNCTIONS, ids=[f"{m}.{q}" for m, q, _ in FUNCTIONS])
def test_fake_signatures_match_the_real_api(module, qualname, fake_object):
    real = _real_parameters(module, qualname)
    parameters = list(inspect.signature(fake_object).parameters.values())
    if parameters and parameters[0].name in ("self", "cls"):
        parameters = parameters[1:]
    names = [p.name for p in parameters if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    assert names == real[: len(names)], f"fake {qualname}{names} differs from the real {real}"
    assert len(names) >= len([name for name in real if name != "handle"]), f"fake {qualname} lacks parameters of {real}"


@pytest.mark.parametrize("module, cls, names", PROPERTIES, ids=[f"{m}.{c}" for m, c, _ in PROPERTIES])
def test_used_properties_exist_in_the_real_api(module, cls, names):
    body = _definition(module, cls).body  # type: ignore[attr-defined]
    properties = {node.name for node in body if _is_property(node)}
    missing = sorted(set(names) - properties)
    assert not missing, f"{cls} lacks the properties {missing}"


@pytest.mark.parametrize("name", sorted(ENUMS))
def test_enum_values_match_the_real_api(name):
    node = _definition("enums", name)
    real = {
        target.id: statement.value.value
        for statement in node.body  # type: ignore[attr-defined]
        if isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Constant)
        for target in statement.targets
        if isinstance(target, ast.Name)
    }
    assert {key: member.value for key, member in ENUMS[name].__members__.items()} == real


def _listener_layout(tree: ast.Module) -> tuple[str, list[tuple[str, str]]]:
    level_enum = next(
        ast.unparse(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "LogLevelEnum" for target in node.targets)
    )
    assignment = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute)
            and target.attr == "_fields_"
            and isinstance(target.value, ast.Name)
            and target.value.id == "BNLogListener"
            for target in node.targets
        )
    )
    assert isinstance(assignment.value, ast.List)
    fields = []
    for element in assignment.value.elts:
        assert isinstance(element, ast.Tuple) and isinstance(element.elts[0], ast.Constant)
        fields.append((element.elts[0].value, ast.unparse(element.elts[1])))
    return level_enum, fields


def test_the_fake_log_listener_has_the_real_layout():
    real = _listener_layout(_module("_binaryninjacore"))
    assert _listener_layout(_parse(FAKE_CORE_SOURCE)) == real
    assert [name for name, _ in real[1]] == ["context", "log", "logWithStackTrace", "close", "getLogLevel"]
    assert [name for name, _ in fake.core.BNLogListener._fields_] == [name for name, _ in real[1]]


def test_top_level_names_used_by_the_plugin_are_exported():
    tree = _module("__init__")
    star_imports = {node.module for node in tree.body if isinstance(node, ast.ImportFrom) and node.names[0].name == "*"}
    assert {"plugin", "settings", "interaction", "enums", "mainthread"} <= star_imports
    log_names = {
        alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "log"
        for alias in node.names
    }
    assert {"log_debug", "log_info", "log_warn", "log_error", "log_alert"} <= log_names
    functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert {"core_ui_enabled", "user_directory"} <= functions
    for module in ("plugin", "settings", "interaction", "enums", "mainthread"):
        assert not any(
            isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
            for node in _module(module).body
        ), f"{module} defines __all__, so a star import could hide names"


def test_form_text_fields_return_decoded_text():
    """Why the plugin can treat TextLineField.result as text: the core struct decodes it."""
    body = _definition("_binaryninjacore", "BNFormInputField").body  # type: ignore[attr-defined]
    (getter,) = [node for node in body if _is_property(node) and node.name == "stringResult"]
    calls = [node.func.id for node in ast.walk(getter) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)]
    assert "pyNativeStr" in calls


def _plugin_sources() -> list[ast.Module]:
    return [_parse(os.path.join(ROOT, "log_timeline", name)) for name in ("plugin.py", "bn_adapter.py")]


_LOCATIONS = {
    "Settings": ("settings", "Settings.__init__"),
    "TextLineField": ("interaction", "TextLineField.__init__"),
    "CheckboxField": ("interaction", "CheckboxField.__init__"),
    "LabelField": ("interaction", "LabelField.__init__"),
    "ChoiceField": ("interaction", "ChoiceField.__init__"),
    "BinaryViewEvent.register": ("binaryview", "BinaryViewEvent.register"),
    "BackgroundTaskThread.__init__": ("plugin", "BackgroundTaskThread.__init__"),
    "core_ui_enabled": ("__init__", "core_ui_enabled"),
    "user_directory": ("__init__", "user_directory"),
    "log_info": ("log", "log_info"),
    "log_warn": ("log", "log_warn"),
    "log_error": ("log", "log_error"),
    "show_message_box": ("interaction", "show_message_box"),
    "show_plain_text_report": ("interaction", "show_plain_text_report"),
    "get_save_filename_input": ("interaction", "get_save_filename_input"),
    "get_open_filename_input": ("interaction", "get_open_filename_input"),
    "get_form_input": ("interaction", "get_form_input"),
}


def test_plugin_call_sites_fit_the_real_signatures():
    seen = set()
    for tree in _plugin_sources():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            target = node.func
            if isinstance(target.value, ast.Name) and target.value.id == "bn":
                name = target.attr
            elif isinstance(target.value, ast.Attribute) and isinstance(target.value.value, ast.Name) and target.value.value.id == "bn":
                name = f"{target.value.attr}.{target.attr}"
            else:
                continue
            assert name in _LOCATIONS, f"bn.{name} is called but not checked against the real API"
            seen.add(name)
            module, qualname = _LOCATIONS[name]
            real = _real_parameters(module, qualname)
            positional = len(node.args) - (1 if name.endswith(".__init__") else 0)
            assert positional <= len(real), f"bn.{name} gets {positional} positional arguments, the real one takes {real}"
            for keyword in node.keywords:
                assert keyword.arg in real, f"bn.{name} has no parameter {keyword.arg!r}"
    assert {"get_form_input", "show_message_box", "Settings", "BackgroundTaskThread.__init__"} <= seen


def test_settings_and_command_methods_used_by_the_plugin_exist():
    called = set()
    for tree in _plugin_sources():
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("settings", "command")
            ):
                called.add((node.func.value.id, node.func.attr, len(node.args)))
    assert called
    assert {("settings", "contains", 1), ("settings", "reset", 3)} <= called  # the migration of the old keys
    for owner, method, count in called:
        module, cls = ("settings", "Settings") if owner == "settings" else ("plugin", "PluginCommand")
        assert count <= len(_real_parameters(module, f"{cls}.{method}")), (owner, method)


def test_the_schema_properties_the_plugin_uses_are_documented_by_the_real_api():
    """Every schema property of the settings is one the real ``Settings`` class documents.

    ``"aliases"`` ("Array of deprecated setting key(s)") is what carries values stored
    under the keys of version 1.0.0 over to the current ones.
    """
    from log_timeline.core.config import SETTINGS

    documented = ast.get_docstring(_definition("settings", "Settings")) or ""
    used = {name for spec in SETTINGS for name in spec.schema()}
    assert "aliases" in used
    for name in sorted(used):
        assert f'"{name}"' in documented, name


def test_core_functions_used_by_the_adapter_exist():
    tree = _parse(os.path.join(ROOT, "log_timeline", "bn_adapter.py"))
    used = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr.startswith("BN")
    } | {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("BN")
        and node.value.isidentifier()
    }
    assert {"BNLogListener", "BNRegisterLogListener", "BNUnregisterLogListener", "BNUpdateLogListeners"} <= used
    real = {node.name for node in _module("_binaryninjacore").body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    assert used <= real, sorted(used - real)
