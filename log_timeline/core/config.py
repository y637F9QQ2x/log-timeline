"""Plugin configuration: the settings schema and validation of stored values.

:data:`SETTINGS` is the single source of truth for every setting: the plugin
registers it with Binary Ninja (:meth:`SettingSpec.schema`) and
:meth:`Config.from_values` turns whatever values are stored back into a valid
:class:`Config`.  Values of the wrong type fall back to the default and numbers are
clamped into range; each correction is reported as a human-readable problem string
instead of an exception.

Every key is ``<GROUP>.<name>``.  Version 1.0.0 used the group :data:`LEGACY_GROUP`;
each setting names its old key in :attr:`SettingSpec.aliases` (the ``"aliases"``
schema property, Binary Ninja's way to rename a setting), so a value stored under
the old key is carried over to the new one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Mapping

from .models import normalize_level, short_repr
from .ringbuffer import MAX_CAPACITY
from .logrecords import LINE_FORMATS, MAX_MAX_SIZE, MAX_ROTATION_COUNT, MIN_MAX_SIZE

__all__ = [
    "Config",
    "GROUP",
    "GROUP_TITLE",
    "LEGACY_GROUP",
    "MEMORY_BUDGET_CHARS",
    "PRECISION_DIGITS",
    "SETTINGS",
    "SettingSpec",
    "TIMESTAMP_FORMATS",
    "TIMESTAMP_PRECISIONS",
]

GROUP = "log_timeline"
"""The settings group, named after the plugin's package; every key is ``<GROUP>.<name>``."""
LEGACY_GROUP = "logTimeline"
"""The settings group of version 1.0.0; its keys are the aliases of the current ones."""
GROUP_TITLE = "Log Timeline"
TIMESTAMP_FORMATS = ("local", "utc", "relative")
TIMESTAMP_PRECISIONS = ("milliseconds", "microseconds")
PRECISION_DIGITS = MappingProxyType({"milliseconds": 3, "microseconds": 6})
"""Decimals of the seconds for each timestamp precision."""
MIN_CAPACITY = 100
MIN_REPORT_LIMIT = 100
MAX_REPORT_LIMIT = 1_000_000
MEMORY_BUDGET_CHARS = 256 * 1024 * 1024
"""Characters of message text the live timeline keeps at most (oldest entries go first)."""

_IGNORED_SCOPES = ("SettingsProjectScope", "SettingsResourceScope")


@dataclass(frozen=True)
class SettingSpec:
    """One Binary Ninja setting and how its stored value maps to a :class:`Config` field."""

    key: str
    attribute: str
    kind: str
    default: bool | int | str
    title: str
    description: str
    minimum: int | None = None
    maximum: int | None = None
    choices: tuple[str, ...] | None = None
    choice_descriptions: tuple[str, ...] | None = None
    canonical: Callable[[str], str] | None = None
    aliases: tuple[str, ...] = ()
    """Older keys of this setting; a value stored under one of them is carried over."""

    def schema(self) -> dict[str, Any]:
        """The JSON schema object passed to ``Settings.register_setting``."""
        result: dict[str, Any] = {
            "title": self.title,
            "type": self.kind,
            "default": self.default,
            "description": self.description,
            "ignore": list(_IGNORED_SCOPES),
        }
        if self.minimum is not None:
            result["minValue"] = self.minimum
        if self.maximum is not None:
            result["maxValue"] = self.maximum
        if self.choices is not None:
            result["enum"] = list(self.choices)
        if self.choice_descriptions is not None:
            result["enumDescriptions"] = list(self.choice_descriptions)
        if self.aliases:
            result["aliases"] = list(self.aliases)
        return result

    @property
    def default_value(self) -> bool | int | str:
        """The default as stored in :class:`Config`."""
        if self.canonical is not None and isinstance(self.default, str):
            return self.canonical(self.default)
        return self.default

    def coerce(self, raw: object) -> tuple[bool | int | str, str | None]:
        """``(value, problem)``: a valid value for ``raw`` and why it was changed, if it was."""
        default = self.default_value
        if self.kind == "boolean":
            if isinstance(raw, bool):
                return raw, None
            return default, f"{self.key}: expected true or false, using {default!r}"
        if self.kind == "number":
            if isinstance(raw, bool) or not isinstance(raw, (int, float)) or (
                isinstance(raw, float) and not raw.is_integer()
            ):
                return default, f"{self.key}: expected a whole number, using {default!r}"
            value = int(raw)
            clamped = value
            if self.minimum is not None:
                clamped = max(clamped, self.minimum)
            if self.maximum is not None:
                clamped = min(clamped, self.maximum)
            if clamped != value:
                return clamped, f"{self.key}: {short_repr(value)} is out of range, using {clamped}"
            return value, None
        if not isinstance(raw, str):
            return default, f"{self.key}: expected text, using {default!r}"
        if self.choices is not None:
            choice = raw.strip().lower()
            if choice not in self.choices:
                return default, f"{self.key}: unknown value {short_repr(raw)}, using {self.default!r}"
            return (self.canonical(choice) if self.canonical is not None else choice), None
        text = raw.strip()
        if "\x00" in text:
            return default, f"{self.key}: the value contains a NUL character, using {default!r}"
        return text, None

    def storable(self, raw: object) -> bool | int | str | None:
        """``raw`` as a value this setting can store with the same meaning, or ``None``.

        Used when a value stored under an old key is carried over: a number is clamped
        into range and a choice is spelled as in :attr:`choices`, exactly as
        :meth:`coerce` reads them; a value of the wrong type gives ``None`` (the
        default applies, as it did for ``raw``).
        """
        value, problem = self.coerce(raw)
        if problem is None:
            return raw.strip().lower() if self.choices is not None and isinstance(raw, str) else value
        if (
            self.kind == "number"
            and isinstance(raw, (int, float))
            and not isinstance(raw, bool)
            and float(raw).is_integer()
        ):
            return value  # clamped into range
        return None


def _setting(name: str, **fields: Any) -> SettingSpec:
    """The setting ``<GROUP>.<name>``, which also answers to its key of version 1.0.0."""
    return SettingSpec(key=f"{GROUP}.{name}", aliases=(f"{LEGACY_GROUP}.{name}",), **fields)


SETTINGS: tuple[SettingSpec, ...] = (
    _setting(
        "captureOnStartup",
        attribute="capture_on_startup",
        kind="boolean",
        default=True,
        title="Capture on Startup",
        description="Start capturing log messages as soon as the plugin is loaded. "
        "When off, capture starts with Log Timeline > Resume Capture.",
    ),
    _setting(
        "capacity",
        attribute="capacity",
        kind="number",
        default=10_000,
        minimum=MIN_CAPACITY,
        maximum=MAX_CAPACITY,
        title="Timeline Capacity",
        description="Most entries kept in memory. When the timeline is full the oldest entries are evicted "
        "(lowering it evicts the oldest entries right away).",
    ),
    _setting(
        "minimumLevel",
        attribute="minimum_level",
        kind="string",
        default="info",
        choices=("debug", "info", "warning", "error", "alert"),
        choice_descriptions=(
            "Debug and above (Binary Ninja then formats debug messages, which can slow analysis down)",
            "Info and above",
            "Warnings and above",
            "Errors and alerts",
            "Alerts only",
        ),
        canonical=normalize_level,
        title="Minimum Level",
        description="Messages below this level are not captured.",
    ),
    _setting(
        "includeStackTraces",
        attribute="include_stack_traces",
        kind="boolean",
        default=True,
        title="Show Stack Traces",
        description="Show the stack trace Binary Ninja attaches to some messages in reports, text exports and a "
        "text log file. Traces are always captured and kept in CSV, JSON and JSON Lines exports.",
    ),
    _setting(
        "timestampFormat",
        attribute="timestamp_format",
        kind="string",
        default="local",
        choices=TIMESTAMP_FORMATS,
        choice_descriptions=(
            "Local time with its UTC offset, e.g. 2026-11-29T18:21:03.123+01:00",
            "UTC, e.g. 2026-11-29T17:21:03.123Z",
            "Seconds since Log Timeline started (saved timelines: since their first entry), e.g. +12.345s",
        ),
        title="Timestamp Format",
        description="How timestamps are shown in timeline reports and text exports.",
    ),
    _setting(
        "timestampPrecision",
        attribute="timestamp_precision",
        kind="string",
        default="milliseconds",
        choices=TIMESTAMP_PRECISIONS,
        choice_descriptions=(
            "Three decimals, e.g. 18:21:03.123",
            "Six decimals, e.g. 18:21:03.123456 (tells apart messages logged within the same millisecond)",
        ),
        title="Timestamp Precision",
        description="Decimals of the seconds in reports and text exports (a text log file always has microseconds).",
    ),
    _setting(
        "showThreads",
        attribute="show_threads",
        kind="boolean",
        default=False,
        title="Show Thread IDs",
        description="Show the id of the thread that logged each message (e.g. T1234) in reports, text exports "
        "and a text log file. The id is always captured and kept in CSV, JSON and JSON Lines exports.",
    ),
    _setting(
        "reportLimit",
        attribute="report_limit",
        kind="number",
        default=10_000,
        minimum=MIN_REPORT_LIMIT,
        maximum=MAX_REPORT_LIMIT,
        title="Report Entry Limit",
        description="Most entries shown in one timeline report (the newest matching ones). Exports are not limited.",
    ),
    _setting(
        "fileSink.enabled",
        attribute="file_sink_enabled",
        kind="boolean",
        default=False,
        title="Write Log File",
        description="Also append every captured entry to a size-capped, rotating log file.",
    ),
    _setting(
        "fileSink.path",
        attribute="file_sink_path",
        kind="string",
        default="",
        title="Log File Path",
        description="Empty: log-timeline/timeline.log (timeline.jsonl for JSON Lines) in the Binary Ninja user folder. "
        "A relative path is relative to the Binary Ninja user folder. "
        "When another Binary Ninja process already writes the file, this one writes <name>.<process id> next to it.",
    ),
    _setting(
        "fileSink.format",
        attribute="file_sink_format",
        kind="string",
        default="text",
        choices=LINE_FORMATS,
        choice_descriptions=(
            "Formatted text, as in timeline reports (opens again with the precision it was written with)",
            "JSON Lines: one JSON object per entry, opens again exactly",
        ),
        title="Log File Format",
        description="Record format of the log file. Both formats can be opened with Open Saved Timeline.",
    ),
    _setting(
        "fileSink.maxBytes",
        attribute="file_sink_max_bytes",
        kind="number",
        default=5 * 1024 * 1024,
        minimum=MIN_MAX_SIZE,
        maximum=MAX_MAX_SIZE,
        title="Log File Size Limit",
        description="Rotate the log file before a record would make it larger than this many bytes.",
    ),
    _setting(
        "fileSink.rotationCount",
        attribute="file_sink_rotation_count",
        kind="number",
        default=3,
        minimum=0,
        maximum=MAX_ROTATION_COUNT,
        title="Log File Backups",
        description="Numbered backups to keep (.1 is the newest). 0 truncates the file instead of keeping backups.",
    ),
)


@dataclass(frozen=True)
class Config:
    """Validated plugin configuration (field defaults equal the setting defaults)."""

    capture_on_startup: bool = True
    capacity: int = 10_000
    minimum_level: str = "INFO"
    include_stack_traces: bool = True
    timestamp_format: str = "local"
    timestamp_precision: str = "milliseconds"
    show_threads: bool = False
    report_limit: int = 10_000
    file_sink_enabled: bool = False
    file_sink_path: str = ""
    file_sink_format: str = "text"
    file_sink_max_bytes: int = 5 * 1024 * 1024
    file_sink_rotation_count: int = 3
    problems: tuple[str, ...] = field(default=(), compare=False)

    @classmethod
    def from_values(cls, values: Mapping[str, object]) -> Config:
        """A valid configuration from stored values keyed by full setting key.

        Missing keys take their default silently; invalid values are corrected and
        listed in :attr:`problems`.
        """
        chosen: dict[str, Any] = {}
        problems = []
        for spec in SETTINGS:
            if spec.key not in values:
                continue
            value, problem = spec.coerce(values[spec.key])
            if problem is not None:
                problems.append(problem)
            chosen[spec.attribute] = value
        return cls(problems=tuple(problems), **chosen)
