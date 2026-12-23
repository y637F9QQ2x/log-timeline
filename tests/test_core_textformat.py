"""Text timelines: reversible escaping, the record grammar and reading text back."""

from __future__ import annotations

import random
import tracemalloc

import pytest
from timeline_helpers import TRICKY, random_entries

from log_timeline.core.errors import LimitError, ParseError
from log_timeline.core.exporters import TextStyle, iter_text, text_header, to_text
from log_timeline.core.formatter import RECORD_START, escape_text, format_absolute, format_entry, unescape_text
from log_timeline.core.importers import from_text, load_entries, read_text
from log_timeline.core.models import MAX_MESSAGE_CHARS, MAX_TIMESTAMP, MIN_TIMESTAMP, LogEntry
from log_timeline.core.textformat import TextRecordBuilder, parse_iso_time, parse_record_start

BS = "\\"


def normalised(text: str) -> str:
    """What text keeps of a message: line breaks become LF, trailing ones are dropped."""
    return "\n".join(text.rstrip("\r\n").replace("\r\n", "\n").replace("\r", "\n").split("\n"))


# ------------------------------------------------------------- escaping


@pytest.mark.parametrize(
    "text, escaped",
    [
        ("C:" + BS + "work" + BS + "x", "C:" + BS + "work" + BS + "x"),  # ordinary backslashes stay readable
        (BS + "x41", BS * 2 + "x41"),  # text that looks like an escape is protected
        (BS + "u0041", BS * 2 + "u0041"),
        (BS + "U00000041", BS * 2 + "U00000041"),
        (BS + "U0000004", BS + "U0000004"),  # too short to be an escape
        (BS * 2, BS * 3),
        ("end" + BS, "end" + BS),
        ("a" + BS + "\x1b", "a" + BS * 2 + BS + "x1b"),
        ("zero\u200bwidth", "zero" + BS + "u200bwidth"),
        ("soft\xadhyphen", "soft" + BS + "xadhyphen"),
        ("word\u2060joiner\u2064", "word" + BS + "u2060joiner" + BS + "u2064"),
        ("tag\U000e0041\U000e007f", "tag" + BS + "U000e0041" + BS + "U000e007f"),
        ("mongolian\u180e", "mongolian" + BS + "u180e"),
        ("anchor\ufff9\ufffb", "anchor" + BS + "ufff9" + BS + "ufffb"),
        ("filler\u3164\u115f", "filler" + BS + "u3164" + BS + "u115f"),
        ("zwj\u200c\u200d", "zwj" + BS + "u200c" + BS + "u200d"),
        ("tab\tstays", "tab\tstays"),
    ],
)
def test_escape_text_is_reversible_and_hides_nothing(text, escaped):
    assert escape_text(text) == escaped
    assert unescape_text(escaped) == text


@pytest.mark.parametrize(
    "first, last",
    [
        (0x034F, 0x034F),  # combining grapheme joiner
        (0x17B4, 0x17B5),  # Khmer inherent vowels
        (0x180B, 0x180F),  # Mongolian free variation selectors (and the vowel separator)
        (0xFE00, 0xFE0F),  # variation selectors
        (0xFFF0, 0xFFF8),  # unassigned default-ignorable code points
        (0xE0100, 0xE01EF),  # variation selectors supplement
        (0xE0080, 0xE00FF),  # unassigned, between the tags and the selectors
        (0xE01F0, 0xE0FFF),  # unassigned, rest of the default-ignorable block
        (0xE0200, 0xE0200),
    ],
)
def test_default_ignorable_characters_are_escaped(first, last):
    for code in (first, (first + last) // 2, last):
        char = chr(code)
        text = "a" + char + "b"
        escaped = escape_text(text)
        assert char not in escaped and escaped.isascii(), hex(code)
        expected = f"{BS}u{code:04x}" if code <= 0xFFFF else f"{BS}U{code:08x}"
        assert escaped == "a" + expected + "b"
        assert unescape_text(escaped) == text


def test_variation_selector_smuggling_is_visible():
    hidden = "".join(chr(0xE0100 + ord(char)) for char in "secret")
    escaped = escape_text("ok" + hidden)
    assert escaped.isascii() and escaped.count(BS + "U000e01") == len("secret")
    assert unescape_text(escaped) == "ok" + hidden
    assert escape_text("\u2764\ufe0f") == "\u2764" + BS + "ufe0f"  # the emoji itself stays


def test_every_control_and_format_character_is_escaped():
    import unicodedata

    for code in range(0x110000):
        char = chr(code)
        if char == "\t" or unicodedata.category(char) not in ("Cc", "Cf", "Zl", "Zp"):
            continue
        assert escape_text(char) != char, hex(code)
        assert unescape_text(escape_text(char)) == char, hex(code)


def test_extra_characters_are_escaped_and_restored():
    assert escape_text("a]b c", "] ") == "a" + BS + "x5db" + BS + "x20c"
    assert escape_text(BS + "]", "]") == BS * 2 + BS + "x5d"  # the backslash before an escape is doubled
    assert unescape_text(escape_text(BS + "] " + BS, "] ")) == BS + "] " + BS
    with pytest.raises(TypeError):
        escape_text("x", 1)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        unescape_text(b"x")  # type: ignore[arg-type]


def test_unescape_leaves_impossible_code_points_alone():
    assert unescape_text(BS + "U00110000") == BS + "U00110000"
    assert unescape_text("plain") == "plain"


def test_escaping_round_trips_random_text():
    rng = random.Random(42)
    alphabet = TRICKY + [BS, "x", "u", "U", "4", "1", "0", "f", "\u200b", "\U000e0041", "]", " ", "|", "-"]
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randrange(12)))
        extra = rng.choice(["", "]", " ", "] "])
        assert unescape_text(escape_text(text, extra)) == text.replace("\ud800", "\ud800"), repr(text)


# --------------------------------------------------------- record layout


def test_records_are_unambiguous():
    entry = LogEntry(
        0,
        "info",
        "a]b",
        "first\n|pipe\n+0.250s INFO    #0 [a] fake\n2026-11-29T00:00:00.000Z INFO #0 [x] fake\n\nlast",
        "-",
        thread=12,
        stack_trace="Traceback\n  File x\n\nValueError",
    )
    text = format_entry(entry, show_thread=True)
    lines = text.split("\n")
    assert lines[0] == "1970-01-01T00:00:00.000Z INFO    #" + BS + "x2d T12 [a" + BS + "x5db] first"
    assert lines[1] == "    " + BS + "x7cpipe"
    assert lines[2].startswith("    " + BS + "x2b0.250s")
    assert lines[3].startswith("    " + BS + "x32026-")
    assert lines[4] == "" and lines[5] == "    last"
    assert lines[6:] == ["    | Traceback", "    |   File x", "    |", "    | ValueError"]
    assert all(RECORD_START.match(line) is None for line in lines[1:])
    (back,) = from_text(text + "\n")
    assert (back.logger, back.session, back.thread, back.stack_trace) == ("a]b", "-", 12, entry.stack_trace)
    assert back.message == entry.message


def test_relative_records_with_padding_stay_apart_from_continuations():
    entry = LogEntry(1.0, "info", message="x\n  +0.250s INFO    #0 [a] looks like a record")
    text = format_entry(entry, 0.0)
    assert text.split("\n")[1] == "    " + BS + "x20 +0.250s INFO    #0 [a] looks like a record"
    (back,) = read_text("# Time origin: 1970-01-01T00:00:00Z\n" + text).entries
    assert back == LogEntry(1.0, "info", message=entry.message)


def test_traces_can_be_hidden():
    entry = LogEntry(0, "error", message="boom", stack_trace="Trace")
    assert "|" not in format_entry(entry, show_trace=False)
    assert format_entry(entry).endswith("\n    | Trace")


# ---------------------------------------------------------- reading text


def test_text_round_trips_random_entries():
    rng = random.Random(42)
    for _ in range(400):
        entries = random_entries(rng, 5)
        entries = [
            LogEntry(e.timestamp, e.level, e.logger, e.message, e.session, thread=rng.choice([None, 1, 2**64 - 1]), stack_trace=rng.choice(["", "T\r\nx"]))
            for e in entries
        ]
        for precision in (3, 6):
            text = to_text(entries, utc_offset=rng.choice([0, 3600, -19_800]), precision=precision, show_thread=True)
            back = from_text(text)
            assert len(back) == len(entries)
            for original, read in zip(entries, back):
                assert (read.level, read.logger, read.session, read.thread) == (
                    original.level,
                    original.logger,
                    original.session,
                    original.thread,
                )
                assert read.message == normalised(original.message)
                assert read.stack_trace == normalised(original.stack_trace)
                assert abs(read.timestamp - original.timestamp) < 10 ** -precision + 1e-6
                assert format_entry(read, precision=precision) == format_entry(
                    LogEntry(original.timestamp, original.level, original.logger, read.message, original.session, stack_trace=read.stack_trace),
                    precision=precision,
                )


def test_headers_and_relative_times():
    entries = [LogEntry(100.25, "info", "a", "one"), LogEntry(101.5, "warn", "b", "two")]
    header = ["Log Timeline export of x", "Time origin: 1970-01-01T00:01:40.000000Z (relative times count from here)"]
    text = to_text(entries, 100.0, header=header)
    assert text.startswith("# Log Timeline export of x\n# Time origin: ")
    result = read_text(text)
    assert result.origin == 100.0 and result.format == "text"
    assert [entry.timestamp for entry in result.entries] == [100.25, 101.5]
    assert load_entries(text.encode()).format == "text"
    with pytest.raises(ParseError, match="needs a '# Time origin: <time>' header line"):
        from_text(to_text(entries, 100.0))


def test_blank_lines_between_records_are_ignored():
    text = "\n# comment\n\n1970-01-01T00:00:00.000Z INFO    #0 [a] x\n\n\n1970-01-01T00:00:01.000Z INFO    #0 [a] y\n"
    assert [entry.message for entry in from_text(text)] == ["x", "y"]
    text = "1970-01-01T00:00:00.000Z INFO    #0 [a] x\n\n    after a blank\n"
    assert from_text(text)[0].message == "x\n\nafter a blank"


@pytest.mark.parametrize(
    "text, message, line",
    [
        ("garbage\n", "not a timeline record", 1),
        ("1970-01-01T00:00:00.000Z INFO    #0 [a] x\nnot indented\n", "neither a record start nor indented", 2),
        ("1970-01-01T00:00:00.000Z INFO    #0 [a] x\n    | trace\n    message after trace\n", "follows the stack trace", 3),
        ("1970-02-30T00:00:00.000Z INFO    #0 [a] x\n", "invalid time", 1),
        ("1970-01-01T25:00:00.000Z INFO    #0 [a] x\n", "invalid time", 1),
        ("1970-01-01T00:00:00.000+24:00 INFO    #0 [a] x\n", "invalid UTC offset", 1),
        ("1970-01-01T00:00:00.000Z INFO    #0 T99999999999999999999 [a] x\n", "thread", 1),
        (b"1970-01-01T00:00:00.000Z INFO    #0 [a] \xff\n", "invalid UTF-8", 1),
    ],
)
def test_text_errors_name_the_line(text, message, line):
    with pytest.raises(ParseError, match=message) as caught:
        from_text(text)
    assert caught.value.line == line


def test_lenient_text_reading_skips_and_counts():
    text = (
        "1970-01-01T00:00:00.000Z INFO    #0 [a] good\n"
        "stray line\n"
        "1970-02-30T00:00:00.000Z INFO    #0 [a] bad date\n"
        "    its continuation\n"
        "1970-01-01T00:00:01.000Z INFO    #0 [a] good again\n"
        "    | trace\n"
        "    late message line\n"
        "1970-01-01T00:00:02.000Z INFO    #0 [a] last\n"
    )
    result = read_text(text, lenient=True)
    assert [entry.message for entry in result.entries] == ["good", "good again", "last"]
    assert result.skipped == 3 and "line 2" in (result.first_problem or "")


def test_lenient_text_skips_long_lines():
    text = "1970-01-01T00:00:00.000Z INFO    #0 [a] " + "x" * 100 + "\n1970-01-01T00:00:01.000Z INFO    #0 [a] ok\n"
    with pytest.raises(ParseError, match="longer than 50 bytes"):
        read_text(text, max_line_bytes=50)
    result = read_text(text, max_line_bytes=50, lenient=True)
    assert [entry.message for entry in result.entries] == ["ok"] and result.skipped == 1


def test_lenient_text_skips_a_record_whose_own_line_cannot_be_read_whole():
    # A record that lost one of its lines is skipped (and counted), never kept with a shortened message.
    good = "1970-01-01T00:00:00.000Z INFO    #0 [a] a\n    one\n"
    ok = "1970-01-01T00:00:01.000Z INFO    #0 [a] ok\n"
    long = good + "    " + "x" * 100 + "\n    three\n" + ok
    result = read_text(long, max_line_bytes=50, lenient=True)
    assert [entry.message for entry in result.entries] == ["ok"] and result.skipped == 1
    invalid = good.encode() + b"    \xff\n    three\n" + ok.encode()
    result = read_text(invalid, lenient=True)
    assert [entry.message for entry in result.entries] == ["ok"] and result.skipped == 1
    assert "invalid UTF-8" in (result.first_problem or "")
    # A bad line that starts a new record leaves the complete record before it as it is.
    bad_start = good.encode() + b"1970-01-01T00:00:01.000Z INFO    #0 [a] \xff\n    cont\n" + ok.encode()
    result = read_text(bad_start, lenient=True)
    assert [entry.message for entry in result.entries] == ["a\none", "ok"] and result.skipped == 1
    with pytest.raises(ParseError, match="invalid UTF-8"):
        read_text(invalid)


def test_an_incomplete_last_text_line_can_be_ignored():
    good = "1970-01-01T00:00:00.000Z INFO    #0 [a] x\n"
    for torn in ("1970-01-01T00:0", "1970-02-30T00:00:00.000Z INFO    #0 [a] y", "\xff"):
        data = good.encode() + torn.encode("utf-8", "surrogateescape") if torn != "\xff" else good.encode() + b"\xff"
        with pytest.raises(ParseError):
            read_text(data)
        result = read_text(data, allow_incomplete_tail=True)
        assert [entry.message for entry in result.entries] == ["x"] and result.incomplete_tail
    stray = good + "    | trace\n    message after trace"
    assert read_text(stray, allow_incomplete_tail=True).incomplete_tail
    assert read_text("stray", allow_incomplete_tail=True).incomplete_tail


def test_text_limits():
    text = "".join(f"1970-01-01T00:00:0{index}.000Z INFO    #0 [a] m\n" for index in range(3))
    assert len(read_text(text, max_entries=3).entries) == 3
    with pytest.raises(LimitError, match="more than 2 entries"):
        read_text(text, max_entries=2)
    with pytest.raises(LimitError, match="characters of text"):
        read_text(text, max_chars=2)


def test_parse_iso_time():
    assert parse_iso_time("1970-01-01T00:00:01.5Z") == 1.5
    assert parse_iso_time("1970-01-01T01:00:00+01:00") == 0.0
    assert parse_iso_time("1969-12-31T23:00:00-01:00") == 0.0
    assert parse_iso_time(format_absolute(1_234_567_890.123, 3600)) == pytest.approx(1_234_567_890.123)
    assert parse_iso_time(format_absolute(MAX_TIMESTAMP)) == MAX_TIMESTAMP
    assert parse_iso_time(format_absolute(MIN_TIMESTAMP)) == MIN_TIMESTAMP
    for bad in ("yesterday", "1970-01-01", "0001-01-01T00:00:00Z", "1970-01-01T00:60:00Z", "1970-13-01T00:00:00Z"):
        with pytest.raises(ParseError):
            parse_iso_time(bad)


def test_parse_record_start():
    fields, first = parse_record_start("1970-01-01T00:00:00.000Z WARNING #3 T7 [x" + BS + "x5d] hi", None)  # type: ignore[misc]
    assert fields == {"timestamp": 0.0, "level": "WARNING", "session": "3", "logger": "x]", "thread": 7} and first == "hi"
    assert parse_record_start("not a record", None) is None
    assert parse_record_start("  1970-01-01T00:00:00.000Z INFO    #0 [x]", None) is None  # absolute times are never padded


def test_record_builder_reports_invalid_fields():
    builder = TextRecordBuilder({"timestamp": 0.0, "level": "INFO", "logger": "", "session": "", "thread": 2**64}, "x", 4)
    with pytest.raises(ParseError, match="thread") as caught:
        builder.build()
    assert caught.value.line == 4


def test_text_header_and_iter_text():
    assert text_header(["a  b", "c"]) == "# a b\n# c\n"
    with pytest.raises(TypeError):
        text_header([1])  # type: ignore[list-item]
    entries = [LogEntry(0, "info", message=str(index)) for index in range(2500)]
    seen = []
    chunks = list(iter_text(entries, TextStyle(), header=["h"], progress=lambda done, total: seen.append((done, total))))
    assert chunks[0] == "# h\n" and len(chunks) == 2501
    assert seen == [(0, 2500), (1000, 2500), (2000, 2500), (2500, 2500)]


def test_lenient_reading_skips_records_whose_fields_are_invalid():
    text = "1970-01-01T00:00:00.000Z INFO    #0 T99999999999999999999 [a] x\n1970-01-01T00:00:01.000Z INFO    #0 [a] ok\n"
    result = read_text(text, lenient=True)
    assert [entry.message for entry in result.entries] == ["ok"] and result.skipped == 1
    assert "thread" in (result.first_problem or "")


# ------------------------------------------------------ bounded record builder

FIELDS = {"timestamp": 0.0, "level": "INFO", "logger": "a", "session": "0", "thread": None}


def test_the_builder_counts_blank_lines_without_storing_them():
    builder = TextRecordBuilder(dict(FIELDS), "m", 1)
    builder._blank = 2**40  # as if 2**40 blank lines had been read: never expanded into a list
    builder.add("    x")
    assert len(builder._message) <= MAX_MESSAGE_CHARS + 2
    message = builder.build().message
    assert len(message) <= MAX_MESSAGE_CHARS
    assert message.endswith(f" [truncated: {2**40 + 3 - 65472} more characters]")


@pytest.mark.parametrize("trace", [False, True], ids=["message", "trace"])
def test_the_builder_keeps_only_what_an_entry_can_hold_and_builds_the_same_entry(trace):
    lines = [f"{index:03d}" + "y" * 996 + BS + "u200b" for index in range(300)]  # 1,000 characters once unescaped
    unescaped = [unescape_text(line) for line in lines]
    assert all(len(line) == 1000 for line in unescaped)
    builder = TextRecordBuilder(dict(FIELDS), "first", 1)
    for line in lines:
        builder.add(("    | " if trace else "    ") + line)
    if trace:
        expected = LogEntry(0.0, "INFO", "a", "first", "0", stack_trace="\n".join(unescaped))
    else:
        expected = LogEntry(0.0, "INFO", "a", "\n".join(["first"] + unescaped), "0")
    assert builder.build() == expected
    kept = builder._trace if trace else builder._message
    assert len("\n".join(kept)) <= MAX_MESSAGE_CHARS + 1001


def test_the_builder_keeps_blank_lines_inside_a_message_exactly():
    for blanks in (1, 3):
        builder = TextRecordBuilder(dict(FIELDS), "a" * (MAX_MESSAGE_CHARS - 2), 1)
        for _ in range(blanks):
            builder.add("")
        builder.add("    z")
        builder.add("")  # a trailing blank line is dropped
        message = "a" * (MAX_MESSAGE_CHARS - 2) + "\n" * (blanks + 1) + "z"
        assert builder.build() == LogEntry(0.0, "INFO", "a", message, "0")


def test_a_record_with_100000_continuation_lines_needs_little_memory():
    data = ("1970-01-01T00:00:00.000Z INFO    #0 [a] first\n" + ("    " + "w" * 100 + "\n") * 100_000).encode("utf-8")
    tracemalloc.start()
    try:
        (entry,) = read_text(data).entries
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    total = len("first") + 100_000 * 101
    assert entry.message.endswith(f" [truncated: {total - 65472} more characters]")
    assert peak < 4 * 1024 * 1024  # every line used to be kept: more than 20 MB


# ------------------------------------------------------ relative times


def test_a_relative_time_with_too_many_digits_is_a_parse_error():
    line = "+123456789012345s INFO #0 [x] m"
    assert RECORD_START.match(line) is not None  # it looks like a record start ...
    with pytest.raises(ParseError, match="invalid relative time"):
        parse_record_start(line, 0.0)  # ... but its time is invalid
    text = "# Time origin: 1970-01-01T00:00:00Z\n" + line + "\n1970-01-01T00:00:01.000Z INFO    #0 [a] ok\n"
    with pytest.raises(ParseError, match="line 2: invalid relative time"):
        read_text(text)
    result = read_text(text, lenient=True)
    assert [entry.message for entry in result.entries] == ["ok"] and result.skipped == 1
