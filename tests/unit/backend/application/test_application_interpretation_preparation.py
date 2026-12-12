"""Application boundary: interpretation preparation behavior."""

from __future__ import annotations

import os
import time
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
    _raw_mock,
    _use_test_raw_factory,
)
from tests.unit.backend.application.preprocess_test_support import (
    _apply_reviewed_epoch_fixture,
    _minimal_raw,
    _write_reviewed_epoch_fixture,
)
from tests.unit.backend.application.test_resource_guard import (
    _write_brainvision_fixture,
)
from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationService,
    ApplicationViewPublication,
    ApplyInterpretationCommand,
    ChangedState,
    CommandResult,
    ErrorType,
    NewSessionCommand,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    UpdateMetadataCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.data_interpretation_apply import (
    DataInterpretationApplyService,
)
from XBrainLab.backend.application.owned_work import (
    OwnedWorkPhase,
)
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.trainer import Trainer


def test_apply_interpretation_rolls_back_when_metadata_apply_raises(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "metadata_failure"
    source_dir.mkdir()
    eeg_path = source_dir / "subject01_run1.fif"
    eeg_path.write_bytes(b"scan-only fixture")
    study = Study()
    manager = study.data_manager
    old_raw = _raw_mock()
    old_raw.get_filepath.return_value = "/previous/active.fif"
    old_backup = _raw_mock()
    old_preprocessed = _raw_mock()
    old_preprocessed.get_preprocess_history.return_value = []
    manager.loaded_data_list = [old_raw]
    manager.backup_loaded_data_list = [old_backup]
    manager.preprocessed_data_list = [old_preprocessed]
    service = ApplicationService(study)
    imported_raw = _raw_mock()
    imported_raw.get_filename.return_value = eeg_path.name
    imported_raw.get_filepath.return_value = str(eeg_path)

    _use_test_raw_factory(service, cast(Raw, imported_raw))
    service.execute(ScanSourceCommand(source_path=str(source_dir)))
    service.execute(
        PreviewInterpretationCommand(
            choices={
                "metadata_overrides": {
                    eeg_path.name: {
                        "subject": "subject01",
                        "session": "session-01",
                        "task": "rest",
                        "run": "1",
                    },
                },
            },
        ),
    )
    service.execute(ValidateInterpretationCommand())
    service.dataset.notify = MagicMock(side_effect=RuntimeError("notify failed"))

    with patch.object(
        DataInterpretationApplyService,
        "apply_candidate_metadata_to_loaded_data",
        side_effect=RuntimeError("metadata write failed"),
    ):
        result = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert result.failed is True
    assert result.error_type == ErrorType.INTERNAL
    assert "metadata write failed" in result.message
    assert manager.loaded_data_list == [old_raw]
    assert manager.backup_loaded_data_list == [old_backup]
    assert manager.preprocessed_data_list == [old_preprocessed]
    assert result.state.interpretation.has_applied_interpretation is False


def _review_replacement(service: ApplicationService, eeg_path: Path) -> str:
    assert service.execute(ScanSourceCommand(source_path=str(eeg_path.parent))).ok
    preview = service.execute(
        PreviewInterpretationCommand(
            choices={
                "selected_eeg_files": [str(eeg_path)],
                "skip_labels": True,
            }
        )
    )
    assert preview.ok
    candidate_id = preview.diagnostics["candidate"]["candidate_id"]
    assert service.execute(ValidateInterpretationCommand(candidate_id=candidate_id)).ok
    return candidate_id


def test_apply_retirement_failure_restores_pipeline_and_training_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_dir = tmp_path / "apply-retirement-failure"
    source_dir.mkdir()
    eeg_path = source_dir / "subject01_run1.fif"
    eeg_path.write_bytes(b"reviewed EEG identity")
    study = Study()
    previous_path = tmp_path / "previous.fif"
    previous_path.write_bytes(b"previous reviewed EEG identity")
    service = ApplicationService(study)
    _use_test_raw_factory(
        service,
        {
            str(previous_path): _minimal_raw(previous_path),
            str(eeg_path): _minimal_raw(eeg_path),
        },
    )
    assert service.execute(ScanSourceCommand(source_path=str(previous_path))).ok
    assert service.execute(
        PreviewInterpretationCommand(choices={"skip_labels": True})
    ).ok
    assert service.execute(ValidateInterpretationCommand()).ok
    applied = service.execute(ApplyInterpretationCommand(confirmed=True))
    assert applied.ok
    recipe_path = tmp_path / "previous-recipe.json"
    saved = service.execute(
        SaveInterpretationRecipeCommand(recipe_path=str(recipe_path))
    )
    assert saved.ok
    interpretation = service.interpretation
    previous_recipe = interpretation.state.checkpoint_session_state().recipe.to_dict()
    replay = interpretation.state.import_replay_source()
    assert replay is not None
    previous_interpretation_id = applied.state.interpretation.latest_interpretation_id
    trainer = Trainer([])
    history_holder = MagicMock(name="completed_apply_training_history")
    trainer.training_plan_holders = cast(Any, [history_holder])
    study.training_manager.trainer = trainer
    # This fixture injects completed history directly; publish it before review.
    service.get_state()
    candidate_id = _review_replacement(service, eeg_path)
    pipeline_before = service.pipeline_transaction.capture()
    publication_before = service.get_view_publication()
    # Exercise the transaction invariant independently of today's capability
    # and raw-admission policies, which both block replacement after trainer
    # creation before the prepared commit contract is reached.
    monkeypatch.setattr(service, "_ensure_command_allowed", lambda *_args: None)
    monkeypatch.setattr(
        service.pipeline_transaction,
        "begin_raw_replacement",
        service.pipeline_transaction.begin_downstream_replacement,
    )

    def _mutate_training_then_fail(expected, *, publish) -> bool:
        del expected
        publish()
        assert (
            interpretation.state.resolve_applied_interpretation().interpretation_id
            != previous_interpretation_id
        )
        trainer.clear_history()
        study.training_manager.trainer = None
        raise RuntimeError("apply trainer retirement failed after cleanup")

    monkeypatch.setattr(
        study.training_manager,
        "commit_pipeline_replacement",
        _mutate_training_then_fail,
    )

    result = service.execute(
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    )

    assert result.failed
    assert result.error_type is ErrorType.INTERNAL
    assert "apply trainer retirement failed after cleanup" in result.message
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
    publication_after = service.get_view_publication()
    assert (
        replace(
            publication_after.state.training,
            read_generation=publication_before.state.training.read_generation,
        )
        == publication_before.state.training
    )
    assert publication_after.training_history == publication_before.training_history


@pytest.mark.parametrize("previously_applied", [False, True])
def test_apply_stale_training_boundary_preserves_newer_training_truth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    previously_applied: bool,
    request: pytest.FixtureRequest,
) -> None:
    service = ApplicationService()
    request.addfinalizer(service.close)
    study = service.study
    if previously_applied:
        previous = tmp_path / "previous_raw.fif"
        _write_reviewed_epoch_fixture(previous)
        _apply_reviewed_epoch_fixture(service, previous)
    eeg_path = tmp_path / "replacement_raw.fif"
    _write_reviewed_epoch_fixture(eeg_path)
    candidate_id = _review_replacement(service, eeg_path)
    pipeline_before = service.pipeline_transaction.capture()
    session = service.interpretation.state
    review = session.snapshot()
    replay = session.import_replay_source()
    assert (replay is not None) == previously_applied
    replacement_trainer = Trainer([])
    owner = study.training_manager
    commit = owner.commit_pipeline_replacement

    def _replace_training_then_commit(expected, *, publish) -> bool:
        owner.trainer = replacement_trainer
        return commit(expected, publish=publish)

    monkeypatch.setattr(
        owner, "commit_pipeline_replacement", _replace_training_then_commit
    )
    result = service.execute(
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    )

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


def test_apply_base_exception_survives_best_effort_rollback_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ApplyCommitSentinel(BaseException):
        pass

    source_dir = tmp_path / "apply-base-exception"
    source_dir.mkdir()
    eeg_path = source_dir / "subject01_run1.fif"
    eeg_path.write_bytes(b"reviewed EEG identity")
    study = Study()
    previous_raw = _minimal_raw(tmp_path / "previous.fif")
    study.set_loaded_data_list([previous_raw], force_update=True)
    service = ApplicationService(study)
    _use_test_raw_factory(service, _minimal_raw(eeg_path))
    candidate_id = _review_replacement(service, eeg_path)
    pipeline_before = service.pipeline_transaction.capture()
    restore_training = MagicMock(
        side_effect=RuntimeError("training rollback failed"),
    )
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

    with pytest.raises(_ApplyCommitSentinel) as raised:
        service.execute(
            ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
        )

    assert raised.value is sentinel
    restore_training.assert_called_once()
    assert service.pipeline_transaction.capture() == pipeline_before
    assert service.get_state().interpretation.has_applied_interpretation is False


def _review_two_recordings(
    tmp_path: Path,
) -> tuple[ApplicationService, ApplyInterpretationCommand, list[Path]]:
    source_dir = tmp_path / "reviewed"
    source_dir.mkdir()
    recording_paths = [
        source_dir / "subject01_run1.fif",
        source_dir / "subject01_run2.fif",
    ]
    for path in recording_paths:
        path.write_bytes(b"reviewed EEG identity")

    old_path = tmp_path / "previous.fif"
    old_path.write_bytes(b"previous EEG identity")
    old_raw = _minimal_raw(old_path)
    study = Study()
    study.set_loaded_data_list([old_raw], force_update=True)
    service = ApplicationService(study)
    assert service.execute(ScanSourceCommand(source_path=str(source_dir))).ok
    preview = service.execute(
        PreviewInterpretationCommand(
            choices={
                "selected_eeg_files": [str(path) for path in recording_paths],
                "skip_labels": True,
            },
        )
    )
    assert preview.ok
    candidate_id = preview.diagnostics["candidate"]["candidate_id"]
    assert service.execute(ValidateInterpretationCommand(candidate_id=candidate_id)).ok
    return (
        service,
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True),
        recording_paths,
    )


@contextmanager
def _pause_second_recording(
    service: ApplicationService, command: ApplyInterpretationCommand
):
    """Keep the real apply in flight, releasing its worker even on assertion failure."""
    started = Event()
    release = Event()
    load_count = 0

    def read_recording(path: str) -> Raw:
        nonlocal load_count
        load_count += 1
        if load_count == 2:
            started.set()
            assert release.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return _minimal_raw(Path(path))

    service.dataset._read_recording = read_recording
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name="apply-interpretation-second-recording",
    )
    worker.start()
    try:
        assert started.wait(timeout=THREAD_WATCHDOG_SECONDS)
        yield operation, results
    finally:
        release.set()
        worker.join(timeout=THREAD_WATCHDOG_SECONDS)
    assert not worker.is_alive()


def test_apply_interpretation_cancel_preserves_real_study_and_can_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, command, recording_paths = _review_two_recordings(tmp_path)
    study = service.study
    old_raw = study.data_manager.loaded_data_list[0]
    candidate_id = command.candidate_id
    publications: list[ApplicationViewPublication] = []
    service.subscribe(
        APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        publications.append,
    )

    before_apply = service.get_view_publication()
    assert service._last_error is None
    with _pause_second_recording(service, command) as (operation, results):
        progress_during_second_load = service.get_owned_operation(
            operation.operation_id
        )
        command_lock_available = service._command_lock.acquire(blocking=False)
        if command_lock_available:
            service._command_lock.release()
        started_at = time.monotonic()
        cancelled = service.cancel_owned_operation(operation.operation_id)
        cancel_elapsed = time.monotonic() - started_at
    assert command_lock_available is True
    assert cancelled is True
    assert cancel_elapsed < 0.1
    assert progress_during_second_load.stage == "Loading EEG recording 2 of 2"
    assert progress_during_second_load.completed == 1
    assert progress_during_second_load.total is None
    assert progress_during_second_load.indeterminate is True
    assert len(results) == 1
    cancelled_result = results[0]
    assert cancelled_result.failed
    assert cancelled_result.error_type is ErrorType.CANCELLED
    assert cancelled_result.recoverable is True
    assert cancelled_result.diagnostics["operation_cancelled"] is True
    assert cancelled_result.diagnostics["state_preserved"] is True
    assert cancelled_result.diagnostics["control_flow_outcome"] is True
    assert cancelled_result.changed_state == ChangedState()
    assert cancelled_result.state == before_apply.state
    assert service._last_error is None
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.CANCELLED
    )
    assert study.data_manager.loaded_data_list == [old_raw]
    assert study.data_manager.preprocessed_data_list == [old_raw]
    assert cancelled_result.state.interpretation.has_applied_interpretation is False
    assert cancelled_result.state.interpretation.latest_candidate_id == candidate_id
    assert cancelled_result.state.interpretation.validation_decision is not None
    cancelled_publication = service.get_view_publication()
    assert cancelled_publication == before_apply
    assert all(
        not publication.state.interpretation.has_applied_interpretation
        for publication in publications
    )

    interpretation = service.interpretation
    original_label_verification = interpretation._ensure_label_apply_succeeded
    ready_to_commit = Event()
    release_commit_admission = Event()

    def _block_before_commit(candidate, label_apply):
        original_label_verification(candidate, label_apply)
        ready_to_commit.set()
        assert release_commit_admission.wait(timeout=THREAD_WATCHDOG_SECONDS)

    monkeypatch.setattr(
        interpretation,
        "_ensure_label_apply_succeeded",
        _block_before_commit,
    )
    commit_operation = service.begin_owned_operation(command)
    commit_results: list[CommandResult] = []
    commit_worker = Thread(
        target=lambda: commit_results.append(
            service.execute(command, operation_id=commit_operation.operation_id)
        ),
        name="apply-interpretation-commit-admission-cancel",
    )

    commit_worker.start()
    assert ready_to_commit.wait(timeout=THREAD_WATCHDOG_SECONDS)
    assert study.data_manager.loaded_data_list == [old_raw]
    assert service.cancel_owned_operation(commit_operation.operation_id) is True
    release_commit_admission.set()
    commit_worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not commit_worker.is_alive()
    assert len(commit_results) == 1
    assert commit_results[0].error_type is ErrorType.CANCELLED
    assert commit_results[0].changed_state == ChangedState()
    assert commit_results[0].state == before_apply.state
    assert service._last_error is None
    assert service.get_owned_operation(commit_operation.operation_id).phase is (
        OwnedWorkPhase.CANCELLED
    )
    assert study.data_manager.loaded_data_list == [old_raw]
    assert study.data_manager.preprocessed_data_list == [old_raw]
    assert commit_results[0].state.interpretation.has_applied_interpretation is False
    commit_cancelled_publication = service.get_view_publication()
    assert commit_cancelled_publication.generation == before_apply.generation
    assert commit_cancelled_publication.state == before_apply.state
    assert all(
        not publication.state.interpretation.has_applied_interpretation
        for publication in publications
    )

    monkeypatch.setattr(
        interpretation,
        "_ensure_label_apply_succeeded",
        original_label_verification,
    )
    retry_operation = service.begin_owned_operation(command)
    retried = service.execute(
        command,
        operation_id=retry_operation.operation_id,
    )

    assert retried.ok
    assert retried.state.interpretation.has_applied_interpretation is True
    assert service.get_owned_operation(retry_operation.operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )
    assert [raw.get_filepath() for raw in study.data_manager.loaded_data_list] == [
        str(path) for path in recording_paths
    ]


def test_apply_interpretation_rejects_preparation_staled_by_concurrent_mutation(
    tmp_path: Path,
) -> None:
    service, command, _paths = _review_two_recordings(tmp_path)
    study = service.study
    with _pause_second_recording(service, command) as (operation, results):
        assert service._command_lock.acquire(blocking=False) is True
        service._command_lock.release()
        concurrent = service.execute(UpdateMetadataCommand(index=0, subject="S99"))
        assert concurrent.ok
        concurrent_raw = study.data_manager.loaded_data_list[0]
        assert concurrent_raw.get_subject_name() == "S99"
    assert len(results) == 1
    stale = results[0]
    assert stale.failed
    assert stale.error_type is ErrorType.PRECONDITION
    assert stale.recoverable is True
    assert stale.diagnostics["stale_prepared_interpretation_apply"] is True
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.FAILED
    )
    assert study.data_manager.loaded_data_list == [concurrent_raw]
    assert concurrent_raw.get_subject_name() == "S99"
    assert stale.state.interpretation.has_applied_interpretation is False


@pytest.mark.parametrize("blocked_phase", ["resource_preflight", "label_admission"])
def test_apply_resource_admission_runs_without_holding_command_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blocked_phase: str,
) -> None:
    source_dir = tmp_path / "reviewed"
    source_dir.mkdir()
    eeg_path = source_dir / "subject01_run1.fif"
    eeg_path.write_bytes(b"reviewed EEG identity")
    service = ApplicationService(Study())
    _use_test_raw_factory(service)
    assert service.execute(ScanSourceCommand(source_path=str(source_dir))).ok
    preview = service.execute(
        PreviewInterpretationCommand(
            choices={"selected_eeg_files": [str(eeg_path)], "skip_labels": True}
        )
    )
    candidate_id = preview.diagnostics["candidate"]["candidate_id"]
    assert service.execute(ValidateInterpretationCommand(candidate_id=candidate_id)).ok
    from XBrainLab.backend.application import data_interpretation_service

    admission_started = Event()
    release_admission = Event()

    if blocked_phase == "resource_preflight":
        original_preflight = data_interpretation_service.check_import_resource_preflight
        monkeypatch.setattr(
            data_interpretation_service,
            "available_ram_bytes",
            lambda: 0,
        )

        def _blocking_preflight(paths):
            admission_started.set()
            assert release_admission.wait(timeout=THREAD_WATCHDOG_SECONDS)
            return original_preflight(paths)

        monkeypatch.setattr(
            data_interpretation_service,
            "check_import_resource_preflight",
            _blocking_preflight,
        )
    else:
        interpretation = service.interpretation
        original_label_admission = interpretation._admitted_reviewed_label_resources

        def _blocking_label_admission(candidate, preflight):
            admission_started.set()
            assert release_admission.wait(timeout=THREAD_WATCHDOG_SECONDS)
            return original_label_admission(candidate, preflight)

        monkeypatch.setattr(
            interpretation,
            "_admitted_reviewed_label_resources",
            _blocking_label_admission,
        )
    command = ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name="apply-interpretation-resource-preflight",
    )

    worker.start()
    assert admission_started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    assert service._command_lock.acquire(blocking=False) is True
    service._command_lock.release()
    release_admission.set()
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert len(results) == 1
    assert results[0].ok


def test_apply_commit_rejects_same_value_interpretation_revision_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_dir = tmp_path / "reviewed"
    source_dir.mkdir()
    eeg_path = source_dir / "subject01_run1.fif"
    eeg_path.write_bytes(b"reviewed EEG identity")
    old_path = tmp_path / "previous.fif"
    old_path.write_bytes(b"previous EEG identity")
    old_raw = _minimal_raw(old_path)
    study = Study()
    study.set_loaded_data_list([old_raw], force_update=True)
    service = ApplicationService(study)
    _use_test_raw_factory(service)
    assert service.execute(ScanSourceCommand(source_path=str(source_dir))).ok
    preview = service.execute(
        PreviewInterpretationCommand(
            choices={"selected_eeg_files": [str(eeg_path)], "skip_labels": True}
        )
    )
    candidate_id = preview.diagnostics["candidate"]["candidate_id"]
    assert service.execute(ValidateInterpretationCommand(candidate_id=candidate_id)).ok
    interpretation = service.interpretation
    original_prepare = interpretation.prepare_apply_interpretation

    def _mutate_same_value_after_prepare(plan):
        prepared = original_prepare(plan)
        decision = interpretation.state.resolve_validation_decision(candidate_id)
        assert decision is not None
        interpretation.state.record_validation(candidate_id, decision)
        return prepared

    monkeypatch.setattr(
        interpretation,
        "prepare_apply_interpretation",
        _mutate_same_value_after_prepare,
    )

    result = service.execute(
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    )

    assert result.failed
    assert result.error_type is ErrorType.PRECONDITION
    assert result.diagnostics["stale_prepared_interpretation_apply"] is True
    assert study.data_manager.loaded_data_list == [old_raw]
    assert result.state.interpretation.has_applied_interpretation is False


@pytest.mark.parametrize("failure_mode", ["cancel", "load_error"])
def test_detached_apply_failure_preserves_concurrent_publication_truth(
    tmp_path: Path,
    failure_mode: str,
) -> None:
    source_dir = tmp_path / "reviewed"
    source_dir.mkdir()
    recording_paths = [
        source_dir / "subject01_run1.fif",
        source_dir / "subject01_run2.fif",
    ]
    for path in recording_paths:
        path.write_bytes(b"reviewed EEG identity")
    old_path = tmp_path / "previous.fif"
    old_path.write_bytes(b"previous EEG identity")
    old_raw = _minimal_raw(old_path)
    study = Study()
    study.set_loaded_data_list([old_raw], force_update=True)
    service = ApplicationService(study)

    assert service.execute(ScanSourceCommand(source_path=str(source_dir))).ok
    preview = service.execute(
        PreviewInterpretationCommand(
            choices={
                "selected_eeg_files": [str(path) for path in recording_paths],
                "skip_labels": True,
            },
        )
    )
    candidate_id = preview.diagnostics["candidate"]["candidate_id"]
    assert service.execute(ValidateInterpretationCommand(candidate_id=candidate_id)).ok

    second_load_started = Event()
    release_second_load = Event()
    load_count = 0

    class _BlockingFactory:
        @staticmethod
        def load(path: str) -> Raw:
            nonlocal load_count
            load_count += 1
            if load_count == 2:
                second_load_started.set()
                assert release_second_load.wait(timeout=THREAD_WATCHDOG_SECONDS)
                if failure_mode == "load_error":
                    raise RuntimeError("detached loader failed")
            return _minimal_raw(Path(path))

    service.dataset._read_recording = _BlockingFactory.load
    command = ApplyInterpretationCommand(
        candidate_id=candidate_id,
        confirmed=True,
    )
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name=f"apply-interpretation-{failure_mode}-after-concurrent-command",
    )

    worker.start()
    assert second_load_started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    concurrent = service.execute(UpdateMetadataCommand(index=0, subject="S99"))
    assert concurrent.ok
    concurrent_publication = service.get_view_publication()
    if failure_mode == "cancel":
        assert service.cancel_owned_operation(operation.operation_id) is True
    release_second_load.set()
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert len(results) == 1
    failed = results[0]
    assert failed.failed
    assert failed.error_type is (
        ErrorType.CANCELLED if failure_mode == "cancel" else ErrorType.RUNTIME
    )
    assert failed.state == concurrent_publication.state
    assert failed.changed_state == ChangedState()
    assert failed.diagnostics["detached_prepare_failed_after_concurrent_change"]
    assert failed.diagnostics["state_preserved"] is True
    assert service.get_view_publication() == concurrent_publication
    assert service._last_error is None
    assert study.data_manager.loaded_data_list[0].get_subject_name() == "S99"
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.CANCELLED if failure_mode == "cancel" else OwnedWorkPhase.FAILED
    )


@pytest.mark.parametrize(
    "command_factory",
    [
        lambda path: ScanSourceCommand(source_path=str(path)),
        lambda path: ReviewInterpretationCommand(
            source_path=str(path),
            choices={"skip_labels": True},
        ),
    ],
    ids=("scan", "review"),
)
def test_import_discovery_heavy_prepare_cancel_preserves_and_can_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command_factory,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"scan fixture one")
    (source / "subject01_run2.fif").write_bytes(b"scan fixture two")
    service = ApplicationService(Study())
    before = service.get_view_publication()
    scan_started = Event()
    release_scan = Event()
    should_block = Event()
    should_block.set()
    from XBrainLab.backend.application import data_interpretation_service

    original_scan = data_interpretation_service.scan_source_path

    def _blocking_scan(*args, **kwargs):
        if should_block.is_set():
            scan_started.set()
            assert release_scan.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original_scan(*args, **kwargs)

    monkeypatch.setattr(
        data_interpretation_service,
        "scan_source_path",
        _blocking_scan,
    )
    command = command_factory(source)
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name="import-discovery-cancel",
    )

    worker.start()
    assert scan_started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    command_lock_available = service._command_lock.acquire(blocking=False)
    if command_lock_available:
        service._command_lock.release()
    started_at = time.monotonic()
    cancelled = service.cancel_owned_operation(operation.operation_id)
    cancel_elapsed = time.monotonic() - started_at
    release_scan.set()
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert command_lock_available is True
    assert cancelled is True
    assert cancel_elapsed < 0.1
    assert len(results) == 1
    cancelled_result = results[0]
    assert cancelled_result.failed
    assert cancelled_result.error_type is ErrorType.CANCELLED
    assert cancelled_result.changed_state == ChangedState()
    assert cancelled_result.state == before.state
    assert cancelled_result.diagnostics["state_preserved"] is True
    assert service._last_error is None
    assert service.get_view_publication() == before
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.CANCELLED
    )
    assert service.get_state().interpretation == before.state.interpretation

    should_block.clear()
    retry = service.begin_owned_operation(command)
    retried = service.execute(command, operation_id=retry.operation_id)

    assert retried.ok
    assert service.get_owned_operation(retry.operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )
    assert retried.state.interpretation.has_scan_result is True
    if isinstance(command, ReviewInterpretationCommand):
        assert retried.state.interpretation.has_candidate is True
        assert retried.state.interpretation.has_validation_decision is True


@pytest.mark.parametrize(
    "command_factory",
    [
        lambda path: ScanSourceCommand(source_path=str(path)),
        lambda path: ReviewInterpretationCommand(
            source_path=str(path),
            choices={"skip_labels": True},
        ),
    ],
    ids=("scan", "review"),
)
def test_import_discovery_rejects_prepare_staled_by_concurrent_session_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command_factory,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"scan fixture")
    service = ApplicationService(Study())
    scan_started = Event()
    release_scan = Event()
    from XBrainLab.backend.application import data_interpretation_service

    original_scan = data_interpretation_service.scan_source_path

    def _blocking_scan(*args, **kwargs):
        scan_started.set()
        assert release_scan.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original_scan(*args, **kwargs)

    monkeypatch.setattr(
        data_interpretation_service,
        "scan_source_path",
        _blocking_scan,
    )
    command = command_factory(source)
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name="interpretation-review-stale",
    )

    worker.start()
    assert scan_started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    assert service._command_lock.acquire(blocking=False) is True
    service._command_lock.release()
    concurrent = service.execute(NewSessionCommand(confirmed=True))
    assert concurrent.ok
    release_scan.set()
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert len(results) == 1
    stale = results[0]
    assert stale.failed
    assert stale.error_type is ErrorType.PRECONDITION
    assert stale.diagnostics["stale_prepared_interpretation_discovery"] is True
    assert stale.changed_state == ChangedState()
    assert stale.state == concurrent.state
    assert stale.state.interpretation.has_scan_result is False
    assert stale.state.interpretation.has_candidate is False
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.FAILED
    )


def test_import_discovery_merges_unrelated_concurrent_metadata_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active_path = tmp_path / "active.fif"
    active_path.write_bytes(b"active fixture")
    study = Study()
    study.set_loaded_data_list([_minimal_raw(active_path)], force_update=True)
    service = ApplicationService(study)
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"scan fixture")
    scan_started = Event()
    release_scan = Event()
    from XBrainLab.backend.application import data_interpretation_service

    original_scan = data_interpretation_service.scan_source_path

    def _blocking_scan(*args, **kwargs):
        scan_started.set()
        assert release_scan.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original_scan(*args, **kwargs)

    monkeypatch.setattr(
        data_interpretation_service,
        "scan_source_path",
        _blocking_scan,
    )
    command = ScanSourceCommand(source_path=str(source))
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name="interpretation-scan-concurrent-metadata",
    )

    worker.start()
    assert scan_started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    concurrent = service.execute(UpdateMetadataCommand(index=0, subject="S99"))
    assert concurrent.ok
    release_scan.set()
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert len(results) == 1
    merged = results[0]
    assert merged.ok
    assert merged.state.raw.metadata[0]["subject"] == "S99"
    assert merged.state.interpretation.has_scan_result is True
    assert study.data_manager.loaded_data_list[0].get_subject_name() == "S99"
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )


@pytest.mark.parametrize("command_kind", ["preview", "validate"])
def test_interpretation_review_heavy_prepare_cancel_preserves_and_can_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command_kind: str,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"review fixture")
    service = ApplicationService(Study())
    assert service.execute(ScanSourceCommand(source_path=str(source))).ok
    if command_kind == "preview":
        command = PreviewInterpretationCommand(choices={"skip_labels": True})
        target_name = "build_interpretation_candidate"
    else:
        preview = service.execute(
            PreviewInterpretationCommand(choices={"skip_labels": True})
        )
        assert preview.ok
        command = ValidateInterpretationCommand(
            candidate_id=preview.diagnostics["candidate"]["candidate_id"]
        )
        target_name = "validate_interpretation_candidate"
    before = service.get_view_publication()
    processing_started = Event()
    release_processing = Event()
    should_block = Event()
    should_block.set()
    from XBrainLab.backend.application import data_interpretation_service

    original = getattr(data_interpretation_service, target_name)

    def _blocking_review_work(*args, **kwargs):
        if should_block.is_set():
            processing_started.set()
            assert release_processing.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original(*args, **kwargs)

    monkeypatch.setattr(
        data_interpretation_service,
        target_name,
        _blocking_review_work,
    )
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name=f"interpretation-{command_kind}-cancel",
    )

    worker.start()
    assert processing_started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    command_lock_available = service._command_lock.acquire(blocking=False)
    if command_lock_available:
        service._command_lock.release()
    started_at = time.monotonic()
    cancelled = service.cancel_owned_operation(operation.operation_id)
    cancel_elapsed = time.monotonic() - started_at
    release_processing.set()
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert command_lock_available is True
    assert operation.cancellable is True
    assert cancelled is True
    assert cancel_elapsed < 0.1
    assert len(results) == 1
    cancelled_result = results[0]
    assert cancelled_result.failed
    assert cancelled_result.error_type is ErrorType.CANCELLED
    assert cancelled_result.changed_state == ChangedState()
    assert cancelled_result.state == before.state
    assert cancelled_result.diagnostics["state_preserved"] is True
    assert service._last_error is None
    assert service.get_view_publication() == before
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.CANCELLED
    )

    should_block.clear()
    retry = service.begin_owned_operation(command)
    retried = service.execute(command, operation_id=retry.operation_id)

    assert retried.ok
    assert service.get_owned_operation(retry.operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )
    assert retried.state.interpretation.has_candidate is True
    assert retried.state.interpretation.has_validation_decision is (
        command_kind == "validate"
    )


@pytest.mark.parametrize("command_kind", ["preview", "validate"])
def test_interpretation_review_rejects_prepare_staled_by_concurrent_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command_kind: str,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"review fixture")
    service = ApplicationService(Study())
    assert service.execute(ScanSourceCommand(source_path=str(source))).ok
    if command_kind == "preview":
        command = PreviewInterpretationCommand(choices={"skip_labels": True})
        target_name = "build_interpretation_candidate"
    else:
        preview = service.execute(
            PreviewInterpretationCommand(choices={"skip_labels": True})
        )
        assert preview.ok
        command = ValidateInterpretationCommand(
            candidate_id=preview.diagnostics["candidate"]["candidate_id"]
        )
        target_name = "validate_interpretation_candidate"
    processing_started = Event()
    release_processing = Event()
    from XBrainLab.backend.application import data_interpretation_service

    original = getattr(data_interpretation_service, target_name)

    def _blocking_review_work(*args, **kwargs):
        processing_started.set()
        assert release_processing.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original(*args, **kwargs)

    monkeypatch.setattr(
        data_interpretation_service,
        target_name,
        _blocking_review_work,
    )
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name=f"interpretation-{command_kind}-stale",
    )

    worker.start()
    assert processing_started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    command_lock_available = service._command_lock.acquire(blocking=False)
    if command_lock_available:
        service._command_lock.release()
    if not command_lock_available:
        release_processing.set()
        worker.join(timeout=THREAD_WATCHDOG_SECONDS)
        pytest.fail("review preparation retained the shared command lock")
    concurrent = service.execute(NewSessionCommand(confirmed=True))
    assert concurrent.ok
    release_processing.set()
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert len(results) == 1
    stale = results[0]
    assert stale.failed
    assert stale.error_type is ErrorType.PRECONDITION
    assert stale.diagnostics["stale_prepared_interpretation_discovery"] is True
    assert stale.changed_state == ChangedState()
    assert stale.state == concurrent.state
    assert stale.state.interpretation.has_scan_result is False
    assert stale.state.interpretation.has_candidate is False
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.FAILED
    )


def test_interpretation_review_failure_after_concurrent_reset_keeps_current_truth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"review fixture")
    service = ApplicationService(Study())
    processing_started = Event()
    release_processing = Event()
    from XBrainLab.backend.application import data_interpretation_service

    original_scan = data_interpretation_service.scan_source_path

    def _failing_scan(*args, **kwargs):
        processing_started.set()
        assert release_processing.wait(timeout=THREAD_WATCHDOG_SECONDS)
        original_scan(*args, **kwargs)
        raise RuntimeError("detached review failed")

    monkeypatch.setattr(
        data_interpretation_service,
        "scan_source_path",
        _failing_scan,
    )
    command = ReviewInterpretationCommand(
        source_path=str(source),
        choices={"skip_labels": True},
    )
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name="interpretation-review-failure-after-reset",
    )

    worker.start()
    assert processing_started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    concurrent = service.execute(NewSessionCommand(confirmed=True))
    assert concurrent.ok
    concurrent_publication = service.get_view_publication()
    release_processing.set()
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert len(results) == 1
    failed = results[0]
    assert failed.failed
    assert failed.error_type is ErrorType.INTERNAL
    assert failed.state == concurrent.state
    assert failed.changed_state == ChangedState()
    assert failed.diagnostics["detached_prepare_failed_after_concurrent_change"]
    assert failed.diagnostics["state_preserved"] is True
    assert service.get_view_publication() == concurrent_publication
    assert service._last_error is None
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.FAILED
    )


def test_validate_cancel_after_commit_admission_is_rejected_and_success_publishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"review fixture")
    service = ApplicationService(Study())
    assert service.execute(ScanSourceCommand(source_path=str(source))).ok
    preview = service.execute(
        PreviewInterpretationCommand(choices={"skip_labels": True})
    )
    assert preview.ok
    command = ValidateInterpretationCommand(
        candidate_id=preview.diagnostics["candidate"]["candidate_id"]
    )
    interpretation = service.interpretation
    original_publish = interpretation.state.publish_staged_session_state
    commit_started = Event()
    release_commit = Event()

    def _blocking_publish(checkpoint) -> None:
        commit_started.set()
        assert release_commit.wait(timeout=THREAD_WATCHDOG_SECONDS)
        original_publish(checkpoint)

    monkeypatch.setattr(
        interpretation.state,
        "publish_staged_session_state",
        _blocking_publish,
    )
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name="interpretation-validate-commit-admitted",
    )

    worker.start()
    assert commit_started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    assert service.cancel_owned_operation(operation.operation_id) is False
    release_commit.set()
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert len(results) == 1
    committed = results[0]
    assert committed.ok
    assert committed.state.interpretation.has_validation_decision is True
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )


@pytest.mark.parametrize(
    "truncate_after",
    ["_resolve_apply_resource_preflight", "prepare_replacement_import"],
)
def test_apply_preserves_review_diagnostics_for_a_truncated_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, truncate_after: str
) -> None:
    eeg = tmp_path / "subject01_run1.fif"
    eeg.write_bytes(b"reviewed EEG")
    service = ApplicationService(Study())
    _use_test_raw_factory(service)
    candidate_id = _review_replacement(service, eeg)
    owner = (
        service.dataset
        if truncate_after == "prepare_replacement_import"
        else service.interpretation
    )
    prepare = getattr(owner, truncate_after)

    def prepare_then_truncate(*args, **kwargs):
        prepared = prepare(*args, **kwargs)
        eeg.write_bytes(b"short")
        return prepared

    monkeypatch.setattr(owner, truncate_after, prepare_then_truncate)
    rejected = service.execute(
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    )
    assert rejected.failed
    assert rejected.diagnostics["reason"] == "reviewed_content_size_changed"
    assert rejected.diagnostics["next_action"] == "preview_and_review_again"
    assert not rejected.state.interpretation.has_applied_interpretation


def test_missing_parent_during_apply_preserves_review_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "reviewed"
    folder.mkdir()
    eeg = folder / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg, channel_names=("C3",))
    service = ApplicationService(Study())
    command = ApplyInterpretationCommand(
        candidate_id=_review_replacement(service, eeg), confirmed=True
    )
    admit = service.interpretation._admitted_reviewed_label_resources

    def move_after_admission(*args):
        result = admit(*args)
        folder.rename(tmp_path / "moved")
        return result

    monkeypatch.setattr(
        service.interpretation,
        "_admitted_reviewed_label_resources",
        move_after_admission,
    )
    result = service.execute(command)
    assert result.failed and result.recoverable
    assert result.diagnostics["next_action"] == "preview_and_review_again"
    assert not result.state.interpretation.has_applied_interpretation


def test_apply_cannot_commit_without_final_content_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eeg = tmp_path / "subject01_run1.fif"
    eeg.write_bytes(b"reviewed EEG")
    service = ApplicationService(Study())
    _use_test_raw_factory(service)
    command = ApplyInterpretationCommand(
        candidate_id=_review_replacement(service, eeg), confirmed=True
    )
    with monkeypatch.context() as patcher:
        patcher.setattr(
            service.interpretation, "verify_prepared_apply_content", lambda data: data
        )
        rejected = service.execute(command)
    assert rejected.failed
    assert rejected.error_type is ErrorType.PRECONDITION
    assert not rejected.state.interpretation.has_applied_interpretation
    assert service.execute(command).ok


def _set_reproducible_mtime(path: Path) -> None:
    # WSL mounts of Windows drives may round utime to whole seconds.
    timestamp = int(path.stat().st_mtime)
    os.utime(path, (timestamp, timestamp))


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "nt", reason="Win32 directory sharing contract")
@pytest.mark.parametrize(
    ("entry", "source"),
    [
        ("prepare_replacement_import", "fif"),
        ("_read_recording", "fif"),
        ("_read_recording", "brainvision_marker"),
    ],
)
def test_apply_keeps_source_parent_in_place_only_while_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, source: str
) -> None:
    folder = tmp_path / "active"
    folder.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    if source == "brainvision_marker":
        eeg, _, marker = _write_brainvision_fixture(tmp_path)
        header = eeg.read_text(encoding="utf-8")
        eeg.write_text(
            header.replace(marker.name, f"active/{marker.name}"), encoding="utf-8"
        )
        marker = marker.rename(folder / marker.name)
        contents = marker.read_bytes() + b"Mk1=Comment,0.0,101,1,0\n"
        marker.write_bytes(contents)
        (other / marker.name).write_bytes(contents.replace(b"0.0,", b"7.0,"))
    else:
        eeg = folder / "subject01_run1_raw.fif"
        _write_reviewed_epoch_fixture(eeg, channel_names=("C3",))
        _write_reviewed_epoch_fixture(other / eeg.name, channel_names=("C4",))
    held = tmp_path / "held"
    study = Study()
    service = ApplicationService(study)
    command = ApplyInterpretationCommand(
        candidate_id=_review_replacement(service, eeg), confirmed=True
    )
    read = getattr(service.dataset, entry)

    def attempt_swap(path):
        (folder / "unrelated.txt").touch()
        try:
            folder.rename(held)
        except PermissionError:
            return read(path)
        other.rename(folder)
        try:
            return read(path)
        finally:
            folder.rename(other)
            held.rename(folder)

    monkeypatch.setattr(service.dataset, entry, attempt_swap)
    result = service.execute(command)
    assert result.ok
    assert (folder / "unrelated.txt").exists()
    recording = study.data_manager.loaded_data_list[0].get_mne()
    if source == "brainvision_marker":
        assert recording.annotations is not None
        assert list(recording.annotations.description) == ["Comment/0.0"]
    else:
        assert recording.ch_names == ["C3"]
    folder.rename(held)
    held.rename(folder)


def test_apply_rejects_fif_restored_after_loading_different_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eeg = tmp_path / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg, channel_names=("C4",))
    unreviewed = eeg.read_bytes()
    _write_reviewed_epoch_fixture(eeg, channel_names=("C3",))
    reviewed = eeg.read_bytes()
    assert len(unreviewed) == len(reviewed)
    _set_reproducible_mtime(eeg)
    previous = _minimal_raw(tmp_path / "previous.fif")
    study = Study()
    study.set_loaded_data_list([previous], force_update=True)
    service = ApplicationService(study)
    command = ApplyInterpretationCommand(
        candidate_id=_review_replacement(service, eeg), confirmed=True
    )
    read = service.dataset._read_recording
    loaded_channels = []

    def read_then_restore(path):
        original = eeg.stat()
        eeg.write_bytes(unreviewed)
        try:
            raw = read(path)
            loaded_channels.extend(raw.get_mne().ch_names)
            return raw
        finally:
            eeg.write_bytes(reviewed)
            os.utime(eeg, ns=(original.st_atime_ns, original.st_mtime_ns))

    with monkeypatch.context() as patcher:
        patcher.setattr(service.dataset, "_read_recording", read_then_restore)
        rejected = service.execute(command)

    assert loaded_channels == ["C4"]
    assert eeg.read_bytes() == reviewed
    assert rejected.failed
    assert rejected.diagnostics["code"] == "interpretation_apply_resource_changed"
    assert study.data_manager.loaded_data_list == [previous]
    assert service.execute(command).ok
    assert study.data_manager.loaded_data_list[0].get_mne().ch_names == ["C3"]


@pytest.mark.parametrize("change", ["replace", "rewrite", "remove"])
def test_apply_rejects_source_changed_after_its_final_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from XBrainLab.backend.load_data import content_identity

    eeg = tmp_path / "subject01_run1.fif"
    reviewed = b"reviewed EEG a"
    eeg.write_bytes(reviewed)
    _set_reproducible_mtime(eeg)
    previous = _minimal_raw(tmp_path / "previous.fif")
    study = Study()
    study.set_loaded_data_list([previous], force_update=True)
    service = ApplicationService(study)
    _use_test_raw_factory(service)
    command = ApplyInterpretationCommand(
        candidate_id=_review_replacement(service, eeg), confirmed=True
    )
    original_hash = content_identity._stable_stream_sha256
    hashed = []

    def hash_then_change(path):
        result = original_hash(path)
        if path == eeg:
            hashed.append(path)
            if change == "remove":
                eeg.unlink()
            else:
                original = eeg.stat()
                replacement = eeg if change == "rewrite" else eeg.with_suffix(".tmp")
                replacement.write_bytes(b"reviewed EEG b")
                os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
                if change == "replace":
                    replacement.replace(eeg)
                else:
                    assert eeg.stat().st_ino == original.st_ino
                assert eeg.stat().st_size == original.st_size
                assert eeg.stat().st_mtime_ns == original.st_mtime_ns
        return result

    with monkeypatch.context() as patcher:
        patcher.setattr(content_identity, "_stable_stream_sha256", hash_then_change)
        rejected = service.execute(command)

    assert hashed == [eeg]
    assert rejected.failed
    assert rejected.error_type is ErrorType.PRECONDITION
    assert rejected.diagnostics["state_preserved"] is True
    assert not rejected.state.interpretation.has_applied_interpretation
    assert study.data_manager.loaded_data_list == [previous]

    eeg.write_bytes(reviewed)
    assert service.execute(command).ok
    assert study.data_manager.loaded_data_list[0].get_filepath() == str(eeg)


def test_apply_interpretation_rehashes_content_before_short_commit_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from XBrainLab.backend.application.data_interpretation_apply_preparation import (
        SourceFileBoundary,
        capture_source_file_boundaries,
    )

    source_dir = tmp_path / "reviewed"
    source_dir.mkdir()
    eeg_path = source_dir / "subject01_run1.fif"
    reviewed_bytes = b"reviewed EEG identity a"
    rewritten_bytes = b"reviewed EEG identity b"
    assert len(reviewed_bytes) == len(rewritten_bytes)
    eeg_path.write_bytes(reviewed_bytes)
    _set_reproducible_mtime(eeg_path)
    old_path = tmp_path / "previous.fif"
    old_path.write_bytes(b"previous EEG identity")
    old_raw = _minimal_raw(old_path)
    study = Study()
    study.set_loaded_data_list([old_raw], force_update=True)
    service = ApplicationService(study)
    _use_test_raw_factory(service)

    candidate_id = _review_replacement(service, eeg_path)
    candidate = service.interpretation.state.resolve_candidate(candidate_id)
    initial_stat = eeg_path.stat()
    # Replay one stale file identity so only the final digest can catch the edit.
    with ExitStack() as parents:
        (untrusted_stat_boundary,), _ = capture_source_file_boundaries(
            candidate.content_identity, parents
        )
    monkeypatch.setattr(
        SourceFileBoundary,
        "capture",
        classmethod(lambda _cls, _path, **_kwargs: untrusted_stat_boundary),
    )

    interpretation = service.interpretation
    verify = interpretation.verify_prepared_apply_content
    preparation_ready = Event()
    release_preparation = Event()

    def _block_before_hash(prepared):
        preparation_ready.set()
        assert release_preparation.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return verify(prepared)

    monkeypatch.setattr(
        interpretation, "verify_prepared_apply_content", _block_before_hash
    )
    command = ApplyInterpretationCommand(
        candidate_id=candidate_id,
        confirmed=True,
    )
    operation = service.begin_owned_operation(command)
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name="apply-interpretation-content-rehash",
    )

    worker.start()
    assert preparation_ready.wait(timeout=THREAD_WATCHDOG_SECONDS)
    eeg_path.write_bytes(rewritten_bytes)
    os.utime(
        eeg_path,
        ns=(initial_stat.st_atime_ns, initial_stat.st_mtime_ns),
    )
    assert eeg_path.stat().st_size == initial_stat.st_size
    assert eeg_path.stat().st_mtime_ns == initial_stat.st_mtime_ns
    release_preparation.set()
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert len(results) == 1
    rejected = results[0]
    assert rejected.failed
    assert rejected.error_type is ErrorType.PRECONDITION
    assert rejected.diagnostics["reason"] == "reviewed_content_or_contract_changed"
    assert study.data_manager.loaded_data_list == [old_raw]
    assert rejected.state.interpretation.has_applied_interpretation is False

    monkeypatch.setattr(interpretation, "verify_prepared_apply_content", verify)
    eeg_path.write_bytes(reviewed_bytes)
    retry = service.execute(
        command,
        operation_id=service.begin_owned_operation(command).operation_id,
    )

    assert retry.ok
    assert retry.state.interpretation.has_applied_interpretation is True
    assert study.data_manager.loaded_data_list[0].get_filepath() == str(eeg_path)


@pytest.mark.platform_contract
@pytest.mark.parametrize("during", ["verification", "hash"])
def test_apply_never_verifies_a_different_fif_than_it_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    from XBrainLab.backend.load_data import content_identity

    root = tmp_path.resolve()
    active, other, reviewed = root / "active", root / "other", root / "reviewed"
    active.mkdir()
    other.mkdir()
    eeg = active / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg, channel_names=("C3",))
    _write_reviewed_epoch_fixture(other / eeg.name, channel_names=("C4",))
    assert eeg.stat().st_size == (other / eeg.name).stat().st_size
    study = Study()
    previous = _minimal_raw(root / "previous.fif")
    study.set_loaded_data_list([previous], force_update=True)
    service = ApplicationService(study)
    command = ApplyInterpretationCommand(
        candidate_id=_review_replacement(service, eeg), confirmed=True
    )
    admit = service.interpretation._admitted_reviewed_label_resources

    def swap_before_load(*args):
        resources = admit(*args)
        active.rename(reviewed)
        other.rename(active)
        return resources

    owner: object
    if during == "hash":
        owner, name = content_identity, "_stable_stream_sha256"
    else:
        owner, name = service.interpretation, "verify_prepared_apply_content"
    verify = getattr(owner, name)
    attempts: list[str] = []

    def verify_original(value):
        attempts.append(during)
        try:
            active.rename(other)
        except PermissionError:
            return verify(value)
        reviewed.rename(active)
        try:
            return verify(value)
        finally:
            active.rename(reviewed)
            other.rename(active)

    monkeypatch.setattr(
        service.interpretation, "_admitted_reviewed_label_resources", swap_before_load
    )
    monkeypatch.setattr(owner, name, verify_original)
    rejected = service.execute(command)
    assert attempts == [during]
    assert rejected.failed and rejected.error_type is ErrorType.PRECONDITION
    assert study.data_manager.loaded_data_list == [previous]
    assert not rejected.state.interpretation.has_applied_interpretation
    active.rename(other)
    reviewed.rename(active)


@contextmanager
def _redirect_during_read(link: Path, target: Path):
    # Windows pins the entry. POSIX permits the change but must reject publication.
    parked = link.with_name("parked")
    if os.name == "nt":
        with pytest.raises(PermissionError):
            link.rename(parked)
        yield
        return
    link.rename(parked)
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
        yield
    finally:
        link.unlink(missing_ok=True)
        parked.rename(link)


@pytest.mark.platform_contract
@pytest.mark.parametrize(
    "alias", ["directory", "chain", "marker", "case", "stable", "revisit"]
)
def test_brainvision_apply_uses_only_reviewed_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alias: str
) -> None:
    root = tmp_path.resolve()
    header, _, marker = _write_brainvision_fixture(root)
    active = root / "active"
    reviewed = root / ("Active" if alias == "case" else "reviewed")
    other = root / "other"
    reviewed.mkdir()
    other.mkdir()
    header.write_text(
        header.read_text(encoding="utf-8").replace(
            marker.name, f"active/{marker.name}"
        ),
        encoding="utf-8",
    )
    marker = marker.rename(reviewed / marker.name)
    contents = marker.read_bytes() + b"Mk1=Comment,0.0,101,1,0\n"
    marker.write_bytes(contents)
    (other / marker.name).write_bytes(contents.replace(b"0.0,", b"7.0,"))
    if alias == "case" and active.exists():
        pytest.skip("Case-insensitive filesystem")
    if os.name == "nt" and alias != "case":
        probe = root / "link_probe"
        try:
            probe.symlink_to(marker)
        except OSError as exc:
            if exc.winerror == 1314:
                pytest.skip("Windows symlink privilege unavailable")
            raise
        probe.unlink()
    link, target = active, other
    if alias == "marker":
        active.mkdir()
        link, target = active / marker.name, other / marker.name
        link.symlink_to(marker)
    elif alias in {"chain", "stable"}:
        link = root / "current"
        link.symlink_to(reviewed, target_is_directory=True)
        active.symlink_to(link.name, target_is_directory=True)
    elif alias != "case":
        active.symlink_to(reviewed, target_is_directory=True)
        if alias == "revisit":
            marker.rename(reviewed / "markers.vmrk")
            marker.symlink_to(Path("..") / "active" / "markers.vmrk")

    study = Study()
    service = ApplicationService(study)
    command = ApplyInterpretationCommand(
        candidate_id=_review_replacement(service, header), confirmed=True
    )
    read = service.dataset._read_recording

    def load(path):
        if alias in {"stable", "revisit"}:
            return read(path)
        if alias == "case":
            other.rename(active)
            try:
                return read(path)
            finally:
                active.rename(other)
        with _redirect_during_read(link, target):
            return read(path)

    monkeypatch.setattr(service.dataset, "_read_recording", load)
    result = service.execute(command)
    if alias in {"stable", "revisit"} or (os.name == "nt" and alias != "case"):
        assert result.ok
        recording = study.data_manager.loaded_data_list[0].get_mne()
        assert recording.annotations is not None
        assert list(recording.annotations.description) == ["Comment/0.0"]
    else:
        assert result.failed
        assert result.diagnostics["code"] == (
            "interpretation_apply_resource_unavailable"
            if alias == "case"
            else "interpretation_apply_resource_changed"
        )
        assert not result.state.interpretation.has_applied_interpretation
        assert not study.data_manager.loaded_data_list


@pytest.mark.platform_contract
@pytest.mark.parametrize(
    "mode", ["stable", "swap", "fallback", "junction", "leading_space", "datfile_first"]
)
def test_eeglab_apply_uses_reviewed_external_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    import numpy as np
    from scipy.io import savemat

    header = tmp_path / "subject.set"
    reviewed = tmp_path / "reviewed"
    reviewed.mkdir()
    active = tmp_path / "active"
    samples = np.ones(200, dtype="<f4")
    samples.tofile(reviewed / "signal.fdt")
    (samples * 7).tofile(header.with_suffix(".fdt"))
    reference = "active/signal.fdt"
    if mode == "leading_space":
        reference = " reviewed/signal.fdt"
    elif mode == "datfile_first":
        reference = "reviewed/signal.fdt"
    elif mode == "junction":
        if os.name != "nt":
            pytest.skip("Windows directory junction")
        import importlib

        importlib.import_module("_winapi").CreateJunction(str(reviewed), str(active))
    elif mode == "fallback":
        reference = "Reviewed/signal.fdt"
        if (tmp_path / "Reviewed").exists():
            pytest.skip("Requires a case-sensitive filesystem")
    else:
        try:
            active.symlink_to(reviewed, target_is_directory=True)
        except OSError as exc:
            if os.name == "nt" and exc.winerror == 1314:
                pytest.skip("Windows symlink privilege unavailable")
            raise
    savemat(
        header,
        {
            "EEG": {
                "nbchan": 1,
                "pnts": 100,
                "trials": 2,
                **({"datfile": "subject.fdt"} if mode == "datfile_first" else {}),
                "data": reference,
                "srate": 100,
                "xmin": 0.0,
                "xmax": 0.99,
                "chanlocs": [],
                "epoch": [{"eventtype": "A"}, {"eventtype": "B"}],
                "event": [{"type": "A", "latency": 1}, {"type": "B", "latency": 101}],
            }
        },
    )
    if mode == "datfile_first":
        from XBrainLab.backend.load_data.eeglab_set_preflight import (
            eeglab_external_data_dependency,
        )

        assert eeglab_external_data_dependency(header) == str(
            (reviewed / "signal.fdt").resolve()
        )

    study = Study()
    service = ApplicationService(study)
    command = ApplyInterpretationCommand(
        candidate_id=_review_replacement(service, header), confirmed=True
    )
    if mode in {"swap", "junction"}:
        other = tmp_path / "other"
        other.mkdir()
        (samples * 7).tofile(other / "signal.fdt")
        read = service.dataset._read_recording

        def load(path):
            with _redirect_during_read(active, other):
                return read(path)

        monkeypatch.setattr(service.dataset, "_read_recording", load)
    result = service.execute(command)
    if result.ok:
        epochs = study.data_manager.loaded_data_list[0].get_mne()
        np.testing.assert_allclose(epochs.get_data(), 1e-6)
    if mode in {"stable", "datfile_first"} or (
        os.name == "nt" and mode in {"swap", "junction"}
    ):
        assert result.ok, result.diagnostics
    else:
        assert result.failed
        assert result.diagnostics["code"] == (
            "interpretation_apply_resource_unavailable"
            if mode in {"fallback", "leading_space"}
            else "interpretation_apply_resource_changed"
        )
        assert not study.data_manager.loaded_data_list
