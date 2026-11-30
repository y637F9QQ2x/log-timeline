"""plugin.json and the repository files must satisfy the Binary Ninja extension rules."""

from __future__ import annotations

import json
import os
import re

import pytest

from log_timeline import __version__
from log_timeline import plugin
from log_timeline.core.config import SETTINGS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

REQUIRED: dict[str, type] = {
    "pluginmetadataversion": int,
    "name": str,
    "type": list,
    "api": list,
    "description": str,
    "longdescription": str,
    "license": dict,
    "platforms": list,
    "installinstructions": dict,
    "dependencies": dict,
    "version": str,
    "author": str,
    "minimumbinaryninjaversion": int,
}
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
ALLOWED_TYPES = {"core", "ui", "architecture", "binaryview", "helper", "sync"}
FORBIDDEN_NAME_WORDS = ("binary ninja", "binja", "plugin", "extension")
PLATFORMS = ["Darwin", "Linux", "Windows"]


@pytest.fixture(scope="module")
def manifest() -> dict:
    with open(os.path.join(ROOT, "plugin.json"), encoding="utf-8") as handle:
        return json.load(handle)


def _read(name: str) -> str:
    with open(os.path.join(ROOT, name), encoding="utf-8", newline="") as handle:
        return handle.read()


def test_required_keys_and_types(manifest):
    for key, kind in REQUIRED.items():
        assert key in manifest, f"missing key {key}"
        value = manifest[key]
        assert isinstance(value, kind) and not isinstance(value, bool), f"{key} has type {type(value).__name__}"
    assert set(manifest) == set(REQUIRED), "unexpected keys in plugin.json"


def test_metadata_version(manifest):
    assert manifest["pluginmetadataversion"] == 2


def test_api(manifest):
    assert manifest["api"] == ["python3"]


def test_types(manifest):
    types = manifest["type"]
    assert types and set(types) <= ALLOWED_TYPES
    assert len(types) == len(set(types)) and all(isinstance(item, str) for item in types)
    assert types == ["helper"]


def test_version(manifest):
    version = manifest["version"]
    assert VERSION_RE.fullmatch(version)
    assert version == "1.0.0" == __version__


def test_name(manifest):
    name = manifest["name"]
    assert 1 <= len(name) <= 64 and name.strip() == name
    lowered = name.lower()
    for word in FORBIDDEN_NAME_WORDS:
        assert word not in lowered, f"the name must not contain {word!r}"
    assert name == "Log Timeline"


def test_descriptions(manifest):
    description = manifest["description"]
    assert 0 < len(description) <= 50 and "\n" not in description and description.strip() == description
    assert description == "Timestamped filterable log console"
    long = manifest["longdescription"]
    assert isinstance(long, str) and 200 <= len(long) <= 2000 and long.strip() == long
    for command in ("Show Timeline", "Set Filter...", "Open Saved Timeline...", "Open Log File History"):
        assert command in long, command  # the Extension Manager shows it: name the main commands


def test_platforms_and_install_instructions(manifest):
    assert manifest["platforms"] == PLATFORMS
    instructions = manifest["installinstructions"]
    assert sorted(instructions) == PLATFORMS
    assert all(isinstance(text, str) and text.strip() for text in instructions.values())


def test_license_matches_the_license_file(manifest):
    license_info = manifest["license"]
    assert set(license_info) == {"name", "text"} and license_info["name"] == "MIT"
    on_disk = _read("LICENSE").replace("\r\n", "\n")
    assert license_info["text"].replace("\r\n", "\n") == on_disk
    assert on_disk.startswith("MIT License\n\nCopyright (c) 2026 Kazuma Matsumoto\n\nPermission is hereby granted")
    assert on_disk.endswith("OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\nSOFTWARE.\n")


def test_author_minimum_version_and_dependencies(manifest):
    assert manifest["author"] == "Kazuma Matsumoto"
    minimum = manifest["minimumbinaryninjaversion"]
    assert isinstance(minimum, int) and not isinstance(minimum, bool) and minimum == 10601
    assert manifest["dependencies"] == {}
    assert not os.path.exists(os.path.join(ROOT, "requirements.txt"))


def test_manifest_file_encoding():
    raw = _read("plugin.json")
    assert not raw.startswith("﻿") and raw.endswith("\n")
    json.loads(raw)


def test_repository_layout():
    for name in ("plugin.json", "LICENSE", "README.md", "__init__.py", ".gitignore", "pyproject.toml"):
        assert os.path.isfile(os.path.join(ROOT, name)), name
    for name in ("__init__.py", "plugin.py", "bn_adapter.py", "core/__init__.py"):
        assert os.path.isfile(os.path.join(ROOT, "log_timeline", name)), name
    for name in ("ringbuffer.py", "filters.py", "formatter.py", "exporters.py", "sink.py"):
        assert os.path.isfile(os.path.join(ROOT, "log_timeline", "core", name)), name
    assert os.path.isfile(os.path.join(ROOT, "tests", "fake_binaryninja", "binaryninja", "__init__.py"))


def test_gitignore_entries():
    entries = set(_read(".gitignore").split())
    assert {"__pycache__/", "*.pyc", ".pytest_cache/", "*.bndb", "dist/", "*.egg-info/", ".coverage"} <= entries


def test_pytest_configuration():
    text = _read("pyproject.toml")
    assert "[tool.pytest.ini_options]" in text
    assert 'testpaths = ["tests"]' in text
    assert 'addopts = "--import-mode=importlib -q"' in text


def menu_path(name: str) -> str:
    """How the menu shows a command: submenus as ``Export > Text...``."""
    return name.replace("\\", " > ")


def test_readme_documents_every_command_and_setting():
    readme = _read("README.md")
    for _, name, _, _, _ in plugin.COMMANDS:
        assert f"`{menu_path(name)}`" in readme, name
    assert "Export\\" not in readme  # never the internal registration path
    documented = set(
        re.findall(
            r"^\| `([^`]+)` \|",
            readme.split("## Commands", 1)[1].split("\n## ", 1)[0],
            re.MULTILINE,
        )
    )
    assert documented == {menu_path(name) for _, name, _, _, _ in plugin.COMMANDS}  # nothing undocumented, nothing invented
    for spec in SETTINGS:
        assert f"`{spec.key}`" in readme, spec.key
    keys = set(re.findall(r"`(logTimeline\.[A-Za-z.]+)`", readme))
    assert keys == {spec.key for spec in SETTINGS}


def test_readme_images_use_absolute_urls():
    for target in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", _read("README.md")):
        assert target.startswith("https://"), target
