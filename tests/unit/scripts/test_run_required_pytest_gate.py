from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.dev import run_required_pytest_gate as gate


def _assert_pytest_args(args: list[str], target: str) -> None:
    # Only a managed Windows shard needs a short, dedicated pytest directory.
    root = Path(os.environ.get("XBRAINLAB_TEST_TMPDIR", ""))
    if (
        sys.platform == "win32"
        and root.name.startswith("pytest-run-")
        and "--basetemp" not in os.environ.get("PYTEST_ADDOPTS", "")
    ):
        option, *args = args
        assert option.startswith("--basetemp=")
        child = Path(option.split("=", 1)[1])
        assert child.is_dir() and child.parent == root
    assert args == [target, "-q"]


def test_required_gate_records_skip_xpass_and_deselection() -> None:
    observer = gate.RequiredPytestGate()

    observer.pytest_collection_finish(SimpleNamespace(items=[object(), object()]))
    missing = SimpleNamespace(
        nodeid="tests/test_public.py::test_missing", when="setup", skipped=True
    )
    observer.pytest_runtest_logreport(missing)
    observer.pytest_runtest_logreport(missing)
    observer.pytest_runtest_logreport(
        SimpleNamespace(
            nodeid="tests/test_public.py::test_unexpected_pass",
            when="call",
            passed=True,
            wasxfail="known gap",
        )
    )
    excluded = SimpleNamespace(nodeid="tests/test_public.py::test_not_run")
    observer.pytest_deselected([excluded, excluded])

    assert observer.clean is False
    assert observer.failure_summary().splitlines()[1:] == [
        "- skipped: 1",
        "  - tests/test_public.py::test_missing",
        "- xpassed: 1",
        "  - tests/test_public.py::test_unexpected_pass",
        "- deselected: 1",
        "  - tests/test_public.py::test_not_run",
    ]


def test_os_specific_skip_contracts_are_explicitly_marked() -> None:
    offenders: list[str] = []
    for path in Path("tests").rglob("test_*.py"):
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if not line.strip().startswith("@pytest.mark.skipif(os.name"):
                continue
            decorators = lines[max(0, index - 2) : index]
            if not any("@pytest.mark.platform_contract" in item for item in decorators):
                offenders.append(f"{path.as_posix()}:{index + 1}")

    assert offenders == []


def _record_pass(observer, name, *, collected):
    observer.pytest_collection_finish(
        SimpleNamespace(items=[object() for _ in range(collected)])
    )
    observer.pytest_runtest_logreport(
        SimpleNamespace(
            nodeid=f"tests/test_clean.py::{name}",
            when="call",
            skipped=False,
            failed=False,
            passed=True,
            wasxfail=None,
        )
    )


@pytest.mark.parametrize(
    ("target", "collected", "pytest_exit", "expected_exit"),
    [
        pytest.param(
            ["tests/integration/io/test_public_bids_fixture.py"],
            0,
            3,
            3,
            id="pytest-failure",
        ),
        pytest.param(["tests/test_clean.py", "-q"], 0, 3, 3, id="mutated-args"),
        pytest.param(["tests/test_clean.py"], 2, 0, 1, id="missing-terminal-outcome"),
        pytest.param(["tests/test_clean.py", "-q"], 1, 0, 0, id="clean"),
    ],
)
def test_required_gate_attests_original_args_and_outcome(
    monkeypatch, tmp_path, target, collected, pytest_exit, expected_exit
):
    def fake_main(args, *, plugins):
        if collected:
            if collected == 1:
                _assert_pytest_args(args, target[0])
            _record_pass(plugins[0], "test_clean", collected=collected)
        elif "-q" in target:
            _assert_pytest_args(args, target[0])
            args[:0] = ["-ra", "-v"]
        return pytest_exit

    monkeypatch.setattr(pytest, "main", fake_main)
    result_path = tmp_path / "result.json"
    assert (
        gate.main(["--result-json", str(result_path), "--", *target]) == expected_exit
    )
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["runner"] == "xbrainlab.required-pytest-gate"
    assert payload["command_args"] == target
    assert payload["exit_code"] == expected_exit
    assert payload["counts"] == {
        "collected": collected,
        "deselected": 0,
        "errors": 0,
        "executed": int(bool(collected)),
        "failed": 0,
        "passed": int(bool(collected)),
        "skipped": 0,
        "xfailed": 0,
        "xpassed": 0,
    }


def _run_gate(root, args, *, allow_optional=False):
    result_path = root / "result.json"
    command = [sys.executable, gate.__file__, "--result-json", str(result_path)]
    if allow_optional:
        command.extend(("--allow-skip-marker", "optional_public_fixture"))
    completed = subprocess.run(  # noqa: S603 - test-owned runner and file.
        [*command, "--", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return completed, result_path


def test_early_process_exit_cannot_forge_completion_attestation(
    child_test_project,
) -> None:
    test_file = child_test_project / "test_early_exit.py"
    test_file.write_text(
        "import os\n\ndef test_early_exit():\n"
        "    print('================ 1 passed in 0.01s ================', flush=True)\n"
        "    os._exit(0)\n",
        encoding="utf-8",
    )
    completed, result_path = _run_gate(child_test_project, ["-s", "-q", str(test_file)])
    assert completed.returncode == 0
    assert "1 passed in 0.01s" in completed.stdout
    assert not result_path.exists()


@pytest.mark.parametrize(
    ("marker", "allow_optional", "exit_code"),
    [
        ("optional_public_fixture", False, 1),
        ("optional_public_fixture", True, 0),
        ("", True, 1),
        ("platform_contract", False, 0),
    ],
)
@pytest.mark.parametrize("skip_in_setup", [False, True])
def test_required_gate_checks_real_pytest_skips(
    child_test_project, marker, allow_optional, exit_code, skip_in_setup
) -> None:
    test_file = child_test_project / "test_skip.py"
    decorator = f"@pytest.mark.{marker}\n" if marker else ""
    if skip_in_setup:
        decorator += "@pytest.mark.skip(reason='fixture absent')\n"
        body = "pytest.fail('setup did not skip')"
    else:
        body = "pytest.skip('fixture absent')"
    test_file.write_text(
        f"import pytest\n\n{decorator}def test_missing():\n    {body}\n",
        encoding="utf-8",
    )
    args = [str(test_file), "-q"]
    completed, result_path = _run_gate(
        child_test_project, args, allow_optional=allow_optional
    )
    assert completed.returncode == exit_code, completed.stderr
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["completed"] is True
    assert payload["exit_code"] == exit_code
    assert payload["command_args"] == args
    assert payload["counts"]["skipped"] == 1
    assert payload["outcomes"] == {"test_skip.py::test_missing": "skipped"}
    assert ("- skipped: 1" in completed.stderr) == bool(exit_code)


def test_required_gate_rejects_missing_result_path() -> None:
    assert gate.main(["--", "tests/test_clean.py"]) == 2
