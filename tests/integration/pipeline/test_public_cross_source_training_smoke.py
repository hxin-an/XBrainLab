"""Cross-source training and import/preprocess smoke for public fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.validation.fetch_public_eeg_fixtures import resolve_public_fixture_dir
from scripts.validation.report_data_interpretation_format_matrix import (
    capture_public_fixture_facts,
)
from scripts.validation.run_public_cross_source_training_smoke import (
    PUBLIC_EPOCH_ONLY_FIXTURES,
    PUBLIC_TRAINING_FIXTURES,
    PublicTrainingFixture,
    apply_reviewed_internal_event_import,
    preprocess_public_epoch,
    train_public_epoch,
    verify_public_training,
)
from XBrainLab.backend.application import ApplicationService, CommandResult
from XBrainLab.backend.training.record import RecordKey

pytestmark = pytest.mark.optional_public_fixture

ROOT = Path(__file__).resolve().parents[2]
PUBLIC_DATA_DIR = resolve_public_fixture_dir()


def _prepare_public_epoch(
    fixture: PublicTrainingFixture,
    request: pytest.FixtureRequest,
) -> tuple[ApplicationService, CommandResult, CommandResult]:
    filepath = PUBLIC_DATA_DIR / str(fixture["filename"])
    if not filepath.exists():
        pytest.skip(f"Public fixture not downloaded at {filepath}")

    fact_case_id = {
        "physionet-edf": "public_physionet_motor_edf",
        "bbci-gdf": "public_bbci_gdf",
        "sccn-eeglab": "public_sccn_eeglab",
        "mne-cnt": "public_mne_cnt",
    }[fixture["name"]]
    facts = capture_public_fixture_facts(fact_case_id, ROOT.parent)
    assert facts["status"] == "passed"
    assert facts["mismatches"] == []

    service = ApplicationService()
    request.addfinalizer(service.close)
    apply_reviewed_internal_event_import(service, filepath, fixture)
    normalize_result, epoch_result = preprocess_public_epoch(service, fixture)
    assert normalize_result.ok is True
    assert (
        normalize_result.diagnostics["normalization_scope"] == "per_epoch_per_channel"
    )
    assert normalize_result.diagnostics["raw_requests_deferred"] == 1
    return service, normalize_result, epoch_result


@pytest.mark.parametrize("fixture", PUBLIC_TRAINING_FIXTURES, ids=lambda f: f["name"])
def test_public_cross_source_training_smoke(
    fixture: PublicTrainingFixture,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """Event-rich public fixtures should support a one-epoch training smoke."""
    service, normalize_result, epoch_result = _prepare_public_epoch(fixture, request)
    assert "split_ratio" in fixture
    output_root = tmp_path / "test-public-output"
    assert normalize_result.diagnostics["recording_statistics_used"] is False
    assert epoch_result.ok is True
    assert epoch_result.diagnostics["deferred_normalization_applied_count"] == 1
    assert epoch_result.diagnostics["recording_statistics_used"] is False
    expected_event_names = [
        fixture["class_map"][event_name] for event_name in fixture["epoch_event_ids"]
    ]
    assert epoch_result.state.epoch.event_names == expected_event_names
    assert epoch_result.state.epoch.event_ids == {
        event_name: index for index, event_name in enumerate(expected_event_names)
    }
    assert epoch_result.state.epoch.epoch_count is not None
    assert epoch_result.state.epoch.epoch_count > 0
    dataset_result, train_result = train_public_epoch(
        service, epoch_result, fixture["split_ratio"], output_root
    )
    assert dataset_result.ok is True
    assert dataset_result.state.dataset.split_spec_saved is True
    assert dataset_result.state.dataset.available is False

    assert train_result.ok is True
    assert train_result.diagnostics["split_preparation"]["split_audit"] == {
        "ok": True,
        "dataset_count": 1,
        "issues": [],
        "truncated_issue_count": 0,
    }
    assert train_result.state.dataset.available is True
    assert train_result.state.dataset.count == 1
    split_summary = train_result.state.dataset.active_split_summary
    assert split_summary["train_count"] > 0
    assert split_summary["val_count"] > 0
    assert split_summary["test_count"] > 0
    assert (
        split_summary["train_count"]
        + split_summary["val_count"]
        + split_summary["test_count"]
        == epoch_result.state.epoch.epoch_count
    )
    assert train_result.state.training.plan_count == 1
    assert train_result.state.training.run_count == 1
    assert train_result.state.training.finished_run_count == 1
    history = verify_public_training(service, train_result, output_root)
    assert history.ok is True
    assert history.diagnostics["row_count"] == 1
    train_metrics = history.diagnostics["rows"][0]["metrics"]["train"]
    assert RecordKey.LOSS in train_metrics
    assert RecordKey.ACC in train_metrics


@pytest.mark.parametrize("fixture", PUBLIC_EPOCH_ONLY_FIXTURES, ids=lambda f: f["name"])
def test_public_cross_source_import_preprocess_boundary(
    fixture: PublicTrainingFixture,
    request: pytest.FixtureRequest,
) -> None:
    """Boundary fixtures must not be relabeled to manufacture training evidence."""
    _, _, epoch_result = _prepare_public_epoch(fixture, request)
    assert "expected_epoch_block" in fixture
    assert epoch_result.failed is True
    assert fixture["expected_epoch_block"] in epoch_result.message
    assert epoch_result.state.epoch.available is False
    assert epoch_result.state.interpretation.class_map == fixture["class_map"]
