"""Application boundary: reset behavior."""

from __future__ import annotations

import gc
import weakref
from pathlib import Path
from typing import Any, cast
from unittest.mock import DEFAULT, patch

import mne
import numpy as np
import pytest

from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
    _positive_epoch_data,
    _RecoveryBlockingPlan,
    _SlowCancellationPlan,
    _valid_model_holder,
    _valid_training_option,
)
from tests.unit.backend.application.preprocess_test_support import (
    _apply_reviewed_epoch_fixture,
    _write_reviewed_epoch_fixture,
)
from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationService,
    ClearDatasetsCommand,
    ClearTrainingHistoryCommand,
    ErrorType,
    NewSessionCommand,
    PreprocessCommand,
    PreprocessOperation,
    ResetPreprocessCommand,
    ResetSessionCommand,
)
from XBrainLab.backend.application.training_recommendation import (
    TrainingRecommendationContext,
)
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.splitting.config import DataSplitter, DataSplittingConfig
from XBrainLab.backend.splitting.options import SplitByType, SplitUnit, TrainingType
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.trainer import Trainer


@pytest.fixture
def resettable_pipeline():
    study = Study()
    raw = Raw(
        "reset-test.fif",
        mne.io.RawArray(
            np.arange(200, dtype=float).reshape(2, 100),
            mne.create_info(["C3", "C4"], sfreq=100.0, ch_types="eeg"),
            verbose="ERROR",
        ),
    )
    study.set_loaded_data_list([raw], force_update=True)
    service = ApplicationService(study)
    try:
        assert service.execute(
            PreprocessCommand(
                operation=PreprocessOperation.SELECT_CHANNELS,
                channels=["C3"],
            )
        ).ok
        assert service.execute(
            PreprocessCommand(
                operation=PreprocessOperation.NORMALIZE,
                method="z-score",
            )
        ).ok
        study.data_manager.epoch_data = _positive_epoch_data()
        generator = study.get_datasets_generator(
            DataSplittingConfig(
                TrainingType.FULL,
                False,
                [],
                [DataSplitter(SplitByType.TRIAL, "0.3", SplitUnit.RATIO)],
            )
        )
        study.data_manager.set_datasets(generator.generate())
        study.data_manager.dataset_generator = generator
        study.training_manager.trainer = Trainer([])
        yield service
    finally:
        service.close()


@pytest.mark.parametrize(
    "command",
    [
        ResetPreprocessCommand(confirmed=True),
        ClearDatasetsCommand(confirmed=True),
        ClearTrainingHistoryCommand(confirmed=True),
    ],
)
def test_live_training_protects_recordings_split_and_history(
    resettable_pipeline, command
):
    service = resettable_pipeline
    trainer = service.study.trainer
    plan = _SlowCancellationPlan()
    trainer.add_training_plan_holders([plan])
    before = service.pipeline_transaction.capture()
    trainer.run(interact=True)
    try:
        assert plan.started.wait(THREAD_WATCHDOG_SECONDS)
        assert service.get_state().active_training.is_running
        capability = service.get_capabilities().get(command.name)
        assert not capability.available
        assert any("training" in reason.lower() for reason in capability.reasons)

        result = service.execute(command)

        assert result.error_type is ErrorType.PRECONDITION
        assert result.state.active_training.is_running
        assert service.pipeline_transaction.capture() == before
        assert service.study.trainer is trainer and trainer.is_running()
        assert trainer.get_training_plan_holders() == [plan]
        assert not plan.interrupt_requested.is_set()
    finally:
        plan.release.set()
        assert trainer.wait_for_completion(timeout=THREAD_WATCHDOG_SECONDS)


@pytest.mark.parametrize("failure", ["write-failure", "new-trainer", "interrupt"])
def test_reset_preprocess_restores_all_data_after_failed_commit(
    resettable_pipeline, monkeypatch, failure
):
    service = resettable_pipeline
    study = service.study
    before = service.pipeline_transaction.capture()
    original = study.trainer
    replacement = Trainer([])
    reset = study.reset_preprocess

    def reset_then_fail(*, force_update):
        reset(force_update=force_update)
        if failure == "new-trainer":
            study.training_manager.trainer = replacement
        elif failure == "interrupt":
            raise KeyboardInterrupt("reset interrupted")
        else:
            raise RuntimeError("reset publication failed")

    monkeypatch.setattr(study, "reset_preprocess", reset_then_fail)
    command = ResetPreprocessCommand(confirmed=True)
    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt, match="reset interrupted"):
            service.execute(command)
    else:
        result = service.execute(command)
        assert result.failed
        if failure == "new-trainer":
            assert result.error_type is ErrorType.PRECONDITION
            assert result.diagnostics["code"] == "training_pipeline_boundary_changed"
        else:
            assert "reset publication failed" in result.message
    assert study.trainer is (replacement if failure == "new-trainer" else original)
    assert service.pipeline_transaction.capture() == before


@pytest.mark.parametrize("command_type", [ResetSessionCommand, NewSessionCommand])
def test_session_clear_releases_real_channel_selection_backup(
    command_type: type[ResetSessionCommand] | type[NewSessionCommand],
    tmp_path: Path,
) -> None:
    study = Study()
    raw = Raw(
        "previous-session.fif",
        mne.io.RawArray(
            np.zeros((2, 500)),
            mne.create_info(["C3", "C4"], sfreq=100.0, ch_types="eeg"),
            verbose="ERROR",
        ),
    )
    study.set_loaded_data_list([raw], force_update=True)
    service = ApplicationService(study)
    selected = service.execute(
        PreprocessCommand(
            operation=PreprocessOperation.SELECT_CHANNELS,
            channels=["C3"],
        )
    )
    assert selected.ok
    backup = study.data_manager.backup_loaded_data_list
    assert backup is not None
    assert backup[0].get_mne().ch_names == ["C3", "C4"]
    backup_ref = weakref.ref(backup[0])
    samples = backup[0].get_mne()._data
    assert samples is not None and samples.nbytes == 8000
    samples_ref = weakref.ref(samples)
    del backup, samples

    result = service.execute(command_type(confirmed=True))
    gc.collect()

    assert result.ok
    assert result.state.pipeline_stage == "empty"
    assert study.loaded_data_list == []
    assert study.preprocessed_data_list == []
    assert study.data_manager.backup_loaded_data_list is None
    assert backup_ref() is None
    assert samples_ref() is None

    replacement_path = tmp_path / "replacement_raw.fif"
    _write_reviewed_epoch_fixture(replacement_path, channel_names=("Pz",))
    _apply_reviewed_epoch_fixture(service, replacement_path)
    replacement = study.loaded_data_list[0]

    reset = service.execute(ResetPreprocessCommand(confirmed=True))

    assert reset.ok
    assert study.loaded_data_list == [replacement]
    assert study.preprocessed_data_list == [replacement]
    assert replacement.get_mne().ch_names == ["Pz"]
    assert Path(replacement.get_filepath()) == replacement_path


def _fail_initial_snapshot(service):
    return patch.object(
        service.state_snapshot,
        "build",
        wraps=service.state_snapshot.build,
        side_effect=[RuntimeError("snapshot unavailable"), DEFAULT],
    )


@pytest.mark.parametrize("command_type", [ResetSessionCommand, NewSessionCommand])
def test_snapshot_failure_does_not_let_recovery_interrupt_training(
    resettable_pipeline, command_type
):
    service = resettable_pipeline
    trainer = service.study.trainer
    plan = _RecoveryBlockingPlan()
    trainer.add_training_plan_holders([plan])
    before = service.pipeline_transaction.capture()
    trainer.run(interact=True)
    try:
        assert plan.started.wait(THREAD_WATCHDOG_SECONDS)
        with _fail_initial_snapshot(service):
            result = service.execute(command_type(confirmed=True))

        assert result.error_type is ErrorType.PRECONDITION
        assert not plan.interrupt_requested.is_set()
        assert service.study.trainer is trainer and trainer.is_running()
        assert service.pipeline_transaction.capture() == before
    finally:
        plan.set_interrupt()
        assert trainer.wait_for_completion(timeout=THREAD_WATCHDOG_SECONDS)


@pytest.mark.parametrize("command_type", [ResetSessionCommand, NewSessionCommand])
def test_recovery_command_executes_real_handler_after_initial_snapshot_failure(
    command_type: type[ResetSessionCommand] | type[NewSessionCommand],
) -> None:
    study = Study()
    service = ApplicationService(study)
    study.data_manager.loaded_data_list = [cast(Any, object())]
    study.data_manager.preprocessed_data_list = [cast(Any, object())]
    study.data_manager.epoch_data = cast(Any, object())
    study.data_manager.datasets = [cast(Any, object())]
    study.data_manager.dataset_generator = cast(Any, object())
    study.data_manager.dataset_locked = True
    # Deliberately corrupt private state to exercise recovery after a failed read.
    study.training_manager._model_holder = cast(Any, object())
    study.training_manager._training_option = cast(Any, object())
    study.training_manager.saliency_params = {"SmoothGrad": {"nt_samples": 5}}
    study.training_manager.trainer = Trainer([])
    command = command_type(confirmed=True)
    with _fail_initial_snapshot(service) as build:
        result = service.execute(command)

    assert result.ok is True
    assert result.command_name == command.name.value
    assert result.state.state_reliable is True
    assert build.call_count == 2
    assert result.state.pipeline_stage == "empty"
    assert study.data_manager.loaded_data_list == []
    assert study.data_manager.preprocessed_data_list == []
    assert study.data_manager.epoch_data is None
    assert study.data_manager.datasets == []
    assert study.data_manager.dataset_generator is None
    assert study.data_manager.dataset_locked is False
    assert study.training_manager.model_holder is None
    assert study.training_manager.training_option is None
    assert study.training_manager.saliency_params is None
    assert study.training_manager.trainer is None


@pytest.mark.parametrize(
    "command_type",
    [ResetSessionCommand, NewSessionCommand],
    ids=["reset-session", "new-session"],
)
@pytest.mark.parametrize(
    "materialize_training_service",
    [False, True],
    ids=["lazy", "materialized"],
)
def test_session_reset_uses_one_training_configuration_owner_regardless_of_laziness(
    command_type: type[ResetSessionCommand] | type[NewSessionCommand],
    materialize_training_service: bool,
) -> None:
    study = Study()
    service = ApplicationService(study)
    manager = study.training_manager
    manager.apply_configuration(
        model_holder=_valid_model_holder(), training_option=_valid_training_option()
    )
    manager.saliency_params = {"SmoothGrad": {"nt_samples": 5}}
    if materialize_training_service:
        assert service.training_commands is not None

    context = TrainingRecommendationContext(
        model_name="braindecode.eegnet",
        model_params={},
        epoch_count=64,
        n_channels=4,
        n_times=128,
        dataset_count=1,
        training_sample_count=40,
        validation_sample_count=12,
        device="cpu",
    )
    before = service.training_recommendation.recommend(context)
    assert (
        service.training_recommendation.for_state_snapshot(context, current_option=None)
        is before
    )
    result = service.execute(command_type(confirmed=True))

    assert result.ok is True
    assert (
        service.training_recommendation.for_state_snapshot(context, current_option=None)
        is None
    )
    assert manager.model_holder is None
    assert manager.training_option is None
    assert manager.saliency_params is None
    assert ("training_commands" in vars(service)) is (materialize_training_service)


def test_reset_preprocess_command_clears_downstream_training_plan(resettable_pipeline):
    service = resettable_pipeline
    study = service.study
    before = service.pipeline_transaction.capture()
    assert before.backup_loaded_data and before.datasets and before.epoch_data
    trainer = study.trainer
    unconfirmed = service.execute(ResetPreprocessCommand())
    assert unconfirmed.error_type is ErrorType.CONFIRMATION_REQUIRED
    assert service.pipeline_transaction.capture() == before
    assert study.trainer is trainer

    delivered = []
    service.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, delivered.append)
    generation = service.training_runtime.saliency_status().generation
    result = service.execute(ResetPreprocessCommand(confirmed=True))

    assert result.ok
    assert delivered == [service.get_view_publication()]
    assert (
        result.state.visualization.post_training_saliency.generation == generation + 1
    )
    assert result.message == "Preprocessing reset to loaded raw data."
    assert result.diagnostics["had_epoch_data"] is True
    assert result.diagnostics["dataset_count_before"] == len(before.datasets)
    assert result.diagnostics["preprocess_operations_before"]
    assert result.diagnostics["trainer_cleared"] is True
    assert tuple(study.loaded_data_list) == before.backup_loaded_data
    assert study.preprocessed_data_list == study.loaded_data_list
    assert study.data_manager.backup_loaded_data_list is None
    assert study.epoch_data is None and not study.datasets and study.trainer is None
    assert not result.state.training.has_trainer


def test_clear_history_then_datasets_preserves_upstream_data(resettable_pipeline):
    service = resettable_pipeline
    study = service.study
    trainer = study.trainer
    plan = _SlowCancellationPlan()
    plan.release.set()
    trainer.add_training_plan_holders([plan])
    trainer.run()
    assert plan.started.is_set()
    before = service.pipeline_transaction.capture()
    delivered = []
    service.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, delivered.append)

    trainer_generation = trainer.get_state_generation()
    refused = service.execute(ClearTrainingHistoryCommand())
    assert refused.error_type is ErrorType.CONFIRMATION_REQUIRED
    assert trainer.get_training_plan_holders() == [plan]
    assert service.pipeline_transaction.capture() == before

    delivered.clear()
    history = service.execute(ClearTrainingHistoryCommand(confirmed=True))
    assert history.ok
    assert history.diagnostics["plan_count_before"] == 1
    assert not history.state.evaluation.total_plans
    assert trainer.get_training_plan_holders() == []
    # One mutation interval opens and closes the shared trainer generation.
    assert trainer.get_state_generation() == trainer_generation + 2
    assert study.trainer is trainer
    assert service.pipeline_transaction.capture() == before
    assert delivered == [service.get_view_publication()]

    generation = service.training_runtime.saliency_status().generation
    refused = service.execute(ClearDatasetsCommand())
    assert refused.error_type is ErrorType.CONFIRMATION_REQUIRED
    assert study.trainer is trainer
    assert service.pipeline_transaction.capture() == before

    delivered.clear()
    cleared = service.execute(ClearDatasetsCommand(confirmed=True))
    assert cleared.ok
    assert cleared.diagnostics["dataset_count_before"] == len(before.datasets)
    assert cleared.diagnostics["trainer_cleared"]
    assert (
        cleared.state.visualization.post_training_saliency.generation == generation + 1
    )
    assert not study.datasets and study.trainer is None
    assert study.data_manager.dataset_generator is None
    assert study.epoch_data is before.epoch_data
    assert tuple(study.preprocessed_data_list) == before.preprocessed_data
    assert tuple(study.loaded_data_list) == before.loaded_data
    assert delivered == [service.get_view_publication()]


def test_clear_datasets_reads_trainer_presence_from_runtime_not_study_alias():
    class _TrainerAliasRaisesStudy(Study):
        @property
        def trainer(self):
            raise AssertionError("Study.trainer alias must not be read")

    study = _TrainerAliasRaisesStudy()
    study.training_manager.trainer = Trainer([])
    service = ApplicationService(study)

    result = service.execute(ClearDatasetsCommand(confirmed=True))

    assert result.ok is True
    assert result.diagnostics["trainer_cleared"] is True
    assert study.training_manager.trainer is None


def test_reset_rollback_failure_keeps_original_error_and_marks_unrestored_state(
    monkeypatch,
):
    study = Study()
    source = Raw(
        "reset-source.fif",
        mne.io.RawArray(
            np.arange(100, dtype=float)[None, :], mne.create_info(["Cz"], 100, "eeg")
        ),
    )
    study.set_loaded_data_list([source], force_update=True)
    service = ApplicationService(study)
    try:
        assert service.execute(
            PreprocessCommand(operation=PreprocessOperation.NORMALIZE, method="z-score")
        ).ok
        processed = study.preprocessed_data_list[0]
        assert processed is not source
        assert processed.get_preprocess_history()
        reset = study.reset_preprocess

        def reset_then_fail(*, force_update):
            reset(force_update=force_update)
            raise RuntimeError("reset publication failed")

        def restore_failure(_snapshot):
            raise RuntimeError("reset rollback failed")

        monkeypatch.setattr(study, "reset_preprocess", reset_then_fail)
        monkeypatch.setattr(service.pipeline_transaction, "restore", restore_failure)
        result = service.execute(ResetPreprocessCommand(confirmed=True))

        assert result.failed
        assert "reset publication failed" in result.message
        assert result.diagnostics["state_preserved"] is False
        assert result.diagnostics["rollback_failed"] is True
        assert result.diagnostics["rollback_errors"] == ["reset rollback failed"]
        assert study.preprocessed_data_list == [source]
        assert source.get_preprocess_history() == []
        assert processed.get_preprocess_history()
        np.testing.assert_array_equal(source.get_mne().get_data()[0], np.arange(100))
    finally:
        service.close()
