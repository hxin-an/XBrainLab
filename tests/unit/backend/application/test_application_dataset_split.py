"""Application boundary: dataset split behavior."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests.unit.backend.application.application_test_support import (
    _positive_epoch_data,
)
from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from tests.unit.backend.application.split_inputs import split_rule
from XBrainLab.backend.application import (
    ApplicationService,
    ClearDatasetsCommand,
    CommandName,
    ErrorType,
    SaveDatasetSplitCommand,
)
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import TrainingType
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import TrainingPlanHolder


def _split_service(*, recording=False):
    service = ApplicationService(Study())
    manager = service.study.data_manager
    if recording:
        raw = _minimal_raw(Path("/tmp/sample.fif"), channel_names=("C3", "C4"))
        raw.set_subject_name("S01")
        raw.set_session_name("001")
        manager.loaded_data_list = [raw]
        manager.preprocessed_data_list = [raw]
    manager.epoch_data = _positive_epoch_data()
    return service


def _split(service, name="replacement_split"):
    dataset = Dataset(
        service.study.epoch_data, DataSplittingConfig(TrainingType.IND, False, [], [])
    )
    dataset.name = name
    dataset.train_mask[:2] = True
    dataset.val_mask[2:4] = True
    dataset.test_mask[4:] = True
    return dataset


@pytest.mark.parametrize("existing", ["generator", "dataset"])
def test_saving_split_without_confirmation_preserves_existing_inputs(existing):
    service = _split_service(recording=True)
    manager = service.study.data_manager
    if existing == "dataset":
        previous = _split(service)
        manager.datasets = [previous]
    else:
        previous = service.study.get_datasets_generator(_split(service).config)
        manager.dataset_generator = previous
    service.get_state()
    capability = service.get_capabilities().get(CommandName.CONFIGURE_DATASET_SPLIT)
    assert capability.enabled is True
    assert capability.requires_confirmation is False
    assert capability.destructive is False
    assert service.execute(SaveDatasetSplitCommand()).ok is True
    if existing == "dataset":
        assert manager.datasets == [previous]
        assert manager.datasets[0] is previous
    else:
        assert manager.dataset_generator is previous
    assert (
        service.get_capabilities().get(CommandName.CONFIGURE_DATASET_SPLIT)
        == capability
    )


def test_deferred_dataset_replacement_failure_restores_previous_training_state(
    monkeypatch,
):
    service = _split_service(recording=True)
    manager = service.study.data_manager
    old_dataset = _split(service, "existing_split")
    old_generator = service.study.get_datasets_generator(old_dataset.config)
    holder = MagicMock(spec=TrainingPlanHolder)
    holder.get_plans.return_value = []
    old_trainer = Trainer([holder])
    manager.datasets = [old_dataset]
    manager.dataset_generator = old_generator
    service.study.training_manager.trainer = old_trainer

    failure = RuntimeError("dataset publication failed")

    def fail_after_partial_publication(datasets, *, force_update):
        assert force_update
        assert tuple(datasets) == candidate.datasets
        manager.datasets = datasets
        manager.dataset_generator = candidate.candidate_publication.dataset_generator
        raise failure

    monkeypatch.setattr(manager, "set_datasets", fail_after_partial_publication)

    assert service.execute(SaveDatasetSplitCommand()).ok is True
    assert manager.datasets == [old_dataset]
    assert manager.dataset_generator is old_generator
    assert service.study.training_manager.trainer is old_trainer
    candidate = service.dataset_generation.prepare_saved_split_candidate()
    with pytest.raises(ApplicationError) as exc_info:
        service.dataset_generation.commit_prepared_split(candidate)

    assert exc_info.value.__cause__ is failure
    assert manager.datasets == [old_dataset]
    assert manager.dataset_generator is old_generator
    assert service.study.training_manager.trainer is old_trainer
    assert old_trainer.get_training_plan_holders() == [holder]
    assert exc_info.value.diagnostics["state_preserved"] is True
    assert exc_info.value.diagnostics["replacement_mode"] == "replace_existing"


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        (SaveDatasetSplitCommand(), "Stop training before changing data splitting."),
        (
            ClearDatasetsCommand(confirmed=True),
            "Stop training before clearing generated datasets.",
        ),
    ],
)
def test_dataset_change_blocks_while_training_is_running(command, reason):
    service = _split_service(recording=True)
    previous = _split(service)
    service.study.data_manager.datasets = [previous]
    service.study.training_manager.is_training = MagicMock(return_value=True)
    result = service.execute(command)
    assert result.failed is True
    assert result.error_type == ErrorType.PRECONDITION
    assert reason in result.message
    assert service.study.datasets == [previous]
    assert result.state.dataset.split_spec_saved is False


def test_training_split_preparation_fails_for_empty_or_leaking_splits(monkeypatch):
    service = _split_service()
    leaking = _split(service, "bad_split")
    leaking.val_mask[:] = False
    leaking.val_mask[1] = True
    leaking.test_mask[:] = False
    from XBrainLab.backend.splitting.allocation import DatasetGenerator

    monkeypatch.setattr(DatasetGenerator, "generate", lambda self: [leaking])

    saved = service.execute(
        SaveDatasetSplitCommand(split_strategy="trial"),
    )

    assert saved.ok is True
    with pytest.raises(ApplicationError) as exc_info:
        service.dataset_generation.prepare_saved_split_candidate()

    error = exc_info.value
    state = service.get_state()
    assert error.error_type == ErrorType.DATA_MISMATCH
    assert "split audit" in error.message
    assert state.dataset.available is False
    assert state.dataset.generator_exists is False
    assert state.training.has_trainer is False
    assert error.diagnostics["state_preserved"] is True
    assert error.diagnostics["split_audit"]["ok"] is False
    assert any(
        "split is empty" in issue["message"]
        for issue in error.diagnostics["split_audit"]["issues"]
    )


def test_training_split_preparation_rolls_back_stale_apply():
    service = _split_service()
    replacement_trainer = Trainer([])

    saved = service.execute(SaveDatasetSplitCommand())

    assert saved.ok is True
    candidate = service.dataset_generation.prepare_saved_split_candidate()
    service.study.training_manager.trainer = replacement_trainer
    with pytest.raises(ApplicationError):
        service.dataset_generation.commit_prepared_split(candidate)
    state = service.get_state()
    assert state.dataset.available is False
    assert state.dataset.generator_exists is False
    assert state.training.has_trainer is True
    assert service.study.training_manager.trainer is replacement_trainer


def test_training_split_preparation_audits_custom_trial_protocol():
    service = _split_service()
    saved = service.execute(
        SaveDatasetSplitCommand(
            split_config={
                "train_type": "Individual",
                "is_cross_validation": False,
                "val_splitters": [split_rule()],
                "test_splitters": [split_rule()],
            }
        )
    )
    assert saved.ok is True
    candidate = service.dataset_generation.prepare_saved_split_candidate()
    prepared = service.dataset_generation.commit_prepared_split(candidate)
    assert prepared["protocol"] == "trial-wise"
    assert service.get_state().dataset.available is True
