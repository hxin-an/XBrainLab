"""StudyTrainingRuntime must report and guard actual manager-owned state."""

from __future__ import annotations

from typing import Any, cast

import pytest

from tests.unit.backend.application.application_test_support import (
    _positive_epoch_data,
    _SlowCancellationPlan,
    _valid_model_holder,
    _valid_training_option,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.training_runtime import StudyTrainingRuntime
from XBrainLab.backend.splitting.config import DataSplitter, DataSplittingConfig
from XBrainLab.backend.splitting.options import SplitByType, SplitUnit, TrainingType
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyStatus,
    TrainingOutcomeState,
)
from XBrainLab.backend.training.trainer import Trainer


def test_configuration_and_resource_snapshots_reflect_and_isolate_saved_inputs():
    study = Study()
    runtime = StudyTrainingRuntime(study)
    study.data_manager.epoch_data = _positive_epoch_data()
    config = DataSplittingConfig(
        TrainingType.FULL,
        False,
        [],
        [DataSplitter(SplitByType.TRIAL, "0.3", SplitUnit.RATIO)],
    )
    datasets = study.get_datasets_generator(config).generate()
    study.data_manager.set_datasets(datasets)
    runtime.apply_configuration(
        model_holder=_valid_model_holder(), training_option=_valid_training_option()
    )
    manager = study.training_manager
    manager.set_saliency_params({"Gradient": {}})
    context = runtime.resource_context()
    configuration = runtime.configuration_snapshot()

    assert context.datasets == tuple(datasets)
    assert context.training_option is not None and context.training_option.bs == 4
    assert context.model_holder is not None
    assert configuration.model_holder is not None
    assert configuration.training_option is not None
    assert (
        configuration.model_holder.catalog_identity
        == context.model_holder.catalog_identity
    )
    configuration.model_holder.display_name = "isolated"
    configuration.training_option.bs = 99
    assert (
        manager.model_holder is not None
        and manager.model_holder.display_name != "isolated"
    )
    assert manager.training_option is not None and manager.training_option.bs == 4
    assert configuration.saliency_params is not None
    configuration.saliency_params["Gradient"]["nt_samples"] = 99
    assert manager.saliency_params == {"Gradient": {}}

    runtime.clear_configuration()
    assert (
        manager.model_holder
        is manager.training_option
        is manager.saliency_params
        is None
    )
    assert runtime.resource_context().datasets == tuple(datasets)


def test_no_trainer_and_unstarted_trainer_have_distinct_replacement_policies():
    study = Study()
    runtime = StudyTrainingRuntime(study)
    assert not runtime.has_trainer()
    assert not runtime.stop_training(wait_timeout=0)
    assert runtime.terminal_outcome().state is TrainingOutcomeState.UNKNOWN
    assert runtime.begin_raw_replacement().read_boundary.trainer_identity is None

    trainer = Trainer([])
    study.training_manager.trainer = trainer
    with pytest.raises(PreconditionError, match="training history"):
        runtime.begin_raw_replacement()
    boundary = runtime.begin_downstream_replacement()
    assert boundary.terminal_outcome.state is TrainingOutcomeState.NOT_STARTED
    assert (
        boundary.read_boundary.trainer_identity == trainer.get_state_snapshot_identity()
    )


def test_trainer_read_failure_blocks_downstream_replacement(monkeypatch):
    study = Study()
    runtime = StudyTrainingRuntime(study)
    trainer = Trainer([])
    study.training_manager.trainer = trainer

    def failed_read():
        raise RuntimeError("backend read failed")

    monkeypatch.setattr(trainer, "get_terminal_outcome", failed_read)
    with pytest.raises(PreconditionError) as failure:
        runtime.begin_downstream_replacement()
    assert failure.value.diagnostics["code"] == "training_pipeline_outcome_unverified"
    assert study.trainer is trainer


def test_direct_study_wait_never_joins_a_later_run(monkeypatch):
    study = Study()
    trainer = Trainer([])
    study.training_manager.trainer = trainer
    wait = trainer.wait_for_completion
    next_plan = _SlowCancellationPlan()

    def restart_before_join(*, expected_run=None):
        assert wait(timeout=2)
        trainer.add_training_plan_holders([next_plan])
        study.train(interact=True)
        assert next_plan.started.wait(timeout=2)
        assert wait(timeout=0, expected_run=expected_run)
        return True

    monkeypatch.setattr(trainer, "wait_for_completion", restart_before_join)
    try:
        study.train(interact=False)
        assert trainer.is_running() and not trainer.interrupt
    finally:
        next_plan.release.set()
        assert wait(timeout=2)


def test_stopping_active_run_preserves_identity_until_worker_finishes():
    study = Study()
    runtime = StudyTrainingRuntime(study)
    plan = _SlowCancellationPlan()
    trainer = Trainer([plan])
    study.training_manager.trainer = trainer
    trainer.run(interact=True)
    try:
        assert plan.started.wait(timeout=5)
        outcome = runtime.terminal_outcome()
        assert outcome.state is TrainingOutcomeState.RUNNING and outcome.run is not None
        assert runtime.is_training()
        assert not runtime.wait_for_training_completion(
            timeout=0, expected_trainer_identity="another-trainer"
        )
        assert runtime.stop_training(wait_timeout=0, expected_run=outcome.run) is False
        assert runtime.terminal_outcome().state is TrainingOutcomeState.STOP_REQUESTED
        with pytest.raises(PreconditionError) as failure:
            runtime.begin_downstream_replacement()
        assert failure.value.diagnostics["code"] == "training_pipeline_active"
    finally:
        plan.release.set()
        assert trainer.wait_for_completion(timeout=5)

    assert runtime.wait_for_training_completion(
        timeout=0, expected_trainer_identity=trainer.get_state_snapshot_identity()
    )
    assert runtime.terminal_outcome().state is TrainingOutcomeState.CANCELLED
    assert runtime.begin_downstream_replacement().terminal_outcome.run == outcome.run


@pytest.mark.parametrize(
    "phase", [PostTrainingSaliencyPhase.PENDING, PostTrainingSaliencyPhase.RUNNING]
)
def test_published_saliency_phase_blocks_downstream_replacement(monkeypatch, phase):
    study = Study()
    runtime = StudyTrainingRuntime(study)
    trainer = Trainer([])
    study.training_manager.trainer = trainer
    trainer.run(interact=False)
    run = runtime.terminal_outcome().run
    assert run is not None
    status = PostTrainingSaliencyStatus.pending(
        generation=1,
        run=run,
        training_generation=runtime.capture_read_boundary().token.generation,
        methods=("Gradient",),
    )
    if phase is PostTrainingSaliencyPhase.RUNNING:
        status = status.transition(generation=1, phase=phase)
    monkeypatch.setattr(
        study.training_manager, "_post_training_saliency_status", status
    )

    with pytest.raises(PreconditionError) as failure:
        runtime.begin_downstream_replacement()
    assert failure.value.diagnostics["code"] == "training_pipeline_saliency_active"


def test_invalid_retirement_inputs_neither_publish_nor_retire():
    study = Study()
    runtime = StudyTrainingRuntime(study)
    study.training_manager.trainer = Trainer([])
    before = runtime.begin_downstream_replacement()
    invalid = cast(Any, None)

    with pytest.raises(TypeError, match="expected"):
        runtime.commit_pipeline_invalidation(invalid)
    with pytest.raises(TypeError, match="expected"):
        runtime.commit_pipeline_replacement(
            invalid, publish=lambda: pytest.fail("published")
        )
    with pytest.raises(TypeError, match="publish"):
        runtime.commit_pipeline_replacement(before, publish=invalid)
    assert runtime.begin_downstream_replacement() == before


def test_replacement_rejects_superseded_trainer_and_publishes_before_retirement():
    study = Study()
    runtime = StudyTrainingRuntime(study)
    first, replacement = Trainer([]), Trainer([])
    study.training_manager.trainer = first
    stale = runtime.begin_downstream_replacement()
    study.training_manager.trainer = replacement

    with pytest.raises(PreconditionError, match="changed"):
        runtime.commit_pipeline_invalidation(stale)
    assert study.trainer is replacement

    replacement.run(interact=False)
    current = runtime.begin_downstream_replacement()
    assert current.terminal_outcome.state is TrainingOutcomeState.COMPLETED
    published = []

    def publish():
        assert study.trainer is replacement
        with pytest.raises(PreconditionError) as failure:
            runtime.begin_downstream_replacement()
        assert failure.value.diagnostics["code"] == "training_pipeline_operation_active"
        published.append(current.terminal_outcome.run)

    assert runtime.commit_pipeline_replacement(current, publish=publish)
    assert study.trainer is None
    with pytest.raises(PreconditionError, match="changed"):
        runtime.commit_pipeline_replacement(current, publish=publish)
    assert published == [current.terminal_outcome.run]
