"""Concurrent commands, cancellation and publication while an import is in flight."""

from __future__ import annotations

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
    _paused_import,
    _service_with_previous_recording,
)
from tests.unit.backend.application.prepared_command_checks import (
    assert_cancelled,
    assert_unlocked,
    cancel_promptly,
    paused_at,
    retry_after_cancel,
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
def discovery(request, tmp_path):
    return _discovery(tmp_path, request.param)


def _discovery(tmp_path, command_kind):
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"review fixture")
    service = ApplicationService()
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


def _review_recordings(tmp_path, count=2, *, previous=True):
    source = tmp_path / "reviewed"
    source.mkdir()
    paths = [source / f"subject01_run{i + 1}_raw.fif" for i in range(count)]
    for path in paths:
        _write_reviewed_epoch_fixture(path)
    service = (
        _service_with_previous_recording(tmp_path)[0]
        if previous
        else ApplicationService()
    )
    candidate = _review_replacement(service, *paths)
    command = ApplyInterpretationCommand(candidate_id=candidate, confirmed=True)
    return service, command, paths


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
) -> None:
    service, command, recording_paths = _review_recordings(tmp_path)
    study = service.study
    old_raw = study.data_manager.loaded_data_list[0]
    candidate_id = command.candidate_id
    publications: list[ApplicationViewPublication] = []
    service.subscribe(
        APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        publications.append,
    )

    before_apply = service.get_view_publication()
    assert before_apply.state.last_error is None
    with _pause_second_recording(service, command) as (operation, results):
        progress = service.get_owned_operation(operation.operation_id)
        cancel_promptly(service, operation)
    assert operation.cancellable is True
    assert progress.stage == "Loading EEG recording 2 of 2"
    assert progress.completed == 1
    assert progress.total is None
    assert progress.indeterminate is True

    def assert_preserved(operation, results):
        cancelled_result = assert_cancelled(service, operation, results, before_apply)
        assert cancelled_result.recoverable is True
        assert cancelled_result.diagnostics["operation_cancelled"] is True
        assert cancelled_result.diagnostics["control_flow_outcome"] is True
        assert study.data_manager.loaded_data_list == [old_raw]
        assert study.data_manager.preprocessed_data_list == [old_raw]
        review = cancelled_result.state.interpretation
        assert review.has_applied_interpretation is False
        assert review.latest_candidate_id == candidate_id
        assert review.validation_decision is not None
        assert all(
            not publication.state.interpretation.has_applied_interpretation
            for publication in publications
        )

    assert_preserved(operation, results)

    # Pause at the actual final content check, after annotation and before commit.
    with paused_at(
        service, command, service.interpretation, "verify_prepared_apply_content"
    ) as (commit_operation, commit_results):
        assert study.data_manager.loaded_data_list == [old_raw]
        assert service.cancel_owned_operation(commit_operation.operation_id) is True
    assert_preserved(commit_operation, commit_results)

    retried = retry_after_cancel(service, command)
    assert retried.state.interpretation.has_applied_interpretation is True
    assert [raw.get_filepath() for raw in study.data_manager.loaded_data_list] == [
        str(path) for path in recording_paths
    ]


def test_import_owns_only_its_study_and_releases_after_commit(
    tmp_path: Path, monkeypatch
) -> None:
    service, command, _ = _review_recordings(tmp_path)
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


@pytest.mark.parametrize(
    "owner, method",
    [
        (data_interpretation_resources, "check_import_resource_preflight"),
        (label_resource_admission, "admit_reviewed_labels"),
    ],
    ids=["resource_preflight", "label_admission"],
)
def test_apply_resource_admission_runs_without_holding_command_lock(
    tmp_path, monkeypatch, owner, method
):
    service, command, _ = _review_recordings(tmp_path, 1, previous=False)
    if owner is data_interpretation_resources:
        monkeypatch.setattr(owner, "available_ram_bytes", lambda: 0)
    with paused_at(service, command, owner, method) as (_, results):
        assert_unlocked(service)
    assert results[0].ok


def test_apply_commit_rejects_same_value_interpretation_revision_change(
    tmp_path, monkeypatch
):
    service, command, _ = _review_recordings(tmp_path, 1)
    study = service.study
    (old_raw,) = study.loaded_data_list
    candidate_id = command.candidate_id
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

    result = service.execute(command)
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
    service, command, _ = _review_recordings(tmp_path)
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

    error = ErrorType.CANCELLED if failure_mode == "cancel" else ErrorType.RUNTIME
    _assert_external_change(service, operation, results, concurrent_publication, error)
    assert study.loaded_data_list[0].get_subject_name() == "S99"


def _assert_external_change(service, operation, results, publication, error):
    (failed,) = results
    assert failed.failed
    assert failed.error_type is error
    assert failed.state == publication.state
    assert failed.changed_state == ChangedState()
    assert failed.diagnostics["detached_prepare_failed_after_concurrent_change"]
    assert failed.diagnostics["state_preserved"] is True
    assert service.get_view_publication() == publication
    assert service.get_state().last_error is None
    phase = (
        OwnedWorkPhase.CANCELLED
        if error is ErrorType.CANCELLED
        else OwnedWorkPhase.FAILED
    )
    assert service.get_owned_operation(operation.operation_id).phase is phase
    return failed


def test_import_discovery_heavy_prepare_cancel_preserves_and_can_retry(
    discovery,
):
    service, command, target = discovery
    before = service.get_view_publication()
    with paused_at(service, command, data_interpretation_review, target) as (
        operation,
        results,
    ):
        cancel_promptly(service, operation)
    assert_cancelled(service, operation, results, before)
    assert service.get_state().interpretation == before.state.interpretation
    retried = retry_after_cancel(service, command)
    assert retried.state.interpretation.has_scan_result is True
    if not isinstance(command, ScanSourceCommand):
        assert retried.state.interpretation.has_candidate is True
        assert retried.state.interpretation.has_validation_decision is not isinstance(
            command, PreviewInterpretationCommand
        )


def test_import_review_rejects_reset_until_preparation_has_finished(
    discovery,
):
    service, command, target = discovery
    reset = NewSessionCommand(confirmed=True)
    with paused_at(service, command, data_interpretation_review, target) as (
        _,
        results,
    ):
        conflict = service.execute(reset)
        assert conflict.error_type is ErrorType.PRECONDITION
        assert conflict.diagnostics["application_busy"]
    assert results[0].ok
    assert service.execute(reset).ok


def test_catalog_only_scan_permits_metadata_edit_without_publishing_import_review(
    tmp_path,
):
    active_path = tmp_path / "active.fif"
    active_path.write_bytes(b"active fixture")
    raw = _minimal_raw(active_path)
    study = Study()
    study.set_loaded_data_list([raw], force_update=True)
    service = ApplicationService(study)
    source = tmp_path / "source"
    source.mkdir()
    (source / "subject01_run1.fif").write_bytes(b"scan fixture")
    command = ScanSourceCommand(source_path=str(source), catalog_only=True)
    with paused_at(
        service, command, data_interpretation_review, "discover_source_preflight_scope"
    ) as (operation, results):
        concurrent = service.execute(UpdateMetadataCommand(index=0, subject="S99"))
        assert concurrent.ok

    merged = results[0]
    assert merged.ok
    assert merged.state.raw.metadata[0]["subject"] == "S99"
    assert merged.state.interpretation.has_scan_result is False
    assert study.loaded_data_list[0].get_subject_name() == "S99"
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
    service = ApplicationService()
    original_scan = data_interpretation_review.scan_source_path

    def _failing_scan(*args, **kwargs):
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
    with paused_at(
        service, command, data_interpretation_review, "scan_source_path"
    ) as (operation, results):
        service.interpretation.clear()
        service.study.set_loaded_data_list([_minimal_raw(tmp_path / "external.fif")])
        service.get_state()
        concurrent_publication = service.get_view_publication()

    error = ErrorType.CANCELLED if cancelled else ErrorType.INTERNAL
    failed = _assert_external_change(
        service, operation, results, concurrent_publication, error
    )
    assert (
        failed.to_public_dict()["diagnostics"]["publication_revision"]
        == concurrent_publication.revision
    )


def test_validate_cancel_after_commit_admission_is_rejected_and_success_publishes(
    tmp_path,
):
    service, command, _ = _discovery(tmp_path, "validate")
    with paused_at(
        service, command, service.interpretation.state, "publish_staged_session_state"
    ) as (operation, results):
        assert service.cancel_owned_operation(operation.operation_id) is False

    committed = results[0]
    assert committed.ok
    assert committed.state.interpretation.has_validation_decision is True
    assert service.get_owned_operation(operation.operation_id).phase is (
        OwnedWorkPhase.COMPLETED
    )
