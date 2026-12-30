"""Failed preparation and publication must restore recordings, recipes and training."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from tests.split_data import materialized_dataset, split_epochs
from tests.unit.backend.application.application_test_support import (
    _review_replacement,
    _review_rest_recording,
    assert_training_publication_restored,
)
from tests.unit.backend.application.interpretation_test_support import (
    _service_with_previous_recording,
)
from tests.unit.backend.application.preprocess_test_support import (
    _apply_reviewed_epoch_fixture,
    _minimal_raw,
    _write_reviewed_epoch_fixture,
)
from tests.unit.backend.training.option_inputs import cpu_option_args
from tests.unit.backend.training.plan_fixtures import FakeModel, prediction_record
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    ErrorType,
    PreprocessCommand,
    SaveInterpretationRecipeCommand,
)
from XBrainLab.backend.application.data_interpretation_apply import (
    DataInterpretationApplyService,
)
from XBrainLab.backend.load_data.applied import AppliedInterpretation
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingOption
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import TrainingPlanHolder


@pytest.mark.parametrize(
    ("owner", "method"),
    [
        (DataInterpretationApplyService, "apply_candidate_metadata_to_loaded_data"),
        (AppliedInterpretation, "to_dict"),
    ],
)
def test_failed_apply_preparation_preserves_all_active_recordings(
    owner,
    method,
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "metadata_failure"
    source_dir.mkdir()
    eeg_path = source_dir / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg_path)
    study = Study()
    manager = study.data_manager
    old_raw = _minimal_raw(Path("/previous/active.fif"))
    old_backup = _minimal_raw(Path("/tmp/sample.fif"))
    old_preprocessed = _minimal_raw(Path("/tmp/sample.fif"))
    manager.loaded_data_list = [old_raw]
    manager.backup_loaded_data_list = [old_backup]
    manager.preprocessed_data_list = [old_preprocessed]
    service = ApplicationService(study)
    _review_rest_recording(service, eeg_path, "subject01")

    with patch.object(owner, method, side_effect=RuntimeError("preparation failed")):
        result = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert result.failed is True
    assert result.error_type == ErrorType.INTERNAL
    assert "preparation failed" in result.message
    assert manager.loaded_data_list == [old_raw]
    assert manager.backup_loaded_data_list == [old_backup]
    assert manager.preprocessed_data_list == [old_preprocessed]
    assert result.state.interpretation.has_applied_interpretation is False


def _completed_history(tmp_path: Path) -> TrainingPlanHolder:
    options = cpu_option_args(str(tmp_path / "history"), bs=2)
    options.update(epoch=7, seed=7)
    history_holder = TrainingPlanHolder(
        ModelHolder(FakeModel, {}),
        materialized_dataset(split_epochs(stride=4, samples=4)),
        TrainingOption(**options),
        {},
    )
    [record] = history_holder.get_plans()
    record.epoch = 7
    record.eval_record = prediction_record(
        np.array([0, 1]), np.array([[0.8, 0.2], [0.1, 0.9]]), split="test"
    )
    assert record.is_finished()
    return history_holder


@pytest.mark.parametrize("apply", [False, True], ids=["normalize", "import"])
def test_retirement_failure_restores_pipeline_and_training_history(
    apply,
    request,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eeg_path = tmp_path / "replacement_raw.fif"
    previous_path = tmp_path / "previous_raw.fif"
    for path in (previous_path, eeg_path):
        _write_reviewed_epoch_fixture(path)
    service = ApplicationService()
    request.addfinalizer(service.close)
    study = service.study
    _apply_reviewed_epoch_fixture(service, previous_path)
    applied = service.get_state()
    recipe_path = tmp_path / "previous-recipe.json"
    saved = service.execute(
        SaveInterpretationRecipeCommand(recipe_path=str(recipe_path))
    )
    assert saved.ok
    interpretation = service.interpretation
    previous_recipe = interpretation.state.checkpoint_session_state().recipe.to_dict()
    replay = interpretation.state.import_replay_source()
    assert replay is not None
    previous_interpretation_id = applied.interpretation.latest_interpretation_id
    history_holder = _completed_history(tmp_path)
    trainer = Trainer([history_holder])
    study.training_manager.trainer = trainer
    service.get_state()
    candidate_id = _review_replacement(service, eeg_path)
    pipeline_before = service.pipeline_transaction.capture()
    publication_before = service.get_view_publication()
    assert publication_before.training_history
    assert publication_before.training_history[0]["epoch"] == 7
    if apply:
        # The command and training guards each prevent replacing a trainer. First
        # prove the public command fails closed, then test rollback beyond both.
        command = ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
        blocked = service.execute(command)
        assert blocked.error_type is ErrorType.PRECONDITION
        assert "after trainer creation" in blocked.message
        assert study.training_manager.trainer is trainer
        assert service.pipeline_transaction.capture() == pipeline_before

        monkeypatch.setattr(service, "_ensure_command_allowed", lambda *_args: None)
        monkeypatch.setattr(
            service.pipeline_transaction,
            "begin_raw_replacement",
            service.pipeline_transaction.begin_downstream_replacement,
        )

    else:
        command = PreprocessCommand("normalize", method="z-score")

    def _mutate_training_then_fail(expected, *, publish) -> bool:
        del expected
        publish()
        if apply:
            assert (
                interpretation.state.resolve_applied_interpretation().interpretation_id
                != previous_interpretation_id
            )
        else:
            assert (
                study.preprocessed_data_list[0]
                is not pipeline_before.preprocessed_data[0]
            )
        trainer.clear_history()
        study.training_manager.trainer = None
        raise RuntimeError("trainer retirement failed after cleanup")

    monkeypatch.setattr(
        study.training_manager,
        "commit_pipeline_replacement",
        _mutate_training_then_fail,
    )

    result = service.execute(command)

    assert result.failed
    assert result.error_type is ErrorType.INTERNAL
    assert "trainer retirement failed after cleanup" in result.message
    assert service.pipeline_transaction.capture() == pipeline_before
    assert study.training_manager.trainer is trainer
    assert trainer.get_training_plan_holders() == [history_holder]
    assert result.state.interpretation.has_applied_interpretation is True
    assert result.state.interpretation.latest_candidate_id == candidate_id
    assert interpretation.state.import_replay_source() == replay
    assert result.state.interpretation.latest_interpretation_id == (
        previous_interpretation_id
    )
    assert result.state.interpretation.latest_recipe_id == (
        saved.state.interpretation.latest_recipe_id
    )
    assert result.state.interpretation.recipe_path == str(recipe_path)
    assert (
        interpretation.state.checkpoint_session_state().recipe.to_dict()
        == previous_recipe
    )
    assert_training_publication_restored(service, publication_before)


@pytest.mark.parametrize("case", ["import", "replace", "normalize"])
def test_stale_training_boundary_preserves_newer_training_truth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case,
    request: pytest.FixtureRequest,
) -> None:
    service = ApplicationService()
    request.addfinalizer(service.close)
    study = service.study
    if case == "replace":
        previous = tmp_path / "previous_raw.fif"
        _write_reviewed_epoch_fixture(previous)
        _apply_reviewed_epoch_fixture(service, previous)
    if case == "normalize":
        study.set_loaded_data_list([_minimal_raw(tmp_path / "active.fif")])
        study.training_manager.trainer = Trainer([])
        service.get_state()
        candidate_id = None
        command = PreprocessCommand("normalize", method="z-score")
    else:
        eeg_path = tmp_path / "replacement_raw.fif"
        _write_reviewed_epoch_fixture(eeg_path)
        candidate_id = _review_replacement(service, eeg_path)
        command = ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    pipeline_before = service.pipeline_transaction.capture()
    session = service.interpretation.state
    review = session.snapshot()
    replay = session.import_replay_source()
    assert (replay is not None) == (case == "replace")
    replacement_trainer = Trainer([])
    owner = study.training_manager
    commit = owner.commit_pipeline_replacement

    def _replace_training_then_commit(expected, *, publish) -> bool:
        owner.trainer = replacement_trainer
        return commit(expected, publish=publish)

    monkeypatch.setattr(
        owner, "commit_pipeline_replacement", _replace_training_then_commit
    )

    def restore_training(*args, **kwargs):
        pytest.fail("stale boundary attempted to restore old training")

    monkeypatch.setattr(owner, "restore_startup_rollback_snapshot", restore_training)
    result = service.execute(command)

    assert result.failed
    assert result.error_type is ErrorType.PRECONDITION
    assert result.diagnostics["code"] == "training_pipeline_boundary_changed"
    assert result.diagnostics["state_preserved"] is True
    assert service.pipeline_transaction.capture() == pipeline_before
    assert owner.trainer is replacement_trainer
    assert result.state.training.has_trainer is True
    assert session.snapshot().latest_candidate_id == candidate_id
    assert session.snapshot() == review
    assert session.import_replay_source() == replay
    assert result.state.interpretation == review


@pytest.mark.parametrize("apply", [False, True], ids=["normalize", "import"])
def test_base_exception_survives_best_effort_rollback_failure(
    tmp_path, monkeypatch, request, apply
):
    class _ApplyCommitSentinel(BaseException):
        pass

    service, previous_raw = _service_with_previous_recording(tmp_path)
    request.addfinalizer(service.close)
    study = service.study
    if apply:
        eeg_path = tmp_path / "replacement_raw.fif"
        _write_reviewed_epoch_fixture(eeg_path)
        candidate_id = _review_replacement(service, eeg_path)
        command = ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    else:
        study.training_manager.trainer = Trainer([])
        service.get_state()
        command = PreprocessCommand("normalize", method="z-score")
    pipeline_before = service.pipeline_transaction.capture()
    restores = []

    def restore_training(snapshot):
        restores.append("training")
        raise RuntimeError("training rollback failed")

    monkeypatch.setattr(
        study.training_manager,
        "restore_startup_rollback_snapshot",
        restore_training,
    )
    sentinel = _ApplyCommitSentinel()

    def _publish_then_interrupt(expected, *, publish) -> bool:
        del expected
        publish()
        raise sentinel

    monkeypatch.setattr(
        study.training_manager,
        "commit_pipeline_replacement",
        _publish_then_interrupt,
    )

    restore = service.pipeline_transaction.restore

    def restore_pipeline(snapshot):
        restores.append("pipeline")
        restore(snapshot)

    monkeypatch.setattr(service.pipeline_transaction, "restore", restore_pipeline)
    with pytest.raises(_ApplyCommitSentinel) as raised:
        service.execute(command)

    assert raised.value is sentinel
    assert restores == ["training", "pipeline"]
    assert study.data_manager.loaded_data_list == [previous_raw]
    assert service.pipeline_transaction.capture() == pipeline_before
    assert service.get_state().interpretation.has_applied_interpretation is False
