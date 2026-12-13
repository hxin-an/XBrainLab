from __future__ import annotations

from datetime import UTC, datetime

import pytest

from scripts.validation import resource_calibration_contract as contract


def _source_identity(source_digest: str, **overrides: object) -> dict:
    identity = {
        "branch": "feature/calibration",
        "commit_sha": "a" * 40,
        "tree_sha": "b" * 40,
        "status_available": True,
        "dirty": False,
        "dirty_count": 0,
        "relevant_dirty_paths": [],
        "protected_local_changes": [],
        "source_paths": list(contract.CALIBRATION_SOURCE_PATHS),
        "source_digest": source_digest,
    }
    identity.update(overrides)
    return identity


_GUARD = "XBrainLab/backend/application/resource_guard.py"


@pytest.mark.parametrize(
    ("lines", "dirty_count", "protected", "relevant"),
    [
        ([" M settings.json", f" M {_GUARD}"], 1, ["settings.json"], [_GUARD]),
        ([" M settings.json"], 0, ["settings.json"], []),
        (["M  settings.json"], 1, [], []),
        (None, None, [], []),
    ],
)
def test_source_identity_only_exempts_unstaged_root_settings(
    monkeypatch,
    tmp_path,
    lines,
    dirty_count,
    protected,
    relevant,
):
    monkeypatch.setattr(contract, "_git_lines", lambda *_args: lines)
    monkeypatch.setattr(contract, "_git_value", lambda *_args: "a" * 40)
    identity = contract.collect_calibration_source_identity(tmp_path)

    assert identity["status_available"] is (lines is not None)
    assert identity["dirty"] is (None if dirty_count is None else bool(dirty_count))
    assert identity["dirty_count"] == dirty_count
    assert identity["relevant_dirty_paths"] == relevant
    assert identity["protected_local_changes"] == protected


def test_source_identity_fails_closed_when_git_status_is_unavailable(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(contract, "_git_lines", lambda *_args: None)
    monkeypatch.setattr(contract, "_git_value", lambda *_args: "a" * 40)
    report = _report("c" * 64)
    report["source_identity"] = contract.collect_calibration_source_identity(tmp_path)
    failures = contract.strict_calibration_failure_reasons(
        report,
        repo_root=tmp_path,
        validate_source=True,
    )
    assert "calibration source git status is unavailable" in failures


def _report(source_digest: str) -> dict:
    return {
        "schema_version": contract.RESOURCE_CALIBRATION_SCHEMA_VERSION,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "source_identity": _source_identity(source_digest),
        "command": ["python", "calibrate_resource_guard.py", "--strict"],
        "environment": {
            "python": "3.12.0",
            "torch": "2.0.0",
            "torch_cuda": "12.0",
            "cuda_available": True,
            "gpu_name": "Test GPU",
            "driver_version": "999.0",
        },
        "expected_models": list(contract.EXPECTED_CALIBRATION_MODELS),
        "cuda_probe": {
            "status": "measured",
            "models": [
                {
                    "model": model,
                    "status": "measured",
                    "estimated_vram_bytes": 128,
                    "observed_peak_allocated_delta_bytes": 128,
                    "estimate_covers_observed_peak": True,
                }
                for model in contract.EXPECTED_CALIBRATION_MODELS
            ],
            "all_estimates_cover_observed_peak": True,
        },
    }


def test_strict_contract_detects_source_content_staleness(monkeypatch, tmp_path):
    source = tmp_path / "source.py"
    source.write_text("first\n", encoding="utf-8")
    monkeypatch.setattr(contract, "CALIBRATION_SOURCE_PATHS", ("source.py",))
    digest = contract.calibration_source_digest(tmp_path, ("source.py",))
    report = _report(digest)
    report["source_identity"]["source_paths"] = ["source.py"]

    def current_identity(_repo_root, *, source_paths):
        return {
            **_source_identity(
                contract.calibration_source_digest(tmp_path, source_paths)
            ),
            "source_paths": list(source_paths),
        }

    monkeypatch.setattr(
        contract, "collect_calibration_source_identity", current_identity
    )

    assert (
        contract.strict_calibration_failure_reasons(
            report,
            repo_root=tmp_path,
            validate_source=True,
        )
        == []
    )

    source.write_text("second\n", encoding="utf-8")
    failures = contract.strict_calibration_failure_reasons(
        report,
        repo_root=tmp_path,
        validate_source=True,
    )

    assert "calibration source digest is stale" in failures


@pytest.mark.parametrize(
    ("field", "recorded_value", "expected_failure"),
    (
        ("branch", "feature/stale", "branch is stale"),
        ("commit_sha", "c" * 40, "commit_sha is stale"),
        ("tree_sha", "d" * 40, "tree_sha is stale"),
        ("dirty_count", 1, "dirty_count is stale"),
        (
            "relevant_dirty_paths",
            ["scripts/validation/resource_calibration_contract.py"],
            "relevant_dirty_paths is stale",
        ),
    ),
)
def test_exact_source_validation_rejects_recorded_identity_drift(
    monkeypatch,
    tmp_path,
    field: str,
    recorded_value: object,
    expected_failure: str,
):
    digest = contract.calibration_source_digest(tmp_path)
    current_identity = _source_identity(digest)
    report = _report(digest)
    report["source_identity"][field] = recorded_value
    monkeypatch.setattr(
        contract,
        "collect_calibration_source_identity",
        lambda _repo_root, *, source_paths: current_identity,
    )

    failures = contract.strict_calibration_failure_reasons(
        report,
        repo_root=tmp_path,
        validate_source=True,
    )

    assert f"calibration source {expected_failure}" in failures


def test_exact_source_validation_rejects_dirty_recorded_identity(
    monkeypatch,
    tmp_path,
):
    digest = contract.calibration_source_digest(tmp_path)
    dirty_identity = _source_identity(
        digest,
        dirty=True,
        dirty_count=1,
        relevant_dirty_paths=[],
    )
    report = _report(digest)
    report["source_identity"] = dirty_identity
    monkeypatch.setattr(
        contract,
        "collect_calibration_source_identity",
        lambda _repo_root, *, source_paths: dirty_identity,
    )

    failures = contract.strict_calibration_failure_reasons(
        report,
        repo_root=tmp_path,
        validate_source=True,
    )

    assert "exact-source calibration was recorded from a dirty worktree" in failures


def test_exact_source_validation_rejects_current_dirty_tree(monkeypatch, tmp_path):
    digest = contract.calibration_source_digest(tmp_path)
    report = _report(digest)
    current_identity = _source_identity(
        digest,
        dirty=True,
        dirty_count=1,
        relevant_dirty_paths=[],
    )
    monkeypatch.setattr(
        contract,
        "collect_calibration_source_identity",
        lambda _repo_root, *, source_paths: current_identity,
    )

    failures = contract.strict_calibration_failure_reasons(
        report,
        repo_root=tmp_path,
        validate_source=True,
    )

    assert "exact-source calibration is being checked from a dirty worktree" in failures


def test_exact_source_validation_requires_a_recorded_branch(monkeypatch, tmp_path):
    digest = contract.calibration_source_digest(tmp_path)
    detached_identity = _source_identity(digest, branch="")
    report = _report(digest)
    report["source_identity"] = detached_identity
    monkeypatch.setattr(
        contract,
        "collect_calibration_source_identity",
        lambda _repo_root, *, source_paths: detached_identity,
    )

    failures = contract.strict_calibration_failure_reasons(
        report,
        repo_root=tmp_path,
        validate_source=True,
    )

    assert "calibration source branch is missing" in failures


def test_non_exact_checkpoint_validation_preserves_recorded_identity():
    digest = "e" * 64
    report = _report(digest)
    report["source_identity"].update(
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
        report,
        validate_source=False,
    )

    assert failures == []


@pytest.mark.parametrize(
    "field", ["estimated_vram_bytes", "observed_peak_allocated_delta_bytes"]
)
@pytest.mark.parametrize("invalid", [True, -1, 0.0, "0", None])
def test_strict_calibration_rejects_invalid_peak_bytes(field, invalid):
    report = _report("c" * 64)
    row = report["cuda_probe"]["models"][0]
    row["observed_peak_allocated_delta_bytes"] = 0
    if invalid is None:
        del row[field]
    else:
        row[field] = invalid

    assert any(
        "EEGNet" in error
        for error in contract.strict_calibration_failure_reasons(report)
    )


@pytest.mark.parametrize("extra", [None, {}, {"model": []}])
def test_strict_calibration_rejects_extra_rows(extra):
    report = _report("c" * 64)
    report["cuda_probe"]["models"].append(extra)
    assert contract.strict_calibration_failure_reasons(report)


@pytest.mark.parametrize(
    ("name", "reason"), [("EEGNet", "duplicate"), ("other", "unexpected")]
)
def test_strict_calibration_rejects_extra_measured_models(name, reason):
    report = _report("c" * 64)
    rows = report["cuda_probe"]["models"]
    rows.append({**rows[0], "model": name})
    assert any(
        reason in failure
        for failure in contract.strict_calibration_failure_reasons(report)
    )


def test_strict_calibration_recomputes_allocated_peak_even_if_flags_claim_success():
    report = _report("c" * 64)
    probe = report["cuda_probe"]
    row = probe["models"][0]
    row["observed_peak_reserved_delta_bytes"] = 1000
    for peak in (0, 128):
        row["observed_peak_allocated_delta_bytes"] = peak
        assert contract.strict_calibration_failure_reasons(report) == []
    row["observed_peak_allocated_delta_bytes"] = 129
    assert any(
        "EEGNet" in error and "underestimates" in error
        for error in contract.strict_calibration_failure_reasons(report)
    )
    row["estimated_vram_bytes"] = 129
    probe["all_estimates_cover_observed_peak"] = False
    assert (
        "not all resource estimates cover their observed peak"
        in contract.strict_calibration_failure_reasons(report)
    )
