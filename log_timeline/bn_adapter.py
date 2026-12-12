"""The Binary Ninja boundary of Log Timeline.

This module converts what Binary Ninja hands over (log callback arguments, views,
settings, dialog results) into core models and applies results back (reports,
message boxes, log messages, background tasks).  The plugin layer never touches the
``binaryninja`` module for anything but command and setting registration.

Binary Ninja's Python API has no wrapper for log listeners, so :class:`LogCapture`
fills a ``BNLogListener`` structure from ``binaryninja._binaryninjacore`` and passes
it to ``BNRegisterLogListener``: the C API the C++ ``LogListener`` class uses.  The
callbacks run on whichever thread logs.  They only append to the ring buffer and queue
the entry for the optional file sink (a :class:`~.files.SinkWriter` thread does
the disk I/O), never log themselves (a thread-local guard drops anything logged while
a message is being handled, and anything the writer thread logs) and never raise.
"""

from __future__ import annotations

import contextlib
import threading
import time
import traceback
from typing import Any, Callable, Iterator, Mapping, Sequence

import binaryninja as bn

from .core.config import SettingSpec
from .core.errors import Cancelled
from .core.models import LEVELS, MAX_THREAD_ID, LogEntry, level_from_bn, level_to_bn
from .core.ringbuffer import RingBuffer
from .files import FileSink, SinkWriter

__all__ = [
    "CASE_FIELD",
    "CaptureUnavailable",
    "FILTER_FIELDS",
    "FILTER_FLAGS",
    "LOGGER_NAME",
    "LogCapture",
    "Periodic",
    "ask_choice_form",
    "ask_filter",
    "ask_open_path",
    "ask_save_path",
    "ask_yes_no",
    "check_core",
    "decode_bn_string",
    "defer",
    "entry_from_bn",
    "load_core",
    "log_error",
    "log_info",
    "log_warn",
    "migrate_settings",
    "progress_reporter",
    "read_settings",
    "register_view_listener",
    "run_in_background",
    "session_name",
    "session_of_view",
    "show_message",
    "show_text_report",
    "ui_enabled",
    "user_directory",
    "view_name",
]

LOGGER_NAME = "Log Timeline"
_CORE_NAMES = ("BNLogListener", "BNRegisterLogListener", "BNUnregisterLogListener")
_MAX_INTERNED_THREADS = 4096
SINK_WAIT_SECONDS = 10.0
"""How long attaching, detaching or flushing the log file waits for the writer thread."""

FILTER_FIELDS: tuple[tuple[str, str], ...] = (
    ("levels", "Levels (e.g. warning+ or info,error; empty: all)"),
    ("logger", "Logger globs, comma-separated (* and ?; empty: any)"),
    ("exclude", "Leave out loggers (globs, comma-separated; empty: none)"),
    ("message", "Message regular expression (empty: any)"),
    ("sessions", "Sessions (e.g. 0,3; empty: all)"),
    ("threads", "Thread ids (e.g. 1234,0x4d2; empty: all)"),
    ("since", "Since (e.g. -5m, +12s, 18:20, 2026-11-29 18:20; empty: start)"),
    ("until", "Until (same forms; empty: now)"),
)
FILTER_FLAGS: tuple[tuple[str, str, bool], ...] = (
    ("invert", "Show entries whose message does NOT match the regular expression", False),
    ("traces", "The regular expression also searches stack traces", True),
    ("ignore_case", "Case-insensitive matching", True),
)
CASE_FIELD = FILTER_FLAGS[2][1]


class CaptureUnavailable(RuntimeError):
    """This Binary Ninja build does not expose the log listener C API."""


# ----------------------------------------------------------------- conversion


def decode_bn_string(value: object) -> str:
    """Text for a value Binary Ninja passed as ``char*`` (``None`` is the empty string)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def session_name(session: object) -> str:
    """The core's name for a log session id (``"0"`` is the global session)."""
    if isinstance(session, int) and not isinstance(session, bool):
        return str(session)
    return decode_bn_string(session)


def _thread_id(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_THREAD_ID:
        return None
    return value


def entry_from_bn(
    session: object,
    level: int,
    message: object,
    logger: object,
    *,
    timestamp: float,
    stack_trace: object = None,
    thread: object = None,
    sequence: int | None = None,
    monotonic: float | None = None,
) -> LogEntry:
    """A :class:`LogEntry` from the arguments of a ``BNLogListener`` callback.

    The stack trace is kept in its own field (trailing line breaks removed); a thread
    id that is not a non-negative 64-bit integer is dropped.
    """
    return LogEntry(
        timestamp,
        level_from_bn(level),
        decode_bn_string(logger),
        decode_bn_string(message),
        session_name(session),
        thread=_thread_id(thread),
        stack_trace=decode_bn_string(stack_trace).rstrip("\r\n"),
        sequence=sequence,
        monotonic=monotonic,
    )


def session_of_view(view: Any) -> str | None:
    """The log session of a view (``view.file.session_id``), or ``None`` if it has none."""
    try:
        session = view.file.session_id
    except Exception:
        return None
    if isinstance(session, bool) or not isinstance(session, int):
        return None
    return str(session)


def view_name(view: Any) -> str:
    """The file name of a view, without its directory (``""`` when unknown).

    Both ``/`` and ``\\`` separate directories on every platform, so a Windows path
    is split on Linux and macOS too.
    """
    try:
        name = view.file.filename
    except Exception:
        return ""
    return name.replace("\\", "/").rsplit("/", 1)[-1] if isinstance(name, str) else ""


def register_view_listener(callback: Callable[[Any], None]) -> bool:
    """Call ``callback(view)`` for every view Binary Ninja finishes loading.

    Returns ``False`` when this build cannot report views.  ``callback`` must not raise.
    """
    try:
        bn.BinaryViewEvent.register(bn.BinaryViewEventType.BinaryViewFinalizationEvent, callback)
    except Exception:
        return False
    return True


# -------------------------------------------------------------- log capture


def check_core(core: Any) -> Any:
    """``core`` if it offers the log listener API, else :class:`CaptureUnavailable`."""
    missing = [name for name in _CORE_NAMES if not hasattr(core, name)]
    if missing:
        raise CaptureUnavailable("this Binary Ninja build lacks " + ", ".join(missing))
    try:
        names = {item[0] for item in core.BNLogListener._fields_}
    except (AttributeError, TypeError, IndexError):
        raise CaptureUnavailable("BNLogListener has an unexpected layout") from None
    if not {"log", "getLogLevel"} <= names:
        raise CaptureUnavailable("BNLogListener has an unexpected layout")
    return core


def load_core() -> Any:
    """``binaryninja._binaryninjacore`` after :func:`check_core`."""
    try:
        from binaryninja import _binaryninjacore as core
    except ImportError as exc:
        raise CaptureUnavailable(f"binaryninja._binaryninjacore cannot be imported ({exc})") from None
    return check_core(core)


class LogCapture:
    """Feeds Binary Ninja log messages into a ring buffer and, optionally, a file sink.

    Every recorded entry gets the next sequence number (1, 2, ...) and the reading of
    the monotonic clock, under one lock, so the sequence numbers follow the order of
    the buffer exactly.
    """

    def __init__(
        self,
        buffer: RingBuffer,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        min_level: str = "INFO",
        on_sink_error: Callable[[str], None] | None = None,
        core_loader: Callable[[], Any] = load_core,
    ) -> None:
        if not isinstance(buffer, RingBuffer):
            raise TypeError("buffer must be a RingBuffer")
        self._buffer = buffer
        self._clock = clock
        self._monotonic = monotonic
        self._min_rank = level_to_bn(min_level)
        self._on_sink_error = on_sink_error
        self._core_loader = core_loader
        self._state_lock = threading.Lock()
        self._sink_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._record_lock = threading.Lock()
        self._local = threading.local()
        self._core: Any = None
        self._listener: Any = None
        self._callbacks: tuple[Any, ...] = ()
        self._active = False
        self._sink: FileSink | None = None
        self._sink_error: str | None = None
        self._failures = 0
        self._last_failure: str | None = None
        self._sequence = 0
        self._threads: dict[int, int] = {}
        self._writer = SinkWriter(on_error=self._sink_failed, on_thread_start=self._writer_started)

    # -- state

    @property
    def buffer(self) -> RingBuffer:
        return self._buffer

    @property
    def active(self) -> bool:
        """Whether the listener is registered with the core."""
        return self._active

    @property
    def min_level(self) -> str:
        return LEVELS[self._min_rank]

    def set_min_level(self, level: str) -> None:
        """Capture ``level`` and above from now on (the core is told to re-query)."""
        rank = level_to_bn(level)
        if rank != self._min_rank:
            self._min_rank = rank
            if self._active:
                self._update_listeners()

    @property
    def sequence(self) -> int:
        """The sequence number of the newest recorded entry (0 before the first)."""
        return self._sequence

    @property
    def sink(self) -> FileSink | None:
        return self._sink

    @property
    def sink_error(self) -> str | None:
        """Why the last sink was stopped, until another sink is attached or detached."""
        return self._sink_error

    @property
    def failures(self) -> int:
        """Messages that could not be recorded."""
        return self._failures

    @property
    def last_failure(self) -> str | None:
        return self._last_failure

    def monotonic(self) -> float:
        """A reading of the monotonic clock the entries use."""
        return float(self._monotonic())

    # -- registration

    def start(self) -> bool:
        """Register the listener; ``False`` if it already is.  Raises :class:`CaptureUnavailable`."""
        with self._state_lock:
            if self._active:
                return False
            core = self._core if self._core is not None else self._core_loader()
            if self._listener is None:
                try:
                    self._listener = self._build_listener(core)
                except Exception as exc:
                    raise CaptureUnavailable(f"cannot create a log listener ({exc})") from None
            self._core = core
            self._active = True
            try:
                core.BNRegisterLogListener(self._listener)
            except Exception:
                self._active = False
                raise
        self._update_listeners()
        return True

    def stop(self) -> bool:
        """Unregister the listener; ``False`` if it was not registered."""
        with self._state_lock:
            if not self._active:
                return False
            self._active = False
            self._core.BNUnregisterLogListener(self._listener)
        return True

    def _build_listener(self, core: Any) -> Any:
        types = dict(core.BNLogListener._fields_)
        listener = core.BNLogListener()
        callbacks = []
        for name, function in (
            ("log", self._on_log),
            ("logWithStackTrace", self._on_log_with_stack_trace),
            ("close", self._on_close),
            ("getLogLevel", self._on_get_log_level),
        ):
            factory = types.get(name)
            if factory is None:
                continue
            callback = factory(function)
            setattr(listener, name, callback)
            callbacks.append(callback)
        # The core keeps raw pointers to these callbacks: they must outlive any registration.
        self._callbacks = tuple(callbacks)
        return listener

    def _update_listeners(self) -> None:
        update = getattr(self._core, "BNUpdateLogListeners", None)
        if callable(update):
            update()

    # -- sink

    def attach_sink(self, sink: FileSink) -> None:
        """Also write every captured entry to ``sink`` (the previous sink is closed).

        The writer thread closes the previous sink, and with it its lock, after
        the entries queued for it and before it writes anything to ``sink``, so the
        two never compete for the same lock.  Returns once that is done (or after
        :data:`SINK_WAIT_SECONDS`).
        """
        if not isinstance(sink, FileSink):
            raise TypeError("sink must be a FileSink")
        with self._sink_lock:
            self._sink = sink
            self._sink_error = None
            ticket = self._writer.set_sink(sink)
        self._writer.wait(ticket, SINK_WAIT_SECONDS)

    def detach_sink(self) -> None:
        """Stop writing to the sink and close it (after the entries already queued)."""
        with self._sink_lock:
            self._sink = None
            self._sink_error = None
            ticket = self._writer.set_sink(None)
        self._writer.wait(ticket, SINK_WAIT_SECONDS)

    def flush_sink(self, timeout: float = SINK_WAIT_SECONDS) -> bool:
        """Wait until every entry captured so far is in the log file, then flush it.

        Returns ``False`` when the writer did not finish within ``timeout`` seconds.
        Raises :class:`~.core.errors.SinkError` when the flush fails.
        """
        done = self._writer.wait(self._writer.barrier(), timeout)
        sink = self._sink
        if sink is not None:
            sink.flush()
        return done

    @property
    def sink_dropped(self) -> int:
        """Entries left out of the log file because the disk did not keep up."""
        return self._writer.dropped

    def _writer_started(self) -> None:
        self._local.busy = True  # what the writer thread logs is not captured

    def _sink_failed(self, sink: FileSink, reason: str) -> None:
        with self._sink_lock:
            if self._sink is not sink:
                return
            self._sink = None
            self._sink_error = reason
            self._writer.set_sink(None)  # closes it (a writer that failed already did)
        callback = self._on_sink_error
        if callback is not None:
            try:
                callback(reason)
            except Exception:
                pass

    # -- messages

    def _intern_thread(self, thread: object) -> int | None:
        value = _thread_id(thread)
        if value is None:
            return None
        known = self._threads.get(value)
        if known is not None:
            return known
        if len(self._threads) < _MAX_INTERNED_THREADS:
            self._threads[value] = value  # one int object per thread keeps a full buffer small
        return value

    def _record(self, session: object, rank: int, message: object, logger: object, trace: object, thread: object) -> LogEntry:
        thread_id = self._intern_thread(thread)
        with self._record_lock:
            entry = self._append_locked(session, rank, message, logger, trace, thread_id)
        self._submit(entry)
        return entry

    def _append_locked(
        self, session: object, rank: int, message: object, logger: object, trace: object, thread_id: int | None
    ) -> LogEntry:
        # The caller holds ``_record_lock``.
        entry = entry_from_bn(
            session,
            rank,
            message,
            logger,
            timestamp=self._clock(),
            stack_trace=trace,
            thread=thread_id,
            sequence=self._sequence + 1,
            monotonic=self.monotonic(),
        )
        self._buffer.append(entry)
        self._sequence += 1
        return entry

    def _submit(self, entry: LogEntry) -> None:
        if self._sink is not None:
            self._writer.submit(entry)  # only queued: the writer thread does the disk I/O

    @contextlib.contextmanager
    def frozen(self) -> Iterator[Callable[..., LogEntry | None]]:
        """No entry is recorded while the block runs (on another thread, recording waits).

        Inside it the buffer and :attr:`sequence` agree: the newest entry in the
        buffer has the sequence number :attr:`sequence` (unless it was evicted).
        The block receives a ``mark(message, *, level="INFO")`` function that records
        a marker (as :meth:`add_marker` does) at once, so the marker comes before any
        entry that another thread is waiting to record, whatever the scheduler does.
        Must not be entered by a thread that is handling a message.
        """
        marked: list[LogEntry] = []

        def mark(message: str, *, level: str = "INFO") -> LogEntry | None:
            try:
                entry = self._append_locked(
                    "0", level_to_bn(level), message, LOGGER_NAME, None, self._intern_thread(threading.get_ident())
                )
            except Exception as exc:
                self._count_failure(exc)
                return None
            marked.append(entry)
            return entry

        with self._record_lock:
            yield mark
        for entry in marked:
            self._submit(entry)

    def snapshot(self) -> tuple[list[LogEntry], int]:
        """The buffered entries and :attr:`sequence`, read together."""
        with self._record_lock:
            return self._buffer.entries(), self._sequence

    def handle(
        self,
        session: object,
        level: object,
        message: object,
        logger: object,
        stack_trace: object = None,
        thread: object = None,
    ) -> LogEntry | None:
        """Record one message exactly as the listener callbacks do.

        Returns the recorded entry, or ``None`` when the message is below the minimum
        level, arrives while this thread is already handling a message (or inside
        :meth:`suppressed`), or cannot be recorded (counted in :attr:`failures`).
        Never raises.
        """
        local = self._local
        if getattr(local, "busy", False):
            return None
        local.busy = True
        try:
            rank = int(level)  # type: ignore[call-overload]
            if rank < self._min_rank:
                return None
            return self._record(session, rank, message, logger, stack_trace, thread)
        except Exception as exc:
            self._count_failure(exc)
            return None
        finally:
            local.busy = False

    def add_marker(self, message: str, *, level: str = "INFO") -> LogEntry | None:
        """Record a message of Log Timeline itself whatever the minimum level is.

        Used for markers such as "Capture paused" that must appear in the timeline
        even when ordinary messages of that level are not captured.
        """
        try:
            return self._record("0", level_to_bn(level), message, LOGGER_NAME, None, threading.get_ident())
        except Exception as exc:
            self._count_failure(exc)
            return None

    def _count_failure(self, exc: Exception) -> None:
        with self._stats_lock:
            self._failures += 1
            self._last_failure = f"{type(exc).__name__}: {exc}"

    @contextlib.contextmanager
    def suppressed(self) -> Iterator[None]:
        """Messages logged by this thread inside the block are not captured."""
        local = self._local
        previous = getattr(local, "busy", False)
        local.busy = True
        try:
            yield
        finally:
            local.busy = previous

    def _on_log(self, ctxt: object, session: int, level: int, message: object, logger: object, tid: int) -> None:
        if self._active:
            self.handle(session, level, message, logger, None, tid)

    def _on_log_with_stack_trace(
        self, ctxt: object, session: int, level: int, stack_trace: object, message: object, logger: object, tid: int
    ) -> None:
        if self._active:
            self.handle(session, level, message, logger, stack_trace, tid)

    def _on_close(self, ctxt: object) -> None:
        if self._sink is not None:
            self._writer.wait(self._writer.close_files(), SINK_WAIT_SECONDS)

    def _on_get_log_level(self, ctxt: object) -> int:
        return self._min_rank


# ------------------------------------------------------------------ settings


def read_settings(specs: Sequence[SettingSpec]) -> dict[str, object]:
    """The stored value of every setting that can be read (unreadable ones are left out)."""
    settings = bn.Settings()
    values: dict[str, object] = {}
    for spec in specs:
        try:
            if spec.kind == "boolean":
                values[spec.key] = settings.get_bool(spec.key)
            elif spec.kind == "number":
                values[spec.key] = settings.get_integer(spec.key)
            else:
                values[spec.key] = settings.get_string(spec.key)
        except Exception:
            continue
    return values


def _get_with_scope(settings: Any, kind: str, key: str) -> tuple[object, Any]:
    """``(value, scope it came from)`` of ``key`` read as a ``kind`` setting."""
    if kind == "boolean":
        return settings.get_bool_with_scope(key)
    if kind == "number":
        return settings.get_integer_with_scope(key)
    return settings.get_string_with_scope(key)


def _set_user_value(settings: Any, kind: str, key: str, value: object) -> bool:
    user = bn.SettingsScope.SettingsUserScope
    if kind == "boolean":
        return bool(settings.set_bool(key, value, None, user))
    if kind == "number":
        return bool(settings.set_integer(key, value, None, user))
    return bool(settings.set_string(key, value, None, user))


def migrate_settings(specs: Sequence[SettingSpec]) -> list[str]:
    """Carry user values stored under the old keys of ``specs`` over to the new keys.

    Run right after the settings are registered.  Binary Ninja itself carries a value
    stored under an old key over when the setting is registered, because every
    schema lists the old key in ``"aliases"``.  This function also covers an old key
    that is still registered (for example by an older copy of the plugin loaded in
    the same session): when the new key has no user value yet and the old key has
    one, the value (see :meth:`SettingSpec.storable`) is stored under the new key and
    the old key is reset.  A new key that already has a user value is never touched,
    so running this again changes nothing.  Returns the new keys that received a
    value; never raises.
    """
    user = bn.SettingsScope.SettingsUserScope
    try:
        settings = bn.Settings()
    except Exception:
        return []
    migrated = []
    for spec in specs:
        for alias in spec.aliases:
            try:
                if _get_with_scope(settings, spec.kind, spec.key)[1] == user:
                    break  # the user already has a value under the new key (or it was carried over)
                if alias == spec.key or not settings.contains(alias):
                    continue
                raw, scope = _get_with_scope(settings, spec.kind, alias)
                if scope != user:
                    continue
                value = spec.storable(raw)
                if value is not None and _set_user_value(settings, spec.kind, spec.key, value):
                    settings.reset(alias, None, user)
                    migrated.append(spec.key)
                    break
            except Exception:
                continue
    return migrated


def user_directory() -> str | None:
    try:
        path = bn.user_directory()
    except Exception:
        return None
    return decode_bn_string(path) or None


class Periodic:
    """Calls ``func`` every ``interval`` seconds on a daemon thread until :meth:`stop`.

    Exceptions from ``func`` are logged once per distinct message and never stop the
    thread.
    """

    def __init__(self, interval: float, func: Callable[[], None], *, name: str = LOGGER_NAME) -> None:
        if not interval > 0:
            raise ValueError("interval must be positive")
        self._interval = float(interval)
        self._func = func
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._errors: set[str] = set()

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._func()
            except Exception as exc:
                text = f"{type(exc).__name__}: {exc}"
                if text not in self._errors:
                    self._errors.add(text)
                    log_error("Log Timeline could not apply the settings:\n" + traceback.format_exc())


# ------------------------------------------------------------------------ UI


def ui_enabled() -> bool:
    try:
        return bool(bn.core_ui_enabled())
    except Exception:
        return False


def log_info(text: str) -> None:
    bn.log_info(text, LOGGER_NAME)


def log_warn(text: str) -> None:
    bn.log_warn(text, LOGGER_NAME)


def log_error(text: str) -> None:
    bn.log_error(text, LOGGER_NAME)


def show_message(title: str, text: str, *, error: bool = False) -> None:
    """Log ``text`` and, when the UI is running, also show it in a message box."""
    if error:
        log_error(text)
    else:
        log_info(text)
    if ui_enabled():
        icon = bn.MessageBoxIcon.ErrorIcon if error else bn.MessageBoxIcon.InformationIcon
        bn.show_message_box(title, text, bn.MessageBoxButtonSet.OKButtonSet, icon)


def ask_yes_no(title: str, question: str, *, default: bool) -> bool:
    """Ask a Yes/No question in a message box; without a UI the answer is ``default``."""
    if not ui_enabled():
        return default
    answer = bn.show_message_box(title, question, bn.MessageBoxButtonSet.YesNoButtonSet, bn.MessageBoxIcon.QuestionIcon)
    return answer == bn.MessageBoxButtonResult.YesButton


def show_text_report(title: str, text: str) -> None:
    bn.show_plain_text_report(title, text)


def _answer(value: object) -> str | None:
    text = None if value is None else decode_bn_string(value)
    return text or None


def ask_save_path(prompt: str, extensions: str, default_name: str) -> str | None:
    return _answer(bn.get_save_filename_input(prompt, extensions, default_name))


def ask_open_path(prompt: str, extensions: str) -> str | None:
    return _answer(bn.get_open_filename_input(prompt, extensions))


def _latin1(text: str) -> str:
    """Binary Ninja encodes choice labels as Latin-1: replace what it cannot encode."""
    return text.encode("latin-1", "replace").decode("latin-1")


def ask_filter(defaults: Mapping[str, object], *, note: str = "") -> dict[str, object] | None:
    """Show the filter form; the answers keyed like :data:`FILTER_FIELDS` and :data:`FILTER_FLAGS`.

    ``note`` is shown as a label above the fields (for example the known sessions).
    Returns ``None`` when the dialog is cancelled.
    """
    text_fields = [bn.TextLineField(prompt, str(defaults.get(key, ""))) for key, prompt in FILTER_FIELDS]
    flags = [(key, bn.CheckboxField(prompt, bool(defaults.get(key, default)))) for key, prompt, default in FILTER_FLAGS]
    fields: list[Any] = [bn.LabelField(note)] if note else []
    fields += text_fields + [checkbox for _, checkbox in flags]
    if not bn.get_form_input(fields, "Log Timeline Filter"):
        return None
    answers: dict[str, object] = {
        key: decode_bn_string(field.result) for (key, _), field in zip(FILTER_FIELDS, text_fields)
    }
    for (key, _, default), (_, checkbox) in zip(FILTER_FLAGS, flags):
        answers[key] = bool(defaults.get(key, default)) if checkbox.result is None else bool(checkbox.result)
    return answers


def ask_choice_form(
    title: str,
    choices: Sequence[str] = (),
    checkbox: str | None = None,
    *,
    choice_prompt: str = "Entries",
    default: int = 0,
) -> tuple[int, bool] | None:
    """A form with an optional choice (``default`` preselected) and an optional checkbox (checked).

    Returns ``(chosen index, checkbox state)``, or ``None`` when cancelled.
    """
    fields: list[Any] = []
    preselected = min(max(default, 0), max(len(choices) - 1, 0))
    choice = bn.ChoiceField(choice_prompt, [_latin1(item) for item in choices], preselected) if len(choices) > 1 else None
    if choice is not None:
        fields.append(choice)
    box = bn.CheckboxField(checkbox, True) if checkbox else None
    if box is not None:
        fields.append(box)
    if not fields:
        return 0, bool(checkbox)
    if not bn.get_form_input(fields, title):
        return None
    index = preselected if choice is None or choice.result is None else int(choice.result)
    checked = box is not None and (True if box.result is None else bool(box.result))
    return min(max(index, 0), max(len(choices) - 1, 0)), checked


def defer(func: Callable[[], None]) -> None:
    """Run ``func`` later on a worker thread; safe to call from inside a log callback."""
    enqueue = getattr(bn, "worker_enqueue", None)
    if callable(enqueue):
        enqueue(func, LOGGER_NAME)
    else:
        threading.Thread(target=func, name=LOGGER_NAME, daemon=True).start()


class _Task(bn.BackgroundTaskThread):  # type: ignore[misc]
    def __init__(self, title: str, work: Callable[[Any], None]) -> None:
        bn.BackgroundTaskThread.__init__(self, title, True)
        self._title = title
        self._work = work

    def run(self) -> None:
        try:
            self._work(self)
        except Cancelled:
            log_info(f"Cancelled: {self._title}")
        except Exception:
            log_error("A Log Timeline task failed:\n" + traceback.format_exc())


def run_in_background(title: str, work: Callable[[Any], None]) -> None:
    """Run ``work(task)`` in a cancellable background task; its exceptions are logged.

    ``work`` should report progress and honour the Cancel button through
    :func:`progress_reporter`; raising :class:`~.core.errors.Cancelled` ends the task
    with a "Cancelled" log line.
    """
    _Task(title, work).start()


def progress_reporter(task: Any, label: str) -> Callable[[int, int], None]:
    """A ``progress(done, total)`` callback that updates ``task`` and raises ``Cancelled``.

    The task text becomes ``"<label> 34%"`` (or ``"<label> 12,000"`` when the total is
    unknown).
    """

    def report(done: int, total: int) -> None:
        try:
            cancelled = bool(task.cancelled)
        except Exception:
            cancelled = False
        if cancelled:
            raise Cancelled(label)
        shown = f"{label} {min(100, done * 100 // total)}%" if total > 0 else f"{label} {done:,}"
        try:
            task.progress = shown
        except Exception:
            pass

    return report
