from __future__ import annotations

import json
import sys
from copy import deepcopy
from types import SimpleNamespace

import pytest

from scripts.validation import calibrate_resource_guard as calibration
from scripts.validation import resource_calibration_contract as contract


def _ram_status() -> dict[str, int]:
    return {
        "total_bytes": 32 * 1024**3,
        "available_bytes": 20 * 1024**3,
        "used_bytes": 12 * 1024**3,
    }


def _gpu_status(*, available_bytes: int | None, reason: str | None = None):
    return {
        "gpu_name": "Test GPU" if available_bytes is not None else None,
        "available_bytes": available_bytes,
        "total_bytes": 16 * 1024**3 if available_bytes is not None else None,
        "used_bytes": None,
        "allocated_bytes": 0,
        "reserved_bytes": 0,
        "gpu_index": 0,
        "device_count": 1,
        "reason": reason,
        "query_error_type": None,
    }


@pytest.fixture(autouse=True)
def resource_snapshot(monkeypatch):
    monkeypatch.setattr(
        calibration.ResourceChecker, "get_system_ram_status", _ram_status
    )
    gpu = _gpu_status(available_bytes=None, reason="cuda_not_available")
    monkeypatch.setattr(
        calibration.ResourceChecker, "get_gpu_vram_status", lambda _: dict(gpu)
    )
    return gpu


@pytest.fixture
def source_identity(monkeypatch, tmp_path):
    """Collect the actual source digest while controlling just the Git answers."""
    monkeypatch.setattr(calibration, "ROOT", tmp_path)
    monkeypatch.setattr(contract, "_git_lines", lambda *_: [])

    def git_value(_root, command, arg):
        if command == "branch":
            return "test"
        return ("a" if arg == "HEAD" else "b") * 40

    monkeypatch.setattr(contract, "_git_value", git_value)
    return contract.collect_calibration_source_identity(tmp_path)


def test_calibration_report_uses_resource_checker_and_exposes_thresholds(
    source_identity,
) -> None:
    report = calibration.build_calibration_report(
        run_cuda_probe=False,
        command=[sys.executable, "scripts/validation/calibrate_resource_guard.py"],
    )

    assert report["ram"] == _ram_status()
    assert report["thresholds"] == {
        "ram_warning_ratio": 0.60,
        "ram_blocking_ratio": 0.80,
        "vram_warning_ratio": 0.75,
        "vram_blocking_ratio": 0.90,
    }
    assert report["cuda_probe"] == {"status": "skipped", "reason": "disabled"}
    assert (
        report["schema_version"]
        == calibration.contract.RESOURCE_CALIBRATION_SCHEMA_VERSION
    )
    assert report["expected_models"] == ["EEGNet", "SCCNet", "ShallowConvNet"]
    assert report["source_identity"] == source_identity
    assert report["command"][-1] == "scripts/validation/calibrate_resource_guard.py"
    assert report["environment"]["python"]
    assert report["environment"]["torch"]


def test_calibration_report_skips_probe_when_cuda_memory_is_unavailable() -> None:
    report = calibration.build_calibration_report()

    assert report["cuda_probe"] == {
        "status": "skipped",
        "reason": "cuda_not_available",
    }
    assert (
        "CUDA probe must be measured for strict calibration"
        in calibration.contract.strict_calibration_failure_reasons(report)
    )


def test_calibration_never_runs_model_above_bounded_probe_budget(
    monkeypatch, resource_snapshot
) -> None:
    resource_snapshot.update(_gpu_status(available_bytes=4 * 1024**3))
    over_budget = calibration.MAX_CUDA_PROBE_ESTIMATE_BYTES + 1
    monkeypatch.setattr(
        calibration,
        "estimate_training_resources",
        lambda *a, **kw: {"estimated_gpu_batch_working_set_bytes": over_budget},
    )

    def probe(*args, **kwargs):
        pytest.fail("probe must not run")

    monkeypatch.setattr(calibration, "_calibrate_model_step", probe)

    report = calibration.build_calibration_report()

    model_reports = report["cuda_probe"]["models"]
    assert model_reports
    assert all(item["estimated_vram_bytes"] == over_budget for item in model_reports)
    assert all(item["status"] == "skipped" for item in model_reports)
    assert all(
        item["reason"] == "estimate_exceeds_probe_budget" for item in model_reports
    )


def test_calibration_cli_publishes_the_same_report_it_prints(
    tmp_path, capsys, source_identity
):
    output = tmp_path / "nested" / "resource-guard-calibration.json"
    assert calibration.main(["--no-cuda-probe", "--output", str(output)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["cuda_probe"] == {"status": "skipped", "reason": "disabled"}
    assert json.loads(output.read_text(encoding="utf-8")) == report


@pytest.fixture(scope="module")
def calibration_reports():
    """Reuse model estimates for the same simulated GPU peak within this module."""
    return {}


@pytest.fixture
def measured_report(
    monkeypatch, request, source_identity, resource_snapshot, calibration_reports
):
    """Keep report mutations independent while sharing the costly calibration."""
    peak = getattr(request, "param", 0)
    if peak in calibration_reports:
        return deepcopy(calibration_reports[peak])
    cuda = SimpleNamespace(
        is_available=lambda: True,
        empty_cache=lambda: None,
        reset_peak_memory_stats=lambda _: None,
        memory_allocated=lambda _: 10,
        memory_reserved=lambda _: 10,
        max_memory_allocated=lambda _: 10 + peak,
        max_memory_reserved=lambda _: 2**30,
    )
    monkeypatch.setattr(
        calibration,
        "torch",
        SimpleNamespace(
            cuda=cuda,
            version=SimpleNamespace(cuda="12.0"),
            __version__=calibration.torch.__version__,
            optim=calibration.torch.optim,
            backends=calibration.torch.backends,
        ),
    )
    monkeypatch.setattr(calibration, "_nvidia_driver_version", lambda: "999.0")
    resource_snapshot.update(_gpu_status(available_bytes=4 * 1024**3))
    steps = []

    def measure(model_type, device):
        steps.append((model_type, device))
        return {"loss": 0.5}

    monkeypatch.setattr(calibration, "_run_one_training_step", measure)
    report = calibration.build_calibration_report()
    assert steps == [
        (calibration.EEGNet, "cuda:0"),
        (calibration.SCCNet, "cuda:0"),
        (calibration.ShallowConvNet, "cuda:0"),
    ]
    calibration_reports[peak] = deepcopy(report)
    return report


def test_strict_calibration_accepts_only_complete_measured_expected_models(
    measured_report,
) -> None:
    assert (
        calibration.contract.strict_calibration_failure_reasons(measured_report) == []
    )
    for row in measured_report["cuda_probe"]["models"]:
        assert row["observed_peak_allocated_delta_bytes"] == 0
        assert row["estimate_to_observed_allocated_ratio"] is None
        assert row["observed_peak_reserved_delta_bytes"] == 2**30 - 10


@pytest.mark.parametrize("measured_report", [2**29], indirect=True)
def test_calibration_reports_underestimates(measured_report):
    probe = measured_report["cuda_probe"]
    assert probe["all_estimates_cover_observed_peak"] is False
    assert all(row["estimate_covers_observed_peak"] is False for row in probe["models"])
    assert (
        "not all resource estimates cover their observed peak"
        in calibration.contract.strict_calibration_failure_reasons(measured_report)
    )


def test_strict_calibration_rejects_missing_failed_or_undercovered_model(
    measured_report,
) -> None:
    report = measured_report
    report["cuda_probe"]["models"] = report["cuda_probe"]["models"][:2]
    report["cuda_probe"]["models"][0]["status"] = "failed"
    report["cuda_probe"]["models"][1]["estimate_covers_observed_peak"] = False

    failures = calibration.contract.strict_calibration_failure_reasons(report)

    assert any(
        "missing" in failure and "ShallowConvNet" in failure for failure in failures
    )
    assert any("EEGNet" in failure and "measured" in failure for failure in failures)
    assert any(
        "SCCNet" in failure and "underestimates" in failure for failure in failures
    )


def test_main_strict_returns_nonzero_for_skipped_probe(capsys, source_identity) -> None:
    assert calibration.main(["--strict"]) == 1
    assert "CUDA probe must be measured" in capsys.readouterr().err


def test_source_identity_fails_closed_when_git_status_is_unavailable(
    monkeypatch, tmp_path, measured_report
):
    monkeypatch.setattr(contract, "_git_lines", lambda *_: None)
    measured_report["source_identity"] = contract.collect_calibration_source_identity(
        tmp_path
    )
    failures = contract.strict_calibration_failure_reasons(
        measured_report, repo_root=tmp_path, validate_source=True
    )
    assert "calibration source git status is unavailable" in failures


def test_strict_contract_detects_source_content_staleness(tmp_path, measured_report):
    source = tmp_path / contract.CALIBRATION_SOURCE_PATHS[0]
    source.parent.mkdir(parents=True)
    source.write_text("first\n", encoding="utf-8")
    measured_report["source_identity"] = contract.collect_calibration_source_identity(
        tmp_path
    )
    assert (
        contract.strict_calibration_failure_reasons(
            measured_report, repo_root=tmp_path, validate_source=True
        )
        == []
    )
    source.write_text("second\n", encoding="utf-8")
    failures = contract.strict_calibration_failure_reasons(
        measured_report, repo_root=tmp_path, validate_source=True
    )
    assert "calibration source digest is stale" in failures


@pytest.mark.parametrize(
    ("change", "failure"),
    [
        ({"branch": "feature/stale"}, "branch is stale"),
        ({"commit_sha": "c" * 40}, "commit_sha is stale"),
        ({"tree_sha": "d" * 40}, "tree_sha is stale"),
        ({"dirty_count": 1}, "dirty_count is stale"),
        (
            {
                "relevant_dirty_paths": [
                    "scripts/validation/resource_calibration_contract.py"
                ]
            },
            "relevant_dirty_paths is stale",
        ),
    ],
)
def test_exact_source_validation_rejects_recorded_identity_drift(
    tmp_path, measured_report, change, failure
):
    measured_report["source_identity"].update(change)
    failures = contract.strict_calibration_failure_reasons(
        measured_report, repo_root=tmp_path, validate_source=True
    )
    assert f"calibration source {failure}" in failures


@pytest.mark.parametrize("record_dirty", [True, False])
def test_dirty_source_reports_current_and_recorded_status(
    tmp_path, monkeypatch, measured_report, record_dirty
):
    monkeypatch.setattr(contract, "_git_lines", lambda *_: [" M unrelated"])
    if record_dirty:
        measured_report["source_identity"] = (
            contract.collect_calibration_source_identity(tmp_path)
        )
    failures = contract.strict_calibration_failure_reasons(
        measured_report, repo_root=tmp_path, validate_source=True
    )
    assert "exact-source calibration is being checked from a dirty worktree" in failures
    recorded = "exact-source calibration was recorded from a dirty worktree"
    assert (recorded in failures) is record_dirty


def test_exact_source_validation_requires_a_recorded_branch(
    tmp_path, monkeypatch, measured_report
):
    monkeypatch.setattr(
        contract,
        "_git_value",
        lambda _, cmd, *_args: "" if cmd == "branch" else "a" * 40,
    )
    measured_report["source_identity"] = contract.collect_calibration_source_identity(
        tmp_path
    )
    failures = contract.strict_calibration_failure_reasons(
        measured_report, repo_root=tmp_path, validate_source=True
    )
    assert "calibration source branch is missing" in failures
    assert "current calibration source branch is unavailable" in failures


def test_non_exact_checkpoint_validation_preserves_recorded_identity(measured_report):
    measured_report["source_identity"].update(
        {
            "branch": "feature/checkpoint",
            "commit_sha": "f" * 40,
            "tree_sha": "1" * 40,
            "dirty": True,
            "dirty_count": 7,
            "relevant_dirty_paths": ["pyproject.toml"],
        }
    )

    failures = contract.strict_calibration_failure_reasons(
        measured_report,
        validate_source=False,
    )

    assert failures == []


@pytest.mark.parametrize(
    "field", ["estimated_vram_bytes", "observed_peak_allocated_delta_bytes"]
)
@pytest.mark.parametrize("invalid", [True, -1, 0.0, "0", None])
def test_strict_calibration_rejects_invalid_peak_bytes(measured_report, field, invalid):
    row = measured_report["cuda_probe"]["models"][0]
    row["observed_peak_allocated_delta_bytes"] = 0
    if invalid is None:
        del row[field]
    else:
        row[field] = invalid

    assert any(
        "EEGNet" in error
        for error in contract.strict_calibration_failure_reasons(measured_report)
    )


@pytest.mark.parametrize("extra", [None, {}, {"model": []}])
def test_strict_calibration_rejects_extra_rows(measured_report, extra):
    measured_report["cuda_probe"]["models"].append(extra)
    assert contract.strict_calibration_failure_reasons(measured_report)


@pytest.mark.parametrize(
    ("name", "reason"), [("EEGNet", "duplicate"), ("other", "unexpected")]
)
def test_strict_calibration_rejects_extra_measured_models(
    measured_report, name, reason
):
    rows = measured_report["cuda_probe"]["models"]
    rows.append({**rows[0], "model": name})
    assert any(
        reason in failure
        for failure in contract.strict_calibration_failure_reasons(measured_report)
    )


def test_strict_calibration_recomputes_allocated_peak_even_if_flags_claim_success(
    measured_report,
):
    probe = measured_report["cuda_probe"]
    row = probe["models"][0]
    row["estimated_vram_bytes"] = 128
    row["observed_peak_reserved_delta_bytes"] = 1000
    for peak in (0, 128):
        row["observed_peak_allocated_delta_bytes"] = peak
        assert contract.strict_calibration_failure_reasons(measured_report) == []
    row["observed_peak_allocated_delta_bytes"] = 129
    assert any(
        "EEGNet" in error and "underestimates" in error
        for error in contract.strict_calibration_failure_reasons(measured_report)
    )
    row["estimated_vram_bytes"] = 129
    probe["all_estimates_cover_observed_peak"] = False
    assert (
        "not all resource estimates cover their observed peak"
        in contract.strict_calibration_failure_reasons(measured_report)
    )
