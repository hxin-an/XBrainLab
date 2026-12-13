"""Cross-source training and import/preprocess smoke for public fixtures."""

from __future__ import annotations

from pathlib import Path
from typing import NotRequired, TypedDict

import pytest

from scripts.validation.fetch_public_eeg_fixtures import resolve_public_fixture_dir
from scripts.validation.report_data_interpretation_format_matrix import (
    capture_public_fixture_facts,
)
from scripts.validation.run_public_cross_source_training_smoke import (
    PUBLIC_EPOCH_ONLY_FIXTURES,
    PUBLIC_TRAINING_FIXTURES,
    _apply_reviewed_internal_event_import,
    _epoch_command,
    _preprocess_commands,
    _training_commands,
)
from scripts.validation.training_evidence_fixture import verify_real_training_artifacts
from XBrainLab.backend.application import (
    ApplicationService,
    CommandName,
    CommandResult,
    QueryStateCommand,
    TrainCommand,
)
from XBrainLab.backend.training.record import RecordKey

pytestmark = pytest.mark.optional_public_fixture

ROOT = Path(__file__).resolve().parents[2]
PUBLIC_DATA_DIR = resolve_public_fixture_dir()


class PublicTrainingFixture(TypedDict):
    name: str
    filename: str
    source_family: str
    label_event_ids: list[str]
    epoch_event_ids: list[str]
    not_label_event_ids: list[str]
    class_map: dict[str, str]
    run_event_mappings: dict[str, dict[str, str]]
    tmin: float
    tmax: float
    expected_epoch_block: NotRequired[str]
    split_ratio: NotRequired[float]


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
    _apply_reviewed_internal_event_import(service, filepath, fixture)
    bandpass, normalize = _preprocess_commands()
    filter_result = service.execute(bandpass)
    normalize_result = service.execute(normalize)
    epoch_result = service.execute(_epoch_command(fixture))

    assert filter_result.ok is True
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
    split, model, options = _training_commands(
        float(fixture["split_ratio"]), output_root
    )
    dataset_result = service.execute(split)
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
    assert dataset_result.ok is True
    assert dataset_result.state.dataset.split_spec_saved is True
    assert dataset_result.state.dataset.available is False

    assert service.execute(model).ok is True
    assert service.execute(options).ok is True
    assert service.get_capabilities().get(CommandName.TRAIN).available is True

    train_result = service.execute(
        TrainCommand(confirmed=True, interactive=False),
    )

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
    history = service.execute(
        QueryStateCommand(query="training_history"),
    )
    assert history.ok is True
    assert history.diagnostics["row_count"] == 1
    train_metrics = history.diagnostics["rows"][0]["metrics"]["train"]
    assert RecordKey.LOSS in train_metrics
    assert RecordKey.ACC in train_metrics
    verify_real_training_artifacts(output_root)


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
