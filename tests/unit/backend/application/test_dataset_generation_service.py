"""Focused tests for dataset-generation command handlers."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import numpy as np
import pytest

from XBrainLab.backend.application.commands import (
    ClearDatasetsCommand,
    SaveDatasetSplitCommand,
)
from XBrainLab.backend.application.dataset_generation_service import (
    DatasetGenerationCommandService,
    HandlerResult,
)
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.backend.application.results import ErrorType
from XBrainLab.backend.dataset.epochs import EpochWindowProvenance
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import SplitByType, SplitUnit, TrainingType
from XBrainLab.backend.training.manager import TrainingManager
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyStatus,
)
from XBrainLab.backend.training.trainer import Trainer


class _Epoch:
    def __init__(self, epoch_count: int = 4) -> None:
        self.subjects = np.asarray([1, 1, 2, 3])[:epoch_count]
        self.sessions = np.asarray([1, 1, 2, 3])[:epoch_count]
        self.labels = np.asarray([1, 2, 1, 2])[:epoch_count]

    def get_subject_list_by_mask(self, mask: np.ndarray) -> np.ndarray:
        return self.subjects[mask]

    def get_session_list_by_mask(self, mask: np.ndarray) -> np.ndarray:
        return self.sessions[mask]

    def get_label_list_by_mask(self, mask: np.ndarray) -> np.ndarray:
        return self.labels[mask]

    def get_trial_group_list(self) -> np.ndarray:
        """Return one atomic group per focused test epoch."""
        return np.arange(len(self.labels))

    def get_epoch_window_provenance(
        self,
    ) -> tuple[EpochWindowProvenance, ...]:
        return tuple(
            EpochWindowProvenance(
                source_recording_id=f"content-sha256:{'a' * 64}",
                event_sample=index * 100,
                window_start_sample=index * 100,
                window_end_sample_exclusive=(index + 1) * 100,
                source_sfreq=100.0,
                epoch_sfreq=100.0,
                tmin_seconds=0.0,
                tmax_seconds=0.99,
                source_coordinates_verified=True,
            )
            for index in range(len(self.labels))
        )


class _Dataset:
    def __init__(
        self,
        *,
        train: list[bool],
        val: list[bool],
        test: list[bool],
    ) -> None:
        self.train_mask = np.asarray(train)
        self.val_mask = np.asarray(val)
        self.test_mask = np.asarray(test)
        self._epoch = _Epoch(len(train))

    def get_name(self) -> str:
        return "focused-dataset"

    def get_epoch_data(self) -> _Epoch:
        return self._epoch


class _DataManager:
    def __init__(self) -> None:
        self.datasets: list[Any] = []
        self.dataset_generator: Any | None = None
        self.loaded_data_list: list[Any] = []
        self.backup_loaded_data_list: list[Any] | None = None
        self.preprocessed_data_list: list[Any] = []
        self.epoch_data: Any | None = None
        self.dataset_locked = False

    def set_datasets(self, datasets: list[Any], force_update: bool = False) -> None:
        del force_update
        self.datasets = list(datasets)


class _Generator:
    def __init__(
        self,
        datasets: list[Any],
        *,
        before_prepare: Callable[[], None] | None = None,
    ) -> None:
        self.datasets = list(datasets)
        self.before_prepare = before_prepare

    def generate(self) -> list[Any]:
        if self.before_prepare is not None:
            self.before_prepare()
        return list(self.datasets)


class _Study:
    def __init__(self) -> None:
        self.data_manager = _DataManager()
        self.training_manager = TrainingManager()
        self.generated_config: DataSplittingConfig | None = None
        self.next_datasets: list[Any] = []

    @property
    def datasets(self) -> list[Any]:
        return self.data_manager.datasets

    @property
    def dataset_generator(self) -> Any | None:
        return self.data_manager.dataset_generator

    @property
    def trainer(self) -> Any | None:
        return self.training_manager.trainer

    def get_datasets_generator(self, config: DataSplittingConfig) -> object:
        self.generated_config = config
        return _Generator(self.next_datasets)


class _TrainingController:
    def __init__(self, study: _Study) -> None:
        self.study = study
        self.cleaned = False
        self.force_update: bool | None = None

    @property
    def next_datasets(self) -> list[Any]:
        return self.study.next_datasets

    @next_datasets.setter
    def next_datasets(self, value: list[Any]) -> None:
        self.study.next_datasets = list(value)

    def clean_datasets(self, *, force_update: bool) -> None:
        self.cleaned = True
        self.force_update = force_update


def _expect_payload(result: HandlerResult) -> tuple[str, dict[str, Any]]:
    assert isinstance(result, tuple)
    return cast(tuple[str, dict[str, Any]], result)


def _service() -> tuple[
    DatasetGenerationCommandService,
    _Study,
    _TrainingController,
]:
    study = _Study()
    training = _TrainingController(study)
    return (
        DatasetGenerationCommandService(
            study=study,
            training=training,
            has_trainer=study.training_manager.has_trainer,
        ),
        study,
        training,
    )


def _save_and_prepare(
    service: DatasetGenerationCommandService,
    command: SaveDatasetSplitCommand,
) -> tuple[tuple[str, dict[str, Any]], dict[str, Any]]:
    saved = _expect_payload(service.handle_save_dataset_split(command))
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
    service, study, training = _service()
    training.next_datasets = [
        _Dataset(
            train=[True, True, False, False],
            val=[False, False, True, False],
            test=[False, False, False, True],
        ),
    ]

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
    assert study.generated_config is not None
    assert study.generated_config.train_type == TrainingType.FULL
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
    service, study, training = _service()
    training.next_datasets = [
        _Dataset(
            train=[True, True, False, False],
            val=[False, False, True, False],
            test=[False, False, False, True],
        ),
    ]

    (_message, _saved), payload = _save_and_prepare(
        service,
        SaveDatasetSplitCommand(training_mode=training_mode),
    )

    assert study.generated_config is not None
    assert study.generated_config.train_type == expected_train_type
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
    service, study, training = _service()
    dataset = _Dataset(
        train=[True, True, False, False],
        val=[False, False, True, False],
        test=[False, False, False, True],
    )
    dataset._epoch.get_epoch_window_provenance = lambda: tuple(  # type: ignore[method-assign]
        EpochWindowProvenance(
            source_recording_id=f"unverified-wrapper-sha256:{'b' * 64}",
            event_sample=index * 100,
            window_start_sample=index * 100,
            window_end_sample_exclusive=(index + 1) * 100,
            source_sfreq=100.0,
            epoch_sfreq=100.0,
            tmin_seconds=0.0,
            tmax_seconds=0.99,
            source_coordinates_verified=False,
        )
        for index in range(4)
    )
    training.next_datasets = [dataset]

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
    service, study, training = _service()
    training.next_datasets = [
        _Dataset(
            train=[True, True, False, False],
            val=[False, False, True, False],
            test=[False, False, False, True],
        ),
    ]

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

    assert study.generated_config is not None
    assert study.generated_config.is_cross_validation is True
    assert study.generated_config.test_splitter_list[0].split_type == SplitByType.TRIAL
    assert study.generated_config.test_splitter_list[0].split_unit == SplitUnit.KFOLD
    assert study.generated_config.test_splitter_list[0].value_var == "5"
    assert payload["protocol"] == "trial-wise"
    assert payload["split_audit"]["ok"] is True


def test_dataset_generation_service_rolls_back_failed_split_audit() -> None:
    service, study, training = _service()
    previous_dataset = object()
    previous_generator = object()
    previous_trainer = Trainer([])
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator
    study.training_manager.trainer = previous_trainer
    previous_saliency_generation = (
        study.training_manager.get_post_training_saliency_status().generation
    )
    training.next_datasets = [
        _Dataset(
            train=[True, False, False],
            val=[False, False, False],
            test=[False, True, False],
        ),
    ]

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
    assert training.cleaned is False


def test_failed_split_audit_snapshot_diagnostics_are_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _study, training = _service()
    training.next_datasets = [
        _Dataset(
            train=[True, False, False],
            val=[False, True, False],
            test=[False, False, True],
        )
    ]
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


def test_split_preparation_cannot_restore_superseded_epochs(monkeypatch) -> None:
    service, study, _training = _service()
    old_epochs = object()
    new_epochs = object()
    study.data_manager.epoch_data = old_epochs
    replacement = _Dataset(
        train=[True, True, False, False],
        val=[False, False, True, False],
        test=[False, False, False, True],
    )
    generator = _Generator(
        [replacement],
        before_prepare=lambda: setattr(study.data_manager, "epoch_data", new_epochs),
    )
    monkeypatch.setattr(study, "get_datasets_generator", lambda _config: generator)
    service.handle_save_dataset_split(SaveDatasetSplitCommand(split_strategy="trial"))

    candidate = service.prepare_saved_split_candidate()
    assert study.data_manager.epoch_data is new_epochs
    with pytest.raises(ApplicationError):
        service.commit_prepared_split(candidate)
    assert not study.data_manager.datasets


def test_failed_deferred_audit_preserves_concrete_saliency_terminal_state() -> None:
    service, study, training = _service()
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
    training.next_datasets = [
        _Dataset(
            train=[True, False, False],
            val=[False, False, False],
            test=[False, True, False],
        ),
    ]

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


def test_dataset_generation_service_stale_commit_preserves_newer_trainer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, study, training = _service()
    previous_dataset = object()
    previous_generator = object()
    previous_trainer = Trainer([])
    replacement_trainer = Trainer([])
    replacement_dataset = _Dataset(
        train=[True, True, False, False],
        val=[False, False, True, False],
        test=[False, False, False, True],
    )
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator
    study.training_manager.trainer = previous_trainer

    def replace_training_before_prepare() -> None:
        study.training_manager.trainer = replacement_trainer

    generator = _Generator(
        [replacement_dataset],
        before_prepare=replace_training_before_prepare,
    )
    monkeypatch.setattr(study, "get_datasets_generator", lambda _config: generator)

    service.handle_save_dataset_split(SaveDatasetSplitCommand())
    candidate = service.prepare_saved_split_candidate()
    with pytest.raises(ApplicationError) as exc_info:
        service.commit_prepared_split(candidate)

    assert exc_info.value.diagnostics["state_preserved"] is True
    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert study.training_manager.trainer is replacement_trainer
    assert training.cleaned is False


def test_dataset_generation_service_mapped_stale_commit_does_not_restore_old_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, study, training = _service()
    previous_dataset = object()
    previous_generator = object()
    previous_trainer = Trainer([])
    replacement_trainer = Trainer([])
    replacement_dataset = _Dataset(
        train=[True, True, False, False],
        val=[False, False, True, False],
        test=[False, False, False, True],
    )
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator
    study.training_manager.trainer = previous_trainer
    training.next_datasets = [replacement_dataset]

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
    service, study, training = _service()
    previous_dataset = object()
    previous_generator = object()
    previous_trainer = Trainer([])
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator
    study.training_manager.trainer = previous_trainer

    message, diagnostics = _expect_payload(
        service.handle_save_dataset_split(SaveDatasetSplitCommand())
    )

    assert message == "Data splitting specification saved."
    assert diagnostics["existing_dataset_count"] == 1
    assert diagnostics["existing_trainer_preserved"] is True
    assert study.data_manager.datasets == [previous_dataset]
    assert study.data_manager.dataset_generator is previous_generator
    assert study.training_manager.trainer is previous_trainer
    assert training.next_datasets == []


def test_dataset_generation_service_commits_confirmed_replacement_once() -> None:
    service, study, training = _service()
    previous_dataset = object()
    previous_generator = object()
    previous_trainer = Trainer([])
    replacement_dataset = _Dataset(
        train=[True, True, False, False],
        val=[False, False, True, False],
        test=[False, False, False, True],
    )
    study.data_manager.datasets = [previous_dataset]
    study.data_manager.dataset_generator = previous_generator
    study.training_manager.trainer = previous_trainer
    training.next_datasets = [replacement_dataset]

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

    message, payload = _expect_payload(
        service.handle_clear_datasets(ClearDatasetsCommand(confirmed=True)),
    )

    assert message == "Datasets and dependent training plans cleared."
    assert payload == {
        "dataset_count_before": 2,
        "trainer_cleared": True,
    }
    assert training.cleaned is True
    assert training.force_update is True
