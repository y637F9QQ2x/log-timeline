# Log Timeline

Log Timeline records the messages Binary Ninja logs and shows them as a filterable,
timestamped plain-text timeline. When it is loaded, the plugin registers a log listener
with the Binary Ninja core. From then on, every message at or above the minimum level
(`info` by default), whether the core, the UI or any plugin logged it, is recorded with
the time it arrived, its level, logger name, log session, the id of the thread that
logged it and, when Binary Ninja attaches one, its stack trace. The newest entries are
kept in memory and shown as a timeline report. You can filter the timeline by level,
logger, message, session, thread and time range, export it, open saved timelines and
log files again, and optionally mirror every entry to a size-capped, rotating log file.

## Installation

Install Log Timeline from the Extension Manager (`Plugins > Manage Extensions`), or
clone this repository into the Binary Ninja user plugins folder
(`Plugins > Open Plugin Folder...`) and restart Binary Ninja. Capture starts when the
plugin loads.

## Commands

All commands are in the `Plugins > Log Timeline` menu (and the command palette).
Commands marked *view* need an open binary.

| Command | What it does |
| --- | --- |
| `Plugins > Log Timeline > Show Timeline` | Shows the captured entries that match the filter as a plain-text report. |
| `Plugins > Log Timeline > Show Timeline for Current View` | *view* The same, limited to the current view's log session plus global messages (session `0`). |
| `Plugins > Log Timeline > Show New Entries` | Shows only the entries captured since the last timeline report (enabled when there are some). |
| `Plugins > Log Timeline > Set Filter...` | Opens a form for the filter (see below), then shows the last report again with the new filter. |
| `Plugins > Log Timeline > Clear Filter` | Removes the filter and shows the last report again. Enabled only while a filter is set. |
| `Plugins > Log Timeline > Pause Capture` | Unregisters the log listener. Enabled only while capturing. |
| `Plugins > Log Timeline > Resume Capture` | Registers the log listener again (and retries a stopped log file). Enabled only while paused. |
| `Plugins > Log Timeline > Clear Captured Entries...` | Empties the in-memory timeline after asking for confirmation. Enabled only when there are entries. |
| `Plugins > Log Timeline > Restart Log File` | Writes the log file again after an error stopped it. Enabled only while it is stopped. |
| `Plugins > Log Timeline > Export > Text...` | Saves the filtered timeline as text (the report format, with a short header). |
| `Plugins > Log Timeline > Export > CSV...` | Saves the filtered timeline as CSV. |
| `Plugins > Log Timeline > Export > JSON...` | Saves the filtered timeline as a JSON document. |
| `Plugins > Log Timeline > Export > JSON Lines...` | Saves the filtered timeline as JSON Lines. |
| `Plugins > Log Timeline > Export for Current View > Text...` | *view* Saves the current view's filtered entries (plus global ones) as text. |
| `Plugins > Log Timeline > Export for Current View > CSV...` | *view* The same as CSV. |
| `Plugins > Log Timeline > Export for Current View > JSON...` | *view* The same as a JSON document. |
| `Plugins > Log Timeline > Export for Current View > JSON Lines...` | *view* The same as JSON Lines. |
| `Plugins > Log Timeline > Open Saved Timeline...` | Shows a timeline saved as JSON, JSON Lines, CSV or text, or a log file, with the filter applied. |
| `Plugins > Log Timeline > Open Log File History` | Shows the log file and its rotated backups as one chronological timeline. |

Reports, exports and opened files are prepared in a background task that shows its
progress in the status bar; the task's Cancel button stops it (an export that is
cancelled writes nothing). An export first says how many entries it will save, for
example `Export 120 of 4,000 entries (filter: levels ERROR) as CSV`; when nothing
matches, it says so instead of writing an empty file. A finished export is confirmed
in a message box (and in the Log pane). After `Open Saved Timeline...`, the `Export`
commands ask whether to export the captured entries or the opened timeline.

A report starts with a short header: how many entries match the filter (or
`10 entries (no filter)`), the capture state (running, paused or unavailable, minimum
level, capacity, evicted entries), the log file state, the file names of the log
sessions that appear (as far as they are known), when capture was paused, and a note
when the filter asks for levels that are not being captured. Each entry is one line,
followed by indented lines for the rest of a multi-line message and `|` lines for its
stack trace:

```
2026-11-29T18:21:03.123+01:00 WARNING #0 [BinaryView] Section .text overlaps
2026-11-29T18:21:04.500+01:00 ERROR   #3 [PluginX] Plugin failed
    | Traceback (most recent call last):
    |   File "plugin.py", line 7, in run
```

The fields are: timestamp, level, `#` log session, optionally `T` and the thread id
(`log_timeline.showThreads`), `[logger]` (`-` when empty) and the message. Control and
invisible formatting characters in log text (C0/C1 controls, zero-width and
bidirectional formatting characters, the soft hyphen, tag characters, variation
selectors and the other default-ignorable characters, Unicode line separators) are
shown as `\xNN`, `\uNNNN` or `\UNNNNNNNN` escapes, so text taken from an
analysed binary cannot reorder, hide or smuggle what the report shows. A backslash is
doubled only where it would otherwise look like such an escape, so Windows paths stay
readable and the text can be read back exactly.

Pausing and resuming capture and clearing the entries are recorded as entries of the
`Log Timeline` logger whatever the minimum level is, so a paused period never looks
like a quiet one. Log sessions are numbers; the plugin learns which file each session
belongs to as views are opened and lists them in reports and in the filter form.

## Filtering

`Set Filter...` asks for these criteria; an entry is shown only when it meets all of
them (empty fields do not restrict anything):

| Field | Accepts |
| --- | --- |
| Levels | Level names separated by commas or spaces (`info, error`); a trailing `+` adds every more severe level (`warning+` is WARNING, ERROR and ALERT). The levels are DEBUG, INFO, WARNING (or `warn`), ERROR and ALERT. |
| Logger globs | Matched against the whole logger name; `*` matches any run of characters and `?` one character. Several globs are separated by commas, and an entry passes when any of them matches (`BinaryView.*, *PE*`). |
| Leave out loggers | Globs in the same form; entries of a matching logger are hidden. |
| Message regular expression | A Python `re` pattern searched for anywhere in the message (and, unless you clear that checkbox, in the stack trace), e.g. `(?m)^ValueError` or `0x[0-9a-f]{8}`. Check *does NOT match* to keep only the entries in which it is not found. |
| Sessions | Binary Ninja log session numbers separated by commas (`0, 3`). The form lists the sessions whose file it knows. |
| Thread ids | Decimal or `0x` hexadecimal thread ids separated by commas. |
| Since, Until | A time range. `-5m` is five minutes before now (for an opened timeline: before its newest entry), `+12.5s` is 12.5 seconds after the start of the relative timestamps, `18:20` is the most recent 18:20 at or before now (for an opened timeline: at or before its newest entry), and `2026-11-29 18:20` or `2026-11-29T18:20:00Z` are absolute times (local unless they name `Z` or an offset). Units are `ms`, `s`, `m`, `h` and `d`. |

Matching is case-insensitive unless you clear the checkbox. The filter also applies
to exports and to opened timelines.

## Timestamps

`log_timeline.timestampFormat` selects how reports and text exports show time:

- `local`: local time with its UTC offset, `2026-11-29T18:21:03.123+01:00` (default)
- `utc`: `2026-11-29T17:21:03.123Z`
- `relative`: seconds since Log Timeline started (or since the entries were last
  cleared), `+12.345s`; for an opened timeline, since its first entry. Relative times
  of captured entries are measured on a monotonic clock, so a change of the system
  clock cannot make them jump.

`log_timeline.timestampPrecision` selects milliseconds (default) or microseconds for
reports and text exports; a text log file always has microseconds. Times are rounded to
the microsecond and then truncated to the precision. Every captured
entry also gets a sequence number (1, 2, ...) in capture order, which is saved in CSV,
JSON and JSON Lines exports, so the exact order survives even within one millisecond.

## Settings

Changed settings take effect a few seconds after they stop changing (so a number that
is still being typed is never applied half-way), or at once when a Log Timeline command
runs; the Log pane then shows `Settings applied: ...`.

| Setting | Title | Default | Meaning |
| --- | --- | --- | --- |
| `log_timeline.captureOnStartup` | Capture on Startup | `true` | Start capturing when the plugin loads. |
| `log_timeline.capacity` | Timeline Capacity | `10000` | Most entries kept in memory (100 to 1,000,000); the oldest are evicted first. |
| `log_timeline.minimumLevel` | Minimum Level | `info` | Messages below this level are not captured. |
| `log_timeline.includeStackTraces` | Show Stack Traces | `true` | Show stack traces in reports, text exports and a text log file. They are always captured and kept in CSV, JSON and JSON Lines exports. |
| `log_timeline.timestampFormat` | Timestamp Format | `local` | `local`, `utc` or `relative` (see above). |
| `log_timeline.timestampPrecision` | Timestamp Precision | `milliseconds` | `milliseconds` or `microseconds` in reports and text exports. |
| `log_timeline.showThreads` | Show Thread IDs | `false` | Show the thread id (`T1234`) in reports, text exports and a text log file. It is always captured and exported. |
| `log_timeline.reportLimit` | Report Entry Limit | `10000` | Most entries shown in one report (the newest matching ones). A report also holds at most 16,777,216 characters of entry text; when the newest entries are longer, fewer are shown and the header says so. Exports are not limited. |
| `log_timeline.fileSink.enabled` | Write Log File | `false` | Also append every captured entry to a log file. |
| `log_timeline.fileSink.path` | Log File Path | empty | Log file path. Empty: `log-timeline/timeline.log` (`timeline.jsonl` for JSON Lines) in the Binary Ninja user folder. A relative path is relative to the Binary Ninja user folder. |
| `log_timeline.fileSink.format` | Log File Format | `text` | `text` (the report format) or `jsonl`. Both can be opened again; JSON Lines keeps everything exactly. |
| `log_timeline.fileSink.maxBytes` | Log File Size Limit | `5242880` | Rotate the file before a record would make it larger than this (1 KiB to 1 GiB). |
| `log_timeline.fileSink.rotationCount` | Log File Backups | `3` | Numbered backups to keep (`timeline.log.1` is the newest). `0` truncates the file instead. |

Out-of-range or invalid stored values are replaced by the nearest valid value or the
default, and a warning names the setting.

Version 1.0.0 kept these settings in the group `logTimeline` (for example
`logTimeline.capacity`). Each setting lists its old key as an alias (the `aliases`
property of Binary Ninja's settings schema), so when the plugin loads, Binary Ninja
carries a value saved under the old key over to the new key and saves it under the
new key. As a fallback, when an old key is still registered and holds a value while
the new key has none of its own, the plugin copies the value itself and the Log pane
says which settings it carried over; a value already set under the new key is never
changed.

Capturing `debug` messages makes Binary Ninja format them, which can slow analysis.

## Log file

When enabled, each entry is appended to the log file as UTF-8 with LF line endings. The
thread that logs a message only queues it; a background thread of the plugin writes
what has queued up in batches and flushes each batch right away, so the threads that
log do not wait for the disk while it keeps up (see below for when it does not). In the
text format, times have microseconds and follow `timestampFormat` (UTC when it is
`utc`, local time otherwise). Before a record would
push the file past `maxBytes`, the file is rotated: `.1` becomes `.2` and so on, the
last backup that moves takes the place of the oldest one (which is how the oldest
is dropped), and the current file becomes `.1` (a missing backup is filled first
instead of dropping the oldest). A single record larger than `maxBytes` is written
alone into a fresh file. The plugin never deletes a log file or a backup; the only
files it ever deletes are temporary files it has just created itself and could not
use (an export that failed or was cancelled, a copy that could not be moved into
place).

On Windows a file cannot be renamed while another program has it open (a viewer, a
tail tool, a virus scanner, or `Open Log File History` reading it). The rotation then
waits: the entries go on into the current file, the report header says
`rotation postponed`, and the rotation is tried again after another sixteenth of
`maxBytes` (at least 1 KiB). The backups that shift are first renamed aside
(`<backup>.shifting`), and the oldest backup is replaced only when all of them could
be, so a held file stops the rotation before anything is lost and every file is put
back where it was. If the file is still held when it reaches twice `maxBytes`, it is
copied to a new file `<file>.<random>.copying`, which becomes `.1`, and truncated in
place instead, which works while it is open elsewhere (only a backup that stays open
blocks that too; the file then grows until it is released).

If Binary Ninja stopped while a record was being written, the incomplete record is
removed when the file is opened again (in a text file all of its lines, in a JSON Lines
file the incomplete line; a last line that is complete but lacks its line break gets
it), so new records never run into it and the file opens again without skipping
anything. A text record that was cut off exactly at the end of one of its lines (a
multi-line message or a stack trace) cannot be told apart from a complete one, because
the text format has no end-of-record marker; it stays in the file as a shorter record.
In a JSON Lines file every complete line is a complete record, so this cannot happen
there. A rotation that was interrupted is finished when the file is opened again
(backups that were set aside go back to their places first). While one Binary Ninja
process writes the log file it holds a lock on
`<file>.lock`; a second process writes `<name>.<process id><extension>` next to it
instead, and the report header says so. When the log file settings change, the old
file is closed (and its lock released) before anything is written to the new one.

If the file cannot be written or rotated (for example because the path is a directory
or the disk is full), the log file is stopped, a warning is logged, and the report
header shows the reason; capture into memory continues. After fixing the cause, use
`Restart Log File` (`Resume Capture` and changing a `fileSink` setting also retry it).
If the disk does not keep up at all (65,536 entries are queued), the thread that logs
the next message waits once, for up to two seconds, for room. When none frees up, that
entry is left out of the file, and while the disk stays stalled further entries are
left out at once (without waiting again) until the queue has drained by half; the
report header counts them.

`Open Log File History` reads the log file and all its backups, newest first, and
shows them as one chronological timeline with the number of entries per file in the
header. Records that cannot be read (for example after a crash) are skipped and
counted. The whole history shares the limits of one timeline (see Export and import
formats): the file that would cross them contributes its newest entries, older files
are not loaded, and the header says both.

## Export and import formats

A text export holds the report lines described above, after `#` header lines that name
the source, the export time, the number of entries and the filter, and (for relative
timestamps) the time origin. `Open Saved Timeline...` reads text exports and text log
files back; times keep the precision they were written with, line breaks inside a
message come back as LF and trailing line breaks are dropped.

A CSV export follows RFC 4180, with the header
`timestamp,time,level,logger,message,session,thread,sequence,stack_trace` and CRLF line
endings. `timestamp` is seconds since the epoch and `time` the same moment as a
readable ISO 8601 time with microseconds (local unless `timestampFormat` is `utc`).
Text fields that start with `=`, `+`, `-`, `@`, TAB, CR or `'` get a leading `'` so
spreadsheet programs do not evaluate them as formulas; opening the file with
`Open Saved Timeline...` removes that prefix again.

A JSON export is `{"format": "log-timeline", "version": 1, "entries": [...]}`, where
every entry is `{"timestamp": <seconds since the epoch>, "level", "logger", "message",
"session"}` plus `thread`, `sequence` and `stack_trace` when the entry has them. A JSON
Lines export holds one entry object per line.

Timestamps are written as the shortest decimal that converts back to the same number,
so CSV, JSON and JSON Lines exports open again with exactly the same entries.

`Open Saved Timeline...` picks the format from the file extension (`.json`, `.jsonl`,
`.ndjson`, `.csv`) or, for other names such as text files and rotated `timeline.jsonl.1`
files, from the content (an empty file is an empty timeline). Files of up to 4 GiB are read as a
stream, so anything the plugin writes opens again. A timeline keeps at most 1,000,000
entries and 512 Mi characters of text; from a file that holds more (a large log file,
for example) the newest entries that fit are shown, and the header says how many older
ones were left out. The readers are strict: input must be UTF-8 (a byte order
mark is fine); JSON may nest at most 64 levels, may hold at most four arrays or objects
per allowed entry (plus 1,024), and may not contain `NaN`, `Infinity` or duplicate
keys; lines, CSV fields and single JSON values are bounded. A JSON file of more than
64 MiB is read entry by entry: each value in it may be at most 16 Mi characters long,
and it may have at most 1,024 top-level members (only `format`, `version` and
`entries` are kept; the others are checked and dropped). An incomplete last line or
record, as a crash during a write leaves behind, is ignored and reported in the
header. Any other problem is reported with the line or position it was found at, and
for JSON Lines, CSV and text files you can choose to open the file anyway, skipping
(and counting) the records that cannot be read. JSON entries need `timestamp`, `level`
and `message`; the other fields are optional and unknown keys are ignored. CSV needs at
least the `timestamp`, `level` and `message` columns, in any order.

## Limitations

- Only messages logged after the plugin has loaded are captured.
- The timeline is a report that shows the moment it was made, not a live view:
  Binary Ninja's Python API offers live dock widgets only through the separate
  `binaryninjaui` Qt module, which this plugin does not use. `Show New Entries` shows
  what arrived since the last report.
- Binary Ninja's Python API has no wrapper for log listeners, so the plugin uses
  `BNRegisterLogListener` from `binaryninja._binaryninjacore`. If a build lacks it,
  capture is reported as unavailable and the other commands keep working.
- A logged message and a stack trace are each stored with at most 65,536 characters
  (longer ones are cut with a note saying how many characters were dropped), a logger
  name with at most 256 and a session with at most 64 characters. In memory, at most
  about 256 Mi characters of text are kept regardless of the capacity.
- Reports are capped in entries and characters (see `log_timeline.reportLimit` under
  Settings); export the timeline to see everything.
- The message filter is evaluated by Python's `re` module for every entry. The Cancel
  button stops between entries, but a pathological pattern (nested quantifiers such as
  `(a+)+$`) can still take a long time on one long message.
- The log file is written by a background thread. If Binary Ninja crashes, the entries
  it had not written yet (normally only those of the last few milliseconds) are
  missing from the file.
- If Binary Ninja stops while a rotation by copy is in progress, the partial copy
  (`<file>.<random>.copying`) stays next to the log file, because the plugin deletes
  only temporary files it created in the same operation. Its entries are still in the
  log file itself, so it can be deleted by hand. Lock files (`<file>.lock`) and the
  per-process files of a second Binary Ninja process are not removed either.

## Prior art

Related tools and the specifications this plugin follows:

- [Binary Ninja](https://binary.ninja/) by Vector 35 already shows the messages of
  the running session in its Log pane, with its own filtering, and its Python API
  can copy the log to a file or the console with
  `binaryninja.log.log_to_file(min_level, path, append)` and
  `binaryninja.log.log_to_stdout(min_level)`. These built-in features cover the
  everyday use of the log. Log Timeline listens through the public log listener C
  API of [binaryninja-api](https://github.com/Vector35/binaryninja-api) (MIT License),
  `BNRegisterLogListener`, which the C++ `LogListener` class also uses, and adds a
  few conveniences around it: a bounded in-memory timeline in which every entry keeps
  a sequence number, its thread id and its stack trace; filters by level, logger
  globs, message regular expression, session, thread and time range; exports that
  open again with the same entries; and an optional size-capped log file.
- [lnav](https://github.com/tstack/lnav), the Logfile Navigator by Timothy Stack
  (BSD 2-Clause License), is a mature log viewer that merges log files into one
  timeline and filters them by level, time and regular expression, far beyond what
  this plugin offers. Log Timeline reads only its own formats.
- The numbered backups of the log file follow the long-standing convention of
  [logrotate](https://github.com/logrotate/logrotate) (GPL-2.0) and of Python's
  [`logging.handlers.RotatingFileHandler`](https://docs.python.org/3/library/logging.handlers.html#rotatingfilehandler)
  (Python Software Foundation License).
- The file formats follow public specifications: CSV as in
  [RFC 4180](https://www.rfc-editor.org/rfc/rfc4180), JSON as in
  [RFC 8259](https://www.rfc-editor.org/rfc/rfc8259),
  [JSON Lines](https://jsonlines.org/), and timestamps as in
  [RFC 3339](https://www.rfc-editor.org/rfc/rfc3339). The guard against spreadsheet
  formulas in CSV exports follows the
  [OWASP CSV Injection](https://owasp.org/www-community/attacks/CSV_Injection)
  guidance.

No code from these projects is used; this implementation follows the public Binary
Ninja API documentation and the public specifications named above. Log Timeline is
an independent project and is not affiliated with or endorsed by Vector 35, Timothy
Stack, the logrotate authors, the Python Software Foundation or OWASP.

## Requirements

Binary Ninja build 10601 or newer with Python 3.10 or newer. Apart from Binary Ninja,
the plugin needs only the Python standard library. It does not use the network or
collect telemetry; `tests/test_engineering_rules.py` checks that no plugin module
imports a network module such as `socket`, `urllib` or `http`.

## Development

`log_timeline/core` is pure Python (standard library only, no file I/O) and holds the
models, ring buffer, filters, formatter, readers, writers, log file records and
settings validation. `log_timeline/files.py` does the file I/O: the rotating log file
and its background writer, atomic exports and reading files.
`log_timeline/bn_adapter.py` is the only module that talks to Binary Ninja besides the
registration in `log_timeline/plugin.py`.

```
python -m pytest tests/ -v
python -m coverage run -m pytest tests/ && python -m coverage report
```

The tests run against a fake of the Binary Ninja API in `tests/fake_binaryninja`; its
log listener structure is a real `ctypes` structure, so the callbacks go through
ctypes marshalling. When a Binary Ninja installation is found, `tests/test_api_parity.py`
also checks the fake and the plugin's Binary Ninja API calls against the installed
API's Python sources. Every parser is fuzzed with at least 2,000 seeded iterations.
CI runs the suite on Python 3.10 to 3.13 on Linux and Windows.

Optional environment variables for the tests:

| Variable | Effect |
| --- | --- |
| `BN_API_PATH` | The `python` directory of a Binary Ninja installation for `tests/test_api_parity.py` (found automatically in the usual install locations when unset; the test is skipped when none is found). |
| `LOG_TIMELINE_PERF` | Set to any non-empty value to also check the wall-clock bounds of the performance tests (machine-dependent, so they are off by default; the tests still run their work and functional checks). |

## License

MIT, see [LICENSE](LICENSE).

Third-party notices: `.github/workflows/release.yml` is an unmodified copy of the
release workflow in Vector 35's
[sample_plugin](https://github.com/Vector35/sample_plugin) repository (MIT License),
which invites plugin authors to copy it as it is; it is included here with thanks,
under that license. The test stand-ins in `tests/fake_binaryninja` were written for
this repository; they reproduce only the names, signatures, enumeration values and
the `BNLogListener` structure layout of the Binary Ninja Python API
([binaryninja-api](https://github.com/Vector35/binaryninja-api), Copyright (c) Vector
35 Inc, MIT License) that the plugin needs, so that the tests can run without Binary
Ninja. The repository contains no other third-party files or data; the tests
generate all of their sample data themselves.
