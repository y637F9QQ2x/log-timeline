"""The entry point must work under whatever package name Binary Ninja chooses."""

from __future__ import annotations

import atexit
import importlib.util
import os
import sys
import uuid

import binaryninja as bn
import pytest

from log_timeline.core.config import GROUP, SETTINGS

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
