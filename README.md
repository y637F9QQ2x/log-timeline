# Log Timeline

A timestamped, filterable log console for Binary Ninja.

Log Timeline registers a log listener with the Binary Ninja core when it is loaded.
Every message at or above the minimum level (`info` by default) logged after that, by
the core, the UI or any plugin, is recorded with the time it arrived, its level, logger
name, log session, the id of the thread that logged it and, when Binary Ninja attaches
one, its stack trace. The newest entries are kept in memory and shown as a plain-text
timeline report. You can filter the timeline by level, logger, message, session, thread
and time range, export it, open saved timelines and log files again, and optionally
mirror every entry to a size-capped, rotating log file.

## Commands

All commands are in the **Plugins > Log Timeline** menu (and the command palette).
Commands marked *view* need an open binary.

| Command | What it does |
| --- | --- |
| `Show Timeline` | Shows the captured entries that match the filter as a plain-text report. |
| `Show Timeline for Current View` | *view* The same, limited to the current view's log session plus global messages (session `0`). |
| `Show New Entries` | Shows only the entries captured since the last timeline report (enabled when there are some). |
| `Set Filter...` | Opens a form for the filter (see below), then shows the last report again with the new filter. |
| `Clear Filter` | Removes the filter and shows the last report again. Enabled only while a filter is set. |
| `Pause Capture` | Unregisters the log listener. Enabled only while capturing. |
| `Resume Capture` | Registers the log listener again (and retries a stopped log file). Enabled only while paused. |
| `Clear Captured Entries...` | Empties the in-memory timeline after asking for confirmation. Enabled only when there are entries. |
| `Restart Log File` | Writes the log file again after an error stopped it. Enabled only while it is stopped. |
| `Export > Text...` | Saves the filtered timeline as text (the report format, with a short header). |
| `Export > CSV...` | Saves the filtered timeline as CSV. |
| `Export > JSON...` | Saves the filtered timeline as a JSON document. |
| `Export > JSON Lines...` | Saves the filtered timeline as JSON Lines. |
| `Export for Current View > Text...` | *view* Saves the current view's filtered entries (plus global ones) as text. |
| `Export for Current View > CSV...` | *view* The same as CSV. |
| `Export for Current View > JSON...` | *view* The same as a JSON document. |
| `Export for Current View > JSON Lines...` | *view* The same as JSON Lines. |
| `Open Saved Timeline...` | Shows a timeline saved as JSON, JSON Lines, CSV or text, or a log file, with the filter applied. |
| `Open Log File History` | Shows the log file and its rotated backups as one chronological timeline. |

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
(`logTimeline.showThreads`), `[logger]` (`-` when empty) and the message. Control and
invisible formatting characters in log text (C0/C1 controls, zero-width and
bidirectional formatting characters, the soft hyphen, tag characters, Unicode line
separators) are shown as `\xNN`, `\uNNNN` or `\UNNNNNNNN` escapes, so text taken from an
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

- **Levels**: level names separated by commas or spaces (`info, error`); a trailing
  `+` adds every more severe level (`warning+` is WARNING, ERROR and ALERT). The
  levels are DEBUG, INFO, WARNING (or `warn`), ERROR and ALERT.
- **Logger globs**: matched against the whole logger name; `*` matches any run of
  characters and `?` one character. Several globs are separated by commas, and an
  entry passes when any of them matches (`BinaryView.*, *PE*`).
- **Leave out loggers**: globs in the same form; entries of a matching logger are
  hidden.
- **Message regular expression**: a Python `re` pattern searched for anywhere in the
  message (and, unless you clear that checkbox, in the stack trace), e.g.
  `(?m)^ValueError` or `0x[0-9a-f]{8}`. Check *does NOT match* to keep only the
  entries in which it is not found.
- **Sessions**: Binary Ninja log session numbers separated by commas (`0, 3`). The
  form lists the sessions whose file it knows.
- **Thread ids**: decimal or `0x` hexadecimal thread ids separated by commas.
- **Since** and **Until**: a time range. `-5m` is five minutes before now (for an
  opened timeline: before its newest entry), `+12.5s` is 12.5 seconds after the start
  of the relative timestamps, `18:20` is that time today, and `2026-11-29 18:20` or
  `2026-11-29T18:20:00Z` are absolute times (local unless they name `Z` or an
  offset). Units are `ms`, `s`, `m`, `h` and `d`.

Matching is case-insensitive unless you clear the checkbox. The filter also applies
to exports and to opened timelines.

## Timestamps

`logTimeline.timestampFormat` selects how reports and text exports show time:

- `local`: local time with its UTC offset, `2026-11-29T18:21:03.123+01:00` (default)
- `utc`: `2026-11-29T17:21:03.123Z`
- `relative`: seconds since Log Timeline started (or since the entries were last
  cleared), `+12.345s`; for an opened timeline, since its first entry. Relative times
  of captured entries are measured on a monotonic clock, so a change of the system
  clock cannot make them jump.

`logTimeline.timestampPrecision` selects milliseconds (default) or microseconds for
reports and text exports; a text log file always has microseconds. Times are rounded to
the microsecond and then truncated to the precision. Every captured
entry also gets a sequence number (1, 2, ...) in capture order, which is saved in CSV,
JSON and JSON Lines exports, so the exact order survives even within one millisecond.

## Settings

Changed settings take effect a few seconds after they stop changing (so a number that
is still being typed is never applied half-way), or at once when a Log Timeline command
runs; the Log pane then shows `Settings applied: ...`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `logTimeline.captureOnStartup` | `true` | Start capturing when the plugin loads. |
| `logTimeline.capacity` | `10000` | Most entries kept in memory (100 to 1,000,000); the oldest are evicted first. |
| `logTimeline.minimumLevel` | `info` | Messages below this level are not captured. |
| `logTimeline.includeStackTraces` | `true` | Show stack traces in reports, text exports and a text log file. They are always captured and kept in CSV, JSON and JSON Lines exports. |
| `logTimeline.timestampFormat` | `local` | `local`, `utc` or `relative` (see above). |
| `logTimeline.timestampPrecision` | `milliseconds` | `milliseconds` or `microseconds` in reports and text exports. |
| `logTimeline.showThreads` | `false` | Show the thread id (`T1234`) in reports, text exports and a text log file. It is always captured and exported. |
| `logTimeline.reportLimit` | `10000` | Most entries shown in one report (the newest matching ones). Exports are not limited. |
| `logTimeline.fileSink.enabled` | `false` | Also append every captured entry to a log file. |
| `logTimeline.fileSink.path` | empty | Log file path. Empty: `log-timeline/timeline.log` (`timeline.jsonl` for JSON Lines) in the Binary Ninja user folder. |
| `logTimeline.fileSink.format` | `text` | `text` (the report format) or `jsonl`. Both can be opened again; JSON Lines keeps everything exactly. |
| `logTimeline.fileSink.maxBytes` | `5242880` | Rotate the file before a record would make it larger than this (1 KiB to 1 GiB). |
| `logTimeline.fileSink.rotationCount` | `3` | Numbered backups to keep (`timeline.log.1` is the newest). `0` truncates the file instead. |

Out-of-range or invalid stored values are replaced by the nearest valid value or the
default, and a warning names the setting.

Capturing `debug` messages makes Binary Ninja format them, which can slow analysis.

## Log file

When enabled, each entry is appended to the log file as UTF-8 with LF line endings. The
thread that logs a message only queues it; a background thread of the plugin writes
what has queued up in batches and flushes each batch right away, so analysis threads
never wait for the disk. In the text format, times have microseconds and follow
`timestampFormat` (UTC when it is `utc`, local time otherwise). Before a record would
push the file past `maxBytes`, the file is rotated: the oldest backup is dropped, `.1`
becomes `.2` and so on, and the current file becomes `.1` (a missing backup is filled
first instead of dropping the oldest). A single record larger than `maxBytes` is
written alone into a fresh file.

On Windows a file cannot be renamed while another program has it open (a viewer, a
tail tool, a virus scanner, or `Open Log File History` reading it). The rotation then
waits: the entries go on into the current file, the report header says
`rotation postponed`, and the rotation is tried again after another sixteenth of
`maxBytes` (at least 1 KiB). No file is moved until the whole rotation can be done, so no backup goes
missing. If the file is still held when it reaches twice `maxBytes`, it is copied to
`.1` and truncated in place instead, which works while it is open elsewhere (only a
backup that stays open blocks that too; the file then grows until it is released).

If Binary Ninja stopped while a record was being written, the incomplete record is
removed when the file is opened again (in a text file all of its lines, in a JSON Lines
file the incomplete line; a last line that is complete but lacks its line break gets
it), so new records never run into it and the file opens again without skipping
anything. A text record that was cut off exactly at the end of one of its lines (a
multi-line message or a stack trace) cannot be told apart from a complete one, because
the text format has no end-of-record marker; it stays in the file as a shorter record.
In a JSON Lines file every complete line is a complete record, so this cannot happen
there. While one Binary Ninja process writes the log file it holds a lock on
`<file>.lock`; a second process writes `<name>.<process id><extension>` next to it
instead, and the report header says so. When the log file settings change, the old
file is closed (and its lock released) before anything is written to the new one.

If the file cannot be written or rotated (for example because the path is a directory
or the disk is full), the log file is stopped, a warning is logged, and the report
header shows the reason; capture into memory continues. After fixing the cause, use
`Restart Log File` (`Resume Capture` and changing a `fileSink` setting also retry it).
If the disk does not keep up at all (65,536 entries are queued and no room frees up
within two seconds), further entries are left out of the file rather than stalling
Binary Ninja, and the report header counts them.

`Open Log File History` reads the log file and all its backups, newest first, and
shows them as one chronological timeline with the number of entries per file in the
header. Records that cannot be read (for example after a crash) are skipped and
counted. The whole history shares the limits of one timeline (1,000,000 entries and
512 Mi characters of text): the file that would cross them contributes its newest
entries, older files are not loaded, and the header says both.

## Export and import formats

- **Text**: the report lines described above, after `#` header lines that name the
  source, the export time, the number of entries and the filter, and (for relative
  timestamps) the time origin. `Open Saved Timeline...` reads text exports and text log
  files back; times keep the precision they were written with, line breaks inside a
  message come back as LF and trailing line breaks are dropped.
- **CSV**: RFC 4180 with the header
  `timestamp,time,level,logger,message,session,thread,sequence,stack_trace` and CRLF line
  endings. `timestamp` is seconds since the epoch and `time` the same moment as a
  readable ISO 8601 time with microseconds (local unless `timestampFormat` is `utc`).
  Text fields that start with `=`, `+`, `-`, `@`, TAB, CR or `'` get a leading `'` so
  spreadsheet programs do not evaluate them as formulas; opening the file with
  `Open Saved Timeline...` removes that prefix again.
- **JSON**: `{"format": "log-timeline", "version": 1, "entries": [...]}`, where every
  entry is `{"timestamp": <seconds since the epoch>, "level", "logger", "message",
  "session"}` plus `thread`, `sequence` and `stack_trace` when the entry has them.
- **JSON Lines**: one entry object per line.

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
keys; lines, CSV fields and single JSON values are bounded. An incomplete last line or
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
- The message filter is evaluated by Python's `re` module for every entry. The Cancel
  button stops between entries, but a pathological pattern (nested quantifiers such as
  `(a+)+$`) can still take a long time on one long message.
- The log file is written by a background thread. If Binary Ninja crashes, the entries
  it had not written yet (normally only those of the last few milliseconds) are
  missing from the file.

## Requirements

Binary Ninja build 10601 or newer with Python 3.10 or newer. The plugin has no
third-party dependencies, does not use the network and does not collect telemetry.

## Development

`log_timeline/core` is pure Python (standard library only) and holds the models, ring
buffer, filters, formatter, readers, writers, file sink and settings validation.
`log_timeline/bn_adapter.py` is the only module that talks to Binary Ninja besides the
registration in `log_timeline/plugin.py`.

```
python -m pytest tests/ -v
python -m coverage run -m pytest tests/ && python -m coverage report
```

The tests run against a fake of the Binary Ninja API in `tests/fake_binaryninja`; its
log listener structure is a real `ctypes` structure, so the callbacks go through genuine
ctypes marshalling. When a Binary Ninja installation is found (or `BN_API_PATH` points
at its `python` directory), `tests/test_api_parity.py` also checks the fake and the
plugin's Binary Ninja API calls against the installed API's Python sources. Every parser
is fuzzed with at least 2,000 seeded iterations, and the suite passes on Python 3.10
to 3.14.

## License

MIT, Copyright (c) 2026 Kazuma Matsumoto. See [LICENSE](LICENSE).
