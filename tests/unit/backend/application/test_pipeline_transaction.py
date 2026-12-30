from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tests.unit.backend.application.application_test_support import _positive_epoch_data
from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from XBrainLab.backend.application.pipeline_transaction import PipelineStateTransaction
from XBrainLab.backend.splitting.config import DataSplitter, DataSplittingConfig
from XBrainLab.backend.splitting.options import SplitByType, SplitUnit, TrainingType
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.trainer import Trainer


def test_pipeline_snapshot_and_restore_do_not_touch_training_manager(
    tmp_path: Path,
) -> None:
    study = Study()
    transaction = PipelineStateTransaction(study)
    raw = _minimal_raw(tmp_path / "original.fif")
    study.set_loaded_data_list([raw])
    snapshot = transaction.capture()

    study.set_loaded_data_list(
        [_minimal_raw(tmp_path / "replacement.fif")], force_update=True
    )
    newer_trainer = Trainer([])
    study.training_manager.trainer = newer_trainer
    transaction.restore(snapshot)

    assert study.loaded_data_list == [raw]
    assert study.preprocessed_data_list == [raw]
    assert study.trainer is newer_trainer


def test_dataset_publication_validates_replacement_before_changing_study():
    study = Study()
    trainer = Trainer([])
    study.training_manager.trainer = trainer
    transaction = PipelineStateTransaction(study)
    before = transaction.capture_dataset_publication()
    with pytest.raises(TypeError):
        transaction.publish_dataset_candidate(replace(before, datasets=(object(),)))
    assert transaction.capture_dataset_publication() == before
    assert study.trainer is trainer


def test_training_startup_rollback_restores_previously_completed_run() -> None:
    study = Study()
    transaction = PipelineStateTransaction(study)
    trainer = Trainer([])
    study.training_manager.trainer = trainer
    trainer.run(interact=False)
    completed = trainer.get_terminal_outcome()
    assert completed.successful
    snapshot = transaction.capture_training_startup_snapshot()

    study.training_manager.trainer = Trainer([])
    transaction.restore_training_startup_snapshot(snapshot)

    assert study.trainer is trainer
    assert trainer.get_terminal_outcome() == completed


def test_dataset_publication_restore_rejects_stale_epoch_before_any_mutation() -> None:
    study = Study()
    transaction = PipelineStateTransaction(study)
    snapshot = transaction.capture_dataset_publication()
    newer_epoch = _positive_epoch_data()
    study.data_manager.epoch_data = newer_epoch
    newer_generator = study.get_datasets_generator(
        DataSplittingConfig(
            TrainingType.FULL,
            False,
            [],
            [DataSplitter(SplitByType.TRIAL, "0.3", SplitUnit.RATIO)],
        )
    )
    newer_datasets = newer_generator.generate()
    study.data_manager.set_datasets(newer_datasets)
    study.data_manager.dataset_generator = newer_generator
    study.data_manager.dataset_locked = True

    with pytest.raises(RuntimeError, match="Epoch data changed"):
        transaction.restore_dataset_publication(snapshot)

    assert study.data_manager.datasets == newer_datasets
    assert study.data_manager.dataset_generator is newer_generator
    assert study.data_manager.dataset_locked is True
    assert study.data_manager.epoch_data is newer_epoch


def test_pipeline_admission_requires_same_ordered_holders_even_when_equal():
    transaction = PipelineStateTransaction(Study())
    first, second = [], []
    pair = (first, second)
    snapshot = replace(
        transaction.capture(),
        loaded_data=pair,
        backup_loaded_data=pair,
        preprocessed_data=pair,
        datasets=pair,
        epoch_data=first,
        dataset_generator=second,
    )
    assert snapshot.matches(replace(snapshot))
    for field in ("loaded_data", "backup_loaded_data", "preprocessed_data", "datasets"):
        for changed in ((second, first), (first,), (first, [])):
            assert not snapshot.matches(replace(snapshot, **{field: changed}))
    assert not snapshot.matches(replace(snapshot, epoch_data=second))
    assert not snapshot.matches(replace(snapshot, dataset_generator=first))
    unlocked = replace(snapshot, dataset_locked=not snapshot.dataset_locked)
    assert not snapshot.matches(unlocked)
    empty = transaction.capture()
    assert not empty.matches(replace(empty, backup_loaded_data=()))
