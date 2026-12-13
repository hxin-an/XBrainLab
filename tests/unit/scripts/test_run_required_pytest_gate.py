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


def test_required_gate_main_preserves_pytest_failure(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(pytest, "main", lambda _args, *, plugins: 3)

    result_path = tmp_path / "failure-result.json"
    assert (
        gate.main(
            [
                "--result-json",
                str(result_path),
                "--",
                "tests/integration/io/test_public_bids_fixture.py",
            ]
        )
        == 3
    )
    assert json.loads(result_path.read_text(encoding="utf-8"))["exit_code"] == 3


def test_required_gate_writes_clean_completion_attestation(
    monkeypatch, tmp_path
) -> None:
    def fake_main(args, *, plugins):
        _assert_pytest_args(args, "tests/test_clean.py")
        observer = plugins[0]
        observer.pytest_collection_finish(SimpleNamespace(items=[object()]))
        observer.pytest_runtest_logreport(
            SimpleNamespace(
                nodeid="tests/test_clean.py::test_clean",
                when="call",
                skipped=False,
                failed=False,
                passed=True,
                wasxfail=None,
            )
        )
        return 0

    monkeypatch.setattr(pytest, "main", fake_main)
    result_path = tmp_path / "clean-result.json"

    assert (
        gate.main(
            ["--result-json", str(result_path), "--", "tests/test_clean.py", "-q"]
        )
        == 0
    )
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["runner"] == "xbrainlab.required-pytest-gate"
    assert payload["command_args"] == ["tests/test_clean.py", "-q"]
    assert payload["counts"] == {
        "collected": 1,
        "deselected": 0,
        "errors": 0,
        "executed": 1,
        "failed": 0,
        "passed": 1,
        "skipped": 0,
        "xfailed": 0,
        "xpassed": 0,
    }


def test_required_gate_attests_original_args_when_pytest_mutates_its_list(
    monkeypatch, tmp_path
) -> None:
    def fake_main(args, *, plugins):
        del plugins
        args[:0] = ["-ra", "-v"]
        return 3

    monkeypatch.setattr(pytest, "main", fake_main)
    result_path = tmp_path / "mutated-args-result.json"

    assert (
        gate.main(
            ["--result-json", str(result_path), "--", "tests/test_clean.py", "-q"]
        )
        == 3
    )
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["command_args"] == ["tests/test_clean.py", "-q"]


def test_required_gate_fails_when_collected_case_has_no_terminal_outcome(
    monkeypatch, tmp_path
) -> None:
    def fake_main(_args, *, plugins):
        observer = plugins[0]
        observer.pytest_collection_finish(SimpleNamespace(items=[object(), object()]))
        observer.pytest_runtest_logreport(
            SimpleNamespace(
                nodeid="tests/test_clean.py::test_reported",
                when="call",
                skipped=False,
                failed=False,
                passed=True,
                wasxfail=None,
            )
        )
        return 0

    monkeypatch.setattr(pytest, "main", fake_main)
    result_path = tmp_path / "incomplete-result.json"

    assert (
        gate.main(["--result-json", str(result_path), "--", "tests/test_clean.py"]) == 1
    )
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["exit_code"] == 1
    assert payload["counts"]["collected"] == 2
    assert payload["counts"]["executed"] == 1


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
    result_path = child_test_project / "must-not-exist.json"
    runner = Path(gate.__file__).resolve()

    completed = subprocess.run(  # noqa: S603 - exact test-owned interpreter and file.
        [
            sys.executable,
            str(runner),
            "--result-json",
            str(result_path),
            "--",
            "-s",
            "-q",
            str(test_file),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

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
    result_path = child_test_project / "result.json"
    command = [sys.executable, gate.__file__, "--result-json", str(result_path)]
    if allow_optional:
        command.extend(("--allow-skip-marker", "optional_public_fixture"))
    args = [str(test_file), "-q"]
    completed = subprocess.run(  # noqa: S603 - test-owned runner and file.
        [*command, "--", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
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
