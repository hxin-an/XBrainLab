from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from scripts.validation import calibrate_resource_guard as calibration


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
def source_identity(monkeypatch):
    monkeypatch.setattr(
        calibration.contract,
        "collect_calibration_source_identity",
        lambda _root, **_kwargs: {
            "branch": "test",
            "dirty": False,
            "dirty_count": 0,
            "relevant_dirty_paths": [],
            "protected_local_changes": [],
            "status_available": True,
            "commit_sha": "a" * 40,
            "tree_sha": "b" * 40,
            "source_paths": list(calibration.contract.CALIBRATION_SOURCE_PATHS),
            "source_digest": "c" * 64,
        },
    )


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
    assert report["source_identity"]["source_digest"] == "c" * 64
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


@pytest.fixture
def measured_report(monkeypatch, request, source_identity, resource_snapshot):
    """Exercise the real calibration report and estimator without a GPU."""
    cuda = SimpleNamespace(
        is_available=lambda: True,
        empty_cache=lambda: None,
        reset_peak_memory_stats=lambda _: None,
        memory_allocated=lambda _: 10,
        memory_reserved=lambda _: 10,
        max_memory_allocated=lambda _: 10 + getattr(request, "param", 0),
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
    monkeypatch.setattr(calibration, "_run_one_training_step", lambda *_: {"loss": 0.5})
    return calibration.build_calibration_report()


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
