"""Focused tests for dataset-generation command handlers."""

from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pytest

from tests.split_data import materialized_dataset, split_epochs
from tests.unit.backend.application.split_inputs import split_rule
from XBrainLab.backend.application.commands import (
    ClearDatasetsCommand,
    SaveDatasetSplitCommand,
)
from XBrainLab.backend.application.dataset_generation_service import (
    DatasetGenerationCommandService,
)
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.backend.application.results import ErrorType
from XBrainLab.backend.dataset.epochs import Epochs, EpochWindowProvenance
from XBrainLab.backend.splitting.allocation import DatasetGenerator
from XBrainLab.backend.splitting.audit import SplitAuditIssue, SplitAuditResult
from XBrainLab.backend.splitting.options import SplitByType, SplitUnit, TrainingType
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyStatus,
)
from XBrainLab.backend.training.trainer import Trainer


def _dataset(split="train train val test", *, verified=True):
    roles = np.asarray(split.split())
    count = len(roles)
    epoch = Epochs([])
    epoch.subject = np.array([1, 1, 2, 3])[:count]
    epoch.session = epoch.subject.copy()
    epoch.label = np.array([1, 2, 1, 2])[:count]
    epoch.data = np.zeros((count, 1, 100), dtype=np.float32)
    epoch.trial_group = np.arange(count)
    source_id = (
        "content-sha256:" + "a" * 64
        if verified
        else "unverified-wrapper-sha256:" + "b" * 64
    )
    epoch.epoch_window_provenance = tuple(
        EpochWindowProvenance(
            source_recording_id=source_id,
            event_sample=index * 100,
            window_start_sample=index * 100,
            window_end_sample_exclusive=(index + 1) * 100,
            source_sfreq=100.0,
            epoch_sfreq=100.0,
            tmin_seconds=0.0,
            tmax_seconds=0.99,
            source_coordinates_verified=verified,
        )
        for index in range(count)
    )
    dataset = materialized_dataset(epoch)
    dataset.name = "focused-dataset"
    dataset.train_mask = roles == "train"
    dataset.val_mask = roles == "val"
    dataset.test_mask = roles == "test"
    return dataset


@pytest.fixture
def study():
    study = Study()
    study.data_manager.epoch_data = split_epochs(stride=100, samples=100)
    return study


@pytest.fixture
def service(study):
    return DatasetGenerationCommandService(
        study=study, training=study, has_trainer=study.training_manager.has_trainer
    )


def _install_previous_split(study):
    dataset = materialized_dataset(study.epoch_data)
    generator = study.get_datasets_generator(dataset.config)
    generator.datasets = [dataset]
    trainer = Trainer([])
    study.data_manager.datasets = generator.datasets
    study.data_manager.dataset_generator = generator
    study.training_manager.trainer = trainer
    return dataset, generator, trainer


def _save_and_prepare(
    service: DatasetGenerationCommandService, command: SaveDatasetSplitCommand
):
    saved = service.handle_save_dataset_split(command)
    assert isinstance(saved, tuple)
    candidate = service.prepare_saved_split_candidate()
    prepared = service.commit_prepared_split(candidate)
    return saved, prepared


@pytest.mark.parametrize("result", [None, ()])
def test_train_rejects_non_list_generation_even_with_stored_datasets(
    service, study, monkeypatch, result
):
    previous = study.datasets

    def malformed_generation(generator):
        generator.datasets = [materialized_dataset(generator.epoch_data)]
        return result

    monkeypatch.setattr(DatasetGenerator, "generate", malformed_generation)
    service.handle_save_dataset_split(SaveDatasetSplitCommand())
    with pytest.raises(ApplicationError, match="invalid prepared result"):
        service.prepare_saved_split_candidate()
    assert study.datasets is previous
    assert study.dataset_generator is None


def test_dataset_generation_service_builds_config_audits_and_summarizes(
    service, study
) -> None:
    epoch = _dataset().get_epoch_data()
    epoch.subject[:] = 1
    study.data_manager.epoch_data = epoch

    (message, saved), payload = _save_and_prepare(
        service,
        SaveDatasetSplitCommand(
            split_strategy="trial",
            training_mode="group",
            test_ratio=0.25,
            val_ratio=0.25,
        ),
    )

    assert message == "Data splitting specification saved."
    assert saved["materialized"] is False
    assert study.dataset_generator is not None
    config = study.dataset_generator.config
    assert config.train_type == TrainingType.FULL
    assert payload["dataset_count"] == 1
    assert payload["protocol"] == "trial-wise"
    assert payload["split_audit"]["ok"] is True
    assert payload["split_summary"]["train_count"] == 2
    assert payload["split_summary"]["val_count"] == 1
    assert payload["split_summary"]["test_count"] == 1


@pytest.mark.parametrize(
    ("training_mode", "expected_train_type"),
    [
        ("individual", TrainingType.IND),
        ("group", TrainingType.FULL),
    ],
)
def test_dataset_generation_service_maps_command_training_modes_without_facade(
    service,
    study,
    training_mode: str,
    expected_train_type: TrainingType,
) -> None:
    (_message, _saved), payload = _save_and_prepare(
        service,
        SaveDatasetSplitCommand(training_mode=training_mode),
    )

    assert study.dataset_generator is not None
    config = study.dataset_generator.config
    assert config.train_type == expected_train_type
    assert payload["split_audit"]["ok"] is True


def test_dataset_generation_service_rejects_empty_split_payload_at_admission(
    service,
) -> None:
    with pytest.raises(
        ValueError,
        match="requires exactly one supported test rule",
    ):
        service.handle_save_dataset_split(
            SaveDatasetSplitCommand(
                split_config={
                    "train_type": "Full Data",
                    "is_cross_validation": False,
                    "val_splitters": [],
                    "test_splitters": [],
                },
            )
        )


def test_dataset_generation_service_rolls_back_unknown_trial_provenance(
    service, study, monkeypatch
) -> None:
    monkeypatch.setattr(
        DatasetGenerator, "generate", lambda self: [_dataset(verified=False)]
    )

    service.handle_save_dataset_split(SaveDatasetSplitCommand(split_strategy="trial"))
    with pytest.raises(ApplicationError) as exc_info:
        service.prepare_saved_split_candidate()

    error = exc_info.value
    provenance_issue = next(
        issue
        for issue in error.diagnostics["split_audit"]["issues"]
        if issue["details"].get("kind") == "missing_epoch_window_provenance"
    )
    assert error.error_type == ErrorType.DATA_MISMATCH
    assert error.diagnostics["state_preserved"] is True
    assert provenance_issue["severity"] == "error"
    assert provenance_issue["details"]["unverified_count"] == 4
    assert study.datasets == []
    assert study.dataset_generator is None
    assert study.trainer is None


def test_dataset_generation_service_accepts_trial_kfold_split_payload(
    service, study
) -> None:
    (_message, _saved), payload = _save_and_prepare(
        service,
        SaveDatasetSplitCommand(
            split_config={
                "train_type": "Full Data",
                "is_cross_validation": True,
                "val_splitters": [split_rule()],
                "test_splitters": [split_rule(unit="K Fold", value="5")],
            },
        ),
    )

    assert study.dataset_generator is not None
    config = study.dataset_generator.config
    assert len(study.datasets) == 5
    assert config.is_cross_validation is True
    assert config.test_splitter_list[0].split_type == SplitByType.TRIAL
    assert config.test_splitter_list[0].split_unit == SplitUnit.KFOLD
    assert config.test_splitter_list[0].value_var == "5"
    assert payload["protocol"] == "trial-wise"
    assert payload["split_audit"]["ok"] is True


@pytest.fixture
def failed_audit(monkeypatch):
    monkeypatch.setattr(
        DatasetGenerator, "generate", lambda self: [_dataset("train test unused")]
    )


def test_dataset_generation_service_rolls_back_failed_split_audit(
    service, study, failed_audit
) -> None:
    previous_dataset, previous_generator, previous_trainer = _install_previous_split(
        study
    )
    previous_saliency_generation = (
        study.training_manager.get_post_training_saliency_status().generation
    )

    service.handle_save_dataset_split(SaveDatasetSplitCommand(split_strategy="trial"))
    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert study.training_manager.trainer is previous_trainer
    with (
        patch.object(study, "clean_datasets", wraps=study.clean_datasets) as clean,
        pytest.raises(ApplicationError) as exc_info,
    ):
        service.prepare_saved_split_candidate()

    error = exc_info.value
    assert error.error_type == ErrorType.DATA_MISMATCH
    assert error.diagnostics["state_preserved"] is True
    assert any(
        "split is empty" in issue["message"]
        for issue in error.diagnostics["split_audit"]["issues"]
    )
    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert study.training_manager.trainer is previous_trainer
    assert (
        study.training_manager.get_post_training_saliency_status().generation
        == previous_saliency_generation
    )
    clean.assert_not_called()


def test_failed_split_audit_snapshot_diagnostics_are_bounded(
    service,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issues = [
        SplitAuditIssue(
            dataset_name=f"dataset-{index}",
            severity="error",
            message="train and test splits overlap",
            indices=list(range(1_000)),
            details={"samples": list(range(1_000)), "kind": "overlap"},
        )
        for index in range(30)
    ]
    audit = SplitAuditResult(
        ok=False,
        dataset_count=1,
        issues=issues,
    )
    monkeypatch.setattr(
        "XBrainLab.backend.splitting.audit.audit_dataset_splits",
        lambda *_args, **_kwargs: audit,
    )

    service.handle_save_dataset_split(SaveDatasetSplitCommand(split_strategy="trial"))
    with pytest.raises(ApplicationError):
        service.prepare_saved_split_candidate()
    snapshot = service.dataset_split_state([]).last_split_attempt["audit"]

    assert len(snapshot["issues"]) == 20
    assert snapshot["truncated_issue_count"] == 10
    assert all(len(issue["indices"]) == 10 for issue in snapshot["issues"])
    assert all(len(issue["details"]["samples"]) == 10 for issue in snapshot["issues"])


def test_split_preparation_cannot_restore_superseded_epochs(
    service, study, monkeypatch
) -> None:
    new_epochs = split_epochs(stride=512)
    generate = DatasetGenerator.generate

    def supersede(generator):
        study.data_manager.epoch_data = new_epochs
        return generate(generator)

    monkeypatch.setattr(DatasetGenerator, "generate", supersede)
    service.handle_save_dataset_split(SaveDatasetSplitCommand(split_strategy="trial"))

    candidate = service.prepare_saved_split_candidate()
    assert study.data_manager.epoch_data is new_epochs
    with pytest.raises(ApplicationError):
        service.commit_prepared_split(candidate)
    assert not study.data_manager.datasets


def test_failed_deferred_audit_preserves_concrete_saliency_terminal_state(
    service, study, failed_audit
) -> None:
    manager = study.training_manager
    previous_dataset, previous_generator, trainer = _install_previous_split(study)
    trainer.run(interact=False)
    completed = trainer.get_terminal_outcome()
    assert completed.run is not None
    manager.saliency_params = {"Gradient": {"absolute": True}}
    pending = PostTrainingSaliencyStatus.pending(
        generation=4,
        run=completed.run,
        training_generation=trainer.get_state_snapshot_token().generation,
        methods=("Gradient",),
    )
    running = pending.transition(
        generation=4,
        phase=PostTrainingSaliencyPhase.RUNNING,
    )
    succeeded = running.transition(
        generation=4,
        phase=PostTrainingSaliencyPhase.SUCCEEDED,
        message="Automatic saliency is available.",
    )
    manager._post_training_saliency_status = succeeded

    service.handle_save_dataset_split(SaveDatasetSplitCommand(split_strategy="trial"))
    with pytest.raises(ApplicationError):
        service.prepare_saved_split_candidate()

    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert manager.trainer is trainer
    assert manager.get_post_training_saliency_status() is succeeded
    assert manager.saliency_params == {"Gradient": {"absolute": True}}
    assert trainer.get_terminal_outcome() == completed


def test_dataset_generation_service_stale_commit_preserves_newer_trainer(
    service, study, monkeypatch
) -> None:
    previous_dataset, previous_generator, _ = _install_previous_split(study)
    replacement_trainer = Trainer([])
    generate = DatasetGenerator.generate

    def supersede(generator):
        study.training_manager.trainer = replacement_trainer
        return generate(generator)

    monkeypatch.setattr(DatasetGenerator, "generate", supersede)
    with patch.object(study, "clean_datasets", wraps=study.clean_datasets) as clean:
        service.handle_save_dataset_split(SaveDatasetSplitCommand())
        candidate = service.prepare_saved_split_candidate()
        with pytest.raises(ApplicationError) as exc_info:
            service.commit_prepared_split(candidate)

    assert exc_info.value.diagnostics["state_preserved"] is True
    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert study.training_manager.trainer is replacement_trainer
    clean.assert_not_called()


def test_dataset_generation_service_mapped_stale_commit_does_not_restore_old_state(
    service,
    study,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_previous_split(study)
    replacement_trainer = Trainer([])

    service.handle_save_dataset_split(SaveDatasetSplitCommand())
    candidate = service.prepare_saved_split_candidate()
    manager = study.training_manager
    newer_dataset = materialized_dataset(study.epoch_data)
    newer_generator = study.get_datasets_generator(newer_dataset.config)
    newer_generator.datasets = [newer_dataset]
    commit = manager.commit_pipeline_replacement

    def supersede_before_commit(expected, *, publish):
        manager.trainer = replacement_trainer
        study.data_manager.datasets = [newer_dataset]
        study.data_manager.dataset_generator = newer_generator
        return commit(expected, publish=publish)

    monkeypatch.setattr(manager, "commit_pipeline_replacement", supersede_before_commit)

    with pytest.raises(ApplicationError) as exc_info:
        service.commit_prepared_split(candidate)

    assert exc_info.value.diagnostics["code"] == "training_pipeline_boundary_changed"
    assert exc_info.value.diagnostics["state_preserved"] is True
    assert manager.trainer is replacement_trainer
    assert study.data_manager.datasets == [newer_dataset]
    assert study.data_manager.dataset_generator is newer_generator


def test_dataset_generation_service_save_never_requires_replacement_mode(
    service, study
) -> None:
    previous_dataset, previous_generator, previous_trainer = _install_previous_split(
        study
    )

    with patch.object(
        study, "get_datasets_generator", wraps=study.get_datasets_generator
    ) as create:
        result = service.handle_save_dataset_split(SaveDatasetSplitCommand())
    assert isinstance(result, tuple)
    message, diagnostics = result

    assert message == "Data splitting specification saved."
    assert diagnostics["existing_dataset_count"] == 1
    assert diagnostics["existing_trainer_preserved"] is True
    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert study.training_manager.trainer is previous_trainer
    create.assert_not_called()


def test_dataset_generation_service_commits_confirmed_replacement_once(
    service, study
) -> None:
    previous, previous_generator, _ = _install_previous_split(study)
    result = service.handle_save_dataset_split(SaveDatasetSplitCommand())
    assert isinstance(result, tuple)
    _, saved = result
    candidate = service.prepare_saved_split_candidate()
    [replacement] = candidate.datasets
    assert replacement is not previous
    payload = service.commit_prepared_split(candidate)
    assert study.datasets == [replacement]
    assert study.dataset_generator is not previous_generator
    assert study.training_manager.trainer is None
    assert saved["existing_dataset_count"] == 1
    assert saved["existing_trainer_preserved"] is True
    assert saved["verified_split_reused"] is False
    assert payload["trainer_retired"] is True
    assert payload["split_audit"]["ok"] is True


def test_dataset_generation_service_clears_dataset_state(service, study) -> None:
    study.data_manager.datasets = [
        materialized_dataset(study.epoch_data) for _ in range(2)
    ]
    study.training_manager.trainer = Trainer([])

    with patch.object(study, "clean_datasets", wraps=study.clean_datasets) as clean:
        result = service.handle_clear_datasets(ClearDatasetsCommand(confirmed=True))

    assert isinstance(result, tuple)
    message, payload = result
    assert study.datasets == []
    assert study.trainer is None
    assert message == "Datasets and dependent training plans cleared."
    assert payload == {
        "dataset_count_before": 2,
        "trainer_cleared": True,
    }
    clean.assert_called_once_with(force_update=True)
