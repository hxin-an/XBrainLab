"""Concurrent commands, cancellation and publication while an import is in flight."""

from __future__ import annotations

import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
    _review_replacement,
)
from tests.unit.backend.application.interpretation_test_support import (
    _pause_import_step,
    _paused_import,
    _service_with_previous_recording,
)
from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
    _write_reviewed_epoch_fixture,
)
from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationService,
    ApplicationViewPublication,
    ApplyInterpretationCommand,
    ChangedState,
    ErrorType,
    NewSessionCommand,
    PreviewInterpretationCommand,
    QueryStateCommand,
    ReviewInterpretationCommand,
    ScanSourceCommand,
    UpdateMetadataCommand,
    ValidateInterpretationCommand,
    data_interpretation_resources,
    data_interpretation_review,
    label_resource_admission,
)
from XBrainLab.backend.application.errors import ApplicationError, PreconditionError
from XBrainLab.backend.application.owned_work import (
    OwnedWorkPhase,
)
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.study import Study


@pytest.fixture(params=["scan", "review", "preview", "validate"])
def discovery(request: pytest.FixtureRequest, tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"review fixture")
    service = ApplicationService(Study())
    command_kind = request.param
    if command_kind in {"scan", "review"}:
        (source / "subject01_run2.fif").write_bytes(b"second recording")
        command = (
            ScanSourceCommand(source_path=str(source))
            if command_kind == "scan"
            else ReviewInterpretationCommand(
                source_path=str(source), choices={"skip_labels": True}
            )
        )
        return service, command, "scan_source_path"
    assert service.execute(ScanSourceCommand(source_path=str(source))).ok
    preview_command = PreviewInterpretationCommand(choices={"skip_labels": True})
    if command_kind == "preview":
        return service, preview_command, "build_interpretation_candidate"
    preview = service.execute(preview_command)
    assert preview.ok
    command = ValidateInterpretationCommand(
        candidate_id=preview.diagnostics["candidate"]["candidate_id"]
    )
    target_name = "validate_interpretation_candidate"
    return service, command, target_name


def _review_two_recordings(
    tmp_path: Path,
) -> tuple[ApplicationService, ApplyInterpretationCommand, list[Path]]:
    source_dir = tmp_path / "reviewed"
    source_dir.mkdir()
    recording_paths = [
        source_dir / "subject01_run1_raw.fif",
        source_dir / "subject01_run2_raw.fif",
    ]
    for path in recording_paths:
        _write_reviewed_epoch_fixture(path)

    service, _previous = _service_with_previous_recording(tmp_path)
    candidate_id = _review_replacement(service, *recording_paths)
    return (
        service,
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True),
        recording_paths,
    )


@contextmanager
def _pause_second_recording(
    service: ApplicationService,
    command: ApplyInterpretationCommand,
    *,
    fail_load: bool = False,
):
    """Keep the real apply in flight, releasing its worker even on assertion failure."""
    started = Event()
    release = Event()
    load_count = 0
    read = service.dataset._read_recording

    def read_recording(path: str) -> Raw:
        nonlocal load_count
        load_count += 1
        if load_count == 2:
            started.set()
            assert release.wait(timeout=THREAD_WATCHDOG_SECONDS)
            if fail_load:
                raise RuntimeError("detached loader failed")
        return read(path)

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(service.dataset, "_read_recording", read_recording)
        with _paused_import(service, command, started, release) as paused:
            yield paused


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
    assert operation.cancellable is True
    assert cancelled is True
    assert cancel_elapsed < 0.1
    assert progress_during_second_load.stage == "Loading EEG recording 2 of 2"
    assert progress_during_second_load.completed == 1
    assert progress_during_second_load.total is None
    assert progress_during_second_load.indeterminate is True

    def assert_preserved(operation, results):
        [cancelled_result] = results
        assert cancelled_result.failed
        assert cancelled_result.error_type is ErrorType.CANCELLED
        assert cancelled_result.recoverable is True
        assert cancelled_result.diagnostics["operation_cancelled"] is True
        assert cancelled_result.diagnostics["state_preserved"] is True
        assert cancelled_result.diagnostics["control_flow_outcome"] is True
        assert cancelled_result.changed_state == ChangedState()
        assert cancelled_result.state == before_apply.state
        assert service._last_error is None
        assert (
            service.get_owned_operation(operation.operation_id).phase
            is OwnedWorkPhase.CANCELLED
        )
        assert study.data_manager.loaded_data_list == [old_raw]
        assert study.data_manager.preprocessed_data_list == [old_raw]
        review = cancelled_result.state.interpretation
        assert review.has_applied_interpretation is False
        assert review.latest_candidate_id == candidate_id
        assert review.validation_decision is not None
        assert service.get_view_publication() == before_apply
        assert all(
            not publication.state.interpretation.has_applied_interpretation
            for publication in publications
        )

    assert_preserved(operation, results)

    # Pause at the actual final content check, after annotation and before commit.
    ready, release = _pause_import_step(
        monkeypatch, "verify_prepared_apply_content", owner=service.interpretation
    )
    with _paused_import(service, command, ready, release) as (
        commit_operation,
        commit_results,
    ):
        assert study.data_manager.loaded_data_list == [old_raw]
        assert service.cancel_owned_operation(commit_operation.operation_id) is True
    assert_preserved(commit_operation, commit_results)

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


def test_import_owns_only_its_study_and_releases_after_commit(
    tmp_path: Path, monkeypatch
) -> None:
    service, command, _ = _review_two_recordings(tmp_path)
    peer = ApplicationService(service.study)
    independent = ApplicationService()
    update = UpdateMetadataCommand(index=0, subject="S99")
    before = service.get_view_publication()
    with _pause_second_recording(service, command) as (_, results):
        for current in (service, peer):
            with pytest.raises(PreconditionError, match="active operation"):
                current.begin_owned_operation(update)
            read = current.begin_owned_operation(QueryStateCommand())
            assert current.execute(
                QueryStateCommand(), operation_id=read.operation_id
            ).ok
            conflict = current.execute(update)
            assert conflict.error_type is ErrorType.PRECONDITION
            assert conflict.diagnostics["application_busy"]
            assert not conflict.changed_state.any_changed()
        unknown: Any = object()
        rejected = service.execute(unknown)
        assert rejected.error_type is ErrorType.UNSUPPORTED_COMMAND
        assert not rejected.changed_state.any_changed()
        assert rejected.state == before.state
        assert independent.execute(NewSessionCommand(confirmed=True)).ok
        assert service.execute(QueryStateCommand()).state == before.state
        assert service.get_view_publication() == before

    assert results[0].ok
    assert len(service.study.loaded_data_list) == 2
    imported = service.get_view_publication()
    assert peer.get_view_publication() == imported
    stale_reset = peer.execute(
        NewSessionCommand(confirmed=True),
        expected_publication_generation=before.generation,
    )
    assert stale_reset.failed and stale_reset.diagnostics["stale_publication"]
    assert peer.execute(QueryStateCommand()).state.raw.count == 2
    assert (
        peer.execute(QueryStateCommand(query="data_summary")).diagnostics["count"] == 2
    )
    reset = peer.dataset.clean_dataset
    reads = []

    def inspect_reset():
        reset()
        reads.append(
            service.execute(
                QueryStateCommand(query="data_lists"),
                expected_publication_generation=imported.generation,
            )
        )
        assert service.get_view_publication() == imported

    monkeypatch.setattr(peer.dataset, "clean_dataset", inspect_reset)
    assert peer.execute(NewSessionCommand(confirmed=True)).ok
    assert reads[0].failed and reads[0].diagnostics["application_busy"]
    assert not service.study.loaded_data_list
    obsolete = service.execute(
        QueryStateCommand(query="data_lists"),
        expected_publication_generation=imported.generation,
    )
    assert obsolete.failed and obsolete.diagnostics["stale_publication"]
    rows = service.execute(QueryStateCommand(query="data_lists"))
    assert rows.ok and rows.diagnostics["raw_count"] == rows.state.raw.count == 0
    assert (
        service.execute(QueryStateCommand(query="data_summary")).diagnostics["count"]
        == 0
    )
    assert not service.execute(
        QueryStateCommand()
    ).state.interpretation.has_applied_interpretation
    assert not service.get_state().interpretation.has_applied_interpretation


@pytest.mark.parametrize("blocked_phase", ["resource_preflight", "label_admission"])
def test_apply_resource_admission_runs_without_holding_command_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blocked_phase: str,
) -> None:
    source_dir = tmp_path / "reviewed"
    source_dir.mkdir()
    eeg_path = source_dir / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg_path)
    service = ApplicationService()
    candidate_id = _review_replacement(service, eeg_path)
    if blocked_phase == "resource_preflight":
        monkeypatch.setattr(
            data_interpretation_resources, "available_ram_bytes", lambda: 0
        )
        admission_started, release_admission = _pause_import_step(
            monkeypatch,
            "check_import_resource_preflight",
            owner=data_interpretation_resources,
        )
    else:
        admission_started, release_admission = _pause_import_step(
            monkeypatch,
            "admit_reviewed_labels",
            owner=label_resource_admission,
        )
    command = ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    with _paused_import(service, command, admission_started, release_admission) as (
        _operation,
        results,
    ):
        assert service._command_lock.acquire(blocking=False) is True
        service._command_lock.release()

    assert results[0].ok


def test_apply_commit_rejects_same_value_interpretation_revision_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_dir = tmp_path / "reviewed"
    source_dir.mkdir()
    eeg_path = source_dir / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg_path)
    service, old_raw = _service_with_previous_recording(tmp_path)
    study = service.study
    candidate_id = _review_replacement(service, eeg_path)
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
    service, command, _ = _review_two_recordings(tmp_path)
    study = service.study
    with _pause_second_recording(
        service, command, fail_load=failure_mode == "load_error"
    ) as (operation, results):
        # An externally changed Study can still invalidate a detached result.
        study.loaded_data_list[0].set_subject_name("S99")
        service.get_state()
        concurrent_publication = service.get_view_publication()
        if failure_mode == "cancel":
            assert service.cancel_owned_operation(operation.operation_id) is True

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


def test_import_discovery_heavy_prepare_cancel_preserves_and_can_retry(
    discovery,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, command, target = discovery
    before = service.get_view_publication()
    scan_started, release_scan = _pause_import_step(monkeypatch, target)
    with _paused_import(service, command, scan_started, release_scan) as (
        operation,
        results,
    ):
        command_lock_available = service._command_lock.acquire(blocking=False)
        if command_lock_available:
            service._command_lock.release()
        started_at = time.monotonic()
        cancelled = service.cancel_owned_operation(operation.operation_id)
        cancel_elapsed = time.monotonic() - started_at

    assert command_lock_available is True
    assert cancelled is True
    assert cancel_elapsed < 0.1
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

    retry = service.begin_owned_operation(command)
    retried = service.execute(command, operation_id=retry.operation_id)

    assert retried.ok
    assert service.get_owned_operation(retry.operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )
    assert retried.state.interpretation.has_scan_result is True
    if not isinstance(command, ScanSourceCommand):
        assert retried.state.interpretation.has_candidate is True
        assert retried.state.interpretation.has_validation_decision is not isinstance(
            command, PreviewInterpretationCommand
        )


def test_import_review_rejects_reset_until_preparation_has_finished(
    discovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, command, target = discovery
    started, release = _pause_import_step(monkeypatch, target)
    reset = NewSessionCommand(confirmed=True)
    with _paused_import(service, command, started, release) as (_, results):
        conflict = service.execute(reset)
        assert conflict.error_type is ErrorType.PRECONDITION
        assert conflict.diagnostics["application_busy"]
    assert results[0].ok
    assert service.execute(reset).ok


def test_catalog_only_scan_permits_metadata_edit_without_publishing_import_review(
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
    scan_started, release_scan = _pause_import_step(
        monkeypatch, "discover_source_preflight_scope"
    )
    command = ScanSourceCommand(source_path=str(source), catalog_only=True)
    with _paused_import(service, command, scan_started, release_scan) as (
        operation,
        results,
    ):
        concurrent = service.execute(UpdateMetadataCommand(index=0, subject="S99"))
        assert concurrent.ok

    merged = results[0]
    assert merged.ok
    assert merged.state.raw.metadata[0]["subject"] == "S99"
    assert merged.state.interpretation.has_scan_result is False
    assert study.data_manager.loaded_data_list[0].get_subject_name() == "S99"
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )


@pytest.mark.parametrize("cancelled", [False, True])
def test_interpretation_review_failure_after_external_change_keeps_current_truth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancelled: bool,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"review fixture")
    service = ApplicationService(Study())
    processing_started = Event()
    release_processing = Event()

    original_scan = data_interpretation_review.scan_source_path

    def _failing_scan(*args, **kwargs):
        processing_started.set()
        assert release_processing.wait(timeout=THREAD_WATCHDOG_SECONDS)
        original_scan(*args, **kwargs)
        if cancelled:
            # Leave exactly eight slots for the public failure and publication fields.
            raise ApplicationError(
                "Cancelled",
                ErrorType.CANCELLED,
                diagnostics={str(i): i for i in range(248)},
            )
        raise RuntimeError("detached review failed")

    monkeypatch.setattr(
        data_interpretation_review,
        "scan_source_path",
        _failing_scan,
    )
    command = ReviewInterpretationCommand(
        source_path=str(source),
        choices={"skip_labels": True},
    )
    with _paused_import(service, command, processing_started, release_processing) as (
        operation,
        results,
    ):
        service.interpretation.clear()
        service.study.set_loaded_data_list([_minimal_raw(tmp_path / "external.fif")])
        service.get_state()
        concurrent_publication = service.get_view_publication()

    failed = results[0]
    assert failed.failed
    assert failed.error_type is (
        ErrorType.CANCELLED if cancelled else ErrorType.INTERNAL
    )
    assert (
        failed.to_public_dict()["diagnostics"]["publication_revision"]
        == concurrent_publication.revision
    )
    assert failed.state == concurrent_publication.state
    assert failed.changed_state == ChangedState()
    assert failed.diagnostics["detached_prepare_failed_after_concurrent_change"]
    assert failed.diagnostics["state_preserved"] is True
    assert service.get_view_publication() == concurrent_publication
    assert service._last_error is None
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.CANCELLED if cancelled else OwnedWorkPhase.FAILED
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
    with _paused_import(service, command, commit_started, release_commit) as (
        operation,
        results,
    ):
        assert service.cancel_owned_operation(operation.operation_id) is False

    committed = results[0]
    assert committed.ok
    assert committed.state.interpretation.has_validation_decision is True
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )
