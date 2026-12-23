"""The file system side of Log Timeline: the rotating log file, atomic exports and reading files.

Everything that opens, renames, copies, truncates, locks or removes files lives here,
outside the pure ``core`` package; the parsing and rendering it relies on are core
functions (:func:`~.core.importers.read_stream`, :func:`~.core.logrecords.render_record`).

:class:`FileSink` writes one record per entry (a :func:`~.core.formatter.format_entry`
block for ``"text"``, a :func:`~.core.exporters.json_line` line for ``"jsonl"``) as UTF-8
with LF line endings on every platform.  Before a record that would push the file
past ``max_size`` bytes is written, the file is rotated with the usual numbered
backups: ``path.N-1`` becomes ``path.N`` (replacing the oldest backup, which is how
it is dropped), ..., ``path`` becomes ``path.1``, and writing continues in a fresh
``path`` (a missing backup is a gap that is filled first, so no older backup is
dropped while a slot is free).  With ``rotation_count == 0`` the file is truncated
instead, so disk usage stays bounded either way.  A single record larger than
``max_size`` is still written, alone, into a fresh file.

Files are only created, renamed, appended to and truncated.  The one deletion is
:func:`_remove_own_temporary`, which removes a temporary file that the same call
created exclusively and could not use (see there for the short list of callers).

A rename fails on Windows while another program (a viewer, a tail tool, a virus
scanner, the plugin's own reader) has the file open.  Such a sharing violation does
not stop the sink: no file is moved, the sink keeps appending to the current file and
tries the rotation again after another sixteenth of ``max_size`` (at least
:data:`MIN_MAX_SIZE` bytes); :attr:`FileSink.rotation_postponed` says why it waits.
Once the file has grown to twice ``max_size`` it is rotated by copying it to
``path.1`` and truncating it in place, which works while it is open elsewhere.

The file is opened lazily on the first write and every batch of records is flushed,
so a crash loses at most the records being written (behind a :class:`SinkWriter`
also the entries still queued for it).  When an existing file is
opened and its last record is incomplete (the previous process died while writing
it), the sink first repairs the end of the file so new records never run into the
broken one: the incomplete record is cut away (in a text file with all of its
lines), and an unterminated last line that is a complete JSON object, or that does
not look like a record the sink wrote, only gets its line break.
:attr:`FileSink.repaired` says what was done.  A text record cut off exactly at the
end of one of its lines leaves a file that ends with a line break and looks like a
shorter, complete record (the text format has no end-of-record marker), so it is
kept as it is; in ``"jsonl"`` a complete line is always a complete record.

With ``lock=True`` the sink holds an advisory lock on ``<path>.lock`` while the file
is open, so two processes never write and rotate the same files.  When another
process holds the lock, this sink writes to ``<name>.<pid><ext>`` next to the file
instead and :attr:`FileSink.fallback_reason` says why.

:meth:`FileSink.close` releases the file handle (and the lock); a later write
reopens it.  I/O failures raise :class:`~.core.errors.SinkError` and leave the sink
ready to retry.  All methods are thread-safe.

:class:`SinkWriter` moves the encoding and the disk I/O off the threads that log: it
queues entries and writes them in batches on its own thread.

The temporary files of an export and of a rotation by copy get random names and are
created exclusively (never through a name that already exists, a planted symbolic
link included).

:func:`load_file` reads a timeline file as a stream.  Only regular files are read: a
FIFO, a device or a directory is refused before it is opened.
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import stat
import sys
import threading
from collections import deque
from typing import BinaryIO, Callable, Iterable, Iterator

from .core.bytereader import check_limit
from .core.errors import LimitError, ParseError, SinkError
from .core.exporters import Progress
from .core.formatter import RECORD_START, UtcOffset
from .core.importers import (
    FORMATS,
    MAX_ENTRIES,
    MAX_FILE_BYTES,
    MAX_INPUT_BYTES,
    MAX_TEXT_CHARS,
    SNIFF_BYTES,
    ReadResult,
    detect_format,
    read_stream,
)
from .core.logrecords import (
    LINE_FORMATS,
    MAX_MAX_SIZE,
    MAX_ROTATION_COUNT,
    MIN_MAX_SIZE,
    is_json_object,
    last_text_record,
    render_record,
)
from .core.models import LogEntry

__all__ = [
    "LINE_FORMATS",
    "MAX_BATCH",
    "MAX_MAX_SIZE",
    "MAX_PENDING",
    "MAX_ROTATION_COUNT",
    "MAX_TAIL_SCAN",
    "MIN_MAX_SIZE",
    "SUBMIT_WAIT_SECONDS",
    "FileSink",
    "SinkWriter",
    "detect_file_format",
    "detect_log_file_format",
    "load_file",
    "read_file",
    "write_chunks_atomic",
    "write_text_atomic",
]

MAX_TAIL_SCAN = 4 * 1024 * 1024
"""How far back from the end the repair of an incomplete last record looks for its start."""
MAX_PENDING = 65_536
"""Entries a :class:`SinkWriter` queues before a logging thread has to wait for the disk."""
MAX_BATCH = 4096
"""Most entries a :class:`SinkWriter` writes (and flushes) at once."""
SUBMIT_WAIT_SECONDS = 2.0
"""How long a logging thread waits for room in a full queue before the entry is left out of the file.

Only the first entry that meets a full queue waits: while the disk stays stalled,
later entries are left out at once (and counted) until the queue has drained by half."""

_TEMPORARY_ATTEMPTS = 16
_CREATE_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


def _check_path(path: object) -> str:
    try:
        text = os.fspath(path)  # type: ignore[call-overload]
    except TypeError:
        raise TypeError(f"path must be a str or os.PathLike, not {type(path).__name__}") from None
    if not isinstance(text, str):
        raise TypeError("path must be text, not bytes")
    if not text or "\x00" in text:
        raise ValueError("path must be a non-empty file name without NUL characters")
    return os.path.abspath(text)


def _check_int(value: object, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def _create_new(name: str) -> BinaryIO:
    """``name`` newly created for writing; ``FileExistsError`` when the name is taken (a symlink too)."""
    descriptor = os.open(name, _CREATE_NEW, 0o666)  # the umask applies, as with open()
    try:
        return os.fdopen(descriptor, "wb")
    except BaseException:
        os.close(descriptor)
        _remove_own_temporary(name)  # created exclusively just above, by this call
        raise


def _remove_own_temporary(path: str) -> None:
    """Delete a temporary file that the calling function itself created, in this same call.

    This is the only place where the plugin deletes a file, and the allowlist of its
    callers is short and fixed (``tests/test_engineering_rules.py`` checks it):

    * :func:`_create_new`, for the file it has just created when wrapping it fails;
    * :func:`write_chunks_atomic`, for the export's temporary file when the export
      fails or is cancelled;
    * :meth:`FileSink._copy_or_postpone`, for the copy of a rotation by copy that
      could not be moved into place.

    Each of those names was created with ``O_CREAT | O_EXCL`` by the same call (so it
    is never a file or link that existed before) and has not been handed over yet.
    No log file, backup, lock file or any other file is ever deleted: the oldest
    backup is dropped by renaming the next one over it.  Errors are ignored.
    """
    try:
        os.remove(path)
    except OSError:
        pass


class FileSink:
    """A thread-safe, size-capped, rotating log file."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        max_size: int,
        rotation_count: int,
        *,
        line_format: str = "text",
        utc_offset: UtcOffset = 0,
        precision: int = 3,
        show_thread: bool = False,
        show_trace: bool = True,
        lock: bool = False,
    ) -> None:
        self._path = _check_path(path)
        self._requested = self._path
        self._max_size = _check_int(max_size, "max_size", MIN_MAX_SIZE, MAX_MAX_SIZE)
        self._rotation_count = _check_int(rotation_count, "rotation_count", 0, MAX_ROTATION_COUNT)
        if line_format not in LINE_FORMATS:
            raise ValueError(f"line_format must be one of {', '.join(LINE_FORMATS)}")
        render_record(LogEntry(0, "info"), precision=precision)  # validates the precision
        self._line_format = line_format
        self._utc_offset = utc_offset
        self._precision = precision
        self._show_thread = bool(show_thread)
        self._show_trace = bool(show_trace)
        self._use_lock = bool(lock)
        self._lock = threading.Lock()
        self._file: BinaryIO | None = None
        self._lock_file: BinaryIO | None = None
        self._size = 0
        self._written = 0
        self._rotations = 0
        self._repaired: str | None = None
        self._fallback: str | None = None
        self._postponed: str | None = None
        self._retry_size: int | None = None
        self._shift_incomplete = False

    @property
    def path(self) -> str:
        """The absolute path of the current file."""
        return self._path

    @property
    def requested_path(self) -> str:
        """The path the sink was created for (:attr:`path` differs after a lock fallback)."""
        return self._requested

    @property
    def max_size(self) -> int:
        return self._max_size

    @property
    def rotation_count(self) -> int:
        return self._rotation_count

    @property
    def line_format(self) -> str:
        return self._line_format

    @property
    def written(self) -> int:
        """Records written successfully."""
        return self._written

    @property
    def rotations(self) -> int:
        """Rotations (or truncations) performed."""
        return self._rotations

    @property
    def is_open(self) -> bool:
        return self._file is not None

    @property
    def repaired(self) -> str | None:
        """What was done to an incomplete last record found when the file was opened."""
        return self._repaired

    @property
    def fallback_reason(self) -> str | None:
        """Why the sink writes to a per-process file instead of :attr:`requested_path`."""
        return self._fallback

    @property
    def rotation_postponed(self) -> str | None:
        """Why a due rotation is waiting (another program has a file open), or ``None``."""
        return self._postponed

    def backup_path(self, index: int) -> str:
        """The path of backup number ``index`` (1 is the newest)."""
        _check_int(index, "index", 1, MAX_ROTATION_COUNT)
        return f"{self._path}.{index}"

    def backup_paths(self) -> list[str]:
        """Every backup path this sink may use, newest first."""
        return [self.backup_path(index) for index in range(1, self._rotation_count + 1)]

    def render(self, entry: LogEntry) -> bytes:
        """The UTF-8 record written for ``entry`` (always ends with LF)."""
        return render_record(
            entry,
            self._line_format,
            utc_offset=self._utc_offset,
            precision=self._precision,
            show_thread=self._show_thread,
            show_trace=self._show_trace,
        )

    def write(self, entry: LogEntry) -> None:
        """Append one entry, rotating first when it would not fit."""
        self.write_many((entry,))

    def write_many(self, entries: Iterable[LogEntry]) -> int:
        """Append ``entries`` in order with as few writes as rotation allows, then flush once.

        Returns the number of records written.  Every record is rendered before
        anything is written, so an entry that cannot be rendered writes nothing.
        """
        records = [self.render(entry) for entry in entries]
        if not records:
            return 0
        with self._lock:
            try:
                handle = self._open()
                pending: list[bytes] = []
                for record in records:
                    if self._size > 0 and self._size + len(record) > self._max_size:
                        if pending:
                            handle.write(b"".join(pending))
                            pending.clear()
                        handle = self._rotate(handle)
                    pending.append(record)
                    self._size += len(record)
                handle.write(b"".join(pending))
                handle.flush()
            except OSError as exc:
                self._discard()
                raise SinkError(f"cannot write {self._path}: {exc}") from exc
            self._written += len(records)
        return len(records)

    def flush(self) -> None:
        with self._lock:
            if self._file is None:
                return
            try:
                self._file.flush()
            except OSError as exc:
                self._discard()
                raise SinkError(f"cannot flush {self._path}: {exc}") from exc

    def close(self) -> None:
        """Release the file handle and the lock (the next write reopens the file)."""
        with self._lock:
            handle, self._file = self._file, None
            self._release_lock()
            if handle is None:
                return
            try:
                handle.close()
            except OSError as exc:
                raise SinkError(f"cannot close {self._path}: {exc}") from exc

    def __enter__(self) -> FileSink:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _open(self) -> BinaryIO:
        if self._file is not None:
            return self._file
        os.makedirs(os.path.dirname(self._requested), exist_ok=True)  # the path is absolute
        if self._use_lock:
            self._acquire_lock()
        self._recover_rotation()
        handle = open(self._path, "a+b")
        self._retry_size = None  # a postponed rotation is tried again at once
        try:
            self._size = handle.seek(0, os.SEEK_END)
            if self._size > 0:
                self._size = self._repair_tail(handle, self._size)
        except OSError:
            handle.close()
            raise
        self._file = handle
        return handle

    def _repair_tail(self, handle: BinaryIO, size: int) -> int:
        """Complete or remove an incomplete last record; returns the new size."""
        handle.seek(size - 1)
        if handle.read(1) == b"\n":
            return size
        start = max(0, size - MAX_TAIL_SCAN)
        handle.seek(start)
        tail = handle.read(size - start)
        cut = tail.rfind(b"\n")
        if self._line_format == "jsonl":
            if (cut >= 0 or start == 0) and not is_json_object(tail[cut + 1 :]):
                return self._cut_tail(handle, size, start + cut + 1)
        else:
            record = last_text_record(tail, whole=start == 0)
            if record is not None:
                return self._cut_tail(handle, size, start + record)
        handle.seek(size)
        handle.write(b"\n")
        handle.flush()
        self._repaired = f"completed an unterminated last line of {self._path}"
        return size + 1

    def _cut_tail(self, handle: BinaryIO, size: int, new_size: int) -> int:
        handle.truncate(new_size)
        handle.seek(new_size)
        self._repaired = f"removed an incomplete last record ({size - new_size} bytes) from {self._path}"
        return new_size

    def _acquire_lock(self) -> None:
        if self._lock_file is not None:
            return
        path = self._requested
        handle = _try_lock(path + ".lock")
        fallback = None
        if handle is None:
            stem, extension = os.path.splitext(path)
            path = f"{stem}.{os.getpid()}{extension}"
            handle = _try_lock(path + ".lock")
            if handle is None:
                raise OSError(f"{self._requested} and {path} are locked by other processes")
            fallback = f"another process is writing {os.path.basename(self._requested)}"
        self._path = path
        self._fallback = fallback
        self._lock_file = handle

    def _release_lock(self) -> None:
        handle, self._lock_file = self._lock_file, None
        if handle is not None:
            _unlock(handle)

    def _rotate(self, handle: BinaryIO) -> BinaryIO:
        """Start a fresh file; returns the handle to write to next.

        The file is renamed to ``<path>.rotating`` first and only then pushed in
        front of the backups (see :meth:`_push_backup`), so a rotation that cannot
        be done leaves every file where it was.  A sharing violation (on Windows:
        another program has the file or a backup open, see :func:`_in_use`)
        postpones the rotation instead of failing: the current file stays in use and
        the rotation is tried again after another sixteenth of ``max_size``; once the
        file is twice ``max_size`` it is copied and truncated in place instead, which
        needs no rename of it.  Any other ``OSError`` propagates.
        """
        if self._rotation_count == 0:
            handle.truncate(0)  # works while other programs have the file open
            return self._rotated(handle)
        if self._retry_size is not None and self._size < self._retry_size:
            return handle  # postponed; not due again yet
        moving = self._path + ".rotating"
        self._file = None
        handle.close()
        try:
            os.replace(self._path, moving)
        except OSError as exc:
            if not _in_use(exc):
                raise
            return self._copy_or_postpone(self._reopen(), exc)
        try:
            self._push_backup(moving)
        except OSError as exc:
            os.replace(moving, self._path)  # put it back where it was
            if not _in_use(exc):
                raise
            return self._postpone(self._reopen(), exc)
        return self._rotated(self._reopen())

    def shifting_path(self, index: int) -> str:
        """The temporary name backup ``index`` has while a full set of backups shifts."""
        return self.backup_path(index) + ".shifting"

    def _push_backup(self, source: str) -> None:
        """Make ``source`` backup 1: shift the backups up as far as the first missing one.

        Nothing is deleted.  When every slot is taken, the backups that shift are
        first renamed aside (to :meth:`shifting_path`), and only when all of them
        could be is the oldest backup dropped, by renaming the next one over it
        (``os.replace``).  So a backup that another program holds open stops the
        rotation before anything is lost.  On any ``OSError`` every rename done so
        far is undone and the error propagates, so nothing has moved (after the
        oldest backup was replaced, an error is possible only through a second,
        unrelated failure; that backup was being dropped anyway).
        """
        if self._shift_incomplete:  # an undo failed earlier: put those backups back first
            self._shift_incomplete = not self._restore_shifting()
        count = self._rotation_count
        done: list[tuple[str, str]] = []

        def move(old: str, new: str) -> None:
            os.replace(old, new)
            done.append((old, new))

        try:
            gap = next((index for index in range(1, count + 1) if not os.path.lexists(self.backup_path(index))), None)
            if gap is None:
                oldest = self.backup_path(count)
                if not os.path.isfile(oldest):
                    raise IsADirectoryError(errno.EISDIR, "the name of the oldest backup is taken by a directory", oldest)
                aside = []
                for index in range(count - 1, 0, -1):
                    try:
                        move(self.backup_path(index), self.shifting_path(index))
                    except FileNotFoundError:
                        continue  # deleted meanwhile: nothing to shift from this slot
                    aside.append(index)
                for index in aside:  # oldest first: the first rename replaces the oldest backup
                    move(self.shifting_path(index), self.backup_path(index + 1))
            else:
                for index in range(gap - 1, 0, -1):
                    try:
                        move(self.backup_path(index), self.backup_path(index + 1))
                    except FileNotFoundError:
                        pass  # deleted meanwhile: one gap more
            move(source, self.backup_path(1))
        except OSError:
            for old, new in reversed(done):
                try:
                    os.replace(new, old)
                except OSError:
                    self._shift_incomplete = True
            raise

    def _restore_shifting(self) -> bool:
        """Rename backups left aside by an interrupted shift back to their own slots.

        A backup is renamed back only while its slot is free, so nothing is ever
        replaced; the backups keep their order, with gaps that the next rotation
        fills.  Returns ``False`` when one could not be renamed back yet.
        """
        restored = True
        for index in range(1, MAX_ROTATION_COUNT + 1):
            aside = self.shifting_path(index)
            if os.path.isfile(aside) and not os.path.lexists(self.backup_path(index)):
                try:
                    os.replace(aside, self.backup_path(index))
                except OSError:
                    restored = False  # tried again later
        return restored

    def _copy_or_postpone(self, handle: BinaryIO, exc: OSError) -> BinaryIO:
        """The file cannot be renamed: postpone, or once it is twice too large, copy and truncate it.

        The copy gets a random name (``<path>.<random>.copying``) and is created
        exclusively, so a file or link that already has its name is never written
        through, replaced or removed.  Only a copy this call created is removed again
        when it cannot be moved into place.
        """
        if self._size < 2 * self._max_size:
            return self._postpone(handle, exc)
        copy: str | None = None  # set only once this call has created the file
        try:
            with open(self._path, "rb") as source, self._create_copy() as (copy, target):
                shutil.copyfileobj(source, target)
            self._push_backup(copy)
        except OSError as copy_exc:
            if copy is not None:
                _remove_own_temporary(copy)  # created exclusively by this call
            if not _in_use(copy_exc):
                raise
            return self._postpone(handle, copy_exc)
        handle.truncate(0)
        return self._rotated(handle)

    @contextlib.contextmanager
    def _create_copy(self) -> Iterator[tuple[str, BinaryIO]]:
        """``(name, handle)`` of a new file ``<path>.<random>.copying``, created exclusively."""
        for attempt in range(1, _TEMPORARY_ATTEMPTS + 1):
            name = f"{self._path}.{os.urandom(8).hex()}.copying"
            try:
                handle = _create_new(name)
            except FileExistsError:
                if attempt == _TEMPORARY_ATTEMPTS:
                    raise
                continue  # someone else's file: left alone, another name is tried
            with handle:
                yield name, handle
            return

    def _reopen(self) -> BinaryIO:
        handle = open(self._path, "ab")
        self._file = handle
        return handle

    def _recover_rotation(self) -> None:
        """Finish a rotation that a crash interrupted.

        Backups left aside by an interrupted shift go back to their slots, and a file
        renamed to ``.rotating`` becomes the newest backup.  A partial copy of an
        interrupted rotation by copy (``<path>.<random>.copying``) is left alone: it
        was created by an earlier call, and its data is still in the file itself.
        """
        if not self._restore_shifting():
            self._shift_incomplete = True
        moving = self._path + ".rotating"
        if self._rotation_count > 0 and os.path.isfile(moving):
            try:
                self._push_backup(moving)
            except OSError:
                pass  # tried again the next time the file is opened

    def _postpone(self, handle: BinaryIO, exc: OSError) -> BinaryIO:
        held = _held_destination(exc) if getattr(exc, "winerror", None) == _ACCESS_DENIED else None
        if held is not None:
            name = os.path.basename(held)
        else:
            name = os.path.basename(exc.filename) if isinstance(exc.filename, str) else os.path.basename(self._path)
        self._postponed = f"rotation postponed because {name} is in use ({exc.strerror or exc}); retrying"
        step = max(MIN_MAX_SIZE, self._max_size // 16)
        double = 2 * self._max_size
        # Retry after ``step`` more bytes, and right when the file reaches twice the limit (the copy).
        self._retry_size = self._size + step if self._size >= double else min(self._size + step, double)
        return handle

    def _rotated(self, handle: BinaryIO) -> BinaryIO:
        self._size = 0
        self._rotations += 1
        self._postponed = None
        self._retry_size = None
        return handle

    def _discard(self) -> None:
        handle, self._file = self._file, None
        self._release_lock()
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass


_SHARING_VIOLATIONS = (32, 33)  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
_ACCESS_DENIED = 5  # ERROR_ACCESS_DENIED


def _in_use(exc: OSError) -> bool:
    """Whether ``exc`` means another program has the file open (only Windows refuses that).

    Renaming over an existing destination that another program has open fails with
    ERROR_ACCESS_DENIED rather than a sharing violation; that counts as in use when
    the destination is an existing, writable regular file (so a read-only file or a
    directory in the way still fails the rotation).
    """
    winerror = getattr(exc, "winerror", None)
    if winerror in _SHARING_VIOLATIONS:
        return True
    return winerror == _ACCESS_DENIED and _held_destination(exc) is not None


def _held_destination(exc: OSError) -> str | None:
    """The destination of a failed rename when it is an existing, writable regular file."""
    target = getattr(exc, "filename2", None)
    if not isinstance(target, str):
        return None
    # isfile() is False (it never raises) for a name os.access() could not take.
    return target if os.path.isfile(target) and os.access(target, os.W_OK) else None


def _close_quietly(sink: FileSink) -> None:
    try:
        sink.close()
    except Exception:
        pass


_ENTRY = 0
_SWITCH = 1
_CLOSE = 2
_BARRIER = 3


class SinkWriter:
    """Writes log entries to the current :class:`FileSink` on a background thread.

    :meth:`submit` only queues the entry; the writer thread renders and writes what
    has queued up in batches of up to :data:`MAX_BATCH` records with one flush each.
    Commands are carried out in the order they were given: :meth:`set_sink` closes
    the previous sink only after every entry queued before it has been written to
    it, so the next sink never meets the previous one's lock.  When a write fails,
    the sink is closed, ``on_error(sink, reason)`` is called on the writer thread and
    entries are discarded until the next :meth:`set_sink`.

    When :data:`MAX_PENDING` entries are queued (the disk does not keep up), the
    logging thread that meets the full queue waits up to ``wait`` seconds for room;
    when none frees up, the entry is left out of the file and counted in
    :attr:`dropped`.  While the disk stays stalled, later entries are left out at
    once instead of waiting again, until the writer has drained the queue by half,
    so a stalled disk costs a logging thread at most one wait.  ``on_thread_start``
    runs first on every writer thread (for example to keep messages it logs from
    being captured).  The thread is a daemon and ends when there is no sink and
    nothing is queued; the next command starts a new one.  Entries are on disk only
    once their batch is written, so a hard crash of the process loses the ones still
    queued; :meth:`barrier` and :meth:`wait` let a caller wait until they are written
    (for example when the program exits normally).
    """

    def __init__(
        self,
        *,
        on_error: Callable[[FileSink, str], None] | None = None,
        on_thread_start: Callable[[], None] | None = None,
        max_pending: int = MAX_PENDING,
        wait: float = SUBMIT_WAIT_SECONDS,
        name: str = "Log Timeline log file",
    ) -> None:
        self._max_pending = _check_int(max_pending, "max_pending", 1, 1 << 30)
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not 0 <= wait <= 3600:
            raise ValueError("wait must be a number of seconds between 0 and 3600")
        self._wait = float(wait)
        self._on_error = on_error
        self._on_thread_start = on_thread_start
        self._name = name
        self._cond = threading.Condition(threading.Lock())
        self._queue: deque[tuple[int, object]] = deque()
        self._queued_entries = 0
        self._given = 0
        self._done = 0
        self._dropped = 0
        self._dropping = False
        self._sink: FileSink | None = None
        self._thread: threading.Thread | None = None

    @property
    def sink(self) -> FileSink | None:
        """The sink the writer thread writes to now (commands still queued not applied)."""
        return self._sink

    @property
    def pending(self) -> int:
        """Entries queued and not written yet."""
        return self._queued_entries

    @property
    def dropped(self) -> int:
        """Entries left out of the file because the queue stayed full for too long."""
        return self._dropped

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def submit(self, entry: LogEntry) -> bool:
        """Queue ``entry`` for the current sink; ``False`` when it was left out (queue full)."""
        if not isinstance(entry, LogEntry):
            raise TypeError(f"expected a LogEntry, not {type(entry).__name__}")
        with self._cond:
            if self._queued_entries >= self._max_pending and threading.current_thread() is not self._thread:
                if self._dropping or not self._cond.wait_for(lambda: self._queued_entries < self._max_pending, self._wait):
                    self._dropping = True  # the disk is stalled: do not wait again until it catches up
                    self._dropped += 1
                    return False
            self._queued_entries += 1
            self._put(_ENTRY, entry)
        return True

    def set_sink(self, sink: FileSink | None) -> int:
        """Write the entries queued from now on to ``sink`` (``None``: discard them).

        The previous sink is closed once everything queued before is written.
        Returns a ticket for :meth:`wait`.
        """
        if sink is not None and not isinstance(sink, FileSink):
            raise TypeError("sink must be a FileSink or None")
        with self._cond:
            return self._put(_SWITCH, sink)

    def close_files(self) -> int:
        """Close the current sink's file after the queued entries (later entries reopen it)."""
        with self._cond:
            return self._put(_CLOSE, None)

    def barrier(self) -> int:
        """A ticket that is done when everything queued so far has been written."""
        with self._cond:
            return self._put(_BARRIER, None)

    def wait(self, ticket: int, timeout: float | None = None) -> bool:
        """Wait until the command or entry ``ticket`` refers to was carried out.

        Returns ``False`` on a timeout, or at once when called on the writer thread
        (which would otherwise wait for itself).
        """
        if threading.current_thread() is self._thread:
            return self._done >= ticket
        with self._cond:
            return self._cond.wait_for(lambda: self._done >= ticket, timeout)

    def _put(self, kind: int, payload: object) -> int:
        # The caller holds the condition's lock.
        self._queue.append((kind, payload))
        self._given += 1
        if self._thread is None:
            thread = threading.Thread(target=self._run, name=self._name, daemon=True)
            try:
                thread.start()
            except RuntimeError:
                pass  # no thread now (the interpreter is shutting down or out of threads); tried again next time
            else:
                self._thread = thread
        self._cond.notify_all()
        return self._given

    def _run(self) -> None:
        start = self._on_thread_start
        if start is not None:
            try:
                start()
            except Exception:
                pass
        while True:
            with self._cond:
                while not self._queue:
                    if self._sink is None:
                        self._thread = None
                        return
                    self._cond.wait()
                kind, payload = self._queue.popleft()
                batch: list[LogEntry] = []
                if kind == _ENTRY:
                    batch.append(payload)  # type: ignore[arg-type]
                    while self._queue and self._queue[0][0] == _ENTRY and len(batch) < MAX_BATCH:
                        batch.append(self._queue.popleft()[1])  # type: ignore[arg-type]
                    self._queued_entries -= len(batch)
                    if self._queued_entries <= self._max_pending // 2:
                        self._dropping = False  # caught up: a full queue is waited for again
                    self._cond.notify_all()  # room for waiting submitters
            try:
                self._carry_out(kind, payload, batch)
            finally:
                with self._cond:
                    self._done += max(1, len(batch))
                    self._cond.notify_all()

    def _carry_out(self, kind: int, payload: object, batch: list[LogEntry]) -> None:
        sink = self._sink
        if kind == _ENTRY:
            if sink is None:
                return
            try:
                sink.write_many(batch)
            except Exception as exc:
                self._sink = None
                _close_quietly(sink)
                callback = self._on_error
                if callback is not None:
                    try:
                        callback(sink, str(exc) or type(exc).__name__)
                    except Exception:
                        pass
        elif kind == _SWITCH:
            self._sink = payload  # type: ignore[assignment]
            if sink is not None and sink is not payload:
                _close_quietly(sink)
        elif kind == _CLOSE and sink is not None:
            _close_quietly(sink)


def _try_lock(path: str) -> BinaryIO | None:
    """An open handle holding an exclusive advisory lock on ``path``, or ``None`` if it is taken."""
    handle = open(path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _unlock(handle: BinaryIO) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        handle.close()
    except OSError:
        pass


def write_text_atomic(path: str | os.PathLike[str], text: str) -> int:
    """Write ``text`` as UTF-8 to ``path`` via a temporary file and an atomic rename.

    Returns the number of bytes written.  An existing file is replaced only once the
    new content is complete on disk; on failure the temporary file is removed and
    :class:`~.core.errors.SinkError` is raised.
    """
    if not isinstance(text, str):
        raise TypeError(f"text must be a str, not {type(text).__name__}")
    return write_chunks_atomic(path, (text,))


def write_chunks_atomic(path: str | os.PathLike[str], chunks: Iterable[str]) -> int:
    """Like :func:`write_text_atomic` for text produced piece by piece.

    The pieces are encoded and written as they come, so the whole text never has to
    be in memory.  When producing a piece raises (for example
    :class:`~.core.errors.Cancelled`), the temporary file is removed, ``path`` is left
    untouched and the exception propagates.  The temporary file next to ``path``
    gets a random name and is created exclusively: a name that is already taken (by a
    planted symbolic link, for example) is never written through or removed, another
    name is tried instead.
    """
    target = _check_path(path)
    temporary: str | None = None  # set only once this call has created the file
    size = 0
    try:
        for attempt in range(1, _TEMPORARY_ATTEMPTS + 1):
            name = f"{target}.{os.urandom(8).hex()}.tmp"
            try:
                handle = _create_new(name)
            except FileExistsError:
                if attempt == _TEMPORARY_ATTEMPTS:
                    raise
                continue  # someone else's file: left alone, another name is tried
            temporary = name
            break
        with handle:
            for chunk in chunks:
                if not isinstance(chunk, str):
                    raise TypeError(f"text must be a str, not {type(chunk).__name__}")
                data = chunk.encode("utf-8")
                handle.write(data)
                size += len(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass  # some file systems cannot sync; the rename below is still atomic
        os.replace(temporary, target)  # type: ignore[arg-type]
    except OSError as exc:
        if temporary is not None:
            _remove_own_temporary(temporary)  # created exclusively by this call
        raise SinkError(f"cannot write {target}: {exc}") from exc
    except BaseException:
        if temporary is not None:
            _remove_own_temporary(temporary)  # created exclusively by this call
        raise
    return size


# --------------------------------------------------------------- reading files


def _check_regular(handle: BinaryIO, name: str) -> os.stat_result:
    info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise ParseError(f"{name} is not a regular file")
    return info


def _open_regular(path: str | os.PathLike[str]) -> BinaryIO:
    """``path`` opened for reading; anything but a regular file raises :class:`ParseError`.

    The type is checked before the file is opened (opening a FIFO would wait for a
    writer) and again on the open handle, in case the name was swapped meanwhile.
    """
    name = os.fspath(path)
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise ParseError(f"{name} is not a regular file")
    handle = open(path, "rb")
    try:
        _check_regular(handle, name)  # type: ignore[arg-type]
    except BaseException:
        handle.close()
        raise
    return handle


def _detect_handle(handle: BinaryIO, name: str) -> str:
    """The format of the open file ``name``: by extension, else by its first bytes."""
    head = handle.read(SNIFF_BYTES)
    handle.seek(0)
    return detect_format(head, name, max_bytes=SNIFF_BYTES)


def load_file(
    path: str | os.PathLike[str],
    fmt: str | None = None,
    *,
    handle: BinaryIO | None = None,
    lenient: bool = False,
    allow_incomplete_tail: bool = True,
    max_entries: int = MAX_ENTRIES,
    max_chars: int = MAX_TEXT_CHARS,
    max_bytes: int = MAX_FILE_BYTES,
    progress: Progress | None = None,
    keep_newest: bool = False,
) -> ReadResult:
    """Read the timeline in the file at ``path`` as a stream.

    The format is taken from ``fmt``, else from the extension, else from the first
    MiB of content.  ``progress(bytes read, file size)`` is called regularly and may
    raise :class:`~.core.errors.Cancelled`.  A file larger than ``max_bytes`` raises
    :class:`~.core.errors.LimitError`, and anything but a regular file (a FIFO, a
    device, a directory) :class:`~.core.errors.ParseError`; ``OSError`` is propagated
    unchanged.  With ``keep_newest`` a file with more than ``max_entries`` entries or
    ``max_chars`` characters of text gives its newest entries that fit instead of a
    :class:`~.core.errors.LimitError`.  ``handle``, a file already opened in binary
    mode at its start, is read instead of opening ``path`` (which then only names it).
    """
    check_limit(max_bytes, "max_bytes")
    if fmt is not None and fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}; expected one of {', '.join(FORMATS)}")
    options = {
        "lenient": lenient,
        "allow_incomplete_tail": allow_incomplete_tail,
        "max_entries": max_entries,
        "max_chars": max_chars,
        "max_bytes": max_bytes,
        "progress": progress,
        "keep_newest": keep_newest,
    }
    if handle is not None:
        return _load_handle(handle, os.fspath(path), fmt, max_bytes, options)  # type: ignore[arg-type]
    with _open_regular(path) as opened:
        return _load_handle(opened, os.fspath(path), fmt, max_bytes, options)  # type: ignore[arg-type]


def _load_handle(handle: BinaryIO, name: str, fmt: str | None, max_bytes: int, options: dict[str, object]) -> ReadResult:
    size = _check_regular(handle, name).st_size
    if size > max_bytes:
        raise LimitError(f"the file is larger than {max_bytes} bytes")
    chosen = fmt or _detect_handle(handle, name)
    return read_stream(chosen, handle, size, **options)  # type: ignore[arg-type]


def detect_file_format(path: str | os.PathLike[str]) -> str:
    """The format :func:`load_file` would read ``path`` as (by extension, else by content)."""
    with _open_regular(path) as handle:
        return _detect_handle(handle, os.fspath(path))  # type: ignore[arg-type]


def detect_log_file_format(handle: BinaryIO, configured: str) -> str:
    """The line format of a log file (or a backup of one) a :class:`FileSink` wrote.

    The format is taken from the content of ``handle`` (a file opened in binary mode at
    its start, left at its start), whatever the file is called: a log file holds text
    or JSON Lines records only, and an explicit ``fileSink.path`` may end in ``.json``
    or ``.csv``.  When the first line decides nothing (a damaged first record, for
    example), the first later line of the sniffed head that is a text record start
    or a whole JSON object decides; a last line the sniff limit may have cut is not
    looked at.  When no line is recognizable, ``configured``, the configured line
    format, is returned.
    """
    if configured not in LINE_FORMATS:
        raise ValueError(f"unknown line format {configured!r}; expected one of {', '.join(LINE_FORMATS)}")
    head = handle.read(SNIFF_BYTES)
    handle.seek(0)
    try:
        found = detect_format(head, max_bytes=SNIFF_BYTES)
    except ParseError:
        found = ""
    if found in LINE_FORMATS:
        return found
    lines = head.split(b"\n")
    if len(head) >= SNIFF_BYTES:
        lines.pop()  # possibly cut by the sniff limit
    for raw in lines:
        line = raw.rstrip(b"\r")
        if RECORD_START.match(line.decode("utf-8", "replace")) is not None:
            return "text"
        if line.startswith(b"{") and is_json_object(line):
            return "jsonl"
    return configured


def read_file(path: str | os.PathLike[str], *, max_bytes: int = MAX_INPUT_BYTES) -> bytes:
    """The bytes of ``path``; a file larger than ``max_bytes`` raises :class:`~.core.errors.ParseError`.

    At most ``max_bytes + 1`` bytes are read, and only from a regular file.  ``OSError``
    is propagated unchanged.
    """
    check_limit(max_bytes, "max_bytes")
    with _open_regular(path) as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ParseError(f"the file is larger than {max_bytes} bytes")
    return data
