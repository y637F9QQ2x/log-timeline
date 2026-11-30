"""Test configuration: the fake ``binaryninja`` package must win over any real one."""

from __future__ import annotations

import os
import sys

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TESTS_DIR)
FAKE_DIR = os.path.join(TESTS_DIR, "fake_binaryninja")

# This runs before any test module imports the plugin: the fake goes first on
# sys.path and every real binaryninja module that may already be loaded is dropped.
for _path in (TESTS_DIR, REPO_ROOT, FAKE_DIR):
    while _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)
for _name in [name for name in sys.modules if name == "binaryninja" or name.startswith("binaryninja.")]:
    del sys.modules[_name]

import binaryninja  # noqa: E402  (the fake, by construction)
import pytest  # noqa: E402

assert getattr(binaryninja, "FAKE", False), "the real binaryninja module was imported"
assert os.path.abspath(binaryninja.__file__).startswith(FAKE_DIR), binaryninja.__file__


@pytest.fixture(autouse=True)
def _fresh_fake_api(tmp_path):
    """Every test starts with an empty fake API and a private Binary Ninja user folder."""
    binaryninja.reset()
    binaryninja.set_user_directory(str(tmp_path / "bn-user"))
    yield
    binaryninja.reset()


@pytest.fixture
def bn():
    return binaryninja


class FakeClock:
    """A deterministic clock: every call returns the next timestamp."""

    def __init__(self, start: float = 1_700_000_000.0, step: float = 0.25) -> None:
        self.now = start
        self.step = step
        self.calls = 0

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        self.calls += 1
        return value


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
