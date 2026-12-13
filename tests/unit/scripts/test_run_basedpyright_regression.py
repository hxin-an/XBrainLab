from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from scripts.dev.handoff_gate_spec import HANDOFF_GATE_SPECS
from scripts.dev.run_basedpyright_regression import (
    BASELINE_PATH,
    BasedpyrightRegressionError,
    DiagnosticKey,
    _evaluate,
    _run_analyzer,
    _run_command,
    _run_dependency_probe,
    _write_ephemeral_analyzer_config,
    load_baseline,
    normalize_diagnostics,
    validate_dependency_probe,
)

ROOT = Path(__file__).resolve().parents[3]


def _diagnostic(*, line: int = 4, rule: str = "reportArgumentType") -> dict:
    return {
        "file": str(ROOT / "XBrainLab" / "example.py"),
        "severity": "error",
        "rule": rule,
        "range": {
            "start": {"line": line, "character": 2},
            "end": {"line": line, "character": 8},
        },
        "message": "Environment-specific wording is not part of the identity.",
    }


def test_normalize_diagnostics_uses_repo_relative_stable_identity() -> None:
    diagnostics = normalize_diagnostics([_diagnostic()], repo_root=ROOT)

    assert diagnostics == (
        DiagnosticKey(
            path="XBrainLab/example.py",
            rule="reportArgumentType",
            start_line=4,
            start_character=2,
            end_line=4,
            end_character=8,
        ),
    )


def test_zero_baseline_rejects_previous_diagnostic_exemptions(tmp_path):
    raw = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    raw["diagnostics"] = [
        {
            "path": "XBrainLab/example.py",
            "rule": "reportArgumentType",
            "start_line": 4,
            "start_character": 2,
            "end_line": 4,
            "end_character": 8,
        }
    ]
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(BasedpyrightRegressionError, match="empty"):
        load_baseline(path)


def test_checked_in_baseline_and_all_handoff_consumers_are_read_only() -> None:
    source_sha, version = load_baseline(BASELINE_PATH)

    assert source_sha == (
        "dace4e7324eea80d296ebcabd67b8d6fb8c40935"  # pragma: allowlist secret
    )
    assert version == "1.39.2"
    assert HANDOFF_GATE_SPECS["basedpyright"].argv == (
        "poetry",
        "run",
        "--",
        "python",
        "scripts/dev/run_basedpyright_regression.py",
    )


def test_typecheck_excludes_only_reviewed_third_party_model_source() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert config["tool"]["basedpyright"]["exclude"] == [
        "XBrainLab/llm/core/models",
        "XBrainLab/backend/model_base/legacy_braindecode",
    ]


def test_dependency_probe_rejects_analyzer_that_erases_pinned_types() -> None:
    with pytest.raises(
        BasedpyrightRegressionError,
        match="did not resolve the pinned PyQt6 types",
    ):
        validate_dependency_probe(
            {
                "generalDiagnostics": [],
                "summary": {"filesAnalyzed": 1, "errorCount": 0},
            },
            probe_path=Path("/tmp/xbrainlab-basedpyright-probe.py"),
        )


def test_dependency_probe_accepts_the_expected_pyqt_sentinel_error() -> None:
    probe_path = Path("/tmp/xbrainlab-basedpyright-probe.py")

    validate_dependency_probe(
        {
            "generalDiagnostics": [
                {
                    "file": str(probe_path),
                    "severity": "error",
                    "rule": "reportAssignmentType",
                    "range": {
                        "start": {"line": 1, "character": 17},
                        "end": {"line": 1, "character": 18},
                    },
                }
            ]
        },
        probe_path=probe_path,
    )


def test_dependency_probe_resolves_pinned_pyqt6_types_in_the_invoking_poetry_environment(
    tmp_path: Path,
) -> None:
    executable = shutil.which("basedpyright")
    config_path = _write_ephemeral_analyzer_config(tmp_path)

    assert executable is not None
    assert json.loads(config_path.read_text(encoding="utf-8")) == {
        "extends": str(ROOT / "pyproject.toml"),
        "executionEnvironments": [{"root": str(ROOT)}],
        "venvPath": str(Path(sys.prefix).parent),
        "venv": Path(sys.prefix).name,
    }
    assert "stubPath" not in json.loads(config_path.read_text(encoding="utf-8"))
    _run_dependency_probe(executable, config_path=config_path)


def test_gate_runs_sentinel_before_accepting_a_project_result(monkeypatch) -> None:
    monkeypatch.setattr(
        "scripts.dev.run_basedpyright_regression.shutil.which", lambda _: "basedpyright"
    )
    monkeypatch.setattr(
        "scripts.dev.run_basedpyright_regression._resolve_version", lambda _: "1.39.2"
    )
    monkeypatch.setattr(
        "scripts.dev.run_basedpyright_regression._run_analyzer",
        lambda _, *, config_path: pytest.fail(
            "The project result must not be accepted before the probe."
        ),
    )

    def fail_probe(_: str, *, config_path: Path) -> None:
        raise BasedpyrightRegressionError(
            "Basedpyright did not resolve the pinned PyQt6 types."
        )

    monkeypatch.setattr(
        "scripts.dev.run_basedpyright_regression._run_dependency_probe", fail_probe
    )

    with pytest.raises(BasedpyrightRegressionError, match="pinned PyQt6 types"):
        _evaluate()


_CLEAN_SUMMARY = {
    "filesAnalyzed": 1,
    "errorCount": 0,
    "warningCount": 0,
    "informationCount": 0,
}


@pytest.mark.parametrize(
    ("code", "summary"),
    [
        (1, {"filesAnalyzed": 0, "errorCount": 1}),
        (1, _CLEAN_SUMMARY),
        (0, None),
        (0, {}),
        (0, {"filesAnalyzed": 1}),
        *((0, {**_CLEAN_SUMMARY, "filesAnalyzed": n}) for n in (0, -1, True, 1.0, "1")),
        *(
            (0, {**_CLEAN_SUMMARY, key: 1})
            for key in ("errorCount", "warningCount", "informationCount")
        ),
        (0, {**_CLEAN_SUMMARY, "errorCount": False}),
    ],
)
def test_empty_diagnostics_cannot_hide_a_failed_or_incomplete_analysis(
    monkeypatch, tmp_path, code, summary
):
    payload = {"generalDiagnostics": []}
    if summary is not None:
        payload["summary"] = summary
    monkeypatch.setattr(
        "scripts.dev.run_basedpyright_regression._run_command",
        lambda argv: subprocess.CompletedProcess(argv, code, json.dumps(payload), ""),
    )
    with pytest.raises(BasedpyrightRegressionError):
        _run_analyzer("basedpyright", config_path=tmp_path / "pyrightconfig.json")


def test_gate_reports_all_diagnostics_including_duplicates(monkeypatch):
    warning = {**_diagnostic(line=7), "severity": "warning"}
    payload = {
        "generalDiagnostics": [warning, _diagnostic(), _diagnostic()],
        "summary": {**_CLEAN_SUMMARY, "warningCount": 1, "errorCount": 2},
    }

    def run(argv):
        if argv[-1] == "--outputjson":
            return subprocess.CompletedProcess(argv, 1, json.dumps(payload), "")
        return _run_command(argv)

    monkeypatch.setattr("scripts.dev.run_basedpyright_regression._run_command", run)
    report, exit_code = _evaluate()
    assert exit_code == 1 and report["passed"] is False
    assert (
        report["baseline_diagnostic_count"] == report["resolved_diagnostic_count"] == 0
    )
    assert report["observed_diagnostic_count"] == 3
    assert [item["start_line"] for item in report["new_diagnostics"]] == [4, 4, 7]


def test_analyzer_is_bound_to_the_gate_python_interpreter(
    monkeypatch, tmp_path: Path
) -> None:
    config_path = _write_ephemeral_analyzer_config(tmp_path)

    def run(argv):
        assert argv == [
            "basedpyright",
            "--project",
            str(config_path),
            "--pythonpath",
            sys.executable,
            "--outputjson",
        ]
        payload = {"generalDiagnostics": [], "summary": _CLEAN_SUMMARY}
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    monkeypatch.setattr("scripts.dev.run_basedpyright_regression._run_command", run)
    _run_analyzer("basedpyright", config_path=config_path)


def test_analyzer_output_is_decoded_as_utf8_on_windows_locales(monkeypatch) -> None:
    recorded: dict[str, object] = {}

    def capture(argv, **kwargs):
        recorded.update(kwargs)
        return type(
            "Completed",
            (),
            {"args": argv, "returncode": 0, "stdout": "{}", "stderr": ""},
        )()

    monkeypatch.setattr("subprocess.run", capture)

    _run_command(["basedpyright", "--version"])

    assert recorded["encoding"] == "utf-8"
