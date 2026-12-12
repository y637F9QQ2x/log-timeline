"""A small, inspectable stand-in for the Binary Ninja Python API (tests only).

Signatures follow the real API; tests/test_api_parity.py checks every function the
plugin calls against the installed Binary Ninja sources when they are available.
Everything records what happened (registered commands, settings, reports, message
boxes, prompts, queued worker jobs, log messages) so tests can assert on it, and
:func:`reset` restores a pristine state between tests.

Interactive functions return scripted answers queued with :func:`queue_answers`; with
no answer queued a prompt behaves as if the user cancelled it.
"""

from __future__ import annotations

import contextlib
import copy
import json
from typing import Any, Callable, Iterator

from . import _binaryninjacore, log
from .enums import (
    BinaryViewEventType,
    FormInputFieldType,
    HighlightStandardColor,
    LogLevel,
    MessageBoxButtonResult,
    MessageBoxButtonSet,
    MessageBoxIcon,
    PluginCommandType,
    SectionSemantics,
    SegmentFlag,
    SettingsScope,
    SymbolBinding,
    SymbolType,
)
from .log import log_alert, log_debug, log_error, log_info, log_warn

core = _binaryninjacore

__all__ = [
    "AddressField",
    "BackgroundTask",
    "BackgroundTaskThread",
    "BinaryView",
    "BinaryViewEvent",
    "BinaryViewEventType",
    "CheckboxField",
    "ChoiceField",
    "DirectoryNameField",
    "FakeBinaryView",
    "FakeFileMetadata",
    "FileMetadata",
    "FormInputFieldType",
    "Function",
    "HighlightStandardColor",
    "IntegerField",
    "LabelField",
    "LogLevel",
    "MessageBoxButtonResult",
    "MessageBoxButtonSet",
    "MessageBoxIcon",
    "MultilineTextField",
    "OpenFileNameField",
    "PluginCommand",
    "PluginCommandType",
    "SaveFileNameField",
    "Section",
    "SectionSemantics",
    "Segment",
    "SegmentFlag",
    "SeparatorField",
    "Settings",
    "SettingsScope",
    "Symbol",
    "SymbolBinding",
    "SymbolType",
    "TextLineField",
    "core_ui_enabled",
    "execute_on_main_thread",
    "execute_on_main_thread_and_wait",
    "get_checkbox_input",
    "get_choice_input",
    "get_directory_name_input",
    "get_form_input",
    "get_int_input",
    "get_open_filename_input",
    "get_save_filename_input",
    "get_text_line_input",
    "is_main_thread",
    "log",
    "log_alert",
    "log_debug",
    "log_error",
    "log_info",
    "log_warn",
    "queue_answers",
    "reset",
    "run_pending_jobs",
    "set_ui_enabled",
    "set_user_directory",
    "show_html_report",
    "show_markdown_report",
    "show_message_box",
    "show_plain_text_report",
    "user_directory",
    "worker_enqueue",
    "worker_interactive_enqueue",
    "worker_priority_enqueue",
]

FAKE = True

# ------------------------------------------------------------ process state

_ui_enabled = True
_user_directory: str | None = None
jobs: list[tuple[Callable[[], Any], str]] = []
"""Functions queued with :func:`worker_enqueue` and friends, run by :func:`run_pending_jobs`."""


def core_ui_enabled() -> bool:
    return _ui_enabled


def set_ui_enabled(value: bool) -> None:
    global _ui_enabled
    _ui_enabled = bool(value)


def user_directory() -> str | None:
    return _user_directory


def set_user_directory(path: str | None) -> None:
    global _user_directory
    _user_directory = path


def execute_on_main_thread(func: Callable[[], Any]) -> None:
    func()


def execute_on_main_thread_and_wait(func: Callable[[], Any]) -> None:
    func()


def is_main_thread() -> bool:
    return True


def worker_enqueue(func: Callable[[], Any], name: str = "") -> None:
    if not callable(func):
        raise TypeError("func must be callable")
    jobs.append((func, name))


def worker_priority_enqueue(func: Callable[[], Any], name: str = "") -> None:
    worker_enqueue(func, name)


def worker_interactive_enqueue(func: Callable[[], Any], name: str = "") -> None:
    worker_enqueue(func, name)


def run_pending_jobs() -> int:
    """Run queued worker jobs (including ones they queue) in order; returns how many ran."""
    count = 0
    while jobs:
        func, _ = jobs.pop(0)
        func()
        count += 1
    return count


# ---------------------------------------------------------- BinaryViewEvent


class BinaryViewEvent:
    """Records callbacks; :meth:`notify` delivers a view to them like the core does."""

    callbacks: list[tuple[BinaryViewEventType, Callable[[Any], None]]] = []

    @classmethod
    def register(cls, event_type: BinaryViewEventType, callback: Callable[[Any], None]) -> None:
        if not isinstance(event_type, BinaryViewEventType):
            raise TypeError("event_type must be a BinaryViewEventType")
        if not callable(callback):
            raise TypeError("callback must be callable")
        cls.callbacks.append((event_type, callback))

    @classmethod
    def notify(cls, view: Any, event_type: BinaryViewEventType = BinaryViewEventType.BinaryViewFinalizationEvent) -> int:
        """Call every callback registered for ``event_type``; like the real ``_notify``,
        exceptions are swallowed.  Returns how many callbacks ran."""
        count = 0
        for kind, callback in list(cls.callbacks):
            if kind == event_type:
                try:
                    callback(view)
                except Exception:
                    pass
                count += 1
        return count


# ------------------------------------------------------------- PluginCommand


class PluginCommand:
    """Records registrations in :attr:`registered` instead of talking to a core."""

    registered: list[dict[str, Any]] = []

    @classmethod
    def _record(cls, kind: str, name: str, description: str, action: Any, is_valid: Any) -> None:
        if not isinstance(name, str) or not name:
            raise TypeError("name must be a non-empty str")
        if not isinstance(description, str):
            raise TypeError("description must be a str")
        if not callable(action):
            raise TypeError("action must be callable")
        if is_valid is not None and not callable(is_valid):
            raise TypeError("is_valid must be callable or None")
        cls.registered.append(
            {"kind": kind, "name": name, "description": description, "action": action, "is_valid": is_valid}
        )

    @classmethod
    def register_global(
        cls, name: str, description: str, action: Callable[[], None], is_valid: Callable[[], bool] | None = None
    ) -> None:
        cls._record("global", name, description, action, is_valid)

    @classmethod
    def register(cls, name: str, description: str, action: Callable[..., None], is_valid: Any = None) -> None:
        cls._record("view", name, description, action, is_valid)

    @classmethod
    def register_for_address(cls, name: str, description: str, action: Callable[..., None], is_valid: Any = None) -> None:
        cls._record("address", name, description, action, is_valid)

    @classmethod
    def register_for_range(cls, name: str, description: str, action: Callable[..., None], is_valid: Any = None) -> None:
        cls._record("range", name, description, action, is_valid)

    @classmethod
    def register_for_function(cls, name: str, description: str, action: Callable[..., None], is_valid: Any = None) -> None:
        cls._record("function", name, description, action, is_valid)

    @classmethod
    def names(cls) -> list[str]:
        return [entry["name"] for entry in cls.registered]

    @classmethod
    def find(cls, name: str) -> dict[str, Any]:
        for entry in cls.registered:
            if entry["name"] == name:
                return entry
        raise KeyError(name)

    @classmethod
    def run(cls, name: str, *args: Any) -> Any:
        return cls.find(name)["action"](*args)

    @classmethod
    def valid(cls, name: str, *args: Any) -> bool:
        is_valid = cls.find(name)["is_valid"]
        return True if is_valid is None else bool(is_valid(*args))


# ------------------------------------------------------------------- Settings

_SCHEMA_KEYS = {
    "title",
    "type",
    "default",
    "description",
    "ignore",
    "enum",
    "enumDescriptions",
    "minValue",
    "maxValue",
    "elementType",
    "readOnly",
    "optional",
    "hidden",
    "requiresRestart",
    "uiSelectionAction",
    "message",
    "aliases",
}
_SCOPE_NAMES = {member.name for member in SettingsScope}
_KIND_CHECKS: dict[str, Callable[[Any], bool]] = {
    "boolean": lambda value: isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "string": lambda value: isinstance(value, str),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
}


class Settings:
    """Dict-backed settings shared by every instance; the schema is validated strictly.

    :attr:`values` is the user scope: it may also hold values of keys nobody has
    registered (as a settings file does).  A key without a value there has its
    schema default (the default scope).  Like the core (checked with Binary Ninja
    6.0), registering a setting whose schema lists ``"aliases"`` (deprecated keys)
    carries a value stored under an alias over to the new key, and every method then
    treats an alias as the key that lists it, unless :attr:`honor_aliases` is
    ``False`` (a build without that support).
    """

    groups: dict[str, str] = {}
    schema: dict[str, dict[str, Any]] = {}
    values: dict[str, Any] = {}
    honor_aliases = True

    def __init__(self, instance_id: str | None = None, handle: Any = None) -> None:
        self.instance_id = instance_id or "default"

    def register_group(self, group: str, title: str) -> bool:
        if not isinstance(group, str) or not group or "." in group:
            raise ValueError(f"invalid settings group {group!r}")
        if not isinstance(title, str) or not title:
            raise ValueError("a settings group needs a title")
        Settings.groups[group] = title
        return True

    def register_setting(self, key: str, properties: str) -> bool:
        if not isinstance(properties, str):
            raise TypeError("properties must be a JSON string")
        schema = json.loads(properties)
        group, dot, name = key.partition(".")
        if not dot or not name or group not in Settings.groups:
            raise ValueError(f"{key}: the key must start with a registered group")
        if not isinstance(schema, dict):
            raise ValueError(f"{key}: the schema must be an object")
        unknown = set(schema) - _SCHEMA_KEYS
        if unknown:
            raise ValueError(f"{key}: unknown schema keys {sorted(unknown)}")
        missing = {"title", "type", "default", "description"} - set(schema)
        if missing:
            raise ValueError(f"{key}: missing schema keys {sorted(missing)}")
        kind = schema["type"]
        if kind not in _KIND_CHECKS or not _KIND_CHECKS[kind](schema["default"]):
            raise ValueError(f"{key}: the default does not match type {kind!r}")
        if "enum" in schema:
            if kind != "string" or schema["default"] not in schema["enum"]:
                raise ValueError(f"{key}: the default is not one of the enum values")
            if "enumDescriptions" in schema and len(schema["enumDescriptions"]) != len(schema["enum"]):
                raise ValueError(f"{key}: enumDescriptions and enum differ in length")
        for bound in ("minValue", "maxValue"):
            if bound in schema and kind != "number":
                raise ValueError(f"{key}: {bound} needs a number setting")
        if "minValue" in schema and schema["default"] < schema["minValue"]:
            raise ValueError(f"{key}: the default is below minValue")
        if "maxValue" in schema and schema["default"] > schema["maxValue"]:
            raise ValueError(f"{key}: the default is above maxValue")
        if not set(schema.get("ignore", [])) <= _SCOPE_NAMES:
            raise ValueError(f"{key}: unknown scope in ignore")
        aliases = schema.get("aliases", [])
        if not isinstance(aliases, list) or not all(isinstance(alias, str) and "." in alias for alias in aliases):
            raise ValueError(f"{key}: aliases must be a list of setting keys")
        Settings.schema[key] = schema
        if Settings.honor_aliases and key not in Settings.values:
            for alias in aliases:
                if alias in Settings.values:
                    Settings.values[key] = Settings.values.pop(alias)
                    break
        return True

    @staticmethod
    def _resolve(key: str) -> str:
        """``key``, or the registered key that lists it in ``"aliases"`` (as the core resolves it)."""
        if key in Settings.schema or not Settings.honor_aliases:
            return key
        for name, schema in Settings.schema.items():
            if key in schema.get("aliases", ()):
                return name
        return key

    def contains(self, key: str) -> bool:
        return self._resolve(key) in Settings.schema

    def keys(self) -> list[str]:
        return list(Settings.schema)

    def _get(self, key: str, kind: str) -> Any:
        key = self._resolve(key)
        if key not in Settings.schema:
            raise KeyError(key)
        actual = Settings.schema[key]["type"]
        if actual != kind:
            raise TypeError(f"{key} is a {actual} setting, not {kind}")
        return Settings.values.get(key, Settings.schema[key]["default"])

    def _set(self, key: str, kind: str, value: Any) -> bool:
        key = self._resolve(key)
        if key not in Settings.schema or Settings.schema[key]["type"] != kind or not _KIND_CHECKS[kind](value):
            return False
        Settings.values[key] = value
        return True

    def get_bool(self, key: str, resource: Any = None) -> bool:
        return bool(self._get(key, "boolean"))

    def get_integer(self, key: str, resource: Any = None) -> int:
        return int(self._get(key, "number"))

    def get_double(self, key: str, resource: Any = None) -> float:
        return float(self._get(key, "number"))

    def get_string(self, key: str, resource: Any = None) -> str:
        return str(self._get(key, "string"))

    def get_string_list(self, key: str, resource: Any = None) -> list[str]:
        return [str(item) for item in self._get(key, "array")]

    def _scope(self, key: str) -> SettingsScope:
        key = self._resolve(key)
        return SettingsScope.SettingsUserScope if key in Settings.values else SettingsScope.SettingsDefaultScope

    def get_bool_with_scope(
        self, key: str, resource: Any = None, scope: SettingsScope = SettingsScope.SettingsAutoScope
    ) -> tuple[bool, SettingsScope]:
        return bool(self._get(key, "boolean")), self._scope(key)

    def get_integer_with_scope(
        self, key: str, resource: Any = None, scope: SettingsScope = SettingsScope.SettingsAutoScope
    ) -> tuple[int, SettingsScope]:
        return int(self._get(key, "number")), self._scope(key)

    def get_string_with_scope(
        self, key: str, resource: Any = None, scope: SettingsScope = SettingsScope.SettingsAutoScope
    ) -> tuple[str, SettingsScope]:
        return str(self._get(key, "string")), self._scope(key)

    def set_bool(self, key: str, value: bool, resource: Any = None, scope: SettingsScope = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, "boolean", value)

    def set_integer(self, key: str, value: int, resource: Any = None, scope: SettingsScope = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, "number", value)

    def set_double(self, key: str, value: float, resource: Any = None, scope: SettingsScope = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, "number", value)

    def set_string(self, key: str, value: str, resource: Any = None, scope: SettingsScope = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, "string", value)

    def set_string_list(
        self, key: str, value: list[str], resource: Any = None, scope: SettingsScope = SettingsScope.SettingsAutoScope
    ) -> bool:
        return self._set(key, "array", list(value))

    def reset(self, key: str, resource: Any = None, scope: SettingsScope = SettingsScope.SettingsAutoScope) -> bool:
        key = self._resolve(key)
        Settings.values.pop(key, None)
        return key in Settings.schema


# ---------------------------------------------------------- background tasks


class BackgroundTask:
    def __init__(self, initial_progress_text: str = "", can_cancel: bool = False, handle: Any = None) -> None:
        self._progress = initial_progress_text
        self._can_cancel = can_cancel
        self._cancelled = False
        self._finished = False

    @property
    def progress(self) -> str:
        return self._progress

    @progress.setter
    def progress(self, value: str) -> None:
        self._progress = str(value)

    @property
    def can_cancel(self) -> bool:
        return self._can_cancel

    @property
    def finished(self) -> bool:
        return self._finished

    @finished.setter
    def finished(self, value: bool) -> None:
        if value:
            self.finish()

    def finish(self) -> None:
        self._finished = True

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @cancelled.setter
    def cancelled(self, value: bool) -> None:
        if value:
            self.cancel()

    def cancel(self) -> None:
        self._cancelled = True


class BackgroundTaskThread(BackgroundTask):
    """``start`` runs the task synchronously, so its effects are visible right away."""

    started: list[BackgroundTaskThread] = []

    def __init__(self, initial_progress_text: str = "", can_cancel: bool = False) -> None:
        BackgroundTask.__init__(self, initial_progress_text, can_cancel)

    def run(self) -> None:
        pass

    def start(self) -> None:
        BackgroundTaskThread.started.append(self)
        try:
            self.run()
        finally:
            self.finish()

    def join(self, timeout: float | None = None) -> None:
        pass


# ---------------------------------------------------------------- interaction

reports: list[dict[str, Any]] = []
message_boxes: list[dict[str, Any]] = []
prompts: list[tuple[str, tuple[Any, ...]]] = []
_answers: dict[str, list[Any]] = {}


def queue_answers(kind: str, *answers: Any) -> None:
    """Script the next answers of the prompt function ``kind`` (e.g. ``"get_form_input"``)."""
    _answers.setdefault(kind, []).extend(answers)


def _answer(kind: str, *details: Any) -> Any:
    prompts.append((kind, details))
    queue = _answers.get(kind)
    return queue.pop(0) if queue else None


def show_plain_text_report(title: str, contents: str) -> None:
    reports.append({"kind": "plain", "title": title, "contents": contents})


def show_markdown_report(title: str, contents: str, plaintext: str = "") -> None:
    reports.append({"kind": "markdown", "title": title, "contents": contents, "plaintext": plaintext})


def show_html_report(title: str, contents: str, plaintext: str = "") -> None:
    reports.append({"kind": "html", "title": title, "contents": contents, "plaintext": plaintext})


def show_message_box(
    title: str,
    text: str,
    buttons: MessageBoxButtonSet = MessageBoxButtonSet.OKButtonSet,
    icon: MessageBoxIcon = MessageBoxIcon.InformationIcon,
) -> MessageBoxButtonResult:
    message_boxes.append({"title": title, "text": text, "buttons": buttons, "icon": icon})
    answer = _answer("show_message_box", title, text)
    return MessageBoxButtonResult.OKButton if answer is None else answer


def get_text_line_input(prompt: str, title: str) -> bytes | None:
    """Like the real function, returns the undecoded ``bytes`` of the answer."""
    answer = _answer("get_text_line_input", prompt, title)
    return None if answer is None else str(answer).encode("utf-8")


def get_int_input(prompt: str, title: str) -> int | None:
    return _answer("get_int_input", prompt, title)


def get_choice_input(prompt: str, title: str, choices: list[str]) -> int | None:
    for choice in choices:
        choice.encode("charmap")
    return _answer("get_choice_input", prompt, title, list(choices))


def get_open_filename_input(prompt: str, ext: str = "") -> str | None:
    return _answer("get_open_filename_input", prompt, ext)


def get_save_filename_input(prompt: str, ext: str = "", default_name: str = "") -> str | None:
    return _answer("get_save_filename_input", prompt, ext, default_name)


def get_directory_name_input(prompt: str, default_name: str = "") -> str | None:
    return _answer("get_directory_name_input", prompt, default_name)


def get_checkbox_input(prompt: str, title: str, default: bool = False) -> bool | None:
    return _answer("get_checkbox_input", prompt, title, default)


class LabelField:
    def __init__(self, text: str) -> None:
        self.text = text


class SeparatorField:
    pass


class _InputField:
    def __init__(self, prompt: str, default: Any = None) -> None:
        self.prompt = prompt
        self.default = default
        self.result: Any = None


class TextLineField(_InputField):
    def __init__(self, prompt: str, default: str | None = None) -> None:
        _InputField.__init__(self, prompt, default)


class MultilineTextField(_InputField):
    def __init__(self, prompt: str, default: str | None = None) -> None:
        _InputField.__init__(self, prompt, default)


class IntegerField(_InputField):
    def __init__(self, prompt: str, default: int | None = None) -> None:
        _InputField.__init__(self, prompt, default)


class AddressField(_InputField):
    def __init__(self, prompt: str, view: Any = None, current_address: int = 0, default: int | None = None) -> None:
        _InputField.__init__(self, prompt, default)
        self.view = view
        self.current_address = current_address


class ChoiceField(_InputField):
    def __init__(self, prompt: str, choices: list[str], default: int | None = None) -> None:
        _InputField.__init__(self, prompt, default)
        self.choices = choices


class OpenFileNameField(_InputField):
    def __init__(self, prompt: str, ext: str = "", default: str | None = None) -> None:
        _InputField.__init__(self, prompt, default)
        self.ext = ext


class SaveFileNameField(_InputField):
    def __init__(self, prompt: str, ext: str = "", default_name: str = "", default: str | None = None) -> None:
        _InputField.__init__(self, prompt, default)
        self.ext = ext
        self.default_name = default_name


class DirectoryNameField(_InputField):
    def __init__(self, prompt: str, default_name: str = "", default: str | None = None) -> None:
        _InputField.__init__(self, prompt, default)
        self.default_name = default_name


class CheckboxField(_InputField):
    def __init__(self, prompt: str, default: bool | None) -> None:
        _InputField.__init__(self, prompt, default)


def get_form_input(fields: list[Any], title: str) -> bool:
    """Fill the input fields from the next queued answer.

    The answer is ``None`` (cancel), a ``dict`` mapping prompts to results (fields not
    mentioned keep their default, as if the user left them alone) or a ``list`` with
    one result per input field.
    """
    inputs = [field for field in fields if isinstance(field, _InputField)]
    for field in fields:
        if not (field is None or isinstance(field, (str, LabelField, SeparatorField, _InputField))):
            raise TypeError(f"unsupported form field {type(field).__name__}")
    answer = _answer("get_form_input", title, [(type(field).__name__, field.prompt, field.default) for field in inputs])
    if answer is None:
        return False
    if isinstance(answer, dict):
        unknown = set(answer) - {field.prompt for field in inputs}
        if unknown:
            raise KeyError(f"no form fields named {sorted(unknown)}")
        for field in inputs:
            field.result = answer.get(field.prompt, field.default)
    else:
        if len(answer) != len(inputs):
            raise ValueError(f"{len(inputs)} form answers needed, got {len(answer)}")
        for field, value in zip(inputs, answer):
            field.result = value
    return True


# ----------------------------------------------------------- binary views


class FileMetadata:
    _next_session = 1

    def __init__(self, filename: str | None = None, handle: Any = None) -> None:
        self.filename = filename or ""
        self.original_filename = self.filename
        self.session_id = FileMetadata._next_session
        FileMetadata._next_session += 1

    @contextlib.contextmanager
    def undoable_transaction(self) -> Iterator[None]:
        yield


class Segment:
    def __init__(
        self,
        start: int,
        length: int,
        data_offset: int = 0,
        data_length: int | None = None,
        *,
        readable: bool = True,
        writable: bool = False,
        executable: bool = False,
    ) -> None:
        self.start = start
        self.length = length
        self.data_offset = data_offset
        self.data_length = length if data_length is None else data_length
        self.readable = readable
        self.writable = writable
        self.executable = executable

    @property
    def end(self) -> int:
        return self.start + self.length

    def __contains__(self, addr: object) -> bool:
        return isinstance(addr, int) and self.start <= addr < self.end


class Section:
    def __init__(
        self, name: str, start: int, length: int, semantics: SectionSemantics = SectionSemantics.DefaultSectionSemantics
    ) -> None:
        self.name = name
        self.start = start
        self.length = length
        self.semantics = semantics

    @property
    def end(self) -> int:
        return self.start + self.length


class Symbol:
    def __init__(
        self,
        sym_type: SymbolType | str,
        addr: int,
        short_name: str,
        full_name: str | None = None,
        raw_name: str | None = None,
        binding: SymbolBinding | None = None,
        namespace: Any = None,
        ordinal: int = 0,
    ) -> None:
        self.type = SymbolType[sym_type] if isinstance(sym_type, str) else SymbolType(sym_type)
        self.address = addr
        self.short_name = short_name
        self.name = short_name
        self.full_name = short_name if full_name is None else full_name
        self.raw_name = self.full_name if raw_name is None else raw_name
        self.binding = SymbolBinding.NoBinding if binding is None else binding
        self.namespace = namespace
        self.ordinal = ordinal


class Function:
    def __init__(self, view: BinaryView, start: int, name: str | None = None) -> None:
        self.view = view
        self.start = start
        self.name = name or f"sub_{start:x}"
        self.comments: dict[int, str] = {}

    @property
    def symbol(self) -> Symbol:
        return Symbol(SymbolType.FunctionSymbol, self.start, self.name)

    def set_comment_at(self, addr: int, comment: str) -> None:
        if comment:
            self.comments[addr] = comment
        else:
            self.comments.pop(addr, None)

    def get_comment_at(self, addr: int) -> str:
        return self.comments.get(addr, "")


_METADATA_SCALARS = (str, int, float, bool, bytes)


def _check_metadata(value: Any, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("metadata nests too deeply")
    if isinstance(value, _METADATA_SCALARS):
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _check_metadata(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("metadata dictionary keys must be str")
            _check_metadata(item, depth + 1)
        return
    raise ValueError(f"{type(value).__name__} cannot be stored as metadata")


class BinaryView:
    """A bytearray-backed view mapped at ``start`` with segments, sections, functions,
    symbols, comments and metadata."""

    def __init__(
        self,
        data: bytes | bytearray = b"",
        *,
        file: FileMetadata | None = None,
        start: int = 0,
        segments: list[Segment] | None = None,
        sections: list[Section] | None = None,
        view_type: str = "Raw",
    ) -> None:
        self._data = bytearray(data)
        self._file = file if file is not None else FileMetadata()
        self._start = start
        self._segments = list(segments) if segments is not None else [Segment(start, len(self._data))]
        self._sections = {section.name: section for section in sections or []}
        self._functions: dict[int, Function] = {}
        self._symbols: dict[int, Symbol] = {}
        self._comments: dict[int, str] = {}
        self._metadata: dict[str, Any] = {}
        self.view_type = view_type

    # -- identity

    @property
    def file(self) -> FileMetadata:
        return self._file

    @property
    def start(self) -> int:
        return self._start

    @property
    def end(self) -> int:
        return self._start + len(self._data)

    @property
    def length(self) -> int:
        return len(self._data)

    def __len__(self) -> int:
        return len(self._data)

    # -- bytes

    def is_valid_offset(self, addr: int) -> bool:
        return self._start <= addr < self.end

    def read(self, addr: int, length: int) -> bytes:
        if length <= 0 or not self.is_valid_offset(addr):
            return b""
        offset = addr - self._start
        return bytes(self._data[offset : offset + length])

    def write(self, addr: int, data: bytes, except_on_relocation: bool = True) -> int:
        if not self.is_valid_offset(addr):
            return 0
        offset = addr - self._start
        count = min(len(data), len(self._data) - offset)
        self._data[offset : offset + count] = data[:count]
        return count

    # -- layout

    @property
    def segments(self) -> list[Segment]:
        return list(self._segments)

    @property
    def sections(self) -> dict[str, Section]:
        return dict(self._sections)

    def get_segment_at(self, addr: int) -> Segment | None:
        return next((segment for segment in self._segments if addr in segment), None)

    def get_sections_at(self, addr: int) -> list[Section]:
        return [section for section in self._sections.values() if section.start <= addr < section.end]

    def get_section_by_name(self, name: str) -> Section | None:
        return self._sections.get(name)

    # -- functions and symbols

    @property
    def functions(self) -> list[Function]:
        return [self._functions[addr] for addr in sorted(self._functions)]

    def add_function(self, addr: int, plat: Any = None, auto_discovered: bool = False, func_type: Any = None) -> Function:
        function = self._functions.setdefault(addr, Function(self, addr))
        return function

    def get_function_at(self, addr: int, plat: Any = None) -> Function | None:
        return self._functions.get(addr)

    def get_functions_at(self, addr: int) -> list[Function]:
        function = self._functions.get(addr)
        return [] if function is None else [function]

    @property
    def symbols(self) -> dict[str, list[Symbol]]:
        mapping: dict[str, list[Symbol]] = {}
        for symbol in self._symbols.values():
            mapping.setdefault(symbol.name, []).append(symbol)
        return mapping

    def define_user_symbol(self, sym: Symbol) -> None:
        self._symbols[sym.address] = sym
        if sym.address in self._functions and sym.type == SymbolType.FunctionSymbol:
            self._functions[sym.address].name = sym.name

    def get_symbol_at(self, addr: int, namespace: Any = None) -> Symbol | None:
        return self._symbols.get(addr)

    def get_symbols_by_name(self, name: str, namespace: Any = None, ordered_filter: Any = None) -> list[Symbol]:
        return [symbol for symbol in self._symbols.values() if symbol.name == name]

    # -- annotations

    def set_comment_at(self, addr: int, comment: str) -> None:
        if comment:
            self._comments[addr] = comment
        else:
            self._comments.pop(addr, None)

    def get_comment_at(self, addr: int) -> str:
        return self._comments.get(addr, "")

    def store_metadata(self, key: str, md: Any, flags: Any = None, isAuto: bool | None = None) -> None:
        if not isinstance(key, str):
            raise TypeError("metadata keys must be str")
        _check_metadata(md)
        self._metadata[key] = copy.deepcopy(md)

    def query_metadata(self, key: str) -> Any:
        if key not in self._metadata:
            raise KeyError(key)
        return copy.deepcopy(self._metadata[key])

    def remove_metadata(self, key: str) -> None:
        self._metadata.pop(key, None)

    @contextlib.contextmanager
    def undoable_transaction(self) -> Iterator[None]:
        """Changes made inside are rolled back when the block raises."""
        saved = (bytearray(self._data), dict(self._comments), copy.deepcopy(self._metadata), dict(self._symbols))
        try:
            yield
        except BaseException:
            self._data, self._comments, self._metadata, self._symbols = saved
            raise


FakeBinaryView = BinaryView
FakeFileMetadata = FileMetadata


# ---------------------------------------------------------------------- reset


def reset() -> None:
    """Forget everything recorded so far."""
    PluginCommand.registered.clear()
    BinaryViewEvent.callbacks.clear()
    Settings.groups.clear()
    Settings.schema.clear()
    Settings.values.clear()
    Settings.honor_aliases = True
    BackgroundTaskThread.started.clear()
    reports.clear()
    message_boxes.clear()
    prompts.clear()
    _answers.clear()
    jobs.clear()
    log.reset()
    _binaryninjacore.reset()
    set_ui_enabled(True)
    set_user_directory(None)
    FileMetadata._next_session = 1

