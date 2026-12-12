"""The entry point must work under whatever package name Binary Ninja chooses."""

from __future__ import annotations

import atexit
import importlib.util
import json
import os
import sys
import uuid

import binaryninja as bn
import pytest

from log_timeline.core.config import GROUP, LEGACY_GROUP, SETTINGS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXPECTED_COMMANDS = {
    "Log Timeline\\Show Timeline": "global",
    "Log Timeline\\Show Timeline for Current View": "view",
    "Log Timeline\\Show New Entries": "global",
    "Log Timeline\\Set Filter...": "global",
    "Log Timeline\\Clear Filter": "global",
    "Log Timeline\\Pause Capture": "global",
    "Log Timeline\\Resume Capture": "global",
    "Log Timeline\\Clear Captured Entries...": "global",
    "Log Timeline\\Restart Log File": "global",
    "Log Timeline\\Export\\Text...": "global",
    "Log Timeline\\Export\\CSV...": "global",
    "Log Timeline\\Export\\JSON...": "global",
    "Log Timeline\\Export\\JSON Lines...": "global",
    "Log Timeline\\Export for Current View\\Text...": "view",
    "Log Timeline\\Export for Current View\\CSV...": "view",
    "Log Timeline\\Export for Current View\\JSON...": "view",
    "Log Timeline\\Export for Current View\\JSON Lines...": "view",
    "Log Timeline\\Open Saved Timeline...": "global",
    "Log Timeline\\Open Log File History": "global",
}


def _load_root(name: str):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(ROOT, "__init__.py"), submodule_search_locations=[ROOT]
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _plugin(package_name: str):
    return sys.modules[f"{package_name}.log_timeline.plugin"]


@pytest.fixture
def package_name(monkeypatch):
    exits: list = []
    monkeypatch.setattr(atexit, "register", exits.append)
    name = "installed_" + uuid.uuid4().hex[:12]
    yield name
    module = sys.modules.get(f"{name}.log_timeline.plugin")
    if module is not None and module.controller() is not None:
        module.controller().shutdown()
    for key in [key for key in sys.modules if key == name or key.startswith(name + ".")]:
        del sys.modules[key]


def test_registers_under_a_random_package_name(package_name):
    _load_root(package_name)
    entries = bn.PluginCommand.registered
    assert {entry["name"]: entry["kind"] for entry in entries} == EXPECTED_COMMANDS
    assert len(entries) == len(EXPECTED_COMMANDS)
    plugin = _plugin(package_name)
    assert plugin._REGISTERED is True
    assert bn.Settings.groups == {GROUP: "Log Timeline"}
    assert set(bn.Settings.schema) == {spec.key for spec in SETTINGS}
    assert len(bn._binaryninjacore.listeners) == 1  # capture started at load time
    # The modules really live under the random name: nothing hardcodes the package.
    for module in ("log_timeline.plugin", "log_timeline.bn_adapter", "log_timeline.core.importers", "log_timeline.core.ringbuffer"):
        assert f"{package_name}.{module}" in sys.modules
    assert plugin.__name__ == f"{package_name}.log_timeline.plugin"
    bn.log_info("captured under any package name")
    assert plugin.controller().buffer.entries()[-1].message == "captured under any package name"
    assert not bn.log.find("warn") and not bn.log.find("error")


def test_settings_saved_by_version_1_0_0_are_carried_over_on_load(package_name):
    # The user settings of 1.0.0: values under the old group, which nothing registers any more.
    bn.Settings.values.update({"logTimeline.capacity": 500, "logTimeline.minimumLevel": "warning"})
    _load_root(package_name)
    config = _plugin(package_name).controller().config
    assert (config.capacity, config.minimum_level) == (500, "WARNING")
    assert bn.Settings.groups == {GROUP: "Log Timeline"}  # the old group is not shown in the Settings view
    assert not bn.log.find("warn") and not bn.log.find("error")
    assert not bn.log.find("info", "carried over")  # Binary Ninja did it through the aliases


def test_old_keys_still_registered_are_carried_over_and_reported_once(package_name):
    bn.Settings.honor_aliases = False  # a build that ignores the aliases
    settings = bn.Settings()
    settings.register_group(LEGACY_GROUP, "Log Timeline")  # an older copy of the plugin loaded first
    capacity = next(spec for spec in SETTINGS if spec.attribute == "capacity")
    schema = capacity.schema()
    del schema["aliases"]
    settings.register_setting(capacity.aliases[0], json.dumps(schema))
    bn.Settings.values[capacity.aliases[0]] = 750
    _load_root(package_name)
    assert _plugin(package_name).controller().config.capacity == 750
    assert bn.log.find("info", f"Settings carried over from {LEGACY_GROUP}.*: {GROUP}.capacity")
    other = package_name + "_again"
    try:
        _load_root(other)  # a second load finds nothing left to carry over
        assert _plugin(other).controller().config.capacity == 750
        assert len(bn.log.find("info", "carried over")) == 1
    finally:
        module = sys.modules.get(f"{other}.log_timeline.plugin")
        if module is not None and module.controller() is not None:
            module.controller().shutdown()
        for key in [key for key in sys.modules if key == other or key.startswith(other + ".")]:
            del sys.modules[key]


def test_second_register_call_is_a_no_op(package_name):
    _load_root(package_name)
    plugin = _plugin(package_name)
    registered = list(bn.PluginCommand.registered)
    schema = dict(bn.Settings.schema)
    listeners = list(bn._binaryninjacore.listeners)
    controller = plugin.controller()
    assert plugin.register() is False
    assert plugin.register() is False
    assert bn.PluginCommand.registered == registered
    assert bn.Settings.schema == schema
    assert bn._binaryninjacore.listeners == listeners
    assert plugin.controller() is controller


def test_missing_binaryninja_is_tolerated(package_name, monkeypatch):
    monkeypatch.setitem(sys.modules, "binaryninja", None)
    _load_root(package_name)  # the ImportError is swallowed by the entry point
    assert bn.PluginCommand.registered == []
    assert bn._binaryninjacore.listeners == []


def test_import_errors_inside_the_plugin_are_not_hidden(package_name, monkeypatch):
    # Inside Binary Ninja a broken plugin module must show up in the log, not silently drop the commands.
    monkeypatch.setitem(sys.modules, f"{package_name}.log_timeline.core.logrecords", None)
    with pytest.raises(ImportError, match="core.logrecords"):
        _load_root(package_name)
    assert bn.PluginCommand.registered == []
    assert bn._binaryninjacore.listeners == []


def test_registered_callbacks_are_guarded(package_name):
    _load_root(package_name)
    for entry in bn.PluginCommand.registered:
        assert hasattr(entry["action"], "__wrapped__"), entry["name"]
        if entry["is_valid"] is not None:
            assert hasattr(entry["is_valid"], "__wrapped__"), entry["name"]
            args = (object(),) if entry["kind"] == "view" else ()
            assert isinstance(entry["is_valid"](*args), bool)
    view_command = bn.PluginCommand.find("Log Timeline\\Show Timeline for Current View")
    view_command["action"](object())  # a view without a session is reported, never raised
    assert bn.message_boxes[-1]["text"] == "This view has no log session."
    assert not bn.log.find("error", "Unexpected error")


def test_every_load_has_its_own_state(package_name):
    _load_root(package_name)
    other = package_name + "_second"
    try:
        _load_root(other)
        assert _plugin(other).controller() is not _plugin(package_name).controller()
        assert len(bn._binaryninjacore.listeners) == 2
    finally:
        module = sys.modules.get(f"{other}.log_timeline.plugin")
        if module is not None and module.controller() is not None:
            module.controller().shutdown()
        for key in [key for key in sys.modules if key == other or key.startswith(other + ".")]:
            del sys.modules[key]


def test_shutdown_is_registered_with_atexit(package_name, monkeypatch):
    exits: list = []
    monkeypatch.setattr(atexit, "register", exits.append)
    _load_root(package_name)
    plugin = _plugin(package_name)
    assert exits == [plugin.controller().shutdown]
    exits[0]()
    assert bn._binaryninjacore.listeners == []
