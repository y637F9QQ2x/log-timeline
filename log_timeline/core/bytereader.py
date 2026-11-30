"""Bounds-checked byte cursor and strict UTF-8 input handling for the parsers.

Every read is checked against the end of the data; running past it raises
:class:`~.errors.ParseError` with the offset, never ``IndexError`` or a silent
short read.
"""

from __future__ import annotations

import re
from typing import Union

from .errors import ParseError

__all__ = ["ByteReader", "BytesLike", "UTF8_BOM", "check_limit", "decode_utf8", "open_reader"]

BytesLike = Union[bytes, bytearray, memoryview]
UTF8_BOM = b"\xef\xbb\xbf"
_UTF32_BOMS = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


def check_limit(value: object, name: str) -> int:
    """``value`` if it is a non-negative ``int`` (``bool`` is rejected)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must not be negative")
    return value


class ByteReader:
    """A read cursor over an immutable copy of some bytes."""

    __slots__ = ("_data", "_pos")

    def __init__(self, data: BytesLike, *, max_size: int | None = None) -> None:
        if isinstance(data, (bytearray, memoryview)):
            data = bytes(data)
        if not isinstance(data, bytes):
            raise TypeError(f"ByteReader needs bytes, not {type(data).__name__}")
        if max_size is not None and len(data) > check_limit(max_size, "max_size"):
            raise ParseError(f"the input is {len(data)} bytes long, over the limit of {max_size} bytes")
        self._data = data
        self._pos = 0

    @property
    def data(self) -> bytes:
        return self._data

    @property
    def pos(self) -> int:
        return self._pos

    @property
    def size(self) -> int:
        return len(self._data)

    @property
    def remaining(self) -> int:
        return len(self._data) - self._pos

    def eof(self) -> bool:
        return self._pos >= len(self._data)

    def seek(self, pos: int) -> None:
        check_limit(pos, "pos")
        if pos > len(self._data):
            raise ValueError(f"position {pos} is past the end ({len(self._data)})")
        self._pos = pos

    def peek(self, count: int = 1) -> bytes:
        """Up to ``count`` bytes without moving; shorter (possibly empty) at the end."""
        check_limit(count, "count")
        return self._data[self._pos : self._pos + count]

    def read(self, count: int) -> bytes:
        """Exactly ``count`` bytes, or :class:`ParseError` if fewer are left."""
        check_limit(count, "count")
        if count > self.remaining:
            raise ParseError(f"truncated input: {count} bytes needed, {self.remaining} left", offset=self._pos)
        chunk = self._data[self._pos : self._pos + count]
        self._pos += count
        return chunk

    def read_byte(self) -> int:
        return self.read(1)[0]

    def skip(self, count: int) -> None:
        check_limit(count, "count")
        if count > self.remaining:
            raise ParseError(f"truncated input: cannot skip {count} bytes, {self.remaining} left", offset=self._pos)
        self._pos += count

    def startswith(self, prefix: bytes) -> bool:
        return self._data.startswith(prefix, self._pos)

    def expect(self, literal: bytes) -> None:
        """Consume ``literal`` or raise :class:`ParseError`."""
        if not self.startswith(literal):
            raise ParseError(f"expected {literal!r}", offset=self._pos)
        self._pos += len(literal)

    def match(self, pattern: re.Pattern[bytes]) -> re.Match[bytes] | None:
        """Match ``pattern`` at the cursor; on success the cursor moves past the match."""
        found = pattern.match(self._data, self._pos)
        if found is not None:
            self._pos = found.end()
        return found

    def read_line(self, *, max_length: int) -> bytes | None:
        """The bytes up to the next LF, without the LF and a CR right before it.

        Returns ``None`` at the end of the data.  The final line does not need a line
        feed.  A line with more than ``max_length`` bytes raises :class:`ParseError`;
        the search never looks further than ``max_length + 2`` bytes ahead.  On error
        the cursor does not move.
        """
        check_limit(max_length, "max_length")
        data, start = self._data, self._pos
        if start >= len(data):
            return None
        window = start + max_length + 2
        end = data.find(b"\n", start, window)
        if end < 0:
            if window <= len(data):
                raise ParseError(f"a line is longer than {max_length} bytes", offset=start)
            line, after = data[start:], len(data)
        else:
            line, after = data[start:end], end + 1
        if line.endswith(b"\r"):
            line = line[:-1]
        if len(line) > max_length:
            raise ParseError(f"a line is longer than {max_length} bytes", offset=start)
        self._pos = after
        return line


def open_reader(data: BytesLike | str, *, max_bytes: int) -> ByteReader:
    """A :class:`ByteReader` over UTF-8 input, positioned after an optional byte order mark.

    ``str`` input is encoded first.  UTF-16 and UTF-32 byte order marks are rejected
    with a clear message instead of a confusing decoding error later on.
    """
    check_limit(max_bytes, "max_bytes")
    if isinstance(data, str):
        if len(data) > max_bytes:
            raise ParseError(f"the input is longer than the limit of {max_bytes} bytes")
        try:
            data = data.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ParseError("the text contains an unpaired surrogate", offset=exc.start) from None
    reader = ByteReader(data, max_size=max_bytes)
    if any(reader.startswith(bom) for bom in _UTF32_BOMS):
        raise ParseError("UTF-32 input is not supported; save the file as UTF-8", offset=0)
    if any(reader.startswith(bom) for bom in _UTF16_BOMS):
        raise ParseError("UTF-16 input is not supported; save the file as UTF-8", offset=0)
    if reader.startswith(UTF8_BOM):
        reader.skip(len(UTF8_BOM))
    return reader


def decode_utf8(data: BytesLike | str, *, max_bytes: int) -> str:
    """Strictly decode UTF-8 input (an optional byte order mark is dropped)."""
    reader = open_reader(data, max_bytes=max_bytes)
    start = reader.pos
    raw = reader.read(reader.remaining)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ParseError("invalid UTF-8", offset=start + exc.start) from None
