"""Bounded, streaming line reading for the parsers.

:class:`LineSource` reads lines from ``bytes``/``str`` or from a binary file object
in chunks, so a large file never has to be held in memory as a whole.  Like
:class:`~.bytereader.ByteReader`, every limit is checked and every problem raises
:class:`~.errors.ParseError`: a line longer than its limit, more input than
``max_bytes``, and UTF-16 or UTF-32 input (a UTF-8 byte order mark is skipped).
"""

from __future__ import annotations

import re
from typing import BinaryIO, Callable, Union

from .bytereader import UTF8_BOM, BytesLike, check_limit, open_reader
from .errors import ParseError

__all__ = ["CHUNK_BYTES", "LineSource", "LineTooLong", "Source"]

CHUNK_BYTES = 1 << 20
_UTF32_BOMS = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
_BREAK = re.compile(rb"[\r\n]")

Source = Union[BytesLike, str, BinaryIO]
"""Input of a streaming reader: bytes, text, or a file opened in binary mode."""


class LineTooLong(ParseError):
    """A line longer than the limit given to :meth:`LineSource.read_line`."""


def _is_file(source: object) -> bool:
    return not isinstance(source, (bytes, bytearray, memoryview, str)) and callable(getattr(source, "read", None))


class LineSource:
    """Lines of UTF-8 input with their line terminators, read with bounded look-ahead."""

    __slots__ = ("_buffer", "_eof", "_file", "_max_bytes", "_offset", "_pos", "_size", "_chunk")

    def __init__(self, source: Source, *, max_bytes: int, chunk_size: int = CHUNK_BYTES) -> None:
        self._max_bytes = check_limit(max_bytes, "max_bytes")
        self._chunk = max(1, check_limit(chunk_size, "chunk_size"))
        self._offset = 0  # absolute offset of self._buffer[0]
        self._pos = 0
        if _is_file(source):
            self._file: BinaryIO | None = source  # type: ignore[assignment]
            self._buffer = b""
            self._eof = False
            self._size = 0
            self._fill(4)
            if any(self._buffer.startswith(bom) for bom in _UTF32_BOMS):
                raise ParseError("UTF-32 input is not supported; save the file as UTF-8", offset=0)
            if any(self._buffer.startswith(bom) for bom in _UTF16_BOMS):
                raise ParseError("UTF-16 input is not supported; save the file as UTF-8", offset=0)
            if self._buffer.startswith(UTF8_BOM):
                self._pos = len(UTF8_BOM)
        else:
            reader = open_reader(source, max_bytes=self._max_bytes)  # type: ignore[arg-type]
            self._file = None
            self._buffer = reader.data
            self._pos = reader.pos
            self._eof = True
            self._size = reader.size

    @property
    def offset(self) -> int:
        """Absolute byte offset of the next unread byte (a byte order mark counts)."""
        return self._offset + self._pos

    @property
    def bytes_read(self) -> int:
        """Bytes taken from the source so far (for progress reports)."""
        return self._size

    def eof(self) -> bool:
        return self._pos >= len(self._buffer) and not self._fill(1)

    def peek(self, count: int) -> bytes:
        """Up to ``count`` bytes without consuming them."""
        check_limit(count, "count")
        self._fill(count)
        return self._buffer[self._pos : self._pos + count]

    def _fill(self, wanted: int) -> bool:
        """Make at least ``wanted`` unread bytes available if the source has them."""
        while len(self._buffer) - self._pos < wanted and not self._eof:
            assert self._file is not None
            try:
                chunk = self._file.read(max(self._chunk, wanted))
            except OSError as exc:
                raise ParseError(f"cannot read the input: {exc}", offset=self.offset) from None
            if not chunk:
                self._eof = True
                break
            self._size += len(chunk)
            if self._size > self._max_bytes:
                raise ParseError(f"the input is longer than the limit of {self._max_bytes} bytes")
            if self._pos:
                self._offset += self._pos
                self._buffer = self._buffer[self._pos :]
                self._pos = 0
            self._buffer += chunk
        return len(self._buffer) - self._pos >= wanted

    def _find(self, max_length: int, *, cr: bool) -> tuple[int, int]:
        """``(end, terminator length)`` of the next line, searching ``max_length + 2`` bytes.

        The search stops at the first line break, so a short line costs a short scan
        whatever the window is.
        """
        window = max_length + 2
        self._fill(window + 1)
        buffer, start = self._buffer, self._pos
        stop = min(len(buffer), start + window)
        if cr:
            found = _BREAK.search(buffer, start, stop)
            if found is not None:
                end = found.start()
                if buffer[end] == 0x0D:
                    return end, 2 if end + 1 < len(buffer) and buffer[end + 1] == 0x0A else 1
                return end, 1
        else:
            lf = buffer.find(b"\n", start, stop)
            if lf >= 0:
                return lf, 1
        if start + window <= len(buffer):
            raise LineTooLong(f"a line is longer than {max_length} bytes", offset=self.offset)
        return len(buffer), 0

    def read_chunk(self, count: int) -> bytes:
        """Up to ``count`` bytes (fewer only at the end of the input; ``b""`` there)."""
        check_limit(count, "count")
        self._fill(count)
        chunk = self._buffer[self._pos : self._pos + count]
        self._pos += len(chunk)
        return chunk

    def skip_line(self, *, cr: bool = False, on_chunk: Callable[[], None] | None = None) -> None:
        """Discard everything up to and including the next line break, however long the line is.

        The break is LF, or CR, LF or CRLF when ``cr`` is true.  The line is searched one
        chunk at a time, and ``on_chunk()`` is called after every chunk without a break
        (for progress and cancellation; it may raise, leaving the cursor after that chunk).
        """
        while True:
            buffer, start = self._buffer, self._pos
            stop = min(len(buffer), start + self._chunk)
            if cr:
                found = _BREAK.search(buffer, start, stop)
                end = -1 if found is None else found.start()
            else:
                end = buffer.find(b"\n", start, stop)
            if end >= 0:
                self._pos = end + 1
                if cr and buffer[end] == 0x0D and self._fill(1) and self._buffer[self._pos] == 0x0A:
                    self._pos += 1  # the LF of a CRLF
                return
            self._pos = stop
            if on_chunk is not None:
                on_chunk()
            if not self._fill(1):
                return

    def read_line(self, *, max_length: int, cr: bool = False) -> tuple[bytes, bytes] | None:
        """``(line, terminator)`` of the next line, or ``None`` at the end of the input.

        Lines end with LF (a CR right before it belongs to the terminator), or with CR,
        LF or CRLF when ``cr`` is true.  The last line needs no terminator.  A line of
        more than ``max_length`` bytes raises :class:`LineTooLong`, a reading problem a
        plain :class:`ParseError`; on error the cursor does not move.
        """
        check_limit(max_length, "max_length")
        if self.eof():
            return None
        end, length = self._find(max_length, cr=cr)
        start = self._pos
        line = self._buffer[start:end]
        terminator = self._buffer[end : end + length]
        if not cr and line.endswith(b"\r"):
            line, terminator = line[:-1], b"\r" + terminator
        if len(line) > max_length:
            raise LineTooLong(f"a line is longer than {max_length} bytes", offset=self.offset)
        self._pos = end + length
        return line, terminator
