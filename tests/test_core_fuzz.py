"""Seeded fuzzing of every parser plus differential and property checks.

Every test uses ``random.Random(42)`` and at least 2000 iterations, so failures are
reproducible.  A parser may return entries or raise :class:`ParseError`; any other
exception (IndexError, struct.error, RecursionError, UnicodeError, ...) fails.
"""

from __future__ import annotations

import fnmatch
import io
import json
import math
import os
import random
import re
from typing import Any, Callable

import pytest
from timeline_helpers import TRICKY, random_entries, random_entry, random_text

from log_timeline.core.bytereader import ByteReader, decode_utf8, open_reader
from log_timeline.core.config import SETTINGS, Config
from log_timeline.core.errors import FilterError, ParseError
from log_timeline.core.exporters import to_csv, to_json, to_jsonl
from log_timeline.core.filters import LogFilter, glob_match, parse_levels, parse_sessions
from log_timeline.core.formatter import MAX_UTC_OFFSET, format_entry, format_timestamp
from log_timeline.core.importers import (
    FORMATS,
    LoadResult,
    detect_format,
    from_csv,
    from_json,
    from_jsonl,
    load_entries,
    parse_csv_records,
)
from log_timeline.core.models import LEVELS, MAX_TIMESTAMP, MIN_TIMESTAMP, LogEntry
from log_timeline.core.ringbuffer import RingBuffer
from log_timeline.files import FileSink
from log_timeline.core import importers as importers_module
from log_timeline.core.exporters import to_text
from log_timeline.core.formatter import escape_text, unescape_text
from log_timeline.core.importers import read_csv, read_jsonl, read_text
from log_timeline.core.stream import LineSource

SEED = 42
ITERATIONS = 2500

TOKENS = [
    b"{",
    b"}",
    b"[",
    b"]",
    b'"',
    b",",
    b":",
    b"\\",
    b"\\u",
    b"\\ud800",
    b"\r",
    b"\n",
    b"\r\n",
    b"'",
    b"=",
    b"null",
    b"true",
    b"1e999",
    b"-1e309",
    b"NaN",
    b"Infinity",
    b"-",
    b"0",
    b"1" * 80,
    b"\x00",
    b"\xff",
    b"\xc3",
    b"\xed\xa0\x80",
    b"\xef\xbb\xbf",
    b"\xff\xfe",
    b'"timestamp"',
    b'"level"',
    b'"entries"',
    b"[" * 70,
    b"]" * 70,
]


def mutate(rng: random.Random, data: bytes) -> bytes:
    buffer = bytearray(data)
    for _ in range(rng.randrange(1, 5)):
        operation = rng.randrange(8)
        position = rng.randrange(len(buffer) + 1)
        if operation == 0:
            del buffer[position:]
        elif operation == 1 and buffer:
            buffer[rng.randrange(len(buffer))] = rng.randrange(256)
        elif operation == 2:
            buffer[position:position] = rng.choice(TOKENS)
        elif operation == 3:
            buffer[position:position] = rng.randbytes(rng.randrange(1, 9))
        elif operation == 4:
            del buffer[position : position + rng.randrange(1, 17)]
        elif operation == 5:
            chunk = buffer[position : position + rng.randrange(1, 33)]
            target = rng.randrange(len(buffer) + 1)
            buffer[target:target] = chunk
        elif operation == 6 and buffer:
            index = rng.randrange(len(buffer))
            buffer[index] ^= 1 << rng.randrange(8)
        else:
            buffer[position : position + rng.randrange(0, 4)] = rng.choice(TOKENS)
    return bytes(buffer)


def expect_entries_or_parse_error(parser: Callable[[Any], Any], data: Any, iteration: int) -> list[LogEntry] | None:
    try:
        result = parser(data)
    except ParseError as exc:
        assert isinstance(exc.reason, str) and str(exc), (iteration, data)
        return None
    except Exception as exc:  # noqa: BLE001 - exactly what this test is looking for
        pytest.fail(f"iteration {iteration}: {getattr(parser, '__name__', parser)} raised {exc!r} for {data!r:.300}")
    if isinstance(result, LoadResult):
        assert result.format in FORMATS
        result = result.entries
    assert isinstance(result, list) and all(isinstance(entry, LogEntry) for entry in result), iteration
    for entry in result:
        to_json([entry]).encode("utf-8")  # every accepted entry can be written back out
    return result


def corpus(rng: random.Random, writer: Callable[[list[LogEntry]], str], count: int = 16) -> list[bytes]:
    return [writer(random_entries(rng, 4)).encode("utf-8") for _ in range(count)]


@pytest.mark.parametrize(
    "parser, writer",
    [(from_json, to_json), (from_jsonl, to_jsonl), (from_csv, to_csv), (load_entries, to_json), (load_entries, to_csv)],
    ids=["json", "jsonl", "csv", "load-json", "load-csv"],
)
def test_mutated_exports(parser, writer):
    rng = random.Random(SEED)
    seeds = corpus(rng, writer)
    accepted = 0
    for iteration in range(ITERATIONS):
        data = mutate(rng, rng.choice(seeds))
        if rng.random() < 0.2:
            data = data.decode("utf-8", "surrogateescape")  # str input, possibly with lone surrogates
        if expect_entries_or_parse_error(parser, data, iteration) is not None:
            accepted += 1
    assert 0 < accepted < ITERATIONS  # the mutations produce both valid and invalid input


def random_json_value(rng: random.Random, depth: int = 0) -> Any:
    roll = rng.random()
    if depth > 4 or roll < 0.4:
        return rng.choice(
            [
                None,
                True,
                False,
                rng.randrange(-(10**20), 10**20),
                rng.uniform(-1e12, 1e12),
                math.nan,
                math.inf,
                random_text(rng, 8),
                rng.choice(LEVELS).lower(),
                10**70,
            ]
        )
    if roll < 0.7:
        return [random_json_value(rng, depth + 1) for _ in range(rng.randrange(4))]
    keys = ["timestamp", "level", "message", "logger", "session", "entries", "format", "version", random_text(rng, 4)]
    return {rng.choice(keys): random_json_value(rng, depth + 1) for _ in range(rng.randrange(6))}


def random_document(rng: random.Random) -> Any:
    roll = rng.random()
    if roll < 0.3:
        return random_json_value(rng)
    entries = []
    for _ in range(rng.randrange(4)):
        entry = {"timestamp": rng.uniform(-1e3, 1e10), "level": rng.choice(LEVELS), "message": random_text(rng, 10)}
        for key in rng.sample(["timestamp", "level", "message", "logger", "session", "extra"], rng.randrange(3)):
            entry[key] = random_json_value(rng, 2)
        entries.append(entry)
    if roll < 0.5:
        return entries
    document: dict[str, Any] = {"format": "log-timeline", "version": 1, "entries": entries}
    for key in rng.sample(["format", "version", "entries", "note"], rng.randrange(3)):
        document[key] = random_json_value(rng, 1)
    return document


def test_structured_json_documents():
    rng = random.Random(SEED)
    accepted = 0
    for iteration in range(ITERATIONS):
        document = random_document(rng)
        text = json.dumps(document)
        if expect_entries_or_parse_error(from_json, text, iteration) is not None:
            accepted += 1
        if isinstance(document, dict):
            expect_entries_or_parse_error(from_jsonl, json.dumps(document) + "\n" + text, iteration)
    assert accepted > 0


CSV_PIECES = ['"', '""', ",", "\r", "\n", "\r\n", "a", "1.5", "info", "timestamp", "level", "message", "'=", "\xe9", " ", "\x00"]


def test_random_csv_token_streams():
    rng = random.Random(SEED)
    header = "timestamp,level,logger,message,session\r\n"
    for iteration in range(ITERATIONS):
        body = "".join(rng.choice(CSV_PIECES) for _ in range(rng.randrange(40)))
        raw = (header + body).encode("utf-8")
        if rng.random() < 0.1:
            raw = raw.replace(b"a", b"\xff", 1)
        expect_entries_or_parse_error(from_csv, raw, iteration)
        try:
            records = parse_csv_records(raw)
        except ParseError:
            continue
        assert all(isinstance(line, int) and isinstance(fields, list) for line, fields in records)
        assert all(isinstance(field, str) for _, fields in records for field in fields)


def test_random_bytes_in_every_reader():
    rng = random.Random(SEED)
    readers = [from_json, from_jsonl, from_csv, load_entries]
    for iteration in range(ITERATIONS):
        data = rng.randbytes(rng.randrange(65))
        for reader in readers:
            expect_entries_or_parse_error(reader, data, iteration)
        try:
            assert detect_format(data, rng.choice([None, "x.log", "x.json", "x.csv", "x.ndjson"])) in FORMATS
        except ParseError:
            pass


def test_decode_utf8_agrees_with_the_codec():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        data = bytes(rng.choice([rng.randrange(0x80), rng.randrange(0x80, 0x100)]) for _ in range(rng.randrange(12)))
        if rng.random() < 0.2:
            data = b"\xef\xbb\xbf" + data
        body = data[3:] if data.startswith(b"\xef\xbb\xbf") else data
        try:
            expected: str | None = body.decode("utf-8")
        except UnicodeDecodeError:
            expected = None
        if body.startswith((b"\xff\xfe", b"\xfe\xff")) or data.startswith((b"\x00\x00\xfe\xff",)):
            expected = None
        try:
            assert decode_utf8(data, max_bytes=64) == expected
        except ParseError:
            assert expected is None, data


def test_byte_reader_against_a_model():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        data = rng.randbytes(rng.randrange(20))
        reader, position = ByteReader(data), 0
        for _ in range(8):
            count = rng.randrange(-1, 25)
            operation = rng.choice(["read", "peek", "skip", "line"])
            if count < 0 and operation != "line":
                with pytest.raises(ValueError):
                    getattr(reader, operation)(count)
                continue
            if operation == "peek":
                assert reader.peek(count) == data[position : position + count]
            elif operation == "line":
                end = data.find(b"\n", position)
                try:
                    line = reader.read_line(max_length=max(count, 0))
                except ParseError:
                    assert reader.pos == position
                    continue
                if position >= len(data):
                    assert line is None
                    continue
                stop = len(data) if end < 0 else end
                expected = data[position:stop]
                assert line == (expected[:-1] if expected.endswith(b"\r") else expected)
                position = len(data) if end < 0 else end + 1
            elif count > len(data) - position:
                with pytest.raises(ParseError):
                    getattr(reader, operation)(count)
            else:
                result = getattr(reader, operation)(count)
                if operation == "read":
                    assert result == data[position : position + count]
                position += count
            assert reader.pos == position and reader.remaining == len(data) - position


def test_open_reader_on_random_text():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        text = random_text(rng, 10)
        try:
            reader = open_reader(text, max_bytes=40)
        except ParseError:
            continue
        assert reader.size <= 40


def test_filter_specifications():
    rng = random.Random(SEED)
    alphabet = ["debug", "info", "warn", "warning", "error", "alert", "+", ",", " ", ";", "x", "*", "all", "none", "Log"]
    for _ in range(ITERATIONS):
        spec = "".join(rng.choice(alphabet) for _ in range(rng.randrange(6)))
        try:
            levels = parse_levels(spec)
        except FilterError:
            levels = "error"
        assert levels in (None, "error") or levels <= set(LEVELS)
        try:
            sessions = parse_sessions(random_text(rng, 12))
        except FilterError:
            continue
        assert sessions is None or all(isinstance(session, str) and session for session in sessions)


@pytest.mark.filterwarnings("ignore:Possible nested set:FutureWarning")
def test_message_regexes_compile_or_raise_filter_errors():
    rng = random.Random(SEED)
    pieces = ["(", ")", "[", "]", "{", "}", "*", "+", "?", "\\", "|", "^", "$", ".", "a", "1", ",", "?P<n>", "?<=", "{2,1}", "{99999999999}"]
    entry = LogEntry(0, "info", "logger", "message text 123", "0")
    for _ in range(ITERATIONS):
        regex = "".join(rng.choice(pieces) for _ in range(rng.randrange(12)))
        pattern = "".join(rng.choice(["*", "?", "a", "L", "o"]) for _ in range(rng.randrange(8)))
        try:
            flt = LogFilter(rng.choice([None, "warning+", {"info"}]), pattern, regex, ignore_case=rng.random() < 0.5)
        except FilterError:
            continue
        assert isinstance(flt.matches(entry), bool)
        assert isinstance(flt.describe(), str)


def test_glob_match_agrees_with_fnmatch():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        pattern = "".join(rng.choice("ab*?") for _ in range(rng.randrange(10)))
        text = "".join(rng.choice("ab") for _ in range(rng.randrange(12)))
        assert glob_match(pattern, text) == fnmatch.fnmatchcase(text, pattern), (pattern, text)


def test_exports_round_trip():
    rng = random.Random(SEED)
    for iteration in range(ITERATIONS):
        entries = random_entries(rng, 4)
        assert from_json(to_json(entries)) == entries, iteration
        assert from_jsonl(to_jsonl(entries)) == entries, iteration
        protect = rng.random() < 0.5
        assert from_csv(to_csv(entries, protect_formulas=protect), protect_formulas=protect) == entries, iteration
        for writer in (to_json, to_jsonl, to_csv):
            assert load_entries(writer(entries).encode("utf-8")).entries == entries, iteration


def test_ring_buffer_against_a_list_model():
    rng = random.Random(SEED)
    buffer, model, capacity = RingBuffer(5), [], 5
    for iteration in range(ITERATIONS):
        operation = rng.random()
        if operation < 0.7:
            entry = LogEntry(float(iteration), "info")
            buffer.append(entry)
            model = (model + [entry])[-capacity:]
        elif operation < 0.8:
            batch = [LogEntry(float(iteration) + n / 10, "info") for n in range(rng.randrange(4))]
            buffer.extend(batch)
            model = (model + batch)[-capacity:]
        elif operation < 0.95:
            capacity = rng.randrange(1, 9)
            buffer.resize(capacity)
            model = model[-capacity:]
        else:
            buffer.clear()
            model = []
        assert buffer.entries() == model and len(buffer) == len(model), iteration


def test_formatting_valid_entries_never_fails_and_never_emits_controls():
    rng = random.Random(SEED)
    forbidden = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
    for iteration in range(ITERATIONS):
        entry = random_entry(rng)
        offset = rng.randrange(-MAX_UTC_OFFSET // 60, MAX_UTC_OFFSET // 60 + 1) * 60
        relative = rng.choice([None, entry.timestamp, rng.uniform(MIN_TIMESTAMP, MAX_TIMESTAMP)])
        text = format_entry(entry, relative, utc_offset=offset)
        assert forbidden.search(text) is None, (iteration, text)
        assert text.count("\n") <= entry.message.count("\n") + entry.message.count("\r")
        stamp = format_timestamp(entry.timestamp, utc_offset=offset)
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}(Z|[+-]\d\d:\d\d)", stamp), stamp


def random_setting_value(rng: random.Random) -> Any:
    return rng.choice(
        [
            None,
            True,
            False,
            rng.randrange(-(10**12), 10**12),
            rng.uniform(-1e9, 1e9),
            math.nan,
            math.inf,
            10**40,
            float(rng.randrange(10**6)),
            random_text(rng, 8),
            rng.choice(["info", "WARNING", "utc", "relative", "jsonl", "text", "local", "  Debug "]),
            ["list"],
        ]
    )


def test_config_values_are_always_corrected_into_range():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        values = {spec.key: random_setting_value(rng) for spec in rng.sample(SETTINGS, rng.randrange(len(SETTINGS) + 1))}
        config = Config.from_values(values)
        for spec in SETTINGS:
            value = getattr(config, spec.attribute)
            if spec.kind == "boolean":
                assert isinstance(value, bool)
            elif spec.kind == "number":
                assert type(value) is int and spec.minimum <= value <= spec.maximum  # type: ignore[operator]
            else:
                assert isinstance(value, str) and "\x00" not in value
                if spec.choices is not None:
                    assert value.lower() in spec.choices
        assert len(config.problems) <= len(values)


def test_sink_rotation_invariants(tmp_path):
    rng = random.Random(SEED)
    path = tmp_path / "fuzz.log"
    sink = FileSink(path, 2048, 3, line_format=rng.choice(["text", "jsonl"]))
    for iteration in range(2000):
        entry = LogEntry(1e9 + iteration, rng.choice(LEVELS), "fuzz", rng.choice(TRICKY) * rng.randrange(0, 700), "0")
        record = sink.render(entry)
        sink.write(entry)
        size = os.path.getsize(path)
        assert size <= 2048 or size == len(record), iteration
        backups = [name for name in os.listdir(tmp_path) if name.startswith("fuzz.log.")]
        assert sorted(backups) == [f"fuzz.log.{index}" for index in range(1, min(sink.rotations, 3) + 1)]
    sink.close()
    assert sink.written == 2000


# ------------------------------------------------------- newer readers


def _read_result(parser: Callable[..., Any], data: Any, iteration: int, **options: Any) -> list[LogEntry] | None:
    return expect_entries_or_parse_error(lambda value: parser(value, **options).entries, data, iteration)


@pytest.mark.parametrize(
    "parser, writer",
    [(read_text, to_text), (read_jsonl, to_jsonl), (read_csv, to_csv)],
    ids=["text", "jsonl", "csv"],
)
def test_mutated_exports_in_every_mode(parser, writer):
    rng = random.Random(SEED)
    seeds = corpus(rng, writer)
    accepted = 0
    for iteration in range(ITERATIONS):
        data = mutate(rng, rng.choice(seeds))
        strict = _read_result(parser, data, iteration)
        tolerant = _read_result(parser, data, iteration, allow_incomplete_tail=True)
        lenient = _read_result(parser, data, iteration, lenient=True, allow_incomplete_tail=True)
        if strict is not None:
            accepted += 1
            assert tolerant == strict, iteration  # tolerance only matters for input strict mode refuses
        if tolerant is not None and lenient is not None:
            assert len(lenient) >= len(tolerant) or parser is read_text, iteration
    assert 0 < accepted < ITERATIONS


def test_text_exports_of_random_entries_always_read_back():
    rng = random.Random(SEED)
    for iteration in range(ITERATIONS):
        entries = random_entries(rng, 4)
        text = to_text(entries, utc_offset=rng.randrange(-1439, 1440) * 60, precision=rng.choice([3, 6]), show_thread=rng.random() < 0.5)
        back = _read_result(read_text, text, iteration)
        assert back is not None and len(back) == len(entries), iteration
        assert [(entry.logger, entry.session) for entry in back] == [(entry.logger, entry.session) for entry in entries], iteration


def test_escaping_is_reversible_on_random_text():
    rng = random.Random(SEED)
    for _ in range(ITERATIONS):
        text = random_text(rng, 30) + rng.choice(["", "\\", "\\x41", "\\u200b", "\\U000e0041", "\u200b"])
        extra = rng.choice(["", "]", " ", "|"])
        assert unescape_text(escape_text(text, extra)) == text


def _stream(data: bytes, chunk: int) -> list[LogEntry]:
    collector = importers_module._Collector(max_entries=50, max_chars=10**6, lenient=False, progress=None)
    importers_module._stream_json(LineSource(io.BytesIO(data), max_bytes=10**6, chunk_size=chunk), collector)
    return collector.entries


def test_streamed_json_agrees_with_the_document_parser():
    rng = random.Random(SEED)
    seeds = corpus(rng, to_json) + [json.dumps(random_document(rng)).encode() for _ in range(16)]
    agreed = 0
    for iteration in range(ITERATIONS):
        data = mutate(rng, rng.choice(seeds)) if rng.random() < 0.8 else json.dumps(random_document(rng)).encode()
        try:
            whole: list[LogEntry] | None = from_json(data, max_entries=50)
        except ParseError:
            whole = None
        try:
            streamed: list[LogEntry] | None = _stream(data, rng.randrange(1, 64))
        except ParseError:
            streamed = None
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"iteration {iteration}: the streamed parser raised {exc!r} for {data!r:.300}")
        assert streamed == whole, (iteration, data[:300])
        agreed += whole is not None
    assert agreed > 0


# ------------------------------------------------------- quoted CSV fields against a reference

QUOTE_PIECES = [b'"', b'""', b",", b"a", b"\r", b"\n", b"\r\n", "\xe9".encode("utf-8"), b"\xff"]


def reference_csv_fields(record: bytes, max_field_bytes: int, max_fields: int = 64) -> tuple[list[str], int, int] | None:
    """RFC 4180 fields of the record at the start of ``record``, read byte by byte.

    Returns ``(fields, bytes used, line after the record)`` like the reader's
    ``_csv_fields`` (starting on line 1), or ``None`` when the record must be refused.
    """
    pos, line, size = 0, 1, len(record)
    fields: list[str] = []
    while True:
        if len(fields) >= max_fields:
            return None
        raw = bytearray()
        if pos < size and record[pos] == 0x22:
            pos += 1
            while True:
                if pos >= size:
                    return None  # no closing quote
                byte = record[pos]
                if byte == 0x22:
                    if pos + 1 < size and record[pos + 1] == 0x22:
                        raw.append(0x22)
                        pos += 2
                        continue
                    pos += 1
                    break
                if byte == 0x0D or (byte == 0x0A and record[pos - 1] != 0x0D):
                    line += 1  # a line break inside the field (CRLF counts once)
                raw.append(byte)
                pos += 1
            if pos < size and record[pos] not in b",\r\n":
                return None  # text after the closing quote
        else:
            while pos < size and record[pos] not in b'",\r\n':
                raw.append(record[pos])
                pos += 1
            if pos < size and record[pos] == 0x22:
                return None  # a quote inside an unquoted field
        if len(raw) > max_field_bytes:
            return None
        try:
            fields.append(raw.decode("utf-8"))
        except UnicodeDecodeError:
            return None
        if pos < size and record[pos] == 0x2C:
            pos += 1
            continue
        if record[pos : pos + 2] == b"\r\n":
            pos += 2
            line += 1
        elif pos < size:
            pos += 1
            line += 1
        return fields, pos, line


def test_quoted_csv_fields_agree_with_a_byte_by_byte_reference():
    rng = random.Random(SEED)
    accepted = refused = 0
    for iteration in range(2 * ITERATIONS):
        record = b"".join(rng.choice(QUOTE_PIECES) for _ in range(rng.randrange(40)))
        if rng.random() < 0.5:
            record = b'"' + record
        limit = rng.randrange(13)
        expected = reference_csv_fields(record, limit)
        try:
            found: tuple[list[str], int, int] | None = importers_module._csv_fields(
                record, base=0, line=1, max_fields=64, max_field_bytes=limit
            )
        except ParseError:
            found = None
        except Exception as exc:  # noqa: BLE001 - exactly what this test is looking for
            pytest.fail(f"iteration {iteration}: _csv_fields raised {exc!r} for {record!r} (limit {limit})")
        assert found == expected, (iteration, record, limit)
        accepted += found is not None
        refused += found is None
    assert accepted > ITERATIONS // 10 and refused > ITERATIONS // 10


# ------------------------------------------------------- JSON container count against a reference

JSON_SCAN_PIECES = ['"', "\\", "[", "{", "]", "}", "a", ",", "\n"]


def brackets_outside_strings(text: str) -> int:
    """Opening brackets outside JSON string literals, character by character."""
    count, inside, index = 0, False, 0
    while index < len(text):
        char = text[index]
        if inside:
            if char == "\\":
                index += 1  # skip the escaped character, if there is one
            elif char == '"':
                inside = False
        elif char == '"':
            inside = True
        elif char in "[{":
            count += 1
        index += 1
    return count


def reference_containers(text: str, limit: int) -> int:
    rough = text.count("[") + text.count("{")
    return rough if rough <= limit else min(brackets_outside_strings(text), limit + 1)


def test_container_count_agrees_with_a_character_by_character_reference():
    rng = random.Random(SEED)
    for iteration in range(2 * ITERATIONS):
        text = "".join(rng.choice(JSON_SCAN_PIECES) for _ in range(rng.randrange(60)))
        limit = rng.randrange(41)
        assert importers_module._count_containers(text, limit) == reference_containers(text, limit), (iteration, text, limit)
    # Runs of escapes around the number one match of the scan takes, with every kind of end:
    # closed, unclosed, an escaped closing quote, and a lone backslash at the very end.
    for pairs in (1023, 1024, 1025, 2047, 2048, 2049, 5000):
        for escape in ("\\\\", '\\"', "\\["):
            for parity in (0, 1):
                for tail in ("", '"', '"[[{', "[[{", "a\\", '"a\\'):
                    text = '[{"' + escape * pairs + "\\" * parity + tail
                    outside = brackets_outside_strings(text)
                    rough = text.count("[") + text.count("{")
                    for limit in (0, 1, 2, 3, 4, 5, 6):
                        expected = rough if rough <= limit else min(outside, limit + 1)
                        assert importers_module._count_containers(text, limit) == expected, (pairs, escape, parity, tail, limit)
