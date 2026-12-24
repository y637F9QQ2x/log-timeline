"""plugin.json and the repository files must satisfy the Binary Ninja extension rules."""

from __future__ import annotations

import hashlib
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
    assert version == "1.0.5" == __version__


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
    assert "minimum level" in long  # messages below it are not recorded: never claim "every message"
    assert "\n## Features\n" in long and "\n## Usage\n" in long  # shown instead of the README
    assert "Plugins > Log Timeline" in long and "Settings > Log Timeline" in long
    assert "](" not in long  # no links: a relative one (such as LICENSE) would break in the Extension Manager
    for _, name, _, _, _ in plugin.COMMANDS:
        assert name.split("\\")[0] in long, name  # every command (or its submenu) is named


def test_platforms_and_install_instructions(manifest):
    assert manifest["platforms"] == PLATFORMS
    instructions = manifest["installinstructions"]
    assert sorted(instructions) == PLATFORMS
    assert all(isinstance(text, str) and text.strip() for text in instructions.values())
    assert all(text == "Install via the Extension Manager (Plugins > Manage Extensions)." for text in instructions.values())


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
    assert not raw.startswith("\ufeff") and raw.endswith("\n")
    json.loads(raw)


def test_manifest_bytes_are_lf_two_space_json():
    with open(os.path.join(ROOT, "plugin.json"), "rb") as handle:
        raw = handle.read()
    assert b"\r" not in raw and not raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8")
    assert text == json.dumps(json.loads(text), indent=2, ensure_ascii=False) + "\n"


def test_repository_layout():
    for name in ("plugin.json", "LICENSE", "README.md", "__init__.py", ".gitignore", ".gitattributes", "pyproject.toml"):
        assert os.path.isfile(os.path.join(ROOT, name)), name
    for name in ("__init__.py", "plugin.py", "bn_adapter.py", "files.py", "core/__init__.py"):
        assert os.path.isfile(os.path.join(ROOT, "log_timeline", name)), name
    for name in ("ringbuffer.py", "filters.py", "formatter.py", "exporters.py", "logrecords.py"):
        assert os.path.isfile(os.path.join(ROOT, "log_timeline", "core", name)), name
    assert not os.path.exists(os.path.join(ROOT, "log_timeline", "core", "sink.py"))  # the file I/O left the core
    assert os.path.isfile(os.path.join(ROOT, "tests", "fake_binaryninja", "binaryninja", "__init__.py"))


def test_gitattributes_forces_lf():
    assert _read(".gitattributes").split("\n")[0] == "* text=auto eol=lf"


def test_gitignore_entries():
    entries = set(_read(".gitignore").split())
    assert {"__pycache__/", "*.pyc", ".pytest_cache/", "*.bndb", "dist/", "*.egg-info/", ".coverage"} <= entries


def test_pytest_configuration():
    text = _read("pyproject.toml")
    assert "[tool.pytest.ini_options]" in text
    assert 'testpaths = ["tests"]' in text
    assert 'addopts = "--import-mode=importlib -q"' in text
    assert "fail_under = 90" in text
    assert '"log_timeline/files.py"' in text  # the file I/O outside the core is held to the same bar


def test_ci_runs_the_full_matrix_and_release_uses_the_vector35_action():
    ci = _read(os.path.join(".github", "workflows", "ci.yml"))
    for needle in (
        "ubuntu-latest",
        "windows-latest",
        '"3.10"',
        '"3.11"',
        '"3.12"',
        '"3.13"',
        "fail-fast: false",
        "coverage run",
        "coverage report",
    ):
        assert needle in ci, needle
    assert "macos" not in ci.lower()  # the matrix is Linux and Windows only
    release = _read(os.path.join(".github", "workflows", "release.yml"))
    assert "Vector35/plugin_actions@v1" in release and "workflow_dispatch" in release
    readme = _read("README.md")
    assert "on Python 3.10 to 3.13 on Linux and Windows." in readme and "macOS" not in readme


def test_every_wall_clock_assertion_is_opt_in():
    # An elapsed-time bound is machine-dependent: it runs only with LOG_TIMELINE_PERF set.
    clocked = re.compile(r"^\s*assert .*(?:time\.(?:monotonic|perf_counter|process_time)\(\) - |< ALGORITHMIC_BOUND)")
    tests = os.path.join(ROOT, "tests")
    for name in sorted(os.listdir(tests)):
        if not name.endswith(".py"):
            continue
        lines = _read(os.path.join("tests", name)).splitlines()
        for number, line in enumerate(lines):
            if clocked.search(line):
                assert 'os.environ.get("LOG_TIMELINE_PERF")' in lines[number - 1], f"{name}:{number + 1}"
    assert "| `LOG_TIMELINE_PERF` |" in _read("README.md")  # documented with the other test variables


def menu_path(name: str) -> str:
    """How the menu shows a command: submenus as ``Export > Text...``."""
    return name.replace("\\", " > ")


def test_readme_documents_every_command_and_setting():
    readme = _read("README.md")
    for _, name, _, _, _ in plugin.COMMANDS:
        assert f"`Plugins > Log Timeline > {menu_path(name)}`" in readme, name  # the full menu path
    assert "Export\\" not in readme  # never the internal registration path
    documented = set(
        re.findall(
            r"^\| `([^`]+)` \|",
            readme.split("## Commands", 1)[1].split("\n## ", 1)[0],
            re.MULTILINE,
        )
    )
    # nothing undocumented, nothing invented
    assert documented == {f"Plugins > Log Timeline > {menu_path(name)}" for _, name, _, _, _ in plugin.COMMANDS}
    for spec in SETTINGS:
        assert f"`{spec.key}`" in readme, spec.key
    keys = set(re.findall(r"`(log_timeline\.[A-Za-z.]+)`", readme))
    assert keys == {spec.key for spec in SETTINGS}
    settings_section = readme.split("\n## Settings\n", 1)[1].split("\n## ", 1)[0]
    for spec in SETTINGS:
        assert f"| `{spec.key}` | {spec.title} |" in settings_section, spec.key  # the title the Settings view shows


def test_readme_has_the_required_sections():
    readme = _read("README.md")
    for heading in ("## Installation", "## Commands", "## Settings", "## Limitations", "## Prior art", "## Development"):
        assert f"\n{heading}\n" in readme, heading
    prior_art = readme.split("## Prior art", 1)[1].split("\n## ", 1)[0]
    assert "log_to_file" in prior_art and "Log pane" in prior_art  # what Binary Ninja itself already offers
    development = readme.split("## Development", 1)[1].split("\n## ", 1)[0]
    assert "| `BN_API_PATH` |" in development  # the opt-in environment variables are listed in a table


def _section(readme: str, heading: str) -> str:
    return readme.split(f"\n{heading}\n", 1)[1].split("\n## ", 1)[0]


def test_prior_art_credits_each_related_project_humbly():
    prior_art = _section(_read("README.md"), "## Prior art")
    flat = " ".join(prior_art.split())
    for credited in (
        "Vector 35",
        "binaryninja-api",
        "MIT License",
        "lnav",
        "Timothy Stack",
        "BSD 2-Clause License",
        "logrotate",
        "GPL-2.0",
        "RotatingFileHandler",
        "Python Software Foundation License",
        "RFC 4180",
        "RFC 8259",
        "JSON Lines",
        "RFC 3339",
        "OWASP",
    ):
        assert credited in flat, credited
    assert "No code from these projects is used; this implementation follows the public" in flat
    assert "not affiliated with or endorsed by Vector 35" in flat
    # No claims of superiority and nothing said against another tool.
    lowered = flat.lower()
    for claim in ("the first", "the only", "best", "better", "faster", "superior", "unlike", "outperform"):
        assert not re.search(rf"\b{claim}\b", lowered), claim


def test_license_section_names_the_third_party_files():
    readme = _read("README.md")
    license_section = " ".join(_section(readme, "## License").split())
    assert license_section.startswith("MIT, see [LICENSE](LICENSE).")
    assert "Kazuma Matsumoto" not in readme  # formal metadata only (LICENSE, plugin.json)
    assert "`.github/workflows/release.yml` is an unmodified copy" in license_section
    assert "sample_plugin" in license_section and "MIT License" in license_section
    assert "`tests/fake_binaryninja`" in license_section and "binaryninja-api" in license_section


RELEASE_WORKFLOW_SHA256 = "68f366e96aee8bb3f79545ea9ba25f37acab6c57f3dea10bbe68af89acd4b53e"
"""SHA-256 of Vector 35's sample_plugin ``.github/workflows/release.yml`` (LF line endings)."""


def test_the_shipped_copy_of_the_release_workflow_is_unmodified():
    """The third-party notice says "unmodified": hold the file to it."""
    raw = _read(os.path.join(".github", "workflows", "release.yml")).replace("\r\n", "\n").encode("utf-8")
    assert hashlib.sha256(raw).hexdigest() == RELEASE_WORKFLOW_SHA256


PERSONAL_PATH = re.compile(r"(?i)\b[a-z]:[\\/]+(users|tools)\b|/home/[a-z]|/Users/[A-Za-z]|appdata[\\/]")
"""A user's or this machine's own folders: no shipped file may name one."""


def test_no_shipped_file_contains_a_personal_or_machine_path():
    checked = 0
    for directory, subdirectories, files in os.walk(ROOT):
        subdirectories[:] = [
            name for name in subdirectories if name not in {".git", "__pycache__", ".pytest_cache", "htmlcov"}
        ]
        for name in files:
            if name.startswith(".coverage") or name.endswith(".pyc"):
                continue  # generated by the test tools, never shipped
            path = os.path.join(directory, name)
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            checked += 1
            assert not PERSONAL_PATH.search(text), os.path.relpath(path, ROOT)
    assert checked > 40


ATTRIBUTION_PHRASES = ("co-authored" + "-by", "generated " + "with " + "cla" + "ude", "anthro" + "pic", "cla" + "ude", "chat" + "gpt")
"""Spelled in pieces so that this file does not contain them itself."""


def test_no_ai_wording_in_the_shipped_text():
    for name in ("README.md", "plugin.json", "pyproject.toml"):
        lowered = _read(name).lower()
        for phrase in ATTRIBUTION_PHRASES:
            assert phrase not in lowered, f"{name} mentions {phrase!r}"


def test_readme_images_use_absolute_urls():
    for target in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", _read("README.md")):
        assert target.startswith("https://"), target
