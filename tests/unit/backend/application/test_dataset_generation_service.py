"""Focused tests for dataset-generation command handlers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import numpy as np
import pytest

from tests.split_data import materialized_dataset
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


def _service(*datasets):
    study = Study()
    study.get_datasets_generator = Mock(
        return_value=SimpleNamespace(generate=Mock(return_value=list(datasets)))
    )
    training = Mock(spec_set=["clean_datasets"])
    service = DatasetGenerationCommandService(
        study=study, training=training, has_trainer=study.training_manager.has_trainer
    )
    return service, study, training


def _save_and_prepare(
    service: DatasetGenerationCommandService,
    command: SaveDatasetSplitCommand,
) -> tuple[tuple[str, dict[str, Any]], dict[str, Any]]:
    saved = service.handle_save_dataset_split(command)
    candidate = service.prepare_saved_split_candidate()
    prepared = service.commit_prepared_split(candidate)
    return saved, prepared


@pytest.mark.parametrize("result", [None, ()])
def test_train_rejects_non_list_generation_even_with_stored_datasets(
    monkeypatch, result
):
    service, study, _ = _service()
    previous = study.datasets
    generator = SimpleNamespace(generate=lambda: result, datasets=[object()])
    monkeypatch.setattr(study, "get_datasets_generator", lambda config: generator)
    service.handle_save_dataset_split(SaveDatasetSplitCommand())
    with pytest.raises(ApplicationError, match="invalid prepared result"):
        service.prepare_saved_split_candidate()
    assert study.datasets is previous
    assert study.dataset_generator is None


def test_dataset_generation_service_builds_config_audits_and_summarizes() -> None:
    service, study, _training = _service(_dataset())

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
    config = study.get_datasets_generator.call_args.args[0]
    assert config is not None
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
    training_mode: str,
    expected_train_type: TrainingType,
) -> None:
    service, study, _training = _service(_dataset())

    (_message, _saved), payload = _save_and_prepare(
        service,
        SaveDatasetSplitCommand(training_mode=training_mode),
    )

    config = study.get_datasets_generator.call_args.args[0]
    assert config is not None
    assert config.train_type == expected_train_type
    assert payload["split_audit"]["ok"] is True


def test_dataset_generation_service_rejects_empty_split_payload_at_admission() -> None:
    service, _study, _training = _service()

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


def test_dataset_generation_service_rolls_back_unknown_trial_provenance() -> None:
    service, study, _training = _service(_dataset(verified=False))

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


def test_dataset_generation_service_accepts_trial_kfold_split_payload() -> None:
    service, study, _training = _service(_dataset())

    (_message, _saved), payload = _save_and_prepare(
        service,
        SaveDatasetSplitCommand(
            split_config={
                "train_type": "Full Data",
                "is_cross_validation": True,
                "val_splitters": [
                    {
                        "split_type": "By Trial",
                        "split_unit": "Ratio",
                        "value": "0.2",
                    },
                ],
                "test_splitters": [
                    {
                        "split_type": "By Trial",
                        "split_unit": "K Fold",
                        "value": "5",
                    },
                ],
            },
        ),
    )

    config = study.get_datasets_generator.call_args.args[0]
    assert config is not None
    assert config.is_cross_validation is True
    assert config.test_splitter_list[0].split_type == SplitByType.TRIAL
    assert config.test_splitter_list[0].split_unit == SplitUnit.KFOLD
    assert config.test_splitter_list[0].value_var == "5"
    assert payload["protocol"] == "trial-wise"
    assert payload["split_audit"]["ok"] is True


def test_dataset_generation_service_rolls_back_failed_split_audit() -> None:
    service, study, training = _service(_dataset("train test unused"))
    previous_dataset = object()
    previous_generator = object()
    previous_trainer = Trainer([])
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator
    study.training_manager.trainer = previous_trainer
    previous_saliency_generation = (
        study.training_manager.get_post_training_saliency_status().generation
    )

    service.handle_save_dataset_split(
        SaveDatasetSplitCommand(
            split_strategy="trial",
        )
    )
    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert study.training_manager.trainer is previous_trainer
    with pytest.raises(ApplicationError) as exc_info:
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
    training.clean_datasets.assert_not_called()


def test_failed_split_audit_snapshot_diagnostics_are_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _study, _training = _service(_dataset("train val test"))
    issues = [
        SimpleNamespace(
            dataset_name=f"dataset-{index}",
            severity="error",
            message="train and test splits overlap",
            indices=list(range(1_000)),
            details={"samples": list(range(1_000)), "kind": "overlap"},
        )
        for index in range(30)
    ]
    audit = SimpleNamespace(
        ok=False,
        dataset_count=1,
        issues=issues,
        to_dict=lambda: {"ok": False, "dataset_count": 1, "issues": []},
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


def test_split_preparation_cannot_restore_superseded_epochs() -> None:
    service, study, _training = _service()
    old_epochs = object()
    new_epochs = object()
    study.data_manager.epoch_data = old_epochs
    replacement = _dataset()

    def generate():
        study.data_manager.epoch_data = new_epochs
        return [replacement]

    study.get_datasets_generator.return_value.generate.side_effect = generate
    service.handle_save_dataset_split(SaveDatasetSplitCommand(split_strategy="trial"))

    candidate = service.prepare_saved_split_candidate()
    assert study.data_manager.epoch_data is new_epochs
    with pytest.raises(ApplicationError):
        service.commit_prepared_split(candidate)
    assert not study.data_manager.datasets


def test_failed_deferred_audit_preserves_concrete_saliency_terminal_state() -> None:
    service, study, _training = _service(_dataset("train test unused"))
    manager = study.training_manager
    previous_dataset = object()
    previous_generator = object()
    trainer = Trainer([])
    manager.trainer = trainer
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
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator

    service.handle_save_dataset_split(
        SaveDatasetSplitCommand(
            split_strategy="trial",
        )
    )
    with pytest.raises(ApplicationError):
        service.prepare_saved_split_candidate()

    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert manager.trainer is trainer
    assert manager.get_post_training_saliency_status() is succeeded
    assert manager.saliency_params == {"Gradient": {"absolute": True}}
    assert trainer.get_terminal_outcome() == completed


def test_dataset_generation_service_stale_commit_preserves_newer_trainer() -> None:
    service, study, training = _service()
    previous_dataset = object()
    previous_generator = object()
    previous_trainer = Trainer([])
    replacement_trainer = Trainer([])
    replacement_dataset = _dataset()
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator
    study.training_manager.trainer = previous_trainer

    def generate():
        study.training_manager.trainer = replacement_trainer
        return [replacement_dataset]

    study.get_datasets_generator.return_value.generate.side_effect = generate
    service.handle_save_dataset_split(SaveDatasetSplitCommand())
    candidate = service.prepare_saved_split_candidate()
    with pytest.raises(ApplicationError) as exc_info:
        service.commit_prepared_split(candidate)

    assert exc_info.value.diagnostics["state_preserved"] is True
    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert study.training_manager.trainer is replacement_trainer
    training.clean_datasets.assert_not_called()


def test_dataset_generation_service_mapped_stale_commit_does_not_restore_old_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replacement_dataset = _dataset()
    service, study, _training = _service(replacement_dataset)
    previous_dataset = object()
    previous_generator = object()
    previous_trainer = Trainer([])
    replacement_trainer = Trainer([])
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator
    study.training_manager.trainer = previous_trainer

    service.handle_save_dataset_split(SaveDatasetSplitCommand())
    candidate = service.prepare_saved_split_candidate()
    manager = study.training_manager
    newer_dataset, newer_generator = object(), object()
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


def test_dataset_generation_service_save_never_requires_replacement_mode() -> None:
    service, study, _training = _service()
    previous_dataset = object()
    previous_generator = object()
    previous_trainer = Trainer([])
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator
    study.training_manager.trainer = previous_trainer

    message, diagnostics = service.handle_save_dataset_split(SaveDatasetSplitCommand())

    assert message == "Data splitting specification saved."
    assert diagnostics["existing_dataset_count"] == 1
    assert diagnostics["existing_trainer_preserved"] is True
    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert study.training_manager.trainer is previous_trainer
    study.get_datasets_generator.assert_not_called()


def test_dataset_generation_service_commits_confirmed_replacement_once() -> None:
    replacement_dataset = _dataset()
    service, study, _training = _service(replacement_dataset)
    previous_dataset = object()
    previous_generator = object()
    previous_trainer = Trainer([])
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator
    study.training_manager.trainer = previous_trainer

    (_message, saved), payload = _save_and_prepare(
        service,
        SaveDatasetSplitCommand(),
    )

    assert study.data_manager.datasets == [replacement_dataset]
    assert study.data_manager.dataset_generator is not previous_generator
    assert study.training_manager.trainer is None
    assert saved["existing_dataset_count"] == 1
    assert saved["existing_trainer_preserved"] is True
    assert saved["verified_split_reused"] is False
    assert payload["trainer_retired"] is True
    assert payload["split_audit"]["ok"] is True


def test_dataset_generation_service_clears_dataset_state() -> None:
    service, study, training = _service()
    study.data_manager.datasets = [object(), object()]
    study.training_manager.trainer = Trainer([])

    message, payload = service.handle_clear_datasets(
        ClearDatasetsCommand(confirmed=True)
    )

    assert message == "Datasets and dependent training plans cleared."
    assert payload == {
        "dataset_count_before": 2,
        "trainer_cleared": True,
    }
    training.clean_datasets.assert_called_once_with(force_update=True)
