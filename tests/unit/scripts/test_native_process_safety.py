"""Tests for platform-aware native subprocess safety setup."""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.dev import native_process_safety

ROOT = Path(__file__).resolve().parents[3]
NATIVE_STRESS_SCRIPTS = (
    ROOT / "scripts" / "validation" / "run_ui_native_render_stress.py",
    ROOT / "tests" / "integration" / "ui" / "test_preprocess_async_filter_lifecycle.py",
    ROOT / "tests" / "integration" / "ui" / "preprocess_native_probe.py",
)


def test_non_posix_platform_reports_core_limit_as_unsupported(monkeypatch) -> None:
    monkeypatch.setattr(native_process_safety, "os", SimpleNamespace(name="nt"))

    policy = native_process_safety.disable_core_dumps()

    assert policy.core_dump_limit_supported is False
    assert policy.core_dumps_disabled is False


@pytest.mark.parametrize(
    ("limit", "failure"),
    [
        ((0, 0), None),
        ((1, 1), None),
        (None, AttributeError),
        (None, OSError),
        (None, ValueError),
    ],
)
def test_posix_core_limit_requires_successful_setup_and_readback(
    monkeypatch, limit, failure
):
    resource = Mock(spec_set=["RLIMIT_CORE", "setrlimit", "getrlimit"], RLIMIT_CORE=4)
    resource.setrlimit.side_effect = failure
    resource.getrlimit.return_value = limit
    monkeypatch.setattr(native_process_safety, "os", SimpleNamespace(name="posix"))
    monkeypatch.setitem(sys.modules, "resource", resource)
    policy = native_process_safety.disable_core_dumps()
    assert policy.core_dump_limit_supported is True
    assert policy.core_dumps_disabled is (limit == (0, 0))
    resource.setrlimit.assert_called_once_with(4, (0, 0))
    if failure is None:
        resource.getrlimit.assert_called_once_with(4)


@pytest.mark.parametrize(
    "script_path", NATIVE_STRESS_SCRIPTS, ids=lambda path: path.stem
)
def test_native_safety_guard_precedes_native_imports(script_path: Path) -> None:
    tree = ast.parse(script_path.read_text(encoding="utf-8"))
    setup = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "disable_core_dumps"
    )
    guard = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.If)
        and any(
            isinstance(candidate, ast.Attribute)
            and candidate.attr == "core_dump_limit_supported"
            for candidate in ast.walk(node.test)
        )
        and any(isinstance(candidate, ast.Raise) for candidate in ast.walk(node))
    )
    first_native_import = min(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module is not None
        and node.module.startswith(("PyQt6", "XBrainLab", "scripts.validation"))
    )

    assert setup.lineno < guard.lineno < first_native_import
