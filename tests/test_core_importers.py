"""The strict readers: valid input, every rejection path and format detection."""

from __future__ import annotations

import json

import pytest

from log_timeline.core.errors import ParseError
from log_timeline.core.exporters import to_csv, to_json, to_jsonl
from log_timeline.core.importers import (
    MAX_JSON_DEPTH,
    MAX_NUMBER_CHARS,
    detect_format,
    from_csv,
    from_json,
    from_jsonl,
    load_entries,
    parse_csv_records,
)
from log_timeline.core.models import LogEntry
from log_timeline.files import read_file

ENTRY = {"timestamp": 1.5, "level": "info", "logger": "L", "message": "M", "session": "0"}


def doc(*entries: object, **extra: object) -> str:
    return json.dumps({"format": "log-timeline", "version": 1, "entries": list(entries), **extra})


# ---------------------------------------------------------------- JSON


def test_json_document():
    assert from_json(doc(ENTRY)) == [LogEntry(1.5, "INFO", "L", "M", "0")]


def test_json_accepts_a_bare_array_and_a_minimal_document():
    assert from_json(json.dumps([ENTRY])) == [LogEntry(1.5, "INFO", "L", "M", "0")]
    assert from_json('{"entries": []}') == []
    assert from_json("\ufeff[]") == [] and from_json(b"\xef\xbb\xbf[]") == []


def test_json_optional_fields_and_unknown_keys():
    entries = from_json(doc({"timestamp": 2, "level": "error", "message": "x", "extra": [1, {"a": None}]}, note="hi"))
    assert entries == [LogEntry(2.0, "ERROR", "", "x", "")]
    assert from_json(doc({**ENTRY, "session": 7}))[0].session == "7"


@pytest.mark.parametrize(
    "document, message",
    [
        ('{"format": "other", "entries": []}', "not a Log Timeline document"),
        ('{"format": 1, "entries": []}', "not a Log Timeline document"),
        ('{"version": 2, "entries": []}', "unsupported document version 2"),
        ('{"version": true, "entries": []}', "unsupported document version True"),
        ('{"version": 1.0, "entries": []}', "unsupported document version 1.0"),
        ('{"version": "1", "entries": []}', "unsupported document version '1'"),
        ('{"format": "log-timeline"}', "missing 'entries'"),
        ('{"entries": {}}', "'entries' must be an array, found an object"),
        ('"text"', "top-level value must be an object or an array, found a string"),
        ("3", "found a number"),
        ("null", "found null"),
        ("true", "found a boolean"),
    ],
)
def test_json_document_errors(document, message):
    with pytest.raises(ParseError, match=message):
        from_json(document)


@pytest.mark.parametrize(
    "entry, message",
    [
        ([1], "expected an object, found an array"),
        ("x", "expected an object, found a string"),
        ({"level": "info", "message": "m"}, "missing 'timestamp'"),
        ({"timestamp": "1", "level": "info", "message": "m"}, "'timestamp' must be a number, found a string"),
        ({"timestamp": True, "level": "info", "message": "m"}, "'timestamp' must be a number, found a boolean"),
        ({"timestamp": None, "level": "info", "message": "m"}, "found null"),
        ({"timestamp": 1, "message": "m"}, "missing 'level'"),
        ({"timestamp": 1, "level": "info"}, "missing 'message'"),
        ({"timestamp": 1, "level": 1, "message": "m"}, "'level' must be a string, found a number"),
        ({"timestamp": 1, "level": "info", "message": ["m"]}, "'message' must be a string, found an array"),
        ({"timestamp": 1, "level": "info", "message": "m", "logger": {}}, "'logger' must be a string"),
        ({"timestamp": 1, "level": "info", "message": "m", "session": False}, "'session' must be a string, found a boolean"),
        ({"timestamp": 1, "level": "info", "message": "m", "session": 1.5}, "'session' must be a string"),
        ({"timestamp": 1, "level": "loud", "message": "m"}, "unknown log level"),
        ({"timestamp": 1e300, "level": "info", "message": "m"}, "between"),
        ({"timestamp": 10**30, "level": "info", "message": "m"}, "between"),
    ],
)
def test_json_entry_errors(entry, message):
    with pytest.raises(ParseError, match=message) as caught:
        from_json(doc(ENTRY, entry))
    assert caught.value.reason.startswith("entry 2: ")


@pytest.mark.parametrize(
    "text, message",
    [
        ('[{"timestamp": NaN, "level": "info", "message": "m"}]', "NaN is not a valid JSON number"),
        ('[{"timestamp": Infinity, "level": "info", "message": "m"}]', "Infinity"),
        ('[{"timestamp": -Infinity, "level": "info", "message": "m"}]', "-Infinity"),
        ('[{"timestamp": 1e999, "level": "info", "message": "m"}]', "out of range"),
        ('[{"timestamp": 1' + "0" * MAX_NUMBER_CHARS + ', "level": "info", "message": "m"}]', "integer literal is longer"),
        ('[{"timestamp": 1.' + "0" * MAX_NUMBER_CHARS + ', "level": "info", "message": "m"}]', "number literal is longer"),
        ('[{"timestamp": 1, "timestamp": 2, "level": "info", "message": "m"}]', "duplicate key 'timestamp'"),
        ('{"entries": [], "entries": []}', "duplicate key 'entries'"),
    ],
)
def test_json_strictness(text, message):
    with pytest.raises(ParseError, match=message):
        from_json(text)


@pytest.mark.parametrize(
    "text",
    ["", "   ", "[", "[1,]", "{'a': 1}", '{"a" 1}', "[1] [2]", "[01]", '["\\x41"]', '["unterminated', "[1, 2", "\x00"],
)
def test_malformed_json_is_a_parse_error_with_a_location(text):
    with pytest.raises(ParseError, match="invalid JSON") as caught:
        from_json(text)
    assert caught.value.line is not None and caught.value.offset is not None


@pytest.mark.parametrize("depth", [MAX_JSON_DEPTH + 1, 1_000, 10_000, 200_000])
def test_deep_nesting_is_rejected_the_same_way_on_every_python(depth):
    # Python 3.14 parses 10 000 levels while 3.10 stops near 1 000: the explicit limit
    # (and the identical message for both causes) makes the outcome version-independent.
    nested = "[" * depth + "]" * depth
    entry = '{"timestamp": 1, "level": "info", "message": "m", "extra": %s}'
    for text in (
        nested,
        '{"note": ' + nested + ', "entries": []}',
        "[" + entry % nested + "]",
        '{"a":' * depth + "1" + "}" * depth,
        '[{"timestamp": "bad"}, ' + nested + "]",  # the nesting is reported before the bad entry
    ):
        with pytest.raises(ParseError, match=f"deeper than {MAX_JSON_DEPTH} levels"):
            from_json(text)
    with pytest.raises(ParseError, match=f"deeper than {MAX_JSON_DEPTH} levels") as caught:
        from_jsonl(entry % nested)
    assert caught.value.line == 1


def test_container_budget_bounds_memory_before_parsing():
    many = "[" + ",".join(["[]"] * 5000) + "]"
    with pytest.raises(ParseError, match="more than 1028 arrays and objects"):
        from_json(many, max_entries=1)
    with pytest.raises(ParseError, match="more than 4001024 arrays and objects"):
        from_json("[" * 5_000_000 + "]" * 5_000_000)
    assert len(from_json('[{"timestamp": 1, "level": "info", "message": "' + "[{" * 5000 + '"}]', max_entries=1)) == 1
    with pytest.raises(ParseError, match="arrays and objects"):
        from_json('[{"timestamp": 1, "level": "info", "message": "\\"[{"}' + ", []" * 2000 + "]", max_entries=1)
    with pytest.raises(ParseError):  # an unterminated string cannot hide brackets or slow the scan down
        from_json('["' + "\\\\[" * 3000 + "[" * 5000, max_entries=1)


def test_nesting_up_to_the_limit_is_accepted():
    def nest(levels: int) -> str:
        return "[" * levels + "]" * levels

    entry = '{"timestamp": 1, "level": "info", "message": "m", "extra": %s}'
    # document (level 1) > entries (2) > entry (3) > the extra value (4 and deeper)
    assert len(from_json('{"entries": [' + entry % nest(MAX_JSON_DEPTH - 3) + "]}")) == 1
    with pytest.raises(ParseError):
        from_json('{"entries": [' + entry % nest(MAX_JSON_DEPTH - 2) + "]}")
    assert len(from_json("[" + entry % nest(MAX_JSON_DEPTH - 2) + "]")) == 1
    with pytest.raises(ParseError):
        from_json("[" + entry % nest(MAX_JSON_DEPTH - 1) + "]")
    assert len(from_jsonl(entry % nest(MAX_JSON_DEPTH - 1))) == 1
    with pytest.raises(ParseError):
        from_jsonl(entry % nest(MAX_JSON_DEPTH))
    assert from_json('{"meta": ' + nest(MAX_JSON_DEPTH - 1) + ', "entries": []}') == []
    with pytest.raises(ParseError):
        from_json('{"meta": ' + nest(MAX_JSON_DEPTH) + ', "entries": []}')
    assert from_json('{"meta": {"a": 1}, "entries": []}') == []


def test_other_decoder_value_errors_become_parse_errors(monkeypatch):
    import log_timeline.core.importers as importers

    def failing(*args: object, **kwargs: object) -> object:
        raise ValueError("decoder failure")

    monkeypatch.setattr(importers.json, "loads", failing)
    with pytest.raises(ParseError, match="invalid JSON: decoder failure"):
        from_json("[]")


def test_json_encoding_errors():
    with pytest.raises(ParseError, match="invalid UTF-8"):
        from_json(b'["\xff"]')
    with pytest.raises(ParseError, match="UTF-16"):
        from_json('[]'.encode("utf-16"))


def test_lone_surrogate_escapes_are_cleaned_not_fatal():
    entry = from_json('[{"timestamp": 0, "level": "info", "message": "a\\ud800b", "logger": "\\udfff"}]')[0]
    assert entry.message == "a\ufffdb" and entry.logger == "\ufffd"


def test_json_limits():
    text = doc(ENTRY, ENTRY, ENTRY)
    assert len(from_json(text, max_entries=3)) == 3
    with pytest.raises(ParseError, match="exceed the limit of 2"):
        from_json(text, max_entries=2)
    with pytest.raises(ParseError, match="limit"):
        from_json(text, max_bytes=10)
    with pytest.raises(TypeError):
        from_json(text, max_entries="3")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        from_json(12)  # type: ignore[arg-type]


# ----------------------------------------------------------- JSON Lines


def test_json_lines():
    text = json.dumps(ENTRY) + "\n\n  \t\r\n" + json.dumps({**ENTRY, "level": "error"}) + "\r\n"
    assert [entry.level for entry in from_jsonl(text)] == ["INFO", "ERROR"]
    assert from_jsonl(json.dumps(ENTRY)) == from_jsonl(json.dumps(ENTRY) + "\n")
    assert from_jsonl("") == [] and from_jsonl(b"\xef\xbb\xbf") == [] and from_jsonl("\n\n") == []


@pytest.mark.parametrize(
    "line, message",
    [
        ("[1]", "expected an object, found an array"),
        ("{", "invalid JSON"),
        ('{"timestamp": NaN, "level": "info", "message": "m"}', "NaN"),
        ('{"level": "info", "message": "m"}', "missing 'timestamp'"),
        (json.dumps(ENTRY) + " " + json.dumps(ENTRY), "invalid JSON: Extra data"),
    ],
)
def test_json_lines_errors_name_the_line(line, message):
    with pytest.raises(ParseError, match=message) as caught:
        from_jsonl(json.dumps(ENTRY) + "\n\n" + line + "\n")
    assert caught.value.line == 3


def test_json_lines_encoding_and_limits():
    with pytest.raises(ParseError, match="invalid UTF-8") as caught:
        from_jsonl(json.dumps(ENTRY).encode() + b'\n{"\xff": 1}\n')
    assert caught.value.line == 2
    with pytest.raises(ParseError, match="longer than 10 bytes") as caught:
        from_jsonl(json.dumps(ENTRY), max_line_bytes=10)
    assert caught.value.line == 1
    two = json.dumps(ENTRY) + "\n" + json.dumps(ENTRY) + "\n"
    assert len(from_jsonl(two, max_entries=2)) == 2
    with pytest.raises(ParseError, match="more than 1 entries") as caught:
        from_jsonl(two, max_entries=1)
    assert caught.value.line == 2
    with pytest.raises(ParseError, match="limit"):
        from_jsonl(two, max_bytes=5)
    with pytest.raises(ParseError, match="UTF-32"):
        from_jsonl(b"\xff\xfe\x00\x00{}")


# ----------------------------------------------------------------- CSV


def records(data: object, **limits: int) -> list[list[str]]:
    return [fields for _, fields in parse_csv_records(data, **limits)]  # type: ignore[arg-type]


# One case of our own for each rule of RFC 4180, section 2.
@pytest.mark.parametrize(
    "data, expected",
    [
        ("1,info,start\r\n2,error,stop\r\n", [["1", "info", "start"], ["2", "error", "stop"]]),  # rule 1: CRLF records
        ("1,info,start\r\n2,error,stop", [["1", "info", "start"], ["2", "error", "stop"]]),  # rule 2: last CRLF optional
        ("timestamp,level,message\r\n1,info,start\r\n", [["timestamp", "level", "message"], ["1", "info", "start"]]),  # rule 3
        ('"1","info","start"\r\n2,error,stop', [["1", "info", "start"], ["2", "error", "stop"]]),  # rule 5: quoted
        ('"1","info","two\r\nlines"\r\n2,error,stop', [["1", "info", "two\r\nlines"], ["2", "error", "stop"]]),  # rule 6
        ('"1","info","say ""hi"""', [["1", "info", 'say "hi"']]),  # rule 7: doubled quotes
    ],
)
def test_rfc_4180_rules(data, expected):
    assert records(data) == expected


@pytest.mark.parametrize(
    "data, expected",
    [
        ("", []),
        ("\r\n\n\r", []),
        ("a", [["a"]]),
        ("a,", [["a", ""]]),
        (",", [["", ""]]),
        ('""', [[""]]),
        ('"",""', [["", ""]]),
        ('"a,b",c', [["a,b", "c"]]),
        ('""""', [['"']]),
        ("a\nb\rc\r\nd", [["a"], ["b"], ["c"], ["d"]]),
        ("a\n\n\nb", [["a"], ["b"]]),
        ("a, b ,c", [["a", " b ", "c"]]),
        ('"x"\r\n"y"', [["x"], ["y"]]),
        ("\xe9,\u4e2d,\U0001f600", [["\xe9", "\u4e2d", "\U0001f600"]]),
        ("\ufeffa,b", [["a", "b"]]),
    ],
)
def test_csv_record_edge_cases(data, expected):
    assert records(data) == expected


def test_csv_records_report_their_first_line():
    found = parse_csv_records('h1,h2\n"multi\nline",x\r\nlast,y')
    assert [line for line, _ in found] == [1, 2, 4]


@pytest.mark.parametrize(
    "data, message, line",
    [
        ('a,"bc', "unterminated quoted field", 1),
        ('ok\n"never closed\nstill open', "unterminated quoted field", 2),
        ('ab"c', "quote character inside an unquoted field", 1),
        ('x\n"a"b', "unexpected character after a closing quote", 2),
        ('"a"""b"', "unexpected character after a closing quote", 1),
        ('"two\nlines"x', "unexpected character after a closing quote", 2),
    ],
)
def test_csv_syntax_errors(data, message, line):
    with pytest.raises(ParseError, match=message) as caught:
        records(data)
    assert caught.value.line == line


def test_csv_record_limits():
    assert len(records("a\nb\nc", max_records=3)) == 3
    with pytest.raises(ParseError, match="more than 2 records"):
        records("a\nb\nc", max_records=2)
    assert records("a,b,c", max_fields=3) == [["a", "b", "c"]]
    with pytest.raises(ParseError, match="more than 2 fields"):
        records("a,b,c", max_fields=2)
    assert records('"abc",de', max_field_bytes=3) == [["abc", "de"]]
    with pytest.raises(ParseError, match="longer than 3 bytes"):
        records("abcd", max_field_bytes=3)
    with pytest.raises(ParseError, match="longer than 3 bytes"):
        records('"abcd"', max_field_bytes=3)
    with pytest.raises(ParseError, match="limit"):
        records("abc", max_bytes=2)
    with pytest.raises(ParseError, match="invalid UTF-8") as caught:
        records(b"ok\nbad\xff,x")
    assert caught.value.line == 2


# A quoted field is searched for its closing quote within 2 * max_field_bytes + 2 bytes
# (8 bytes after the opening quote for a limit of 3): escaped text any longer cannot fit.
@pytest.mark.parametrize(
    "data, expected",
    [
        ('"' + '""' * 3 + '"', [['"""']]),  # three escaped quotes: exactly the limit
        ('"""",x', [['"', "x"]]),
        ('"a""b",c', [['a"b', "c"]]),
        ('"abc"\r\n"d""e"', [["abc"], ['d"e']]),
        ('"",""""', [["", '"']]),
    ],
)
def test_quoted_fields_up_to_the_limit_are_read_within_the_search_window(data, expected):
    assert records(data, max_field_bytes=3) == expected


@pytest.mark.parametrize(
    "data, message",
    [
        ('"' + '""' * 4 + '"', "longer than 3 bytes"),  # no closing quote within the window
        ('"abcdefg""x"', "longer than 3 bytes"),  # the window ends inside a doubled quote
        ('"abcdefg",x', "longer than 3 bytes"),  # the closing quote is the last byte of the window
        ('"' + "a" * 20, "longer than 3 bytes"),  # unterminated, and longer than the window
        ('"ab""', "unterminated quoted field"),  # unterminated, with an escaped quote
        ('"a""', "unterminated quoted field"),
        ('x,"a""b""', "unterminated quoted field"),
    ],
)
def test_quoted_fields_past_the_window_or_unterminated_are_refused(data, message):
    with pytest.raises(ParseError, match=message) as caught:
        records(data, max_field_bytes=3)
    assert caught.value.line == 1


def test_a_doubled_quote_cut_by_the_search_window_belongs_to_a_longer_field():
    assert records('"abcdefg""x"', max_field_bytes=9) == [['abcdefg"x']]
    assert records('"abcdefg",x', max_field_bytes=7) == [["abcdefg", "x"]]


HEADER = "timestamp,level,logger,message,session\r\n"


def test_csv_entries():
    text = HEADER + "1.5,INFO,L,M,0\r\n2,warn,,\"multi\nline\",\r\n"
    assert from_csv(text) == [LogEntry(1.5, "INFO", "L", "M", "0"), LogEntry(2.0, "WARNING", "", "multi\nline", "")]


def test_csv_header_order_case_and_extra_columns():
    text = "Message, LEVEL ,extra,Timestamp\r\nhello,error,ignored,3\r\n"
    assert from_csv(text) == [LogEntry(3.0, "ERROR", "", "hello", "")]
    assert from_csv(HEADER) == []


@pytest.mark.parametrize(
    "text, message, line",
    [
        ("", "no header row", None),
        ("\r\n\r\n", "no header row", None),
        ("level,message\r\n", "missing column\\(s\\): timestamp", 1),
        ("timestamp,logger\r\n", "missing column\\(s\\): level, message", 1),
        ("timestamp,level,message,Level\r\n", "duplicate column 'level'", 1),
        (HEADER + "1,info,l,m\r\n", "expected 5 fields, found 4", 2),
        (HEADER + "1,info,l,m,s,x\r\n", "expected 5 fields, found 6", 2),
        (HEADER + "abc,info,l,m,s\r\n", "invalid timestamp 'abc'", 2),
        (HEADER + "nan,info,l,m,s\r\n", "invalid timestamp 'nan'", 2),
        (HEADER + "inf,info,l,m,s\r\n", "invalid timestamp", 2),
        (HEADER + "1_000,info,l,m,s\r\n", "invalid timestamp", 2),
        (HEADER + "0x10,info,l,m,s\r\n", "invalid timestamp", 2),
        (HEADER + ",info,l,m,s\r\n", "invalid timestamp ''", 2),
        (HEADER + "1e999,info,l,m,s\r\n", "out of range", 2),
        (HEADER + "1" + "0" * 70 + ",info,l,m,s\r\n", "invalid timestamp", 2),
        (HEADER + "1e300,info,l,m,s\r\n", "between", 2),
        (HEADER + "1,loud,l,m,s\r\n", "unknown log level", 2),
        (HEADER + '1,info,"a\nb",m,s\r\n2,x,l,m,s\r\n', "unknown log level", 4),
    ],
)
def test_csv_entry_errors(text, message, line):
    with pytest.raises(ParseError, match=message) as caught:
        from_csv(text)
    assert caught.value.line == line


@pytest.mark.parametrize("value", ["1", "-1.5", "+2.", ".5", "1e3", "1E-3", " 7 ", "1700000000.123456"])
def test_csv_timestamp_syntax(value):
    assert from_csv(HEADER + f"{value},info,,,\r\n")[0].timestamp == float(value)


def test_csv_formula_prefix_removal():
    text = HEADER + "1,info,'=a,'+b,'x\r\n"
    assert from_csv(text)[0] == LogEntry(1.0, "INFO", "=a", "+b", "'x")
    assert from_csv(text, protect_formulas=False)[0] == LogEntry(1.0, "INFO", "'=a", "'+b", "'x")


def test_csv_entry_limit():
    text = HEADER + "1,info,,,\r\n2,info,,,\r\n"
    assert len(from_csv(text, max_entries=2)) == 2
    with pytest.raises(ParseError, match="more than 2 records"):
        from_csv(text, max_entries=1)


# ------------------------------------------------------------ detection

DETECTION = [
    ("[]", "json"),
    ("  \n\t[1]", "json"),
    (to_json([]), "json"),
    ('{"format": "log-timeline", "entries": []}', "json"),
    ('{"entries": []}\n', "json"),
    ("{\n", "json"),
    ('{"unfinished": \n', "json"),
    ('{"a": [[[1]]]} trailing}', "json"),
    (json.dumps(ENTRY) + "\n" + json.dumps(ENTRY), "jsonl"),
    ("\ufeff" + json.dumps(ENTRY), "jsonl"),
    ("{}", "jsonl"),
    (HEADER, "csv"),
    ('"timestamp","level","message"\r\n', "csv"),
    ("level,TIMESTAMP\n", "csv"),
    ("2026-11-29T17:21:03.123Z INFO #0 [x] text\n", "text"),
    ("# Log Timeline export\n\n    +0.250s INFO    #0 [-] x\n", "text"),
    ("", "jsonl"),
    (" \r\n\t", "jsonl"),
]


@pytest.mark.parametrize("data, fmt", DETECTION)
def test_detect_format_from_content(data, fmt):
    assert detect_format(data) == fmt
    assert detect_format(data.encode("utf-8")) == fmt


@pytest.mark.parametrize(
    "name, fmt",
    [("t.json", "json"), ("T.JSON", "json"), ("t.jsonl", "jsonl"), ("t.ndjson", "jsonl"), ("dir.v2/t.csv", "csv")],
)
def test_detect_format_from_the_extension(name, fmt):
    assert detect_format(b"garbage", name) == fmt


def test_unknown_extensions_fall_back_to_the_content():
    assert detect_format(to_jsonl([LogEntry(0, "info")]), "timeline.log.1") == "jsonl"
    assert detect_format(b"[]", "no_extension") == "json"


@pytest.mark.parametrize(
    "data, message",
    [
        ("2026-11-29 17:21:03 INFO #0 [x] text\n", "unrecognized format"),
        ("# only a comment\n", "unrecognized format"),
        ("timestamp only\n", "unrecognized format"),
        ("a,b,c\n", "unrecognized format"),
    ],
)
def test_detect_format_errors(data, message):
    with pytest.raises(ParseError, match=message):
        detect_format(data)


def test_detect_format_validates_its_input():
    with pytest.raises(TypeError):
        detect_format(b"[]", 3)  # type: ignore[arg-type]
    with pytest.raises(ParseError, match="UTF-16"):
        detect_format("[]".encode("utf-16"))
    with pytest.raises(ParseError, match="limit"):
        detect_format(b"[]" * 10, max_bytes=5)


def test_detect_format_reads_only_the_start():
    long_line = "{" + '"k": "' + "x" * (2 * 1024 * 1024) + '"}'
    assert detect_format(long_line) == "json"


def test_empty_input_is_an_empty_json_lines_file():
    assert load_entries(b"") == ("jsonl", [])
    assert load_entries(b"\xef\xbb\xbf \n") == ("jsonl", [])


def test_load_entries_dispatch_and_explicit_formats():
    entries = [LogEntry(1.0, "info", "a", "b", "c")]
    assert load_entries(to_csv(entries), "csv") == ("csv", entries)
    assert load_entries(to_json(entries), filename="x.json").entries == entries
    assert load_entries(to_jsonl(entries), "jsonl").entries == entries
    assert load_entries(to_csv([LogEntry(0, "info", message="=x")]), "csv", protect_formulas=False).entries[0].message == "'=x"
    with pytest.raises(ValueError, match="unknown format"):
        load_entries(b"[]", "xml")
    with pytest.raises(ParseError):
        load_entries(to_csv(entries), "json")


def test_read_file(tmp_path):
    path = tmp_path / "timeline.json"
    path.write_bytes(b"[]")
    assert read_file(path) == b"[]"
    assert read_file(str(path), max_bytes=2) == b"[]"
    with pytest.raises(ParseError, match="larger than 1 bytes"):
        read_file(path, max_bytes=1)
    with pytest.raises(OSError):
        read_file(tmp_path / "missing.json")


@pytest.mark.parametrize(
    "data",
    [
        "2025-12-14T08:13:20.000000Z INFO    #0 [PE] Invalid timestamp, using 0\n",
        "# Log Timeline export of timestamp, raw.bndb\n\n    +0.250s INFO    #0 [-] x\n",
        "\n2025-12-14T08:13:20.000000Z ERROR   #3 [a] bad timestamp, x\n",
    ],
)
def test_a_text_record_mentioning_timestamp_and_a_comma_is_text_not_csv(data):
    assert detect_format(data) == "text"
    assert detect_format(data.encode("utf-8"), "timeline.log.1") == "text"


@pytest.mark.parametrize("data", ["timestamps,level\n", "the timestamp, said\n", "# timestamp,level\n"])
def test_csv_needs_a_header_field_named_timestamp(data):
    with pytest.raises(ParseError, match="unrecognized format"):
        detect_format(data)


def test_a_text_sink_file_whose_first_message_mentions_timestamp_opens(tmp_path):
    from log_timeline.files import FileSink, detect_file_format, load_file

    path = str(tmp_path / "timeline.log")
    entry = LogEntry(1765700000.0, "info", "PE", "Invalid timestamp, using 0", "0")
    sink = FileSink(path, 1024, 3, precision=6)
    sink.write(entry)
    sink.close()
    assert detect_file_format(path) == "text"
    assert [item.message for item in load_file(path, lenient=True, keep_newest=True).entries] == [entry.message]


def _bracket_strings(count: int) -> str:
    """A JSON array of ``count`` one-character strings that each hold a bracket."""
    return "[" + ",".join(['"["'] * count) + "]"


def test_the_json_container_scan_can_be_cancelled():
    import io

    from log_timeline.core import importers
    from log_timeline.core.errors import Cancelled

    seen: list[int] = []

    def progress(done: int, total: int) -> None:
        seen.append(done)
        if done > 0:
            raise Cancelled("cancelled")

    data = _bracket_strings(200_000)  # brackets inside strings: the slow, exact count runs
    with pytest.raises(Cancelled):
        importers.read_json(data, max_entries=10, progress=progress)
    assert seen and 0 < seen[-1] < len(data)
    raw = data.encode("utf-8")
    seen.clear()
    with pytest.raises(Cancelled):
        importers.read_stream("json", io.BytesIO(raw), len(raw), max_entries=10, progress=progress)
    # A string with many escape sequences is scanned in several matches; those tick too.
    escaped = '["' + "\\n" * (66 * 1024) + '"' + ',"["' * 2000 + "]"
    seen.clear()
    with pytest.raises(Cancelled):
        importers.read_json(escaped, max_entries=10, progress=progress)
    # Without a cancellation the result is what it always was.
    with pytest.raises(ParseError, match="entries exceed the limit|entry 1"):
        importers.read_json(data, max_entries=10, progress=lambda done, total: None)


@pytest.mark.parametrize(
    "data",
    [
        b"level,message,timestamp\rinfo,a,1.0\rinfo,b,2.0\r",  # CR-only line breaks, timestamp last
        b"level,message,timestamp\r\ninfo,a,1.0\r\ninfo,b,2.0\r\n",
        b'"Timestamp", level,message\r1.0,info,a\r2.0,info,b\r',
    ],
)
def test_a_csv_header_is_found_whatever_its_line_breaks(data):
    assert detect_format(data) == "csv"
    assert [entry.message for entry in load_entries(data).entries] == ["a", "b"]
