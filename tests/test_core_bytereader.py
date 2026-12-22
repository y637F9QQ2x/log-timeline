"""The bounds-checked byte cursor and strict UTF-8 handling."""

from __future__ import annotations

import os
import re
import time

import pytest

from log_timeline.core.bytereader import UTF8_BOM, ByteReader, check_limit, decode_utf8, open_reader
from log_timeline.core.errors import ParseError


def test_sequential_reads():
    reader = ByteReader(b"abcdef")
    assert (reader.size, reader.pos, reader.remaining, reader.eof()) == (6, 0, 6, False)
    assert reader.read(2) == b"ab"
    assert reader.read_byte() == ord("c")
    assert reader.pos == 3 and reader.remaining == 3
    assert reader.read(3) == b"def"
    assert reader.eof() and reader.remaining == 0
    assert reader.read(0) == b""
    assert reader.data == b"abcdef"


def test_reading_past_the_end_is_a_parse_error_with_the_offset():
    reader = ByteReader(b"abc")
    reader.read(2)
    with pytest.raises(ParseError) as caught:
        reader.read(2)
    assert caught.value.offset == 2
    assert "truncated" in str(caught.value)
    assert reader.pos == 2  # a failed read does not move
    with pytest.raises(ParseError):
        reader.skip(5)
    reader.read(1)
    with pytest.raises(ParseError):
        reader.read_byte()


def test_peek_does_not_move_and_is_short_at_the_end():
    reader = ByteReader(b"xyz")
    assert reader.peek() == b"x"
    assert reader.peek(10) == b"xyz"
    assert reader.pos == 0
    reader.skip(3)
    assert reader.peek() == b""
    assert reader.peek(0) == b""


def test_seek():
    reader = ByteReader(b"0123")
    reader.seek(4)
    assert reader.eof()
    reader.seek(1)
    assert reader.read(1) == b"1"
    with pytest.raises(ValueError):
        reader.seek(5)
    with pytest.raises(ValueError):
        reader.seek(-1)


def test_startswith_and_expect():
    reader = ByteReader(b"key=value")
    assert reader.startswith(b"key")
    reader.expect(b"key")
    with pytest.raises(ParseError) as caught:
        reader.expect(b"==")
    assert caught.value.offset == 3
    reader.expect(b"=")
    assert reader.read(reader.remaining) == b"value"


def test_match_moves_only_on_success():
    reader = ByteReader(b"123abc")
    digits = re.compile(rb"[0-9]+")
    found = reader.match(digits)
    assert found is not None and found.group() == b"123" and reader.pos == 3
    assert reader.match(digits) is None
    assert reader.pos == 3


@pytest.mark.parametrize("method", ["read", "skip", "peek"])
def test_counts_are_validated(method):
    reader = ByteReader(b"abc")
    with pytest.raises(ValueError):
        getattr(reader, method)(-1)
    with pytest.raises(TypeError):
        getattr(reader, method)(True)
    with pytest.raises(TypeError):
        getattr(reader, method)("1")


def test_input_types():
    assert ByteReader(bytearray(b"ab")).read(2) == b"ab"
    assert ByteReader(memoryview(b"ab")).read(2) == b"ab"
    source = bytearray(b"ab")
    reader = ByteReader(source)
    source[0] = ord("z")
    assert reader.read(1) == b"a"  # the reader holds its own copy
    with pytest.raises(TypeError):
        ByteReader("text")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ByteReader(None)  # type: ignore[arg-type]


def test_max_size():
    assert ByteReader(b"abc", max_size=3).size == 3
    with pytest.raises(ParseError, match="3 bytes long, over the limit of 2 bytes"):
        ByteReader(b"abc", max_size=2)


def test_check_limit():
    assert check_limit(0, "n") == 0
    with pytest.raises(ValueError):
        check_limit(-1, "n")
    with pytest.raises(TypeError):
        check_limit(False, "n")
    with pytest.raises(TypeError):
        check_limit(1.0, "n")


def _lines(data: bytes, max_length: int = 100) -> list[bytes]:
    reader = ByteReader(data)
    found = []
    while (line := reader.read_line(max_length=max_length)) is not None:
        found.append(line)
    return found


@pytest.mark.parametrize(
    "data, lines",
    [
        (b"", []),
        (b"a", [b"a"]),
        (b"a\n", [b"a"]),
        (b"a\nb", [b"a", b"b"]),
        (b"a\r\nb\r\n", [b"a", b"b"]),
        (b"\n\n", [b"", b""]),
        (b"a\rb\n", [b"a\rb"]),
        (b"a\r", [b"a"]),
        (b"\r\n", [b""]),
    ],
)
def test_read_line(data, lines):
    assert _lines(data) == lines


def test_read_line_length_limit():
    assert _lines(b"abc\nde", max_length=3) == [b"abc", b"de"]
    assert _lines(b"abc\r\n", max_length=3) == [b"abc"]
    assert _lines(b"abc\r", max_length=3) == [b"abc"]
    for data in (b"abcd\n", b"abcd", b"abcd\r\n", b"ab\nabcd"):
        with pytest.raises(ParseError, match="longer than 3"):
            _lines(data, max_length=3)


def test_a_failed_read_line_does_not_move_the_cursor():
    # Regression found by the fuzz suite: the cursor used to advance before the check.
    for data in (b"ab\nabcdef\nx", b"ab\nabcd\r\nx", b"ab\nabcdef"):
        reader = ByteReader(data)
        assert reader.read_line(max_length=3) == b"ab"
        for _ in range(2):
            with pytest.raises(ParseError):
                reader.read_line(max_length=3)
            assert reader.pos == 3
        assert reader.read_line(max_length=6) in (b"abcdef", b"abcd")


def test_read_line_never_scans_far_ahead():
    reader = ByteReader(b"x" * 20_000_000)
    started = time.perf_counter()
    with pytest.raises(ParseError) as caught:
        reader.read_line(max_length=10)
    assert caught.value.offset == 0
    if os.environ.get("LOG_TIMELINE_PERF"):  # opt-in: a wall-clock bound is machine-dependent
        assert time.perf_counter() - started < 30.0  # generous: only catches algorithmic regressions on slow shared runners


def test_open_reader_skips_a_utf8_bom():
    reader = open_reader(UTF8_BOM + b"data", max_bytes=100)
    assert reader.pos == 3 and reader.read(reader.remaining) == b"data"
    assert open_reader("\ufeffdata", max_bytes=100).read(4) == b"data"


@pytest.mark.parametrize(
    "bom, name",
    [(b"\xff\xfe", "UTF-16"), (b"\xfe\xff", "UTF-16"), (b"\xff\xfe\x00\x00", "UTF-32"), (b"\x00\x00\xfe\xff", "UTF-32")],
)
def test_open_reader_rejects_utf16_and_utf32(bom, name):
    with pytest.raises(ParseError, match=name):
        open_reader(bom + b"x\x00", max_bytes=100)


def test_open_reader_text_input():
    assert open_reader("\xe9", max_bytes=10).read(2) == "\xe9".encode()
    with pytest.raises(ParseError, match="surrogate") as caught:
        open_reader("ab\ud800", max_bytes=10)
    assert caught.value.offset == 2
    with pytest.raises(ParseError, match="longer than the limit of 3 bytes"):
        open_reader("abcd", max_bytes=3)
    with pytest.raises(ParseError):
        open_reader("\xe9\xe9\xe9", max_bytes=4)  # 3 characters, but 6 bytes


# Well-formed and ill-formed UTF-8 per RFC 3629 / Unicode Table 3-7 (one sequence of each length).
@pytest.mark.parametrize(
    "data, text",
    [
        (b"\x41", "A"),
        (b"\xc3\xa9", "\xe9"),
        (b"\xe4\xb8\xad", "\u4e2d"),
        (b"\xf0\x9f\x98\x80", "\U0001f600"),
        (b"\xef\xbf\xbd", "\ufffd"),
        (b"\xf4\x8f\xbf\xbf", "\U0010ffff"),
    ],
)
def test_decode_utf8_known_answers(data, text):
    assert decode_utf8(data, max_bytes=10) == text


@pytest.mark.parametrize(
    "data, offset",
    [
        (b"\xc0\xaf", 0),  # overlong encoding of '/'
        (b"a\xed\xa0\x80", 1),  # encoded surrogate U+D800
        (b"ab\xf4\x90\x80\x80", 2),  # beyond U+10FFFF
        (b"\xe2\x82", 0),  # truncated sequence
        (b"abc\xff", 3),
        (b"\x80", 0),  # lone continuation byte
    ],
)
def test_decode_utf8_rejects_ill_formed_input(data, offset):
    with pytest.raises(ParseError, match="invalid UTF-8") as caught:
        decode_utf8(data, max_bytes=100)
    assert caught.value.offset == offset


def test_decode_utf8_offsets_count_the_bom():
    with pytest.raises(ParseError) as caught:
        decode_utf8(UTF8_BOM + b"a\xff", max_bytes=100)
    assert caught.value.offset == 4


def test_decode_utf8_limits():
    assert decode_utf8(b"", max_bytes=0) == ""
    with pytest.raises(ParseError):
        decode_utf8(b"a", max_bytes=0)
    with pytest.raises(TypeError):
        decode_utf8(b"a", max_bytes=None)  # type: ignore[arg-type]
