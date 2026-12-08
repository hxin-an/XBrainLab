"""Deferred dataset-split materialization through the public command spine."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest
import torch

from XBrainLab.backend.application import (
    ApplicationService,
    CommandName,
    ConfigureTrainingCommand,
    DiscardTrainingPreparationCommand,
    SaveDatasetSplitCommand,
    TrainCommand,
)
from XBrainLab.backend.application.dataset_split_preview import (
    DatasetSplitPreviewPublication,
    DatasetSplitPreviewRequest,
    DatasetSplitPreviewRow,
)
from XBrainLab.backend.application.errors import ApplicationError, PreconditionError
from XBrainLab.backend.application.resource_guard import ResourcePreflightResult
from XBrainLab.backend.application.training_recommendation import (
    LAST_EPOCH_STRATEGY,
    TrainingRecommendationField,
    TrainingSettingProvenance,
)
from XBrainLab.backend.application.training_submission import (
    attach_training_submission_provenance,
)
from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.dataset.epochs import Epochs, EpochWindowProvenance
from XBrainLab.backend.splitting.audit import (
    split_preview_rows,
    split_protocols_for_config,
)
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import (
    SplitByType,
    SplitUnit,
    TrainingType,
    ValSplitByType,
)
from XBrainLab.backend.splitting.specification import DatasetSplitSpecification
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption
from XBrainLab.backend.training.record.eval import EvalRecord
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyStatus,
    TrainingRunIdentity,
)
from XBrainLab.backend.training.trainer import Trainer


def _epoch_data() -> Epochs:
    labels = np.asarray([0, 1] * 6, dtype=int)
    epoch = Epochs([])
    epoch.data = np.zeros((len(labels), 2, 512), dtype=np.float32)
    epoch.event_id = {"Left": 0, "Right": 1}
    epoch.label_map = {0: "Left", 1: "Right"}
    epoch.label = labels
    epoch.subject = np.zeros(len(labels), dtype=int)
    epoch.session = np.zeros(len(labels), dtype=int)
    epoch.idx = np.arange(len(labels), dtype=int)
    epoch.trial_group = np.arange(len(labels), dtype=int)
    epoch.subject_map = {0: "S01"}
    epoch.session_map = {0: "001"}
    epoch.ch_names = ["C3", "C4"]
    epoch.sfreq = 128.0
    epoch.epoch_window_provenance = tuple(
        EpochWindowProvenance(
            source_recording_id=f"content-sha256:{index:064x}",
            event_sample=index * 64,
            window_start_sample=index * 64,
            window_end_sample_exclusive=index * 64 + 512,
            source_sfreq=128.0,
            epoch_sfreq=128.0,
            tmin_seconds=0.0,
            tmax_seconds=511 / 128,
            source_coordinates_verified=True,
        )
        for index in range(len(labels))
    )
    return epoch


def _raw() -> MagicMock:
    raw = MagicMock()
    raw.get_filename.return_value = "sample.fif"
    raw.get_filepath.return_value = "/tmp/sample.fif"
    raw.get_subject_name.return_value = "S01"
    raw.get_session_name.return_value = "001"
    raw.is_raw.return_value = True
    mne_raw = MagicMock()
    mne_raw.ch_names = ["C3", "C4"]
    raw.get_mne.return_value = mne_raw
    return raw


def _specification(*, ratio: str = "0.2") -> DatasetSplitSpecification:
    return DatasetSplitSpecification.from_payload(
        {
            "train_type": "Individual",
            "is_cross_validation": False,
            "val_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": ratio,
                }
            ],
            "test_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": ratio,
                }
            ],
        }
    )


def _receipt(
    specification: DatasetSplitSpecification,
    *,
    generation: int,
    epoch: Epochs,
) -> Any:
    request = DatasetSplitPreviewRequest(
        request_id=f"preview-{generation}",
        publication_generation=generation,
        specification=specification,
    )
    publication = DatasetSplitPreviewPublication(
        request=request,
        generation=generation,
        epoch_token=id(epoch),
        rows=(
            DatasetSplitPreviewRow(
                name="S01",
                train_count=8,
                validation_count=2,
                test_count=2,
            ),
        ),
    )
    return publication.receipt


def _service_with_epoch(
    epoch: Epochs | None = None,
) -> tuple[ApplicationService, Epochs]:
    study = Study()
    raw = _raw()
    epoch = epoch or _epoch_data()
    study.data_manager.loaded_data_list = [raw]
    study.data_manager.preprocessed_data_list = [raw]
    study.data_manager.epoch_data = epoch
    study.training_manager.apply_configuration(
        training_option=TrainingOption(
            output_dir="./test-output",
            optim=torch.optim.Adam,
            optim_params={},
            use_cpu=True,
            gpu_idx=None,
            epoch=1,
            bs=4,
            lr=0.001,
            checkpoint_epoch=0,
            evaluation_option=TrainingEvaluation.LAST_EPOCH,
            repeat_num=1,
        )
    )
    return ApplicationService(study), epoch


@pytest.fixture
def service_factory(request):
    def create(epoch=None):
        service, epoch = _service_with_epoch(epoch)
        request.addfinalizer(service.close)
        return service, epoch

    return create


def _two_subject_epoch_data() -> Epochs:
    epoch = _epoch_data()
    epoch.subject = np.asarray([0] * 6 + [1] * 6, dtype=int)
    epoch.subject_map = {0: "S01", 1: "S02"}
    return epoch


def _split_matrix_epoch_data() -> Epochs:
    """Return real balanced epochs across four subjects and two sessions."""
    epoch = _epoch_data()
    epoch_count = 32
    epoch.data = np.zeros((epoch_count, 2, 512), dtype=np.float32)
    epoch.label = np.tile(np.asarray([0, 1, 0, 1], dtype=int), 8)
    epoch.subject = np.repeat(np.arange(4, dtype=int), 8)
    epoch.session = np.tile(np.repeat(np.arange(2, dtype=int), 4), 4)
    epoch.idx = np.arange(epoch_count, dtype=int)
    epoch.trial_group = np.arange(epoch_count, dtype=int)
    epoch.subject_map = {index: f"S{index + 1:02d}" for index in range(4)}
    epoch.session_map = {0: "001", 1: "002"}
    epoch.epoch_window_provenance = tuple(
        EpochWindowProvenance(
            source_recording_id=f"content-sha256:{index:064x}",
            event_sample=index * 64,
            window_start_sample=index * 64,
            window_end_sample_exclusive=index * 64 + 512,
            source_sfreq=128.0,
            epoch_sfreq=128.0,
            tmin_seconds=0.0,
            tmax_seconds=511 / 128,
            source_coordinates_verified=True,
        )
        for index in range(epoch_count)
    )
    return epoch


def _cross_validation_specification(
    *,
    train_type: TrainingType,
    test_type: SplitByType,
    validation_type: ValSplitByType,
) -> DatasetSplitSpecification:
    return DatasetSplitSpecification.from_payload(
        {
            "train_type": train_type.value,
            "is_cross_validation": True,
            "val_splitters": [
                {
                    "split_type": validation_type.value,
                    "split_unit": SplitUnit.RATIO.value,
                    "value": "0.25",
                }
            ],
            "test_splitters": [
                {
                    "split_type": test_type.value,
                    "split_unit": SplitUnit.KFOLD.value,
                    "value": "2",
                }
            ],
        }
    )


def _configure_training(service: ApplicationService) -> None:
    result = service.execute(
        ConfigureTrainingCommand(
            model_name="EEGNet",
            epoch=1,
            batch_size=4,
            learning_rate=0.001,
            device="cpu",
        )
    )
    assert result.ok is True


def _materialized_dataset(epoch: Epochs) -> Dataset:
    dataset = Dataset(
        epoch,
        DataSplittingConfig(
            train_type=TrainingType.IND,
            is_cross_validation=False,
            val_splitter_list=[],
            test_splitter_list=[],
        ),
    )
    dataset.name = "S01"
    dataset.train_mask[:6] = True
    dataset.val_mask[6:9] = True
    dataset.test_mask[9:] = True
    return dataset


def _publish_training_identity(service: ApplicationService) -> int:
    trainer = Trainer([])
    trainer.run(interact=False)
    service.study.training_manager.trainer = trainer
    return 1


def test_split_confirmation_saves_typed_summary_without_materializing_masks(
    service_factory,
) -> None:
    service, _epoch = service_factory()
    generation = service.get_view_publication().generation
    specification = _specification()
    service.study.get_datasets_generator = MagicMock(
        side_effect=AssertionError("split confirmation must not create a generator")
    )

    result = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=generation,
    )

    assert result.ok is True
    assert result.message == "Data splitting specification saved."
    assert result.state.dataset.available is False
    assert result.state.dataset.generator_exists is False
    assert result.state.dataset.split_spec_saved is True
    assert result.state.dataset.split_materialized is False
    assert result.state.dataset.split_preview_summary == {}
    assert result.state.dataset.split_lifecycle.value == "saved"
    assert result.state.dataset.active_split_summary == {}
    assert result.state.dataset.last_split_attempt == {}
    service.study.get_datasets_generator.assert_not_called()


def test_default_split_command_and_explicit_empty_payload_keep_distinct_contracts(
    service_factory,
) -> None:
    service, epoch = service_factory()
    try:
        saved = service.execute(SaveDatasetSplitCommand(split_config=None))

        assert saved.ok, saved.message
        assert saved.state.dataset.split_specification == {
            "train_type": "Full Data",
            "seed": 42,
            "is_cross_validation": False,
            "val_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": "0.2",
                    "is_option": True,
                }
            ],
            "test_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": "0.2",
                    "is_option": True,
                }
            ],
        }
        assert saved.state.dataset.split_materialized is False
        saved_specification = saved.state.dataset.split_specification
        saved_fingerprint = saved.state.dataset.split_specification_fingerprint

        rejected = service.execute(SaveDatasetSplitCommand(split_config={}))

        assert rejected.failed is True
        assert rejected.message == "train_type is required"
        assert rejected.state.dataset.split_specification == saved_specification
        assert (
            rejected.state.dataset.split_specification_fingerprint == saved_fingerprint
        )
        assert rejected.state.dataset.split_materialized is False
        assert service.study.epoch_data is epoch
        assert service.study.datasets == []
        assert service.study.dataset_generator is None
    finally:
        service.close()


def test_saved_split_publishes_consistent_training_readiness_before_materialization(
    service_factory,
) -> None:
    service, _epoch = service_factory()
    specification = _specification()
    generation = service.get_view_publication().generation

    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=generation,
    )
    assert saved.ok is True
    _configure_training(service)

    state = service.get_state()
    train_capability = service.get_capabilities().get(CommandName.TRAIN)

    assert state.dataset.split_spec_saved is True
    assert state.dataset.split_materialized is False
    assert train_capability.enabled is True
    assert state.training.missing_requirements == []


def test_first_split_save_after_reading_training_recommendation(
    service_factory,
) -> None:
    """Opening advisory settings must not invalidate the next reviewed split."""
    service, _epoch = service_factory(_two_subject_epoch_data())
    publication = service.get_view_publication()
    service.get_training_recommendation(
        expected_publication_generation=publication.generation,
    )
    specification = _specification()
    generation = service.get_view_publication().generation
    preview = service.get_dataset_split_preview(
        DatasetSplitPreviewRequest(
            request_id="first-split-after-training-settings",
            publication_generation=generation,
            specification=specification,
        )
    )

    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=preview.receipt,
        ),
        expected_publication_generation=generation,
    )

    assert saved.ok is True, saved.message
    assert saved.state.dataset.split_specification == specification.to_payload()
    assert (
        saved.state.dataset.split_preview_summary == preview.receipt.summary_payload()
    )
    assert service.study.datasets == []


@pytest.mark.parametrize("prospective_model", [None, "braindecode.eegconformer"])
def test_advisory_recommendation_preserves_committed_training_publication(
    service_factory,
    prospective_model: str | None,
) -> None:
    service, _epoch = service_factory(_two_subject_epoch_data())
    _configure_training(service)
    before = service.get_view_publication()
    assert before.state.training.recommendation is not None

    recommendation = service.get_training_recommendation(
        expected_publication_generation=before.generation,
        prospective_model_name=prospective_model,
    )
    if prospective_model is not None:
        assert recommendation.recommended_values.optimizer == "AdamW"

    # A later command rebuilds state; a read must not leave a deferred mutation.
    assert service.get_state() == before.state
    assert service.get_view_publication() == before


def test_real_preview_receipt_round_trips_to_deferred_materialization(
    service_factory,
    monkeypatch,
) -> None:
    service, _epoch = service_factory(_two_subject_epoch_data())
    specification = DatasetSplitSpecification.from_payload(
        {**_specification().to_payload(), "seed": 173}
    )
    generation = service.get_view_publication().generation
    preview = service.get_dataset_split_preview(
        DatasetSplitPreviewRequest(
            request_id="real-two-subject-preview",
            publication_generation=generation,
            specification=specification,
        )
    )

    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=preview.receipt,
        ),
        expected_publication_generation=generation,
    )
    _configure_training(service)
    service.training.start_training = MagicMock(
        side_effect=lambda **_kwargs: _publish_training_identity(service)
    )
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda *_args, **_kwargs: ResourcePreflightResult(
            issues=(), diagnostics={"risk_level": "safe"}
        ),
    )

    trained = service.execute(TrainCommand(confirmed=True))

    assert saved.state.dataset.split_specification["seed"] == 173
    assert preview.receipt.summary_payload()["split_seed"] == 173
    assert saved.ok is True
    assert trained.ok is True, trained.diagnostics
    preview_counts = {
        row.name: (row.train_count, row.validation_count, row.test_count)
        for row in preview.rows
    }
    materialized_counts = {
        str(dataset.get_name()): (
            int(np.count_nonzero(dataset.train_mask)),
            int(np.count_nonzero(dataset.val_mask)),
            int(np.count_nonzero(dataset.test_mask)),
        )
        for dataset in service.study.datasets
    }
    assert len(preview.rows) == 2
    assert materialized_counts == preview_counts
    assert trained.state.dataset.split_lifecycle.value == "verified"


@pytest.mark.parametrize(
    ("split_strategy", "test_type", "validation_type", "protocol"),
    [
        ("trial", SplitByType.TRIAL, ValSplitByType.TRIAL, "trial-wise"),
        ("session", SplitByType.SESSION, ValSplitByType.SESSION, "session-wise"),
        ("subject", SplitByType.SUBJECT, ValSplitByType.SUBJECT, "subject-wise"),
    ],
)
def test_real_shorthand_split_command_saves_canonical_non_cv_specification(
    service_factory,
    split_strategy: str,
    test_type: SplitByType,
    validation_type: ValSplitByType,
    protocol: str,
) -> None:
    """Headless shorthand retains its real ApplicationService contract."""
    service, _epoch = service_factory(_split_matrix_epoch_data())
    result = service.execute(
        SaveDatasetSplitCommand(
            split_strategy=split_strategy,
            training_mode="group",
            test_ratio=0.25,
            val_ratio=0.25,
        ),
        expected_publication_generation=service.get_view_publication().generation,
    )

    assert result.ok is True, result.message
    specification = result.state.dataset.split_specification
    assert specification["is_cross_validation"] is False
    assert specification["test_splitters"] == [
        {
            "split_type": test_type.value,
            "split_unit": SplitUnit.RATIO.value,
            "value": "0.25",
            "is_option": True,
        }
    ]
    assert specification["val_splitters"] == [
        {
            "split_type": validation_type.value,
            "split_unit": SplitUnit.RATIO.value,
            "value": "0.25",
            "is_option": True,
        }
    ]
    canonical = DatasetSplitSpecification.from_payload(specification).to_config()
    assert split_protocols_for_config(canonical) == {
        "test": protocol,
        "validation": protocol,
    }


@pytest.mark.parametrize(
    ("train_type", "test_type", "validation_type", "protected_values"),
    [
        (
            TrainingType.FULL,
            SplitByType.SESSION,
            ValSplitByType.TRIAL,
            "session",
        ),
        (
            TrainingType.FULL,
            SplitByType.SUBJECT,
            ValSplitByType.TRIAL,
            "subject",
        ),
        (
            TrainingType.IND,
            SplitByType.SESSION,
            ValSplitByType.TRIAL,
            "session",
        ),
    ],
)
def test_real_cross_split_preview_save_and_preparation_preserve_reviewed_membership(
    service_factory,
    train_type: TrainingType,
    test_type: SplitByType,
    validation_type: ValSplitByType,
    protected_values: str,
) -> None:
    """Exercise real allocation through preview, save, and deferred preparation."""
    service, _epoch = service_factory(_split_matrix_epoch_data())
    specification = _cross_validation_specification(
        train_type=train_type,
        test_type=test_type,
        validation_type=validation_type,
    )
    generation = service.get_view_publication().generation
    preview = service.get_dataset_split_preview(
        DatasetSplitPreviewRequest(
            request_id=f"{train_type.value}-{test_type.value}-preview",
            publication_generation=generation,
            specification=specification,
        )
    )

    # Preview validates the canonical split contract but must not construct the
    # generation command service or mutate its saved/materialized state.
    assert "dataset_generation" not in vars(service)

    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=preview.receipt,
        ),
        expected_publication_generation=generation,
    )
    candidate = service.dataset_generation.prepare_saved_split_candidate()

    assert saved.ok is True, saved.message
    assert candidate.summary["audit"]["ok"] is True
    assert service.study.datasets == []
    assert service.get_state().dataset.split_materialized is False
    assert {
        row.name: (row.train_count, row.validation_count, row.test_count)
        for row in preview.rows
    } == {
        str(dataset.get_name()): (
            int(np.count_nonzero(dataset.train_mask)),
            int(np.count_nonzero(dataset.val_mask)),
            int(np.count_nonzero(dataset.test_mask)),
        )
        for dataset in candidate.datasets
    }
    for dataset in candidate.datasets:
        epoch_data = dataset.get_epoch_data()
        assert not np.any(dataset.train_mask & dataset.val_mask)
        assert not np.any(dataset.train_mask & dataset.test_mask)
        assert not np.any(dataset.val_mask & dataset.test_mask)
        assert set(epoch_data.label[dataset.train_mask].tolist()) == {0, 1}
        values = getattr(epoch_data, protected_values)

        def group_values(mask, values=values, epoch_data=epoch_data):
            if protected_values == "session":
                return set(zip(epoch_data.subject[mask], values[mask], strict=True))
            return set(values[mask].tolist())

        test_values = group_values(dataset.test_mask)
        assert not test_values & group_values(dataset.train_mask)
        assert not test_values & group_values(dataset.val_mask)


def test_individual_subject_split_is_rejected_by_preview_without_publication(
    service_factory,
) -> None:
    """The public preview rejects unsupported Individual subject allocation."""
    service, _epoch = service_factory(_split_matrix_epoch_data())
    specification = _cross_validation_specification(
        train_type=TrainingType.IND,
        test_type=SplitByType.SUBJECT,
        validation_type=ValSplitByType.TRIAL,
    )
    generation = service.get_view_publication().generation
    with pytest.raises(
        PreconditionError,
        match="Individual training does not support By Subject splits",
    ):
        service.get_dataset_split_preview(
            DatasetSplitPreviewRequest(
                request_id="individual-subject-preview",
                publication_generation=generation,
                specification=specification,
            )
        )

    assert service.study.datasets == []
    state = service.get_state().dataset
    assert state.split_spec_saved is False
    assert state.split_materialized is False


def test_mixed_trial_provenance_is_rejected_by_preview_and_unreviewed_prepare(
    service_factory,
) -> None:
    """Preview and Train share the same blocking audit for a mixed split."""
    service, epoch = service_factory(_epoch_data())
    epoch.session = np.repeat([0, 1], 6)
    epoch.session_map = {0: "ses-0", 1: "ses-1"}
    epoch.epoch_window_provenance = tuple(
        replace(item, source_coordinates_verified=False)
        for item in epoch.epoch_window_provenance
    )
    specification = DatasetSplitSpecification.from_payload(
        {
            "train_type": "Full Data",
            "is_cross_validation": False,
            "val_splitters": [
                {
                    "split_type": ValSplitByType.TRIAL.value,
                    "split_unit": SplitUnit.RATIO.value,
                    "value": "0.2",
                    "is_option": True,
                }
            ],
            "test_splitters": [
                {
                    "split_type": SplitByType.SESSION.value,
                    "split_unit": SplitUnit.RATIO.value,
                    "value": "0.5",
                    "is_option": True,
                }
            ],
        }
    )
    generation = service.get_view_publication().generation

    with pytest.raises(PreconditionError, match="temporal leakage"):
        service.get_dataset_split_preview(
            DatasetSplitPreviewRequest(
                request_id="mixed-provenance-parity",
                publication_generation=generation,
                specification=specification,
            )
        )

    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(), preview_receipt=None
        ),
        expected_publication_generation=generation,
    )
    assert saved.ok is True
    with pytest.raises(ApplicationError, match="failed split audit"):
        service.dataset_generation.prepare_saved_split_candidate()
    assert service.study.datasets == []


def test_training_blocks_same_count_materialization_with_different_membership(
    service_factory,
    monkeypatch,
) -> None:
    service, _epoch = service_factory(_two_subject_epoch_data())
    specification = _specification()
    generation = service.get_view_publication().generation
    preview = service.get_dataset_split_preview(
        DatasetSplitPreviewRequest(
            request_id="digest-preview",
            publication_generation=generation,
            specification=specification,
        )
    )
    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(), preview_receipt=preview.receipt
        ),
        expected_publication_generation=generation,
    )
    assert saved.ok is True
    _configure_training(service)

    generator = service.study.get_datasets_generator(specification.to_config())
    original_generate = generator.generate

    def generate_with_same_counts_different_membership():
        datasets = original_generate()
        dataset = datasets[0]
        train_index = int(np.flatnonzero(dataset.train_mask)[0])
        test_index = int(np.flatnonzero(dataset.test_mask)[0])
        dataset.train_mask[train_index] = False
        dataset.test_mask[test_index] = False
        dataset.train_mask[test_index] = True
        dataset.test_mask[train_index] = True
        return datasets

    monkeypatch.setattr(
        generator, "generate", generate_with_same_counts_different_membership
    )
    monkeypatch.setattr(
        service.study, "get_datasets_generator", lambda _config: generator
    )

    trained = service.execute(TrainCommand(confirmed=True))

    assert trained.ok is False
    assert "differs from its reviewed preview" in trained.message
    assert service.study.datasets == []


def test_training_blocks_tampered_preview_coverage_evidence_even_when_digest_matches(
    service_factory,
    monkeypatch,
) -> None:
    """A receipt binds the rendered allocation evidence as well as mask membership."""
    service, _epoch = service_factory(_two_subject_epoch_data())
    specification = _specification()
    generation = service.get_view_publication().generation
    preview = service.get_dataset_split_preview(
        DatasetSplitPreviewRequest(
            request_id="coverage-evidence-preview",
            publication_generation=generation,
            specification=specification,
        )
    )
    tampered_row = replace(
        preview.receipt.rows[0],
        test_selected_group_count=preview.receipt.rows[0].test_selected_group_count + 1,
        test_missing_class_names=("Left",),
        saliency_source="unavailable",
    )
    tampered_receipt = replace(
        preview.receipt,
        rows=(tampered_row, *preview.receipt.rows[1:]),
    )
    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=tampered_receipt,
        ),
        expected_publication_generation=generation,
    )
    assert saved.ok is True
    _configure_training(service)
    service.training.start_training = MagicMock(
        side_effect=lambda **_kwargs: _publish_training_identity(service)
    )
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda *_args, **_kwargs: ResourcePreflightResult(
            issues=(), diagnostics={"risk_level": "safe"}
        ),
    )

    trained = service.execute(TrainCommand(confirmed=True))

    assert trained.ok is False
    assert "reviewed preview" in trained.message
    assert service.study.datasets == []


def test_preview_receipt_aggregate_evidence_rejects_tampering_after_many_rows(
    service_factory,
) -> None:
    """The receipt binds totals as well as every published row detail."""
    service, epoch = service_factory()
    specification = _specification()
    config = specification.to_config()
    datasets = []
    for index in range(51):
        dataset = _materialized_dataset(epoch)
        dataset.name = f"row-{index:02d}"
        datasets.append(dataset)
    generation_service = service.dataset_generation
    rows = split_preview_rows(
        datasets,
        test_rule=next(rule for rule in config.test_splitter_list if rule.is_option),
        validation_rule=next(
            (rule for rule in config.val_splitter_list if rule.is_option), None
        ),
    )
    summary = {
        "total_count": len(rows),
        "truncated_count": 0,
        "train_count": sum(row["train_count"] for row in rows),
        "validation_count": sum(row["validation_count"] for row in rows),
        "test_count": sum(row["test_count"] for row in rows),
        "rows": rows,
    }

    for key in (
        "total_count",
        "truncated_count",
        "train_count",
        "validation_count",
        "test_count",
    ):
        tampered = dict(summary)
        tampered[key] = int(tampered[key]) + 1
        with pytest.raises(PreconditionError, match="evidence differs"):
            generation_service._require_preview_evidence_matches(
                tampered,
                datasets,
                config,
            )


def test_recommendation_preserves_only_manual_fields_across_split_transition(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    initial_specification = _specification()
    initial_generation = service.get_view_publication().generation
    initial_saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=initial_specification.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=initial_generation,
    )
    assert initial_saved.ok is True
    initial = service.get_training_recommendation(
        prospective_model_name="EEGNet",
    )
    manual_epochs = initial.values.epochs + 7
    configured = service.execute(
        attach_training_submission_provenance(
            ConfigureTrainingCommand(
                model_name="EEGNet",
                epoch=manual_epochs,
                batch_size=initial.values.batch_size,
                learning_rate=initial.values.learning_rate,
                device="cpu",
                optimizer=initial.values.optimizer,
                evaluation_option=initial.values.evaluation_strategy,
            ),
            frozenset({TrainingRecommendationField.EPOCHS}),
        )
    )
    assert configured.ok is True
    assert configured.state.training.recommendation is not None
    assert configured.state.training.recommendation.manual_fields == (
        TrainingRecommendationField.EPOCHS,
    )

    no_validation_specification = DatasetSplitSpecification.from_payload(
        {
            "train_type": "Individual",
            "is_cross_validation": False,
            "val_splitters": [],
            "test_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": "0.2",
                }
            ],
        }
    )
    next_generation = service.get_view_publication().generation
    changed = service.execute(
        SaveDatasetSplitCommand(
            split_config=no_validation_specification.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=next_generation,
    )
    assert changed.ok is True

    refreshed = service.get_training_recommendation(
        prospective_model_name="Deep4Net",
    )
    assert refreshed.values.epochs == manual_epochs
    assert refreshed.provenance["epochs"] is TrainingSettingProvenance.MANUAL
    assert refreshed.values.evaluation_strategy == LAST_EPOCH_STRATEGY
    assert refreshed.provenance["evaluation_strategy"] is (
        TrainingSettingProvenance.RECOMMENDED
    )

    materialized = _materialized_dataset(epoch)
    materialized.train_mask[:] = False
    materialized.val_mask[:] = False
    materialized.test_mask[:] = False
    materialized.train_mask[:8] = True
    materialized.test_mask[8:] = True
    generator = MagicMock()
    generator.generate.return_value = [materialized]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    service.training.start_training = MagicMock(
        side_effect=lambda **_kwargs: _publish_training_identity(service)
    )
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda *_args, **_kwargs: ResourcePreflightResult(
            issues=(), diagnostics={"risk_level": "safe"}
        ),
    )

    trained = service.execute(TrainCommand(confirmed=True))
    final_recommendation = service.get_training_recommendation(
        prospective_model_name="Deep4Net",
    )

    assert trained.ok is True, trained.diagnostics.get("split_audit")
    assert final_recommendation.values.epochs == manual_epochs
    assert final_recommendation.values.evaluation_strategy == LAST_EPOCH_STRATEGY
    assert final_recommendation.manual_fields == (TrainingRecommendationField.EPOCHS,)


def test_train_materializes_once_and_state_reads_skip_epoch_payload(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    specification = _specification()
    generation = service.get_view_publication().generation
    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=generation,
    )
    assert saved.ok is True
    _configure_training(service)
    train_capability = service.get_capabilities().get(CommandName.TRAIN)
    assert train_capability.enabled is True
    assert "Save a valid data splitting specification before training." not in (
        train_capability.reasons
    )

    dataset = _materialized_dataset(epoch)
    generator = MagicMock()
    generator.generate.return_value = [dataset]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    service.training.start_training = MagicMock(
        side_effect=lambda **_kwargs: _publish_training_identity(service)
    )

    import XBrainLab.backend.application.dataset_generation_service as split_service

    def unexpected_digest(_datasets):
        pytest.fail(
            "A split saved without a preview receipt must not hash epoch labels"
        )

    monkeypatch.setattr(split_service, "materialization_digest", unexpected_digest)
    real_audit = split_service.audit_dataset_splits
    audit_calls = 0

    def counting_audit(*args, **kwargs):
        nonlocal audit_calls
        audit_calls += 1
        return real_audit(*args, **kwargs)

    monkeypatch.setattr(split_service, "audit_dataset_splits", counting_audit)
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda *_args, **_kwargs: ResourcePreflightResult(
            issues=(), diagnostics={"risk_level": "safe"}
        ),
    )

    first = service.execute(TrainCommand(confirmed=True))
    original_epoch_getter = dataset.get_epoch_data
    hostile_epoch_getter = MagicMock(
        side_effect=AssertionError("state reads must not access epoch payload")
    )
    dataset.get_epoch_data = hostile_epoch_getter  # type: ignore[method-assign]
    direct_state = service.dataset_generation.dataset_split_state([dataset])
    first_snapshot = service.get_state()
    second_snapshot = service.get_state()
    hostile_epoch_getter.assert_not_called()
    dataset.get_epoch_data = original_epoch_getter  # type: ignore[method-assign]

    unchanged_generation = service.get_view_publication().generation
    unchanged = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=unchanged_generation,
    )
    second = service.execute(TrainCommand(confirmed=True))

    assert first.ok is True
    assert second.ok is True
    assert generator.generate.call_count == 1
    assert audit_calls == 1
    assert first.diagnostics["split_preparation"]["materialized"] is True
    assert second.diagnostics["split_preparation"]["cache_reused"] is True
    assert unchanged.ok is True
    assert unchanged.state.dataset.split_materialized is True
    assert direct_state.split_materialized is True
    assert (
        first_snapshot.dataset.active_split_summary
        == second_snapshot.dataset.active_split_summary
    )
    assert first_snapshot.dataset.active_split_summary["audit"]["ok"] is True


def test_changed_split_spec_invalidates_materialized_masks_without_regeneration(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    first_spec = _specification(ratio="0.2")
    generation = service.get_view_publication().generation
    service.execute(
        SaveDatasetSplitCommand(
            split_config=first_spec.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=generation,
    )
    _configure_training(service)
    generator = MagicMock()
    generator.generate.return_value = [_materialized_dataset(epoch)]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    service.training.start_training = MagicMock(
        side_effect=lambda **_kwargs: _publish_training_identity(service)
    )
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda *_args, **_kwargs: ResourcePreflightResult(
            issues=(), diagnostics={"risk_level": "safe"}
        ),
    )
    assert service.execute(TrainCommand(confirmed=True)).ok is True
    previous_datasets = list(service.study.datasets)
    previous_trainer = service.study.training_manager.trainer
    previous_summary = service.get_state().dataset.active_split_summary

    next_spec = _specification(ratio="0.25")
    next_generation = service.get_view_publication().generation
    changed = service.execute(
        SaveDatasetSplitCommand(
            split_config=next_spec.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=next_generation,
    )

    assert changed.ok is True
    assert changed.state.dataset.split_spec_saved is True
    assert changed.state.dataset.split_materialized is False
    assert changed.state.dataset.available is True
    assert changed.state.dataset.split_lifecycle.value == "saved"
    assert changed.state.dataset.active_split_summary == previous_summary
    assert service.study.datasets == previous_datasets
    assert service.study.training_manager.trainer is previous_trainer
    assert generator.generate.call_count == 1


def test_train_blocks_existing_datasets_without_saved_split_specification(
    request,
) -> None:
    study = Study()
    raw = _raw()
    epoch = _epoch_data()
    study.data_manager.loaded_data_list = [raw]
    study.data_manager.preprocessed_data_list = [raw]
    study.data_manager.epoch_data = epoch
    study.data_manager.datasets = [_materialized_dataset(epoch)]
    service = ApplicationService(study)
    request.addfinalizer(service.close)
    _configure_training(service)

    capability = service.get_capabilities().get(CommandName.TRAIN)
    result = service.execute(TrainCommand(confirmed=True))

    assert capability.enabled is False
    assert "Save a valid data splitting specification before training." in (
        capability.reasons
    )
    assert result.failed is True
    assert (
        "Save a valid data splitting specification before training." in result.message
    )


def test_changed_epoch_invalidates_saved_split_and_train_capability(
    service_factory,
) -> None:
    service, _epoch = service_factory()
    specification = _specification()
    generation = service.get_view_publication().generation
    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=generation,
    )
    assert saved.ok is True

    service.study.data_manager.epoch_data = _epoch_data()
    state = service.get_state()
    train_capability = service.get_capabilities().get(CommandName.TRAIN)

    assert state.dataset.split_spec_saved is False
    assert state.dataset.split_preview_summary == {}
    assert train_capability.enabled is False
    assert "Save a valid data splitting specification before training." in (
        train_capability.reasons
    )


def test_mismatched_preview_receipt_is_rejected_without_saving_stale_rows(
    service_factory,
) -> None:
    service, epoch = service_factory()
    generation = service.get_view_publication().generation
    previewed = _specification(ratio="0.2")
    submitted = _specification(ratio="0.25")

    result = service.execute(
        SaveDatasetSplitCommand(
            split_config=submitted.to_payload(),
            preview_receipt=_receipt(
                previewed,
                generation=generation,
                epoch=epoch,
            ),
        ),
        expected_publication_generation=generation,
    )

    assert result.failed is True
    assert "preview receipt" in result.message.casefold()
    assert result.state.dataset.split_spec_saved is False
    assert result.state.dataset.split_preview_summary == {}


def test_stale_publication_and_epoch_preview_receipts_are_rejected(
    service_factory,
) -> None:
    service, epoch = service_factory()
    specification = _specification()
    original_generation = service.get_view_publication().generation
    publication_receipt = _receipt(
        specification,
        generation=original_generation,
        epoch=epoch,
    )
    _configure_training(service)
    current_generation = service.get_view_publication().generation

    stale_publication = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=publication_receipt,
        ),
        expected_publication_generation=current_generation,
    )

    epoch_generation = service.get_view_publication().generation
    epoch_receipt = _receipt(
        specification,
        generation=epoch_generation,
        epoch=epoch,
    )
    service.study.data_manager.epoch_data = _epoch_data()
    stale_epoch = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=epoch_receipt,
        ),
        expected_publication_generation=epoch_generation,
    )

    assert stale_publication.failed is True
    assert "stale" in stale_publication.message.casefold()
    assert stale_epoch.failed is True
    assert "current EEG epochs" in stale_epoch.message


def test_commands_save_split_then_train_materializes_once(
    service_factory, monkeypatch
) -> None:
    service, epoch = service_factory()
    generator = MagicMock()
    generator.generate.return_value = [_materialized_dataset(epoch)]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    service.training.start_training = MagicMock(
        side_effect=lambda **_kwargs: _publish_training_identity(service)
    )
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda *_args, **_kwargs: ResourcePreflightResult(
            issues=(), diagnostics={"risk_level": "safe"}
        ),
    )

    saved = service.execute(
        SaveDatasetSplitCommand(split_config=_specification().to_payload()),
    )
    configured = service.execute(
        ConfigureTrainingCommand(
            model_name="EEGNet",
            epoch=1,
            batch_size=4,
            learning_rate=0.001,
            device="cpu",
        ),
    )
    trained = service.execute(TrainCommand(confirmed=True))

    assert saved.ok is True
    assert saved.state.dataset.split_spec_saved is True
    assert saved.state.dataset.available is False
    assert configured.ok is True
    assert trained.ok is True
    assert generator.generate.call_count == 1


def test_train_failure_result_and_state_share_bounded_audit_and_preserve_old_state(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    specification = _specification()
    generation = service.get_view_publication().generation
    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=generation,
    )
    assert saved.ok is True
    _configure_training(service)

    old_dataset = _materialized_dataset(epoch)
    old_trainer = Trainer([])
    old_trainer.run(interact=False)
    service.study.data_manager.datasets = [old_dataset]
    service.study.data_manager.dataset_generator = MagicMock(name="old_generator")
    service.study.training_manager.trainer = old_trainer

    candidate = _materialized_dataset(epoch)
    generator = MagicMock()
    generator.generate.return_value = [candidate]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    issues = [
        SimpleNamespace(
            dataset_name=f"candidate-{index}",
            severity="error",
            message="train and test splits overlap",
            indices=list(range(1_000)),
            details={"samples": list(range(1_000)), "kind": "overlap"},
        )
        for index in range(30)
    ]
    full_serializer = MagicMock(
        side_effect=AssertionError("failed audits must not serialize full payloads")
    )
    audit = SimpleNamespace(
        ok=False,
        dataset_count=1,
        issues=issues,
        to_dict=full_serializer,
    )
    monkeypatch.setattr(
        "XBrainLab.backend.application.dataset_generation_service.audit_dataset_splits",
        lambda *_args, **_kwargs: audit,
    )

    result = service.execute(TrainCommand(confirmed=True))

    assert result.failed is True
    assert result.diagnostics["state_preserved"] is True
    result_audit = result.diagnostics["split_audit"]
    state_audit = result.state.dataset.last_split_attempt["audit"]
    assert result_audit == state_audit
    assert len(result_audit["issues"]) == 20
    assert result_audit["truncated_issue_count"] == 10
    assert all(len(issue["indices"]) == 10 for issue in result_audit["issues"])
    assert all(
        len(issue["details"]["samples"]) == 10 for issue in result_audit["issues"]
    )
    assert service.study.datasets == [old_dataset]
    assert service.study.datasets[0] is old_dataset
    assert service.study.training_manager.trainer is old_trainer
    assert result.state.dataset.split_lifecycle.value == "failed"
    assert result.state.dataset.active_split_summary == {}
    full_serializer.assert_not_called()


def _install_existing_training_state(
    service: ApplicationService,
    epoch: Epochs,
) -> tuple[Dataset, Trainer, Any]:
    old_dataset = _materialized_dataset(epoch)
    old_trainer = Trainer([])
    old_trainer.run(interact=False)
    completed_history = MagicMock(name="completed_training_history")
    completed_history.get_name.return_value = "completed sentinel"
    completed_history.get_plans.return_value = []
    old_trainer.training_plan_holders = [completed_history]
    service.study.data_manager.datasets = [old_dataset]
    service.study.data_manager.dataset_generator = MagicMock(name="old_generator")
    service.study.training_manager.trainer = old_trainer
    return old_dataset, old_trainer, completed_history


def _save_split_and_configure_training(
    service: ApplicationService,
    epoch: Epochs,
) -> None:
    specification = _specification()
    generation = service.get_view_publication().generation
    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config=specification.to_payload(),
            preview_receipt=None,
        ),
        expected_publication_generation=generation,
    )
    assert saved.ok is True
    _configure_training(service)


def test_training_resource_block_preserves_active_dataset_and_trainer(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    _save_split_and_configure_training(service, epoch)
    old_dataset, old_trainer, _history = _install_existing_training_state(
        service, epoch
    )
    candidate = _materialized_dataset(epoch)
    generator = MagicMock()
    generator.generate.return_value = [candidate]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    service.training.start_training = MagicMock()
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda datasets, *_args: ResourcePreflightResult(
            issues=("Candidate split exceeds available memory.",),
            diagnostics={
                "risk_level": "blocking",
                "dataset_ids": [id(dataset) for dataset in datasets],
            },
        ),
    )

    result = service.execute(TrainCommand(confirmed=True))

    assert result.failed is True
    assert result.diagnostics["state_preserved"] is True
    assert result.diagnostics["resource_preflight"]["risk_level"] == "blocking"
    assert result.diagnostics["resource_preflight"]["dataset_ids"] == [id(candidate)]
    assert service.study.datasets[0] is old_dataset
    assert service.study.training_manager.trainer is old_trainer
    assert generator.generate.call_count == 1
    assert service.dataset_generation.discard_prepared_split() is False
    service.training.start_training.assert_not_called()


def test_training_start_failure_restores_active_dataset_trainer_and_history(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    _save_split_and_configure_training(service, epoch)
    old_dataset, old_trainer, history = _install_existing_training_state(service, epoch)
    old_generator = service.study.data_manager.dataset_generator
    history_before = old_trainer.training_plan_holders

    candidate = _materialized_dataset(epoch)
    generator = MagicMock()
    generator.generate.return_value = [candidate]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    failed_replacement_trainer = MagicMock(name="failed_replacement_trainer")

    def fail_after_replacement_trainer_is_published(**_kwargs) -> None:
        service.study.training_manager.trainer = failed_replacement_trainer
        raise RuntimeError("training startup failed")

    service.training.start_training = MagicMock(
        side_effect=fail_after_replacement_trainer_is_published
    )
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda datasets, *_args: ResourcePreflightResult(
            issues=(),
            diagnostics={
                "risk_level": "safe",
                "dataset_ids": [id(dataset) for dataset in datasets],
            },
        ),
    )

    result = service.execute(TrainCommand(confirmed=True))

    assert result.failed is True
    assert result.diagnostics["state_preserved"] is True
    assert result.diagnostics["split_rollback"] is True
    assert service.study.datasets == [old_dataset]
    assert service.study.datasets[0] is old_dataset
    assert service.study.data_manager.dataset_generator is old_generator
    assert service.study.training_manager.trainer is old_trainer
    assert old_trainer.training_plan_holders is history_before
    assert old_trainer.training_plan_holders == [history]
    failed_replacement_trainer.clean.assert_called_once_with(force_update=True)
    assert service.dataset_generation.discard_prepared_split() is False


def test_split_commit_cleanup_failure_restores_trainer_and_dataset(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    _save_split_and_configure_training(service, epoch)
    old_dataset, old_trainer, history = _install_existing_training_state(service, epoch)
    old_generator = service.study.data_manager.dataset_generator
    candidate_dataset = _materialized_dataset(epoch)
    generator = MagicMock()
    generator.generate.return_value = [candidate_dataset]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    candidate = service.dataset_generation.prepare_saved_split_candidate()
    original_clean = old_trainer.clean
    clean_attempts = 0

    def fail_once(*, force_update: bool) -> None:
        nonlocal clean_attempts
        clean_attempts += 1
        if clean_attempts == 1:
            old_trainer.training_plan_holders = []
            raise RuntimeError("trainer cleanup failed")
        original_clean(force_update=force_update)

    monkeypatch.setattr(old_trainer, "clean", fail_once)

    with pytest.raises(ApplicationError) as exc_info:
        service.dataset_generation.commit_prepared_split(candidate)

    assert exc_info.value.diagnostics["state_preserved"] is True
    assert clean_attempts == 2
    assert service.study.datasets == [old_dataset]
    assert service.study.data_manager.dataset_generator is old_generator
    assert service.study.training_manager.trainer is old_trainer
    assert old_trainer.training_plan_holders == [history]


def test_real_deferred_start_failure_restores_saliency_and_pipeline_identities(
    service_factory,
    monkeypatch,
) -> None:
    service, _epoch = service_factory()
    initial_specification = _specification(ratio="0.2")
    assert service.execute(
        SaveDatasetSplitCommand(split_config=initial_specification.to_payload())
    ).ok
    initial_candidate = service.dataset_generation.prepare_saved_split_candidate()
    service.dataset_generation.commit_prepared_split(initial_candidate)
    _configure_training(service)

    service.study.generate_plan(force_update=True, append=False)
    manager = service.study.training_manager
    previous_trainer = manager.trainer
    assert previous_trainer is not None
    previous_dataset = service.study.datasets[0]
    previous_generator = service.study.data_manager.dataset_generator
    dataset_generation = service.dataset_generation
    previous_active_split = dataset_generation._active_split
    previous_split_summary = service.get_state().dataset.active_split_summary
    previous_record = previous_trainer.get_training_plan_holders()[0].get_plans()[0]
    saliency_result = EvalRecord(
        label=np.asarray([0, 1], dtype=int),
        output=np.asarray([[0.9, 0.1], [0.2, 0.8]], dtype=np.float32),
        gradient={0: np.ones((1, 2, 4), dtype=np.float32)},
        gradient_input={},
        smoothgrad={},
        smoothgrad_sq={},
        vargrad={},
        evaluation_split="test",
    )
    previous_record.set_evaluation_records(
        {"test": saliency_result}, primary_split="test"
    )
    training_generation = previous_trainer.get_state_snapshot_token().generation
    previous_saliency_status = (
        PostTrainingSaliencyStatus.pending(
            generation=7,
            run=TrainingRunIdentity(
                trainer_id=previous_trainer.get_state_snapshot_identity(),
                run_id=1,
            ),
            training_generation=training_generation,
            methods=("Gradient",),
        )
        .transition(
            generation=7,
            phase=PostTrainingSaliencyPhase.RUNNING,
            message="Automatic saliency is running.",
        )
        .transition(
            generation=7,
            phase=PostTrainingSaliencyPhase.SUCCEEDED,
            message="Automatic saliency finished.",
        )
    )
    manager._saliency_request_sequence = previous_saliency_status.generation
    manager._saliency_job_sequence = previous_saliency_status.generation
    manager._post_training_saliency_status = previous_saliency_status

    replacement_specification = _specification(ratio="0.25")
    assert service.execute(
        SaveDatasetSplitCommand(split_config=replacement_specification.to_payload())
    ).ok
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda *_args, **_kwargs: ResourcePreflightResult(
            issues=(), diagnostics={"risk_level": "safe"}
        ),
    )
    failed_trainers: list[Trainer] = []

    def fail_after_real_plan_generation(*, interact: bool = False) -> None:
        del interact
        replacement_trainer = manager.trainer
        assert replacement_trainer is not None
        assert replacement_trainer is not previous_trainer
        failed_trainers.append(replacement_trainer)
        raise RuntimeError("injected training start failure")

    monkeypatch.setattr(service.study, "train", fail_after_real_plan_generation)

    result = service.execute(TrainCommand(confirmed=True))

    assert result.failed is True
    assert result.diagnostics["state_preserved"] is True
    assert result.diagnostics["split_rollback"] is True
    assert len(failed_trainers) == 1
    assert failed_trainers[0].interrupt is True
    assert all(
        holder.interrupt for holder in failed_trainers[0].get_training_plan_holders()
    )
    assert service.study.datasets[0] is previous_dataset
    assert service.study.data_manager.dataset_generator is previous_generator
    assert manager.trainer is previous_trainer
    assert dataset_generation._active_split is previous_active_split
    assert service.get_state().dataset.active_split_summary == previous_split_summary
    assert manager.get_post_training_saliency_status() is previous_saliency_status
    restored_record = previous_trainer.get_training_plan_holders()[0].get_plans()[0]
    assert restored_record is previous_record
    assert restored_record.get_saliency_eval_record() is saliency_result


def test_training_restart_failure_restores_verified_split_history(
    service_factory, monkeypatch
) -> None:
    service, epoch = service_factory()
    _save_split_and_configure_training(service, epoch)
    candidate = _materialized_dataset(epoch)
    generator = MagicMock()
    generator.generate.return_value = [candidate]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda datasets, *_args: ResourcePreflightResult(
            issues=(),
            diagnostics={
                "risk_level": "safe",
                "dataset_ids": [id(dataset) for dataset in datasets],
            },
        ),
    )
    service.training.start_training = MagicMock(
        side_effect=lambda **_kwargs: _publish_training_identity(service)
    )
    assert service.execute(TrainCommand(confirmed=True)).ok is True

    verified_dataset = service.study.datasets[0]
    verified_generator = service.study.data_manager.dataset_generator
    previous_trainer = service.study.training_manager.trainer
    assert previous_trainer is not None
    history = MagicMock(name="verified_training_history")
    previous_trainer.training_plan_holders = [history]
    failed_replacement_trainer = MagicMock(name="failed_restart_trainer")

    def fail_restart_after_replacement(**_kwargs) -> None:
        service.study.training_manager.trainer = failed_replacement_trainer
        raise RuntimeError("training restart failed")

    service.training.start_training = MagicMock(
        side_effect=fail_restart_after_replacement
    )

    result = service.execute(TrainCommand(confirmed=True))

    assert result.failed is True
    assert result.diagnostics["state_preserved"] is True
    assert result.diagnostics["split_rollback"] is True
    assert service.study.datasets[0] is verified_dataset
    assert service.study.data_manager.dataset_generator is verified_generator
    assert service.study.training_manager.trainer is previous_trainer
    assert previous_trainer.training_plan_holders == [history]
    failed_replacement_trainer.clean.assert_called_once_with(force_update=True)


def test_real_append_restart_failure_removes_only_new_training_plans(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    _save_split_and_configure_training(service, epoch)
    candidate = _materialized_dataset(epoch)
    generator = MagicMock()
    generator.generate.return_value = [candidate]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda *_args, **_kwargs: ResourcePreflightResult(
            issues=(), diagnostics={"risk_level": "safe"}
        ),
    )
    real_start_training = service.training.start_training
    service.training.start_training = MagicMock(
        side_effect=lambda **_kwargs: _publish_training_identity(service)
    )
    assert service.execute(TrainCommand(confirmed=True)).ok is True

    previous_trainer = Trainer([])
    completed_history = MagicMock(name="completed_history")
    previous_trainer.training_plan_holders.append(completed_history)
    previous_trainer.current_idx = 1
    service.study.training_manager.trainer = previous_trainer
    service.training.start_training = real_start_training
    monkeypatch.setattr(
        service.study,
        "train",
        MagicMock(side_effect=RuntimeError("training admission failed")),
    )

    result = service.execute(TrainCommand(confirmed=True))

    assert result.failed is True
    assert result.diagnostics["state_preserved"] is True
    assert result.diagnostics["split_rollback"] is True
    assert service.study.training_manager.trainer is previous_trainer
    assert previous_trainer.training_plan_holders == [completed_history]
    assert previous_trainer.current_idx == 1


def test_cleanup_failure_keeps_candidate_dataset_and_trainer_paired(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    _save_split_and_configure_training(service, epoch)
    old_dataset, old_trainer, _history = _install_existing_training_state(
        service,
        epoch,
    )
    candidate = _materialized_dataset(epoch)
    generator = MagicMock()
    generator.generate.return_value = [candidate]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    failed_trainer = MagicMock(name="failed_trainer")
    failed_trainer.clean.side_effect = RuntimeError("cleanup failed")

    def fail_after_replacement(**_kwargs) -> None:
        service.study.training_manager.trainer = failed_trainer
        raise RuntimeError("training startup failed")

    service.training.start_training = MagicMock(side_effect=fail_after_replacement)
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda *_args, **_kwargs: ResourcePreflightResult(
            issues=(), diagnostics={"risk_level": "safe"}
        ),
    )

    result = service.execute(TrainCommand(confirmed=True))

    assert result.failed is True
    assert result.diagnostics["state_preserved"] is False
    assert result.diagnostics["split_rollback"] is False
    assert result.diagnostics["rollback_failed"] is True
    assert service.study.datasets == [candidate]
    assert service.study.training_manager.trainer is failed_trainer
    assert service.study.datasets != [old_dataset]
    assert service.study.training_manager.trainer is not old_trainer


def test_training_resource_warning_and_cancel_preserve_active_identity(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    _save_split_and_configure_training(service, epoch)
    old_dataset, old_trainer, history = _install_existing_training_state(service, epoch)
    candidate = _materialized_dataset(epoch)
    generator = MagicMock()
    generator.generate.return_value = [candidate]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    service.training.start_training = MagicMock()
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda datasets, *_args: ResourcePreflightResult(
            issues=(),
            warnings=("Candidate split may use most available memory.",),
            diagnostics={
                "risk_level": "warning",
                "dataset_ids": [id(dataset) for dataset in datasets],
            },
        ),
    )

    active_summary_before = service.get_state().dataset.active_split_summary
    history_before = old_trainer.training_plan_holders
    warning = service.execute(TrainCommand(confirmed=True))
    token = warning.diagnostics["resource_preflight"]["confirmation_token"]
    state_after_warning = service.get_state()
    cancelled = service.execute(
        DiscardTrainingPreparationCommand(resource_preflight_token=token)
    )
    candidate_remained_after_cancel = (
        service.dataset_generation.discard_prepared_split()
    )
    replay = service.execute(
        TrainCommand(
            confirmed=True,
            resource_preflight_confirmed=True,
            resource_preflight_token=token,
        )
    )
    state_after_cancel = service.get_state()

    assert warning.failed is True
    assert warning.error_type.value == "confirmation_required"
    assert cancelled.ok is True
    assert cancelled.diagnostics["candidate_discarded"] is True
    assert candidate_remained_after_cancel is False
    assert replay.failed is True
    assert replay.error_type.value == "confirmation_required"
    assert replay.diagnostics["resource_preflight"]["confirmation_token"] != token
    assert warning.diagnostics["resource_preflight"]["dataset_ids"] == [id(candidate)]
    assert service.study.datasets[0] is old_dataset
    assert service.study.training_manager.trainer is old_trainer
    assert old_trainer.training_plan_holders is history_before
    assert old_trainer.training_plan_holders == [history]
    assert state_after_warning.dataset.active_split_summary == active_summary_before
    assert state_after_warning.dataset.split_materialized is False
    assert state_after_cancel.dataset.active_split_summary == active_summary_before
    assert state_after_cancel.dataset.split_materialized is False
    assert generator.generate.call_count == 2
    service.training.start_training.assert_not_called()


def test_confirmed_resource_retry_reuses_candidate_and_commits_once(
    service_factory,
    monkeypatch,
) -> None:
    service, epoch = service_factory()
    _save_split_and_configure_training(service, epoch)
    _old_dataset, old_trainer, _history = _install_existing_training_state(
        service, epoch
    )
    candidate = _materialized_dataset(epoch)
    generator = MagicMock()
    generator.generate.return_value = [candidate]
    service.study.get_datasets_generator = MagicMock(return_value=generator)
    service.training.start_training = MagicMock(
        side_effect=lambda **_kwargs: _publish_training_identity(service)
    )
    monkeypatch.setattr(
        "XBrainLab.backend.application.training_service.check_training_resource_preflight",
        lambda datasets, *_args: ResourcePreflightResult(
            issues=(),
            warnings=("Candidate split may use most available memory.",),
            diagnostics={
                "risk_level": "warning",
                "dataset_ids": [id(dataset) for dataset in datasets],
            },
        ),
    )
    original_commit = service.pipeline_transaction.commit_dataset_replacement
    commit = MagicMock(wraps=original_commit)
    service.pipeline_transaction.commit_dataset_replacement = commit

    warning = service.execute(TrainCommand(confirmed=True))
    token = warning.diagnostics["resource_preflight"]["confirmation_token"]
    confirmed = service.execute(
        TrainCommand(
            confirmed=True,
            resource_preflight_confirmed=True,
            resource_preflight_token=token,
        )
    )

    assert warning.failed is True
    assert confirmed.ok is True
    assert generator.generate.call_count == 1
    assert commit.call_count == 1
    assert service.study.datasets[0] is candidate
    assert service.study.training_manager.trainer is not old_trainer
    assert confirmed.diagnostics["split_preparation"]["materialized"] is True
    assert (
        confirmed.diagnostics["resource_preflight"]["confirmation_receipt_reused"]
        is True
    )
    assert confirmed.state.dataset.split_lifecycle.value == "verified"
    assert confirmed.state.dataset.active_split_summary["audit"]["ok"] is True
    assert confirmed.state.dataset.last_split_attempt == {}


def test_preview_receipt_serialization_keeps_every_row() -> None:
    specification = _specification()
    rows = tuple(
        DatasetSplitPreviewRow(
            name=f"subject-{index}",
            train_count=8,
            validation_count=2,
            test_count=2,
        )
        for index in range(1_000)
    )
    publication = DatasetSplitPreviewPublication(
        request=DatasetSplitPreviewRequest(
            request_id="bounded-preview",
            publication_generation=1,
            specification=specification,
        ),
        generation=1,
        epoch_token=1,
        rows=rows,
        total_count=1_000,
        truncated_count=0,
        train_count=8_000,
        validation_count=2_000,
        test_count=2_000,
    )

    payload = publication.receipt.summary_payload()
    serialized = json.loads(json.dumps(payload))

    assert len(serialized["rows"]) == 1_000
    assert serialized["dataset_count"] == 1_000
    assert serialized["total_count"] == 1_000
    assert serialized["truncated_count"] == 0
    assert serialized["train_count"] == 8_000

    expanded = DatasetSplitPreviewPublication(
        request=publication.request,
        generation=1,
        epoch_token=1,
        rows=(
            *rows,
            DatasetSplitPreviewRow(
                name="overflow",
                train_count=1,
                validation_count=0,
                test_count=0,
            ),
        ),
        total_count=1_001,
        truncated_count=0,
        train_count=8_001,
        validation_count=2_000,
        test_count=2_000,
    )
    assert len(expanded.rows) == 1_001
