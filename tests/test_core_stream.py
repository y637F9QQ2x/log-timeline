"""The streaming line source the readers use for files."""

from __future__ import annotations

import io
import random

import pytest

from log_timeline.core.bytereader import ByteReader
from log_timeline.core.errors import ParseError
from log_timeline.core.stream import LineSource


def lines(source: LineSource, *, max_length: int = 100, cr: bool = False) -> list[tuple[bytes, bytes]]:
    found = []
    while True:
        item = source.read_line(max_length=max_length, cr=cr)
        if item is None:
            return found
        found.append(item)


@pytest.mark.parametrize("chunk", [1, 2, 3, 7, 1 << 20])
def test_lf_lines_from_a_file_in_any_chunk_size(chunk):
    data = b"one\r\ntwo\n\nthree\rstill three\nlast"
    source = LineSource(io.BytesIO(data), max_bytes=1000, chunk_size=chunk)
    assert lines(source) == [
        (b"one", b"\r\n"),
        (b"two", b"\n"),
        (b"", b"\n"),
        (b"three\rstill three", b"\n"),
        (b"last", b""),
    ]
    assert source.eof() and source.offset == len(data) and source.bytes_read == len(data)


@pytest.mark.parametrize("chunk", [1, 2, 5, 1 << 20])
def test_cr_mode_splits_on_every_line_break(chunk):
    data = b"a\r\nb\rc\nd\r"
    source = LineSource(io.BytesIO(data), max_bytes=1000, chunk_size=chunk)
    assert lines(source, cr=True) == [(b"a", b"\r\n"), (b"b", b"\r"), (b"c", b"\n"), (b"d", b"\r")]


def test_bytes_and_text_input():
    assert lines(LineSource(b"x\ny", max_bytes=10)) == [(b"x", b"\n"), (b"y", b"")]
    assert lines(LineSource("\xe9\n", max_bytes=10)) == [("\xe9".encode(), b"\n")]
    assert lines(LineSource(bytearray(b"a"), max_bytes=10)) == [(b"a", b"")]
    assert lines(LineSource(b"", max_bytes=10)) == []
    assert LineSource(b"", max_bytes=0).eof()


def test_a_last_line_with_a_lone_cr_loses_the_cr_like_the_byte_reader():
    for data in (b"x\r", b"a\r\nb\r"):
        reader = ByteReader(data)
        expected = []
        while (line := reader.read_line(max_length=10)) is not None:
            expected.append(line)
        assert [line for line, _ in lines(LineSource(data, max_bytes=10))] == expected


def test_byte_order_marks():
    source = LineSource(io.BytesIO(b"\xef\xbb\xbfx\n"), max_bytes=100)
    assert source.offset == 3 and lines(source) == [(b"x", b"\n")]
    for data, name in ((b"\xff\xfe\x00\x00x", "UTF-32"), (b"\xff\xfex\x00", "UTF-16"), (b"\xfe\xff\x00x", "UTF-16")):
        with pytest.raises(ParseError, match=name):
            LineSource(io.BytesIO(data), max_bytes=100)


def test_long_lines_are_refused_without_moving():
    source = LineSource(io.BytesIO(b"x" * 50 + b"\nok\n"), max_bytes=1000, chunk_size=4)
    with pytest.raises(ParseError, match="longer than 10 bytes") as caught:
        source.read_line(max_length=10)
    assert caught.value.offset == 0 and source.offset == 0
    source.skip_line()
    assert lines(source) == [(b"ok", b"\n")]
    short = LineSource(io.BytesIO(b"x" * 11), max_bytes=1000)
    with pytest.raises(ParseError, match="longer than 10 bytes"):
        short.read_line(max_length=10)
    exact = LineSource(io.BytesIO(b"x" * 10 + b"\r\n"), max_bytes=1000)
    assert exact.read_line(max_length=10) == (b"x" * 10, b"\r\n")


def test_skip_line_at_the_end_and_without_a_line_break():
    source = LineSource(io.BytesIO(b"no line break at all"), max_bytes=1000, chunk_size=3)
    source.skip_line()
    assert source.eof() and source.read_line(max_length=10) is None


def test_the_size_limit_applies_to_files():
    source = LineSource(io.BytesIO(b"x\n" * 100), max_bytes=50, chunk_size=16)
    with pytest.raises(ParseError, match="longer than the limit of 50 bytes"):
        lines(source)
    with pytest.raises(ParseError, match="limit"):
        LineSource(b"x" * 51, max_bytes=50)


def test_read_errors_become_parse_errors():
    class Broken(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            raise OSError("device gone")

    with pytest.raises(ParseError, match="cannot read the input: device gone"):
        LineSource(Broken(), max_bytes=10)


def test_peek_and_read_chunk():
    source = LineSource(io.BytesIO(b"abcdef"), max_bytes=100, chunk_size=2)
    assert source.peek(4) == b"abcd" and source.offset == 0
    assert source.read_chunk(3) == b"abc" and source.read_chunk(10) == b"def" and source.read_chunk(1) == b""
    with pytest.raises(ValueError):
        source.peek(-1)
    with pytest.raises(TypeError):
        LineSource(io.BytesIO(b""), max_bytes="1")  # type: ignore[arg-type]


def test_against_the_byte_reader_on_random_data():
    rng = random.Random(42)
    alphabet = [b"a", b"b", b"\n", b"\r", b"\r\n", b"xyz"]
    for _ in range(2000):
        data = b"".join(rng.choice(alphabet) for _ in range(rng.randrange(30)))
        limit = rng.randrange(1, 12)
        reader = ByteReader(data)
        expected: list[object] = []
        while True:
            try:
                line = reader.read_line(max_length=limit)
            except ParseError:
                expected.append("error")
                break
            if line is None:
                break
            expected.append(line)
        source = LineSource(io.BytesIO(data), max_bytes=1000, chunk_size=rng.randrange(1, 9))
        got: list[object] = []
        while True:
            try:
                item = source.read_line(max_length=limit)
            except ParseError:
                got.append("error")
                break
            if item is None:
                break
            got.append(item[0])
        assert got == expected, (data, limit)


@pytest.mark.parametrize(
    "data, cr, rest",
    [
        (b"abcdefghij\nnext\n", False, (b"next", b"\n")),
        (b"abcdefghij\r\nnext\n", True, (b"next", b"\n")),
        (b"abcdefghij\rnext\n", True, (b"next", b"\n")),
        (b"abc\r\nz", True, (b"z", b"")),  # the CR ends one chunk, its LF starts the next
        (b"abcdefghij\rnext\n", False, None),  # without cr only an LF ends the line
    ],
)
def test_skip_line_ticks_every_chunk(data, cr, rest):
    for source in (io.BytesIO(data), data):
        chunks: list[int] = []
        lines = LineSource(source, max_bytes=100, chunk_size=4)
        lines.skip_line(cr=cr, on_chunk=lambda: chunks.append(lines.offset))
        assert lines.read_line(max_length=50, cr=cr) == rest
        assert chunks == sorted(chunks)
        assert bool(chunks) == (data.index(b"\r" if cr else b"\n") >= 4)  # a tick per chunk without a break


def test_skip_line_stops_when_on_chunk_raises():
    class Stop(Exception):
        pass

    def stop() -> None:
        raise Stop

    lines = LineSource(io.BytesIO(b"x" * 100 + b"\nz"), max_bytes=1000, chunk_size=8)
    with pytest.raises(Stop):
        lines.skip_line(on_chunk=stop)
    assert lines.offset == 8
