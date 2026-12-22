"""Binary Ninja registration for Log Timeline: settings, capture and plugin commands.

:func:`register` is idempotent: the first call registers the settings (and carries
values stored under their keys of version 1.0.0 over, see
:func:`~.bn_adapter.migrate_settings`) and commands, creates the :class:`Controller`,
starts capturing and starts watching the settings; later calls return ``False``
without doing anything.  Every command and validity
callback is wrapped so an unexpected exception is logged instead of propagating
into Binary Ninja, and the work behind reports, exports and imports runs in a
cancellable background task that reports its progress.
"""

from __future__ import annotations

import atexit
import functools
import json
import os
import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator

import binaryninja as bn

from . import bn_adapter as adapter
from .core.config import GROUP, GROUP_TITLE, LEGACY_GROUP, MEMORY_BUDGET_CHARS, PRECISION_DIGITS, SETTINGS, Config
from .core.errors import FilterError, LimitError, ParseError, SinkError
from .core.exporters import TextStyle, iter_csv, iter_json, iter_jsonl, iter_text, render_newest
from .core.filters import (
    AllOf,
    AnyFilter,
    LogFilter,
    format_levels,
    format_sessions,
    format_threads,
    parse_levels,
    parse_sessions,
    parse_threads,
    parse_time_bound,
)
from .core.formatter import MAX_UTC_OFFSET, UtcOffset, escape_text, format_absolute, format_timestamp
from .core.importers import MAX_ENTRIES, MAX_FILE_BYTES, MAX_TEXT_CHARS, ReadResult
from .core.logrecords import MAX_ROTATION_COUNT
from .core.models import LEVELS, LogEntry, level_rank
from .core.ringbuffer import RingBuffer
from .files import FileSink, detect_file_format, detect_log_file_format, load_file, write_chunks_atomic

__all__ = ["COMMANDS", "Controller", "OpenedTimeline", "controller", "local_utc_offset", "register"]

TITLE = "Log Timeline"
MENU = "Log Timeline\\"
GLOBAL_SESSION = "0"
SETTINGS_POLL_SECONDS = 2.0
MAX_OPEN_BYTES = MAX_FILE_BYTES
MAX_KNOWN_SESSIONS = 256
MAX_PAUSES = 20
MAX_LISTED_SESSIONS = 10
MAX_REPORT_CHARS = 16 * 1024 * 1024
"""Most characters of entry text one report shows (the newest entries that fit)."""

EXPORTS: dict[str, tuple[str, str, str]] = {
    "text": ("Text", "Text files (*.txt);;All files (*)", "txt"),
    "csv": ("CSV", "CSV files (*.csv);;All files (*)", "csv"),
    "json": ("JSON", "JSON files (*.json);;All files (*)", "json"),
    "jsonl": ("JSON Lines", "JSON Lines files (*.jsonl);;All files (*)", "jsonl"),
}
OPEN_FILTER = (
    "Log timelines (*.json *.jsonl *.ndjson *.csv *.txt *.log *.jsonl.* *.log.*);;"
    "Log files (*.log *.jsonl *.log.* *.jsonl.*);;All files (*)"
)
FORMAT_LABELS = {"json": "JSON", "jsonl": "JSON Lines", "csv": "CSV", "text": "text"}
LENIENT_FORMATS = frozenset({"jsonl", "csv", "text"})

_REGISTERED = False
_CONTROLLER: Controller | None = None


def local_utc_offset(timestamp: float) -> int:
    """The machine's UTC offset at ``timestamp`` in whole minutes (0 when unknown)."""
    try:
        offset = time.localtime(timestamp).tm_gmtoff
    except (OverflowError, OSError, ValueError, TypeError):
        return 0
    if isinstance(offset, bool) or not isinstance(offset, int) or abs(offset) > MAX_UTC_OFFSET:
        return 0
    return int(offset / 60) * 60


def _count(number: int, singular: str, plural: str | None = None) -> str:
    """``"1 entry"``, ``"2,000 entries"``."""
    return f"{number:,} {singular if number == 1 else plural or singular + 's'}"


def _setting_text(value: object) -> str:
    """A setting value as the Settings view shows it: ``true``, ``500``, ``"text"``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return f'"{value}"'
    return str(value)


def _entries(number: int, adjective: str = "") -> str:
    prefix = adjective + " " if adjective else ""
    return _count(number, prefix + "entry", prefix + "entries")


def _were(number: int) -> str:
    return "was" if number == 1 else "were"


def _shown_name(view: Any) -> str:
    """A view's file name made safe to show (``""`` when unknown).

    A file name can hold bidirectional or invisible characters (a right-to-left
    override that disguises an extension, for example); they are shown as escapes,
    as in entry text.
    """
    return escape_text(adapter.view_name(view))


@dataclass
class OpenedTimeline:
    """The timeline last opened from a file (or a log file history)."""

    name: str
    source: str
    entries: list[LogEntry]
    notes: list[str] = field(default_factory=list)
    origin: float | None = None


@dataclass(frozen=True)
class _Scope:
    """What the last live report showed: every session, or one view's session."""

    session: str | None = None
    title: str = TITLE
    label: str = "the captured entries"
    where: str | None = None
    """``"sample.bin and global messages"`` for a view, ``None`` for every session."""


class Controller:
    """The state behind the Log Timeline commands: buffer, capture, filter and settings."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        local_offset: Callable[[float], int] = local_utc_offset,
        core_loader: Callable[[], Any] = adapter.load_core,
    ) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._local_offset = local_offset
        self.config = Config()
        self.buffer = RingBuffer(self.config.capacity, max_chars=MEMORY_BUDGET_CHARS)
        self.capture = adapter.LogCapture(
            self.buffer,
            clock=clock,
            monotonic=monotonic,
            min_level=self.config.minimum_level,
            on_sink_error=self._sink_failed,
            core_loader=core_loader,
        )
        self.origin = float(clock())
        self.origin_monotonic = self.capture.monotonic()
        self.origin_reason = "when Log Timeline started"
        self.filter = LogFilter()
        self.unavailable: str | None = None
        self.opened: OpenedTimeline | None = None
        self.sessions: dict[str, str] = {}
        self.pauses: list[tuple[float, float | None]] = []
        self.cursor = 0
        self.scope = _Scope()
        self.last_shown = "live"
        self._sink_key: tuple[object, ...] | None = None
        self._reported: set[str] = set()
        self._loaded = False
        self._watcher: adapter.Periodic | None = None
        self._pending: Config | None = None

    # -- lifecycle

    def startup(self) -> None:
        self.refresh_settings()
        if self.config.capture_on_startup:
            self.resume(announce=False)

    def start_watching(self, interval: float = SETTINGS_POLL_SECONDS) -> None:
        """Apply changed settings within ``interval`` seconds, without waiting for a command."""
        if self._watcher is None:
            self._watcher = adapter.Periodic(interval, self.poll_settings, name="Log Timeline settings")
            self._watcher.start()

    def poll_settings(self) -> None:
        """Apply settings that changed and then stayed the same for one polling interval.

        Waiting for a value to settle means a number that is still being typed in the
        Settings view (for example ``1`` on the way to ``1000`` as the capacity) is never
        applied; commands apply the settings at once.
        """
        config = Config.from_values(adapter.read_settings(SETTINGS))
        with self._lock:
            settled = config == self._pending
            self._pending = config
            unchanged = config == self.config
        if settled and not unchanged:
            self._apply(config)

    def shutdown(self) -> None:
        """Stop watching, unregister the listener and close the log file (run at exit)."""
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            watcher.stop()
        try:
            self.capture.stop()
        except Exception:
            pass
        self.capture.detach_sink()

    def refresh_settings(self) -> Config:
        """Re-read the settings and apply them to the buffer, the capture and the log file.

        Changed settings are logged ("Settings applied: ..."), except when the plugin
        loads.
        """
        return self._apply(Config.from_values(adapter.read_settings(SETTINGS)))

    def _apply(self, config: Config) -> Config:
        with self._lock:
            previous, self.config = self.config, config
            self.buffer.resize(config.capacity)
            self.capture.set_min_level(config.minimum_level)
            self._configure_sink(config)
            changed = [spec for spec in SETTINGS if getattr(previous, spec.attribute) != getattr(config, spec.attribute)]
            announce = self._loaded and bool(changed)
            self._loaded = True
        for problem in config.problems:
            if problem not in self._reported:
                self._reported.add(problem)
                adapter.log_warn(f"Invalid setting: {problem}")
        if announce:
            shown = ", ".join(f"{spec.key} = {_setting_text(getattr(config, spec.attribute))}" for spec in changed)
            adapter.log_info(f"Settings applied: {shown}")
        return config

    @property
    def precision(self) -> int:
        return PRECISION_DIGITS[self.config.timestamp_precision]

    def default_sink_path(self, line_format: str) -> str | None:
        base = adapter.user_directory()
        if base is None:
            return None
        return os.path.join(base, "log-timeline", "timeline.jsonl" if line_format == "jsonl" else "timeline.log")

    def _sink_path(self, config: Config) -> str | None:
        """The configured log file path; a relative one counts from the Binary Ninja user folder.

        ``None`` when the path depends on the user folder and that is not known.
        """
        path = config.file_sink_path
        if not path:
            return self.default_sink_path(config.file_sink_format)
        if os.path.isabs(path):
            return path
        base = adapter.user_directory()
        return None if base is None else os.path.join(base, path)

    def log_file_path(self) -> str | None:
        """The log file this process writes (or would write) to."""
        sink = self.capture.sink
        if sink is not None:
            return sink.path
        return self._sink_path(self.config)

    def _configure_sink(self, config: Config) -> None:
        if not config.file_sink_enabled:
            if self._sink_key is not None:
                self.capture.detach_sink()
                self._sink_key = None
            return
        path = self._sink_path(config)
        utc = config.timestamp_format == "utc"
        text = config.file_sink_format == "text"
        key = (
            path,
            config.file_sink_max_bytes,
            config.file_sink_rotation_count,
            config.file_sink_format,
            utc and text,
            config.show_threads if text else None,
            config.include_stack_traces if text else None,
        )
        if key == self._sink_key:
            return  # unchanged (a stopped sink is retried by Restart Log File or Resume Capture)
        self._sink_key = key
        if path is None:
            self.capture.detach_sink()
            adapter.log_warn(f"The log file is off: no user folder is known; set {GROUP}.fileSink.path")
            return
        try:
            sink = FileSink(
                path,
                config.file_sink_max_bytes,
                config.file_sink_rotation_count,
                line_format=config.file_sink_format,
                utc_offset=0 if utc else self._local_offset,
                precision=6,  # a log file keeps microseconds, so it can be read back precisely
                show_thread=config.show_threads,
                show_trace=config.include_stack_traces,
                lock=True,
            )
        except (TypeError, ValueError) as exc:
            self.capture.detach_sink()
            adapter.log_warn(f"The log file is off: {exc}")
            return
        self.capture.attach_sink(sink)

    def _sink_failed(self, reason: str) -> None:
        # Called from inside a log callback: logging must happen later, on another thread.
        text = (
            f"The log file was stopped: {reason}. Fix the cause, then use Log Timeline > Restart Log File "
            "(Resume Capture also tries again)."
        )
        adapter.defer(functools.partial(adapter.log_warn, text))

    def restart_log_file(self) -> None:
        """Try a log file that was stopped by an error again."""
        self.refresh_settings()
        if not self.config.file_sink_enabled:
            adapter.show_message(TITLE, f"The log file is off. Turn on {GROUP}.fileSink.enabled to write one.")
            return
        with self._lock:
            self._sink_key = None
            self._configure_sink(self.config)
        sink = self.capture.sink
        if sink is not None:
            adapter.log_info(f"Writing the log file again: {sink.path}")

    # -- capture

    def _announce(self, text: str) -> None:
        """Log ``text`` and record it in the timeline whatever the minimum level is."""
        with self.capture.suppressed():
            adapter.log_info(text)
        self.capture.add_marker(text)

    def pause(self) -> bool:
        self.refresh_settings()
        if not self.capture.active:
            return False
        self._announce("Capture paused")
        stopped = self.capture.stop()
        with self._lock:
            self.pauses.append((float(self._clock()), None))
            del self.pauses[:-MAX_PAUSES]
        return stopped

    def resume(self, *, announce: bool = True) -> bool:
        if announce:  # a command (at startup the settings were just read)
            self.refresh_settings()
            if self.capture.sink_error is not None and self.config.file_sink_enabled:
                with self._lock:
                    self._sink_key = None
                    self._configure_sink(self.config)
        try:
            started = self.capture.start()
        except adapter.CaptureUnavailable as exc:
            self.unavailable = str(exc)
            adapter.log_warn(f"Log capture is unavailable: {exc}")
            return False
        if started:
            with self._lock:
                if self.pauses and self.pauses[-1][1] is None:
                    self.pauses[-1] = (self.pauses[-1][0], float(self._clock()))
            if announce:
                self._announce("Capture resumed")
        return started

    def clear_entries(self) -> None:
        self.refresh_settings()
        count = len(self.buffer)
        if count == 0:
            adapter.show_message(TITLE, "There are no captured entries to clear.")
            return
        question = (
            f"Remove all {_entries(count, 'captured')} from the timeline?\n\n"
            "This cannot be undone. Export the timeline first if you still need them."
        )
        if not adapter.ask_yes_no(TITLE, question, default=True):
            return
        text = f"Cleared {_entries(count, 'captured')}"
        with self._lock:
            # No entry can arrive between the clear, the cursor and the marker: the
            # marker is always the first entry after a clear (and a new one), and an
            # entry another thread logs meanwhile is recorded after it, on every
            # platform and whatever order the waiting threads are woken in.
            with self.capture.frozen() as mark:
                self.buffer.clear()
                self.buffer.reset_evicted()
                self.origin = float(self._clock())
                self.origin_monotonic = self.capture.monotonic()
                self.origin_reason = "when the entries were cleared"
                self.cursor = self.capture.sequence
                mark(text)
            self.pauses = [pause for pause in self.pauses[-1:] if pause[1] is None]
        with self.capture.suppressed():  # already recorded: only Binary Ninja's log gets it
            adapter.log_info(text)

    # -- validity checks

    def can_pause(self) -> bool:
        return self.capture.active

    def can_resume(self) -> bool:
        return not self.capture.active and self.unavailable is None

    def has_filter(self) -> bool:
        return not self.filter.is_empty

    def has_entries(self) -> bool:
        return len(self.buffer) > 0

    def has_new_entries(self) -> bool:
        return self.capture.sequence > self.cursor

    def sink_stopped(self) -> bool:
        return self.capture.sink_error is not None

    def has_session(self, view: Any) -> bool:
        return adapter.session_of_view(view) is not None

    # -- sessions

    def note_view(self, view: Any) -> None:
        """Remember the file name of a view's log session (for reports and the filter form)."""
        session = adapter.session_of_view(view)
        name = _shown_name(view)
        if session is None or not name:
            return
        with self._lock:
            self.sessions.pop(session, None)
            self.sessions[session] = name
            while len(self.sessions) > MAX_KNOWN_SESSIONS:
                del self.sessions[next(iter(self.sessions))]

    def session_label(self, session: str) -> str:
        if session == GLOBAL_SESSION:
            return "#0 (global)"
        name = self.sessions.get(session)
        return f"#{session} {name}" if name else f"#{session}"

    def _sessions_line(self, entries: list[LogEntry]) -> str | None:
        present = {entry.session for entry in entries if entry.session in self.sessions}
        if not present:
            return None
        return "Sessions: " + self._session_list(present)

    def _session_list(self, sessions: Iterable[str]) -> str:
        numeric = [item for item in sessions if item.isascii() and item.isdigit()]
        ordered = sorted(numeric, key=int) + sorted(item for item in sessions if item not in numeric)
        shown = [self.session_label(item) for item in ordered[:MAX_LISTED_SESSIONS]]
        more = len(ordered) - len(shown)
        return ", ".join(shown) + (f" and {more} more" if more else "")

    # -- filter

    def edit_filter(self) -> None:
        self.refresh_settings()
        current = self.filter
        recent = list(self.sessions)[-(MAX_LISTED_SESSIONS - 1) :]
        known = self._session_list([GLOBAL_SESSION, *recent])
        if len(self.sessions) > len(recent):
            known += f" (and {len(self.sessions) - len(recent):,} older)"
        answers = adapter.ask_filter(
            {
                "levels": format_levels(current.levels),
                "logger": current.logger_pattern or "",
                "exclude": current.exclude_loggers or "",
                "message": current.message_regex or "",
                "sessions": format_sessions(current.sessions),
                "threads": format_threads(current.threads),
                "since": "" if current.since is None else current.since.text or format_absolute(current.since.value, self._local_offset),
                "until": "" if current.until is None else current.until.text or format_absolute(current.until.value, self._local_offset),
                "invert": current.invert_message,
                "traces": current.search_traces,
                "ignore_case": current.ignore_case,
            },
            note=f"Known sessions: {known}",
        )
        if answers is None:
            return
        try:
            chosen = LogFilter(
                parse_levels(str(answers["levels"])),
                str(answers["logger"]) or None,
                str(answers["message"]) or None,
                sessions=parse_sessions(str(answers["sessions"])),
                ignore_case=bool(answers["ignore_case"]),
                exclude_loggers=str(answers["exclude"]) or None,
                invert_message=bool(answers["invert"]),
                search_traces=bool(answers["traces"]),
                threads=parse_threads(str(answers["threads"])),
                since=parse_time_bound(str(answers["since"]), utc_offset=self._local_offset),
                until=parse_time_bound(str(answers["until"]), utc_offset=self._local_offset),
            )
        except FilterError as exc:
            adapter.show_message(TITLE, f"The filter was not changed: {exc}", error=True)
            return
        self.filter = chosen
        adapter.log_info(f"Filter: {chosen.describe(self._local_offset)}")
        self._show_again()

    def clear_filter(self) -> None:
        self.refresh_settings()
        self.filter = LogFilter()
        adapter.log_info("Filter cleared")
        self._show_again()

    def _show_again(self) -> None:
        """Show what the last report showed again, with the current filter."""
        if self.last_shown == "opened" and self.opened is not None:
            self.show_opened()
        else:
            self._show_live(self.scope)

    # -- reports

    def _time_style(self, origin: float | None, monotonic_origin: float | None = None) -> TextStyle:
        config = self.config
        style = config.timestamp_format
        relative = style == "relative" and origin is not None
        return TextStyle(
            origin if relative else None,
            utc_offset=self._local_offset if style == "local" else 0,
            precision=self.precision,
            show_thread=config.show_threads,
            show_trace=config.include_stack_traces,
            monotonic_origin=monotonic_origin if relative else None,
        )

    def _stamp(self, timestamp: float) -> str:
        """``timestamp`` as an absolute time in the configured style (local unless utc)."""
        offset: UtcOffset = 0 if self.config.timestamp_format == "utc" else self._local_offset
        return format_absolute(timestamp, offset, precision=self.precision)

    def status_lines(self) -> list[str]:
        capture = self.capture
        if capture.active:
            state = "running"
        elif self.unavailable is not None:
            state = f"unavailable ({self.unavailable})"
        else:
            state = "paused"
        lines = [
            f"Capture: {state}; minimum level {capture.min_level}; "
            f"capacity {self.buffer.max_size}; {self.buffer.evicted} evicted"
        ]
        if capture.failures:
            lines.append(f"Messages not recorded: {capture.failures} (last error: {capture.last_failure})")
        sink = capture.sink
        if sink is not None:
            notes = [note for note in (sink.fallback_reason, sink.repaired, sink.rotation_postponed) if note]
            if capture.sink_dropped:
                notes.append(f"{_entries(capture.sink_dropped)} left out because the disk did not keep up")
            lines.append(f"Log file: {sink.path} ({sink.line_format})" + "".join(f"; {note}" for note in notes))
        elif capture.sink_error is not None:
            lines.append(f"Log file: stopped ({capture.sink_error}); use Log Timeline > Restart Log File after fixing it")
        else:
            lines.append("Log file: off")
        return lines

    def _pause_line(self, style: TextStyle) -> str | None:
        if not self.pauses:
            return None

        def shown(moment: float) -> str:
            return format_timestamp(moment, style.relative_to, utc_offset=style.utc_offset, precision=style.precision)

        parts = [f"{shown(start)} to {'now' if end is None else shown(end)}" for start, end in self.pauses]
        return "Capture was paused: " + "; ".join(parts)

    def _level_note(self, active: AnyFilter) -> str | None:
        levels = [item.levels for item in (active.filters if isinstance(active, AllOf) else (active,))]
        if all(item is None for item in levels):
            return None
        minimum = level_rank(self.capture.min_level)
        hidden = [level for level in LEVELS if level in active.wants_levels and level_rank(level) < minimum]
        if not hidden:
            return None
        names = " and ".join(hidden)
        return (
            f"Note: {names} messages are not captured ({GROUP}.minimumLevel is {self.capture.min_level.lower()})."
        )

    def render_report(
        self,
        matching: list[LogEntry],
        *,
        total: int,
        active: AnyFilter,
        style: TextStyle,
        status: list[str],
        adjective: str = "",
        progress: Callable[[int, int], None] | None = None,
        described: AnyFilter | None = None,
        where: str | None = None,
    ) -> str:
        """The report: a header, then the newest matching entries.

        ``described`` is the filter to name in the header when ``active`` also holds
        the restriction to one view (``where`` then says which entries those are).
        At most ``reportLimit`` entries and :data:`MAX_REPORT_CHARS` characters of
        entry text are shown, so the report never grows past what the UI can take.
        """
        limit = self.config.report_limit
        shown = matching[-limit:]
        pieces, cut = render_newest(shown, style, max_chars=MAX_REPORT_CHARS, progress=progress) if shown else ([], 0)
        shown = shown[cut:]
        user = active if described is None else described
        noun = (adjective + " entries").strip()
        if user.is_empty and where is None:
            lines = [f"{_entries(total, adjective)} (no filter)"]
        elif user.is_empty:
            lines = [f"{len(matching):,} of {total:,} {noun} are from {where} (no filter)"]
        else:
            verb = "matches" if len(matching) == 1 else "match"
            source = f" from {where}" if where else ""
            lines = [f"{len(matching):,} of {total:,} {noun}{source} {verb} the filter: {user.describe(self._local_offset)}"]
        if cut:
            lines.append(
                f"Showing the newest {len(shown):,} (a report holds at most {MAX_REPORT_CHARS:,} characters); "
                "export the timeline to see all."
            )
        elif len(shown) < len(matching):
            lines.append(f"Showing the newest {len(shown):,}; export the timeline or raise {GROUP}.reportLimit to see all.")
        lines.extend(status)
        for extra in (self._sessions_line(shown), self._level_note(active)):
            if extra:
                lines.append(extra)
        body = "".join(pieces) if shown else "No entries.\n"
        return "\n".join(lines) + "\n\n" + body

    def _live_filter(self, scope: _Scope) -> AnyFilter:
        if scope.session is None:
            return self.filter
        return AllOf(self.filter, LogFilter(sessions={scope.session, GLOBAL_SESSION}))

    def _resolve(self, active: AnyFilter, *, now: float, origin: float | None) -> AnyFilter | None:
        try:
            return active.resolved(now=now, origin=origin, utc_offset=self._local_offset)
        except FilterError as exc:
            adapter.show_message(TITLE, f"The filter cannot be applied: {exc}", error=True)
            return None

    def show_timeline(self, view: Any = None) -> None:
        self.refresh_settings()
        scope = _Scope()
        if view is not None:
            session = adapter.session_of_view(view)
            if session is None:
                adapter.show_message(TITLE, "This view has no log session.", error=True)
                return
            self.note_view(view)
            name = _shown_name(view)
            scope = _Scope(
                session,
                f"{TITLE}: {name}" if name else TITLE,
                f"the captured entries of {name or 'this view'}",
                f"{name or 'this view'} and global messages",
            )
        self._show_live(scope)

    def _show_live(self, scope: _Scope, *, new_only: bool = False) -> None:
        with self._lock:
            self.scope = scope
            self.last_shown = "live"
            entries, sequence = self.capture.snapshot()  # the cursor covers exactly what is shown
            after, self.cursor = self.cursor, sequence
            if new_only:
                entries = [entry for entry in entries if entry.sequence is not None and entry.sequence > after]
            origin, monotonic_origin = self.origin, self.origin_monotonic
        now = float(self._clock())
        active = self._resolve(self._live_filter(scope), now=now, origin=origin)
        described = self._resolve(self.filter, now=now, origin=origin) if active is not None else None
        if active is None or described is None:
            return
        status = self.status_lines()
        style = self._time_style(origin, monotonic_origin)
        pause = self._pause_line(style)
        if pause:
            status.append(pause)
        if style.relative_to is not None:
            status.append(f"Relative times count from {self._stamp(origin)} ({self.origin_reason}).")
        title = scope.title if not new_only else f"{scope.title} (new entries)"

        def work(task: Any) -> None:
            matching = active.apply(entries, progress=adapter.progress_reporter(task, "Log Timeline: filtering"))
            report = self.render_report(
                matching,
                total=len(entries),
                active=active,
                style=style,
                status=status,
                adjective="new" if new_only else "",
                progress=adapter.progress_reporter(task, "Log Timeline: formatting"),
                described=described,
                where=scope.where,
            )
            adapter.show_text_report(title, report)

        adapter.run_in_background("Log Timeline: preparing the timeline", work)

    def show_new_entries(self) -> None:
        """Show the entries captured since the last live report."""
        self.refresh_settings()
        if not self.has_new_entries():
            adapter.show_message(TITLE, "No new entries were captured since the last timeline report.")
            return
        self._show_live(_Scope(), new_only=True)

    # -- opened timelines

    def show_opened(self) -> None:
        opened = self.opened
        if opened is None:
            adapter.show_message(TITLE, "No saved timeline is open.")
            return
        self.last_shown = "opened"
        entries = opened.entries
        origin = opened.origin if opened.origin is not None else (entries[0].timestamp if entries else None)
        now = entries[-1].timestamp if entries else float(self._clock())
        active = self._resolve(self.filter, now=now, origin=origin)
        if active is None:
            return
        style = self._time_style(origin)
        status = [f"Source: {opened.source}", *opened.notes]
        if style.relative_to is not None and origin is not None:
            status.append(f"Relative times count from {self._stamp(origin)}.")

        def work(task: Any) -> None:
            matching = active.apply(entries, progress=adapter.progress_reporter(task, "Log Timeline: filtering"))
            report = self.render_report(
                matching,
                total=len(entries),
                active=active,
                style=style,
                status=status,
                progress=adapter.progress_reporter(task, "Log Timeline: formatting"),
            )
            adapter.show_text_report(f"{TITLE}: {opened.name}", report)

        adapter.run_in_background("Log Timeline: preparing the timeline", work)

    @staticmethod
    def _read_notes(result: ReadResult, *, history: bool = False) -> list[str]:
        notes = []
        if result.skipped:
            notes.append(
                f"Skipped {_count(result.skipped, 'record')} that could not be read (first problem: {result.first_problem})."
            )
        if result.incomplete_tail:
            notes.append("Ignored an incomplete last record (the file was still being written or the writer stopped).")
        if result.dropped and not history:  # the history says which limit of the whole timeline
            notes.append(
                f"Loaded only the newest {_entries(len(result.entries))}: the file holds {result.dropped_reason}, "
                f"so the {_entries(result.dropped, 'oldest')} {_were(result.dropped)} left out."
            )
        if result.format == "text":
            notes.append("Text files keep the times with the precision they were written with.")
        return notes

    def open_saved(self) -> None:
        self.refresh_settings()
        path = adapter.ask_open_path("Open a saved log timeline", OPEN_FILTER)
        if path is None:
            return

        def work(task: Any) -> None:
            name = os.path.basename(path)
            progress = adapter.progress_reporter(task, f"Log Timeline: reading {name}")
            try:
                result = load_file(path, max_bytes=MAX_OPEN_BYTES, progress=progress, keep_newest=True)
            except OSError as exc:
                adapter.show_message(TITLE, f"Cannot open {path}: {exc}", error=True)
                return
            except ParseError as exc:
                result = self._offer_lenient(path, exc, progress)
                if result is None:
                    return
            label = FORMAT_LABELS[result.format]
            self.opened = OpenedTimeline(name, f"{path} ({label})", result.entries, self._read_notes(result), result.origin)
            self.show_opened()

        adapter.run_in_background("Log Timeline: reading a saved timeline", work)

    def _offer_lenient(self, path: str, problem: ParseError, progress: Callable[[int, int], None]) -> ReadResult | None:
        text = f"Cannot open {path}: {problem}"
        try:
            fmt = detect_file_format(path)
        except (OSError, ParseError):
            fmt = None
        if isinstance(problem, LimitError) or fmt not in LENIENT_FORMATS:
            adapter.show_message(TITLE, text, error=True)
            return None
        question = f"{text}\n\nOpen it anyway and skip the records that cannot be read?"
        if not adapter.ask_yes_no(TITLE, question, default=False):
            adapter.log_error(text)
            return None
        try:
            return load_file(path, max_bytes=MAX_OPEN_BYTES, lenient=True, progress=progress, keep_newest=True)
        except (OSError, ParseError) as exc:
            adapter.show_message(TITLE, f"Cannot open {path}: {exc}", error=True)
            return None

    def history_files(self) -> list[str]:
        """The log file and its existing numbered backups, oldest first.

        Every possible name is checked directly (no directory listing), so a path whose
        case differs from the files on a case-insensitive volume still finds them.
        """
        path = self.log_file_path()
        if path is None:
            return []
        candidates = [f"{path}.{index}" for index in range(MAX_ROTATION_COUNT, 0, -1)] + [path]
        return [name for name in candidates if os.path.isfile(name)]

    def has_history(self) -> bool:
        """Whether the log file or its newest backup exists (at most two checks: menus call this often)."""
        path = self.log_file_path()
        return path is not None and (os.path.isfile(path) or os.path.isfile(path + ".1"))

    def open_history(self) -> None:
        """Show the log file and its rotated backups as one timeline."""
        self.refresh_settings()

        def work(task: Any) -> None:
            try:
                self.capture.flush_sink()  # everything captured so far is in the files
            except SinkError:
                pass
            files = self.history_files()
            path = self.log_file_path()
            if not files:
                where = path or f"the path in {GROUP}.fileSink.path"
                adapter.show_message(
                    TITLE, f"There is no log file yet ({where} does not exist). Turn on {GROUP}.fileSink.enabled to write one."
                )
                return
            loaded: list[tuple[str, ReadResult]] = []
            seen: set[tuple[int, int]] = set()  # files already read, in case a rotation renamed one meanwhile
            entries_left, chars_left = MAX_ENTRIES, MAX_TEXT_CHARS  # one budget for the whole history
            omitted = 0
            for number, name in enumerate(reversed(files), 1):  # newest first, so the limits keep the newest
                if entries_left <= 0 or chars_left <= 0:
                    omitted = len(files) - number + 1
                    break
                progress = adapter.progress_reporter(task, f"Log Timeline: reading {os.path.basename(name)} ({number}/{len(files)})")
                try:
                    with open(name, "rb") as handle:
                        info = os.fstat(handle.fileno())
                        identity = (info.st_dev, info.st_ino)
                        if info.st_ino and identity in seen:
                            continue  # the writer rotated a file already read to this name
                        seen.add(identity)
                        # By content, not by name: an explicit fileSink.path may end in .json or
                        # .csv, and a backup may predate a change of fileSink.format.
                        fmt = detect_log_file_format(handle, self.config.file_sink_format)
                        result = load_file(
                            name,
                            fmt=fmt,
                            handle=handle,
                            lenient=True,
                            keep_newest=True,
                            max_entries=entries_left,
                            max_chars=chars_left,
                            max_bytes=MAX_OPEN_BYTES,
                            progress=progress,
                        )
                except FileNotFoundError:
                    continue  # dropped by a rotation meanwhile
                except (OSError, ParseError) as exc:
                    adapter.show_message(TITLE, f"Cannot read {name}: {exc}", error=True)
                    return
                loaded.append((name, result))
                entries_left -= len(result.entries)
                chars_left -= result.chars
                if result.dropped:  # this file crossed a limit: its newest entries fill what was left
                    omitted = len(files) - number
                    break
            limit = f"{MAX_ENTRIES:,} entries" if entries_left <= 0 else f"{MAX_TEXT_CHARS:,} characters of text"
            loaded.reverse()
            entries = [entry for _, result in loaded for entry in result.entries]
            notes = ["Files (oldest first): " + "; ".join(f"{os.path.basename(name)} {_entries(len(result.entries))}" for name, result in loaded)]
            for name, result in loaded:
                notes.extend(
                    f"{os.path.basename(name)}: {note}"
                    for note in self._read_notes(result, history=True)
                    if not note.startswith("Text files")
                )
                if result.dropped:
                    notes.append(
                        f"{os.path.basename(name)}: Loaded only the newest {_entries(len(result.entries))}; the "
                        f"{_entries(result.dropped, 'older')} {_were(result.dropped)} left out, because the timeline "
                        f"would exceed {limit}."
                    )
            if omitted:
                notes.append(f"Not loaded: the {_count(omitted, 'oldest file')}, because the timeline would exceed {limit}.")
            base = os.path.basename(str(path))
            self.opened = OpenedTimeline(f"{base} history", f"{path} and its backups (log file history)", entries, notes)
            self.show_opened()

        adapter.run_in_background("Log Timeline: reading the log file history", work)

    # -- exports

    def _export_header(
        self, label: str, matching: int, total: int, active: AnyFilter, style: TextStyle, where: str | None = None
    ) -> list[str]:
        lines = [f"Log Timeline export of {label}", f"Exported: {self._stamp(float(self._clock()))}"]
        source = f" from {where}" if where else ""
        if active.is_empty and where is None:
            lines.append(f"{_entries(total)}; no filter")
        elif active.is_empty:
            lines.append(f"{matching:,} of {total:,} entries{source}; no filter")
        else:
            lines.append(f"{matching:,} of {total:,} entries{source}; filter: {active.describe(self._local_offset)}")
        if style.relative_to is not None:
            lines.append(f"Time origin: {format_absolute(style.relative_to, 0, precision=6)} (relative times count from here)")
        return lines

    def _chunks(self, fmt: str, entries: list[LogEntry], style: TextStyle, header: list[str], progress: Any) -> Iterator[str]:
        if fmt == "text":
            return iter_text(entries, style, header=header, progress=progress)
        if fmt == "csv":
            offset: UtcOffset = 0 if self.config.timestamp_format == "utc" else self._local_offset
            return iter_csv(entries, utc_offset=offset, precision=6, all_columns=True, progress=progress)
        if fmt == "json":
            return iter_json(entries, progress=progress)
        return iter_jsonl(entries, progress=progress)

    def export(self, fmt: str) -> None:
        """Export the captured timeline (or the opened one) with the filter applied."""
        self.refresh_settings()
        with self._lock:
            entries = self.buffer.entries()
            origin = self.origin
        sources = [f"Captured entries ({len(entries):,})"]
        opened = self.opened
        if opened is not None:
            sources.append(f"Opened timeline {opened.name} ({len(opened.entries):,})")
            answer = adapter.ask_choice_form(
                f"Export as {EXPORTS[fmt][0]}",
                sources,
                choice_prompt="Entries to export",
                default=1 if self.last_shown == "opened" else 0,  # what the last report showed
            )
            if answer is None:
                return
            if answer[0] == 1:
                origin = opened.origin if opened.origin is not None else (opened.entries[0].timestamp if opened.entries else None)
                now = opened.entries[-1].timestamp if opened.entries else float(self._clock())
                self._export(
                    fmt,
                    opened.entries,
                    self.filter,
                    now=now,
                    origin=origin,
                    label=opened.name,
                    empty=f"{opened.name} has no entries",
                )
                return
        self._export(
            fmt, entries, self.filter, now=float(self._clock()), origin=origin, label="the captured entries"
        )

    def export_view(self, fmt: str, view: Any) -> None:
        """Export the captured entries of the view's session (and global ones), filtered."""
        self.refresh_settings()
        session = adapter.session_of_view(view)
        if session is None:
            adapter.show_message(TITLE, "This view has no log session.", error=True)
            return
        self.note_view(view)
        raw_name = adapter.view_name(view)
        name = _shown_name(view) or "this view"
        with self._lock:
            entries = self.buffer.entries()
            origin = self.origin
        active = AllOf(self.filter, LogFilter(sessions={session, GLOBAL_SESSION}))
        self._export(
            fmt,
            entries,
            active,
            now=float(self._clock()),
            origin=origin,
            label=f"the captured entries of {name}",
            default_stem=f"log-timeline-{os.path.splitext(raw_name)[0] or 'view'}",
            empty=f"no entries of {name} have been captured yet",
            where=f"{name} and global messages",
        )

    def _export(
        self,
        fmt: str,
        entries: list[LogEntry],
        active: AnyFilter,
        *,
        now: float,
        origin: float | None,
        label: str,
        default_stem: str = "log-timeline",
        empty: str = "no entries have been captured yet",
        where: str | None = None,
    ) -> None:
        kind, extensions, suffix = EXPORTS[fmt]
        resolved = self._resolve(active, now=now, origin=origin)
        user = self._resolve(self.filter, now=now, origin=origin) if where is not None else resolved
        if resolved is None or user is None:
            return
        # Wall-clock offsets: a text export's "Time origin" header plus each offset must
        # give back every entry's timestamp when the file is opened again, which
        # monotonic offsets do not once the wall clock was adjusted during the capture.
        style = self._time_style(origin)
        described = user.describe(self._local_offset)

        def work(task: Any) -> None:
            chosen = resolved.apply(entries, progress=adapter.progress_reporter(task, "Log Timeline: filtering"))
            source = f" from {where}" if where else ""
            what = f"{len(chosen):,} of {len(entries):,} entries{source}" + ("" if user.is_empty else f" (filter: {described})")
            if user.is_empty and where is None:
                what = _entries(len(entries))
            if not chosen:
                if not entries:
                    text = f"Nothing to export: {empty}."
                elif user.is_empty:
                    if len(entries) == 1:
                        text = f"Nothing to export: the 1 entry is not from {where}."
                    else:
                        text = f"Nothing to export: none of the {len(entries):,} entries are from {where}."
                elif len(entries) == 1:
                    text = f"Nothing to export: the 1 entry{source} does not match the filter ({described})."
                else:
                    text = f"Nothing to export: 0 of {len(entries):,} entries{source} match the filter ({described})."
                adapter.show_message(TITLE, text)
                return
            path = adapter.ask_save_path(f"Export {what} as {kind}", extensions, f"{default_stem}.{suffix}")
            if path is None:
                return
            header = self._export_header(label, len(chosen), len(entries), user, style, where) if fmt == "text" else []
            progress = adapter.progress_reporter(task, f"Log Timeline: exporting {kind}")
            try:
                size = write_chunks_atomic(path, self._chunks(fmt, chosen, style, header, progress))
            except SinkError as exc:
                adapter.show_message(TITLE, f"The export failed: {exc}", error=True)
                return
            adapter.show_message(TITLE, f"Exported {what} to {path} ({size:,} bytes).")

        adapter.run_in_background(f"Log Timeline: exporting {kind}", work)


# --------------------------------------------------------------- registration

COMMANDS: tuple[tuple[str, str, str, str, str | None], ...] = (
    ("global", "Show Timeline", "Show the captured log messages that match the filter", "show_timeline", None),
    (
        "view",
        "Show Timeline for Current View",
        "Show the messages of the current view's log session and global messages",
        "show_timeline",
        "has_session",
    ),
    (
        "global",
        "Show New Entries",
        "Show the messages captured since the last timeline report",
        "show_new_entries",
        "has_new_entries",
    ),
    ("global", "Set Filter...", "Filter the timeline by level, logger, message, session, thread and time", "edit_filter", None),
    ("global", "Clear Filter", "Show every captured message again", "clear_filter", "has_filter"),
    ("global", "Pause Capture", "Stop capturing log messages", "pause", "can_pause"),
    ("global", "Resume Capture", "Capture log messages again", "resume", "can_resume"),
    (
        "global",
        "Clear Captured Entries...",
        "Remove every captured message from the timeline (asks first)",
        "clear_entries",
        "has_entries",
    ),
    ("global", "Restart Log File", "Write the log file again after it was stopped by an error", "restart_log_file", "sink_stopped"),
    ("global", "Export\\Text...", "Save the filtered timeline as text", "export:text", None),
    ("global", "Export\\CSV...", "Save the filtered timeline as CSV", "export:csv", None),
    ("global", "Export\\JSON...", "Save the filtered timeline as JSON", "export:json", None),
    ("global", "Export\\JSON Lines...", "Save the filtered timeline as JSON Lines", "export:jsonl", None),
    ("view", "Export for Current View\\Text...", "Save the current view's filtered messages as text", "export_view:text", "has_session"),
    ("view", "Export for Current View\\CSV...", "Save the current view's filtered messages as CSV", "export_view:csv", "has_session"),
    ("view", "Export for Current View\\JSON...", "Save the current view's filtered messages as JSON", "export_view:json", "has_session"),
    (
        "view",
        "Export for Current View\\JSON Lines...",
        "Save the current view's filtered messages as JSON Lines",
        "export_view:jsonl",
        "has_session",
    ),
    (
        "global",
        "Open Saved Timeline...",
        "Show a timeline saved as JSON, JSON Lines, CSV or text, or a log file",
        "open_saved",
        None,
    ),
    (
        "global",
        "Open Log File History",
        "Show the log file and its rotated backups as one timeline",
        "open_history",
        "has_history",
    ),
)
"""``(kind, menu name, description, Controller method, validity method)`` for every command."""


def _guard(func: Callable[..., Any]) -> Callable[..., None]:
    @functools.wraps(func)
    def guarded(*args: Any) -> None:
        try:
            func(*args)
        except Exception:
            adapter.log_error("Unexpected error:\n" + traceback.format_exc())

    return guarded


def _guard_valid(func: Callable[..., Any]) -> Callable[..., bool]:
    @functools.wraps(func)
    def guarded(*args: Any) -> bool:
        try:
            return bool(func(*args))
        except Exception:
            return False

    return guarded


def _method(target: Controller, name: str) -> Callable[..., Any]:
    if name.startswith("export:"):
        return functools.partial(target.export, name.split(":", 1)[1])
    if name.startswith("export_view:"):
        return functools.partial(target.export_view, name.split(":", 1)[1])
    return getattr(target, name)


def _register_command(
    kind: str, name: str, description: str, action: Callable[..., None], is_valid: Callable[..., bool] | None
) -> None:
    command = bn.PluginCommand
    register_global = getattr(command, "register_global", None)
    if kind == "view":
        command.register(name, description, action, is_valid)
    elif callable(register_global):
        register_global(name, description, action, is_valid)
    else:  # builds without global commands: offer the command for every view instead
        view_action = functools.wraps(action)(lambda view: action())
        view_valid = None if is_valid is None else functools.wraps(is_valid)(lambda view: is_valid())
        command.register(name, description, view_action, view_valid)


def controller() -> Controller | None:
    """The controller created by :func:`register` (``None`` before registration)."""
    return _CONTROLLER


def register() -> bool:
    """Register settings and commands and start capturing.  Later calls return ``False``."""
    global _REGISTERED, _CONTROLLER
    if _REGISTERED:
        return False
    _REGISTERED = True
    settings = bn.Settings()
    settings.register_group(GROUP, GROUP_TITLE)
    for spec in SETTINGS:
        settings.register_setting(spec.key, json.dumps(spec.schema()))
    migrated = adapter.migrate_settings(SETTINGS)  # values under the keys of version 1.0.0 (group logTimeline)
    target = Controller()
    _CONTROLLER = target
    for kind, name, description, action, is_valid in COMMANDS:
        _register_command(
            kind,
            MENU + name,
            description,
            _guard(_method(target, action)),
            None if is_valid is None else _guard_valid(_method(target, is_valid)),
        )
    adapter.register_view_listener(_guard(target.note_view))
    try:
        target.startup()
        if migrated:
            adapter.log_info(f"Settings carried over from {LEGACY_GROUP}.*: {', '.join(migrated)}")
        target.start_watching()
    except Exception:
        adapter.log_error("Log Timeline could not start:\n" + traceback.format_exc())
    # atexit runs handlers last-in first-out, so this one runs before the handler that
    # ``binaryninja`` registered on import to call BNShutdown: the listener is removed
    # while the core is still alive, and no callback can reach a finalizing interpreter.
    atexit.register(target.shutdown)
    return True
