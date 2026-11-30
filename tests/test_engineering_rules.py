"""Static checks of the repository's engineering rules."""

from __future__ import annotations

import ast
import importlib
import os
import sys
from types import MappingProxyType, ModuleType

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = os.path.join(ROOT, "log_timeline")


def _python_files(base: str) -> list[str]:
    found = []
    for directory, subdirectories, files in os.walk(base):
        subdirectories[:] = [name for name in subdirectories if name != "__pycache__"]
        found.extend(os.path.join(directory, name) for name in files if name.endswith(".py"))
    return sorted(found)


PACKAGE_FILES = [os.path.join(ROOT, "__init__.py")] + _python_files(PACKAGE)
CORE_FILES = _python_files(os.path.join(PACKAGE, "core"))
TEST_FILES = _python_files(os.path.join(ROOT, "tests"))
BINARY_NINJA_FILES = {os.path.join(PACKAGE, "bn_adapter.py"), os.path.join(PACKAGE, "plugin.py")}


def _rel(path: str) -> str:
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def _tree(path: str) -> ast.Module:
    with open(path, encoding="utf-8") as handle:
        return ast.parse(handle.read(), filename=path)


def _imports(tree: ast.AST) -> list[tuple[int, str, list[str]]]:
    """``(level, module, imported names)`` of every import statement."""
    result = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.extend((0, alias.name, []) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            result.append((node.level, node.module or "", [alias.name for alias in node.names]))
    return result


def _docstrings(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                ids.add(id(first.value))
    return ids


def test_the_file_lists_are_complete():
    names = {_rel(path) for path in PACKAGE_FILES}
    assert {
        "__init__.py",
        "log_timeline/__init__.py",
        "log_timeline/bn_adapter.py",
        "log_timeline/plugin.py",
        "log_timeline/core/__init__.py",
        "log_timeline/core/ringbuffer.py",
        "log_timeline/core/filters.py",
        "log_timeline/core/formatter.py",
        "log_timeline/core/exporters.py",
        "log_timeline/core/sink.py",
        "log_timeline/core/importers.py",
        "log_timeline/core/bytereader.py",
        "log_timeline/core/models.py",
        "log_timeline/core/errors.py",
        "log_timeline/core/config.py",
    } <= names
    assert CORE_FILES and TEST_FILES


@pytest.mark.parametrize("path", CORE_FILES, ids=_rel)
def test_core_imports_only_the_standard_library(path):
    for level, module, _ in _imports(_tree(path)):
        if level:
            continue
        top = module.split(".")[0]
        assert top != "binaryninja", f"{_rel(path)} imports binaryninja"
        assert top in sys.stdlib_module_names, f"{_rel(path)} imports the non-standard module {module}"


@pytest.mark.parametrize("path", PACKAGE_FILES, ids=_rel)
def test_package_imports_are_relative(path):
    for level, module, _ in _imports(_tree(path)):
        if level:
            continue
        top = module.split(".")[0]
        assert top != "log_timeline", f"{_rel(path)} imports the package by name"
        if top == "binaryninja":
            assert path in BINARY_NINJA_FILES, f"{_rel(path)} must not import binaryninja"
        else:
            assert top in sys.stdlib_module_names, f"{_rel(path)} imports {module}"


@pytest.mark.parametrize("path", PACKAGE_FILES, ids=_rel)
def test_the_package_name_is_never_hardcoded(path):
    tree = _tree(path)
    docstrings = _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            assert "log_timeline" not in node.value, f"{_rel(path)}:{node.lineno} hardcodes the package name"


def test_the_entry_point_has_the_required_shape():
    tree = _tree(os.path.join(ROOT, "__init__.py"))
    (handler,) = [node for node in tree.body if isinstance(node, ast.Try)]
    first, second = handler.body
    assert isinstance(first, ast.ImportFrom) and first.level == 1
    assert first.module == "log_timeline.plugin" and [(a.name, a.asname) for a in first.names] == [("register", "_r")]
    assert isinstance(second, ast.Expr) and isinstance(second.value, ast.Call) and second.value.func.id == "_r"
    (except_handler,) = handler.handlers
    assert isinstance(except_handler.type, ast.Name) and except_handler.type.id == "ImportError"
    assert [type(node).__name__ for node in except_handler.body] == ["Pass"]


DANGEROUS_CALLS = {"eval", "exec", "compile", "__import__", "breakpoint", "input", "print"}
DANGEROUS_MODULES = {
    "subprocess",
    "socket",
    "ssl",
    "urllib",
    "http",
    "ftplib",
    "smtplib",
    "telnetlib",
    "requests",
    "pickle",
    "marshal",
    "shelve",
    "ctypes",
    "multiprocessing",
    "webbrowser",
    "xmlrpc",
    "asyncio",
}
DANGEROUS_OS = {"system", "popen", "spawnl", "spawnv", "execv", "execl", "startfile", "fork", "kill"}


@pytest.mark.parametrize("path", PACKAGE_FILES, ids=_rel)
def test_no_dynamic_code_processes_network_or_printing(path):
    tree = _tree(path)
    for level, module, _ in _imports(tree):
        assert level or module.split(".")[0] not in DANGEROUS_MODULES, f"{_rel(path)} imports {module}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                assert func.id not in DANGEROUS_CALLS, f"{_rel(path)}:{node.lineno} calls {func.id}"
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "os":
                assert func.attr not in DANGEROUS_OS, f"{_rel(path)}:{node.lineno} calls os.{func.attr}"
        if isinstance(node, ast.ExceptHandler):
            assert node.type is not None, f"{_rel(path)}:{node.lineno} uses a bare except"


CLOCK_CALLS = {
    ("time", "time"),
    ("time", "time_ns"),
    ("time", "monotonic"),
    ("time", "localtime"),
    ("time", "gmtime"),
    ("datetime", "now"),
    ("datetime", "utcnow"),
    ("datetime", "today"),
    ("date", "today"),
}


@pytest.mark.parametrize("path", CORE_FILES, ids=_rel)
def test_core_is_deterministic(path):
    tree = _tree(path)
    for _, module, _ in _imports(tree):
        assert module.split(".")[0] not in {"random", "secrets", "uuid"}, f"{_rel(path)} imports {module}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            assert (node.value.id, node.attr) not in CLOCK_CALLS, f"{_rel(path)}:{node.lineno} reads the clock"
        assert not isinstance(node, ast.Global), f"{_rel(path)}:{node.lineno} uses global"


CORE_MODULES = [
    "log_timeline.core." + os.path.splitext(os.path.basename(path))[0]
    for path in CORE_FILES
    if not path.endswith("__init__.py")
]


@pytest.mark.parametrize("name", CORE_MODULES)
def test_core_has_no_module_level_mutable_state(name):
    module = importlib.import_module(name)
    for attribute, value in vars(module).items():
        if attribute.startswith("__") or isinstance(value, (ModuleType, type)) or callable(value):
            continue
        assert not isinstance(value, (list, dict, set, bytearray)), f"{name}.{attribute} is mutable"
        if isinstance(value, tuple):
            assert all(not isinstance(item, (list, dict, set, bytearray)) for item in value), f"{name}.{attribute}"
        assert not isinstance(value, MappingProxyType) or all(
            not isinstance(item, (list, dict, set)) for item in value.values()
        )


@pytest.mark.parametrize("path", PACKAGE_FILES, ids=_rel)
def test_no_mutable_default_arguments(path):
    for node in ast.walk(_tree(path)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for default in node.args.defaults + [d for d in node.args.kw_defaults if d is not None]:
                assert not isinstance(default, (ast.List, ast.Dict, ast.Set)), f"{_rel(path)}:{node.lineno}"


@pytest.mark.parametrize("path", PACKAGE_FILES + TEST_FILES, ids=_rel)
def test_sources_parse_with_the_python_310_grammar(path):
    with open(path, encoding="utf-8") as handle:
        ast.parse(handle.read(), filename=path, feature_version=(3, 10))


NEWER_NAMES = {
    ("typing", "Self"),
    ("typing", "override"),
    ("typing", "Never"),
    ("typing", "LiteralString"),
    ("typing", "assert_never"),
    ("typing", "reveal_type"),
    ("typing", "TypeVarTuple"),
    ("typing", "Unpack"),
    ("typing", "TypeIs"),
    ("typing", "ReadOnly"),
    ("datetime", "UTC"),
    ("itertools", "batched"),
    ("enum", "StrEnum"),
    ("contextlib", "chdir"),
    ("hashlib", "file_digest"),
    ("asyncio", "TaskGroup"),
    ("warnings", "deprecated"),
}


@pytest.mark.parametrize("path", PACKAGE_FILES + TEST_FILES, ids=_rel)
def test_no_apis_newer_than_python_310(path):
    tree = _tree(path)
    for _, module, names in _imports(tree):
        assert module.split(".")[0] != "tomllib", f"{_rel(path)} imports tomllib"
        for name in names:
            assert (module, name) not in NEWER_NAMES, f"{_rel(path)} imports {module}.{name}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            assert (node.value.id, node.attr) not in NEWER_NAMES, f"{_rel(path)}:{node.lineno} uses {node.value.id}.{node.attr}"
        if isinstance(node, ast.Name):
            assert node.id not in {"ExceptionGroup", "BaseExceptionGroup"}, f"{_rel(path)}:{node.lineno}"
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            assert not getattr(node, "type_params", None), f"{_rel(path)}:{node.lineno} uses PEP 695 generics"
        assert type(node).__name__ not in {"TypeAlias", "TryStar"}, f"{_rel(path)}:{node.lineno}"


@pytest.mark.parametrize("path", PACKAGE_FILES + TEST_FILES, ids=_rel)
def test_modules_with_code_use_postponed_annotations(path):
    tree = _tree(path)
    if not any(isinstance(node, (ast.FunctionDef, ast.ClassDef)) for node in tree.body):
        return
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    ), f"{_rel(path)} lacks 'from __future__ import annotations'"


def test_the_fuzz_suite_is_seeded_and_large_enough():
    tree = _tree(os.path.join(ROOT, "tests", "test_core_fuzz.py"))
    constants = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert constants["SEED"] == 42 and constants["ITERATIONS"] >= 2000
    seeded = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "Random"
    ]
    assert seeded and all(
        len(call.args) == 1 and isinstance(call.args[0], ast.Name) and call.args[0].id == "SEED" for call in seeded
    )


def test_the_fake_api_is_the_one_under_test():
    import binaryninja

    assert getattr(binaryninja, "FAKE", False)
    assert os.path.abspath(binaryninja.__file__).startswith(os.path.join(ROOT, "tests", "fake_binaryninja"))
