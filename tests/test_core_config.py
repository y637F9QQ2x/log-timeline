"""The settings schema and validation of stored setting values."""

from __future__ import annotations

import dataclasses
import json

import pytest

from log_timeline.core.config import GROUP, LEGACY_GROUP, SETTINGS, TIMESTAMP_FORMATS, Config, SettingSpec
from log_timeline.core.models import LEVELS
from log_timeline.core.ringbuffer import MAX_CAPACITY
from log_timeline.core.logrecords import LINE_FORMATS

SPECS = {spec.attribute: spec for spec in SETTINGS}


def test_every_config_field_has_exactly_one_setting():
    fields = [field.name for field in dataclasses.fields(Config) if field.name != "problems"]
    assert sorted(fields) == sorted(SPECS)
    keys = [spec.key for spec in SETTINGS]
    assert len(keys) == len(set(keys))
    assert all(key.startswith(GROUP + ".") for key in keys)


def test_defaults_agree_with_the_config_defaults():
    defaults = Config()
    for spec in SETTINGS:
        assert spec.default_value == getattr(defaults, spec.attribute), spec.key
        assert spec.coerce(spec.default) == (spec.default_value, None), spec.key


def test_schemas_are_valid_binary_ninja_settings_json():
    for spec in SETTINGS:
        schema = json.loads(json.dumps(spec.schema()))
        assert {"title", "type", "default", "description", "ignore"} <= set(schema)
        assert schema["type"] in ("boolean", "number", "string")
        assert schema["ignore"] == ["SettingsProjectScope", "SettingsResourceScope"]
        if "enum" in schema:
            assert schema["default"] in schema["enum"]
            assert len(schema["enumDescriptions"]) == len(schema["enum"])
        if schema["type"] == "number":
            assert schema["minValue"] <= schema["default"] <= schema["maxValue"]
        assert schema["title"] and schema["description"].endswith(".")


def test_enumerations():
    assert SPECS["minimum_level"].choices == tuple(level.lower() for level in LEVELS)
    assert SPECS["timestamp_format"].choices == TIMESTAMP_FORMATS
    assert SPECS["file_sink_format"].choices == LINE_FORMATS
    assert SPECS["capacity"].maximum == MAX_CAPACITY


def test_valid_values_are_taken_as_they_are():
    values = {
        f"{GROUP}.captureOnStartup": False,
        f"{GROUP}.capacity": 500,
        f"{GROUP}.minimumLevel": "warning",
        f"{GROUP}.includeStackTraces": False,
        f"{GROUP}.timestampFormat": "relative",
        f"{GROUP}.reportLimit": 250,
        f"{GROUP}.fileSink.enabled": True,
        f"{GROUP}.fileSink.path": "  /tmp/x.log  ",
        f"{GROUP}.fileSink.format": "jsonl",
        f"{GROUP}.fileSink.maxBytes": 4096,
        f"{GROUP}.fileSink.rotationCount": 0,
    }
    config = Config.from_values(values)
    assert config == Config(
        capture_on_startup=False,
        capacity=500,
        minimum_level="WARNING",
        include_stack_traces=False,
        timestamp_format="relative",
        report_limit=250,
        file_sink_enabled=True,
        file_sink_path="/tmp/x.log",
        file_sink_format="jsonl",
        file_sink_max_bytes=4096,
        file_sink_rotation_count=0,
    )
    assert config.problems == ()


def test_missing_values_take_the_defaults_silently():
    config = Config.from_values({})
    assert config == Config() and config.problems == ()


def test_choices_are_case_insensitive():
    config = Config.from_values({f"{GROUP}.minimumLevel": " ERROR ", f"{GROUP}.timestampFormat": "UTC"})
    assert (config.minimum_level, config.timestamp_format) == ("ERROR", "utc")


@pytest.mark.parametrize(
    "key, raw, expected, problem",
    [
        ("capacity", 5, 100, "out of range, using 100"),
        ("capacity", 10**9, MAX_CAPACITY, "out of range"),
        ("capacity", 250.0, 250, None),
        ("capacity", 250.5, 10_000, "expected a whole number"),
        ("capacity", float("nan"), 10_000, "expected a whole number"),
        ("capacity", float("inf"), 10_000, "expected a whole number"),
        ("capacity", "500", 10_000, "expected a whole number"),
        ("capacity", True, 10_000, "expected a whole number"),
        ("fileSink.rotationCount", -3, 0, "out of range"),
        ("fileSink.maxBytes", 10**30, 1 << 30, "out of range"),
        ("captureOnStartup", "yes", True, "expected true or false"),
        ("captureOnStartup", 1, True, "expected true or false"),
        ("minimumLevel", "verbose", "INFO", "unknown value 'verbose'"),
        ("minimumLevel", 3, "INFO", "expected text"),
        ("timestampFormat", "iso", "local", "unknown value"),
        ("fileSink.format", "csv", "text", "unknown value"),
        ("fileSink.path", "a\x00b", "", "NUL"),
        ("fileSink.path", None, "", "expected text"),
    ],
)
def test_invalid_values_are_corrected_and_reported(key, raw, expected, problem):
    spec = next(spec for spec in SETTINGS if spec.key == f"{GROUP}.{key}")
    config = Config.from_values({spec.key: raw})
    assert getattr(config, spec.attribute) == expected
    if problem is None:
        assert config.problems == ()
    else:
        assert len(config.problems) == 1
        assert config.problems[0].startswith(spec.key + ": ")
        assert problem in config.problems[0]


def test_problems_do_not_affect_equality():
    assert Config.from_values({f"{GROUP}.capacity": 5}) == Config(capacity=100)


def test_spec_without_bounds_or_canonical_form():
    spec = SettingSpec(key="g.n", attribute="n", kind="number", default=1, title="N", description="N.")
    assert spec.coerce(10**20) == (10**20, None)
    assert "minValue" not in spec.schema()
    choice = SettingSpec(key="g.c", attribute="c", kind="string", default="a", title="C", description="C.", choices=("a", "b"))
    assert choice.coerce("B") == ("b", None)
    assert choice.default_value == "a"
    assert spec.aliases == () and "aliases" not in spec.schema()


# ------------------------------------------------------- settings of 1.0.0


def test_the_settings_group_is_the_package_name():
    assert GROUP == "log_timeline" and LEGACY_GROUP == "logTimeline"
    assert all(spec.key.startswith(GROUP + ".") for spec in SETTINGS)


def test_every_setting_aliases_its_key_of_version_1_0_0():
    for spec in SETTINGS:
        name = spec.key[len(GROUP) + 1 :]
        assert spec.aliases == (f"{LEGACY_GROUP}.{name}",), spec.key
        assert spec.schema()["aliases"] == [f"{LEGACY_GROUP}.{name}"]
    # The keys 1.0.0 registered, so that every value a user saved is carried over.
    assert {alias for spec in SETTINGS for alias in spec.aliases} == {
        "logTimeline.captureOnStartup",
        "logTimeline.capacity",
        "logTimeline.minimumLevel",
        "logTimeline.includeStackTraces",
        "logTimeline.timestampFormat",
        "logTimeline.timestampPrecision",
        "logTimeline.showThreads",
        "logTimeline.reportLimit",
        "logTimeline.fileSink.enabled",
        "logTimeline.fileSink.path",
        "logTimeline.fileSink.format",
        "logTimeline.fileSink.maxBytes",
        "logTimeline.fileSink.rotationCount",
    }


@pytest.mark.parametrize(
    "key, raw, stored",
    [
        ("capacity", 500, 500),
        ("capacity", 250.0, 250),
        ("capacity", 5, 100),  # clamped, as reading it does
        ("capacity", 10**9, MAX_CAPACITY),
        ("capacity", 250.5, None),  # not a whole number: the default applies, as before
        ("capacity", float("inf"), None),
        ("capacity", "500", None),
        ("capacity", True, None),
        ("captureOnStartup", False, False),
        ("captureOnStartup", 1, None),
        ("minimumLevel", " Warning ", "warning"),  # spelled as the schema's enum
        ("minimumLevel", "verbose", None),
        ("timestampFormat", "UTC", "utc"),
        ("fileSink.path", "  /var/log/t.log  ", "/var/log/t.log"),
        ("fileSink.path", "a\x00b", None),
        ("fileSink.path", None, None),
    ],
)
def test_values_of_old_keys_are_stored_with_the_same_meaning(key, raw, stored):
    spec = next(spec for spec in SETTINGS if spec.key == f"{GROUP}.{key}")
    assert spec.storable(raw) == stored
    if stored is not None:
        if spec.choices is not None:
            assert stored in spec.choices
        # Reading the stored value gives the configuration the old value gave.
        assert getattr(Config.from_values({spec.key: stored}), spec.attribute) == getattr(
            Config.from_values({spec.key: raw}), spec.attribute
        )
