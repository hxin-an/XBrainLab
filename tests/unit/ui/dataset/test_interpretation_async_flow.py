"""Lifecycle tests for non-blocking Data Interpretation command continuations."""

from __future__ import annotations

import gc
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, call
from weakref import ref

import mne
import numpy as np
import pytest
from PyQt6 import QtCore, QtWidgets, sip
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QDialog, QMainWindow, QPushButton, QWidget

from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    ChangedState,
    CommandResult,
    ErrorType,
    PreviewInterpretationCommand,
    QueryStateCommand,
    ReloadInterpretationRecipeCommand,
    ReviewInterpretationCommand,
    SaveInterpretationRecipeCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.capabilities import (
    CapabilityPolicy,
    build_capability_policy,
)
from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
    OwnedWorkKind,
    owned_work_checkpoint,
)
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    InterpretationStateSnapshot,
    VisualizationStateSnapshot,
)
from XBrainLab.backend.application.view_publication import (
    ApplicationViewPublication,
    InterpretationReviewIdentity,
)
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.load_data import (
    internal_events as data_interpretation_internal_events,
)
from XBrainLab.backend.load_data.metadata import (
    file_metadata_from_dict,
    metadata_for_file,
)
from XBrainLab.backend.load_data.recipe import (
    ImportRecipe,
    choices_from_import_recipe,
    load_import_recipe,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui import application_capabilities, async_command_runner
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.components import modal_presentation
from XBrainLab.ui.dialogs.dataset import (
    data_interpretation_loading_dialog,
    data_interpretation_preview_dialog,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionEvent,
    InteractionCompletionSession,
    InteractionCompletionStatus,
    InteractionOutcome,
    InteractionStatus,
    bind_interaction_completion,
)
from XBrainLab.ui.panels.dataset import (
    data_interpretation_action_coordinator as import_flow,
)
from XBrainLab.ui.panels.dataset.actions import DatasetActionHandler
from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
    DataInterpretationActionCoordinator,
    _InterpretationReviewState,
    _ReviewSource,
)


def _use_runtime(monkeypatch, runtime):
    monkeypatch.setattr(
        application_capabilities, "application_ui_runtime", lambda _widget: runtime
    )


def _command_replies(monkeypatch, *results, publication=None):
    """Keep the real Qt runner and substitute only the backend responses."""
    execute = MagicMock(side_effect=results)
    _use_runtime(
        monkeypatch,
        SimpleNamespace(execute=execute, get_view_publication=lambda: publication),
    )
    return execute


@pytest.fixture
def paused_worker(qtbot, request):
    """Hold the backend until a GUI event runs and the result is still pending."""
    ui_thread = threading.current_thread()
    worker_thread = None
    entered = threading.Event()
    release = threading.Event()
    request.addfinalizer(release.set)

    def hold():
        nonlocal worker_thread
        worker_thread = threading.current_thread()
        entered.set()
        # A synchronous dispatch must fail the thread assertion without deadlocking Qt.
        if worker_thread is not ui_thread and not release.wait(timeout=15):
            raise TimeoutError("GUI never released the paused command")

    def resume_after_heartbeat(completed: Callable[[], bool], *, while_paused=None):
        qtbot.waitUntil(entered.is_set)
        assert worker_thread is not ui_thread, "Backend work ran on the GUI thread"
        heartbeat = threading.Event()
        QTimer.singleShot(0, heartbeat.set)
        qtbot.waitUntil(heartbeat.is_set)
        assert not completed(), "Completion was delivered while the backend was paused"
        if while_paused is not None:
            while_paused()
        release.set()

    return hold, resume_after_heartbeat


def _use_loading_dialog(monkeypatch, dialog_type):
    monkeypatch.setattr(
        data_interpretation_loading_dialog,
        "DataInterpretationLoadingDialog",
        dialog_type,
    )


def _mock_loading_dialog(monkeypatch) -> MagicMock:
    loading = MagicMock(cancelled_by_user=False)
    _use_loading_dialog(monkeypatch, lambda *_args, **_kwargs: loading)
    return loading


def _use_preview_dialog(monkeypatch, dialog_type):
    monkeypatch.setattr(
        data_interpretation_preview_dialog,
        "DataInterpretationPreviewDialog",
        dialog_type,
    )


def _submit_preview_dialog(monkeypatch, result):
    """Stand in for the modal boundary when testing coordinator continuations."""
    dialog = SimpleNamespace(exec=lambda: True, get_result=lambda: result)
    _use_preview_dialog(monkeypatch, lambda *_args, **_kwargs: dialog)
    monkeypatch.setattr(
        import_flow.DataInterpretationActionCoordinator,
        "_close_accepted_review",
        lambda _owner, _dialog, proceed: proceed(),
    )


@pytest.mark.parametrize("table_enabled", [True, False])
def test_interpretation_busy_surface_keeps_visible_cancel_enabled(
    qtbot, table_enabled: bool
) -> None:
    """A cancellable Apply cannot disable its own visible product control."""
    from tests.integration.ui.data_import_wizard_harness import build_dataset_panel

    _host, panel, runtime = build_dataset_panel(qtbot)
    coordinator = panel.action_handler._data_interpretation
    cancel = panel.sidebar.import_cancel_btn
    cancel.setEnabled(True)
    panel.table.setEnabled(table_enabled)
    try:
        coordinator.set_busy(True)
        coordinator.set_busy(True)
        assert coordinator.is_busy
        assert panel.isEnabled()
        assert not panel.sidebar.import_btn.isEnabled()
        assert not panel.table.isEnabled()
        assert cancel.isEnabled()

        coordinator.set_busy(False)
        coordinator.set_busy(False)
        assert not coordinator.is_busy
        assert panel.sidebar.import_btn.isEnabled()
        assert not panel.sidebar.chan_select_btn.isEnabled()
        assert panel.table.isEnabled() is table_enabled
        assert cancel.isEnabled()
    finally:
        coordinator.set_busy(False)
        runtime.close()


def test_catalog_scan_can_be_cancelled_before_worker_starts(
    qtbot, monkeypatch, tmp_path
):
    """The pending catalog is visible and cancellable at the scheduler boundary."""
    _window, handler, status = _visible_apply_handler(qtbot)
    pool = async_command_runner.QThreadPool.globalInstance()
    assert pool is not None
    pending = []
    service = ApplicationService()
    _use_runtime(monkeypatch, service)
    warning = MagicMock()
    error = MagicMock()
    subjects = MagicMock()
    coordinator = handler._data_interpretation
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    monkeypatch.setattr(modal_presentation, "show_error", error)
    monkeypatch.setattr(coordinator, "_present_bids_subject_catalog", subjects)

    def queue(worker):
        pending.append(
            (status.property("operationId"), status.currentMessage(), worker)
        )

    monkeypatch.setattr(
        async_command_runner.QThreadPool,
        "globalInstance",
        lambda: SimpleNamespace(start=queue),
    )
    terminal: list[InteractionCompletionEvent] = []
    messages: list[str] = []
    status.messageChanged.connect(messages.append)
    completion = InteractionCompletionSession(
        request_id="catalog", command_name="scan_source", on_terminal=terminal.append
    )
    try:
        with bind_interaction_completion(completion):
            outcome = coordinator._start_source_classification_async(str(tmp_path))
        assert outcome.status is InteractionStatus.ACCEPTED
        [(operation_id, queued_message, worker)] = pending
        assert operation_id
        assert queued_message == "Checking selected EEG data · Working…"
        assert status.property("stage") == "Queued"
        assert status.property("operationPhase") == "pending"
        [cancel] = handler.panel.findChildren(QPushButton)
        assert cancel.text() == "Cancel Import"
        assert cancel.isVisible() and cancel.isEnabled()
        cancel.click()
        assert service.get_owned_operation(operation_id).cancel_requested
        pool.start(worker)
        qtbot.waitUntil(
            lambda: bool(terminal) and status.property("operationPhase") == "cancelled"
        )
        assert [item.status for item in terminal] == [
            InteractionCompletionStatus.CANCELLED
        ]
        assert "Checking EEG source…" in messages
        assert "Dataset import cancelled" in messages
        assert not cancel.isEnabled()
        assert not service.study.loaded_data_list
        warning.assert_not_called()
        error.assert_not_called()
        subjects.assert_not_called()
    finally:
        service.close()


def test_label_source_change_invalidates_decisions_from_previous_carrier_set():
    choices = DataInterpretationActionCoordinator._choices_after_label_source_change(
        {
            "skip_labels": True,
            "selected_eeg_files": ["/eeg/A01T.gdf"],
            "metadata_overrides": {"A01T.gdf": {"subject": "01"}},
            "excluded_label_carriers": ["/labels/rejected.mat"],
            "label_carrier": "embedded_events",
            "internal_event_selection": {"selected_codes": ["769"]},
            "run_event_mappings": {"A01T.gdf": {"769": "left"}},
            "class_map": {"769": "left"},
            "event_roles": {"769": "class label"},
            "required_label_carriers": ["/labels/old.mat"],
            "label_carrier_choices": {"/labels/old.mat": {"label_field": "classlabel"}},
            "label_carrier_remap": {"/labels/old.mat": "/labels/new.mat"},
        }
    )

    assert choices == {
        "skip_labels": True,
        "selected_eeg_files": ["/eeg/A01T.gdf"],
        "metadata_overrides": {"A01T.gdf": {"subject": "01"}},
        "excluded_label_carriers": ["/labels/rejected.mat"],
    }


def _review_publication(
    *,
    generation: int = 9,
    scan_id: str = "scan-1",
    candidate_id: str = "candidate-2",
    interpretation_id: str | None = None,
    montage_preparation_state: str = "not_applicable",
) -> ApplicationViewPublication:
    state = replace(
        ApplicationStateSnapshot.empty(),
        interpretation=InterpretationStateSnapshot(
            has_scan_result=True,
            has_candidate=True,
            has_preview=True,
            has_validation_decision=True,
            has_applied_interpretation=interpretation_id is not None,
            latest_scan_id=scan_id,
            latest_candidate_id=candidate_id,
            latest_interpretation_id=interpretation_id,
        ),
        visualization=VisualizationStateSnapshot(
            montage_preparation_state=montage_preparation_state,
        ),
    )
    return ApplicationViewPublication(
        generation=generation,
        state=state,
        capabilities=build_capability_policy(state),
    )


@pytest.mark.parametrize("with_identity", [False, True])
def test_review_current_import_preserves_the_published_choices_and_step(
    qtbot, monkeypatch, with_identity
):
    handler = _real_study_dataset_handler(qtbot)
    identity = InterpretationReviewIdentity(9, "scan-1", "candidate-2")
    labels = "/labels/sub-01_events.tsv"
    review = {
        "source_path": "/data/sub-01_task-mi_eeg.edf",
        "source_hint": "file",
        "label_sources": [labels],
        "choices": {} if with_identity else {"label_carrier": labels},
        "scan_result": {"scan_id": identity.scan_id},
        "candidate": {"candidate_id": identity.candidate_id},
        "preview": {"preview_id": "preview-3"},
        "validation_decision": {
            "candidate_id": identity.candidate_id,
            "decision": "safe" if with_identity else "needs_confirmation",
        },
    }
    runtime = SimpleNamespace(
        get_view_publication=MagicMock(return_value=_review_publication()),
        get_interpretation_review=MagicMock(return_value=review),
    )
    _use_runtime(monkeypatch, runtime)
    resume = MagicMock(return_value=InteractionOutcome.completed("Applied."))
    monkeypatch.setattr(
        handler._data_interpretation, "_continue_data_interpretation_import", resume
    )

    outcome = handler.review_current_import(
        initial_step="Match Labels",
        expected_identity=identity if with_identity else None,
    )

    assert outcome.status is InteractionStatus.COMPLETED
    assert runtime.get_view_publication.call_count == 2
    runtime.get_interpretation_review.assert_called_once_with(
        expected_identity=identity
    )
    resume.assert_called_once_with(
        source=_ReviewSource(review["source_path"], "file", (labels,)),
        choices=review["choices"],
        initial_step="Match Labels",
        review_state=_InterpretationReviewState(
            scan=review["scan_result"],
            candidate=review["candidate"],
            preview=review["preview"],
            decision=review["validation_decision"],
            identity=identity,
        ),
    )


@pytest.mark.parametrize(
    "failure", ["unavailable", "before", "during", "payload", "decision"]
)
def test_review_current_import_rejects_superseded_review(qtbot, monkeypatch, failure):
    handler = _real_study_dataset_handler(qtbot)
    identity = InterpretationReviewIdentity(9, "scan-1", "candidate-2")
    current = _review_publication()
    changed = _review_publication(generation=10, candidate_id="candidate-new")
    review = {
        "source_path": "/data/sub-01_task-mi_eeg.edf",
        "scan_result": {"scan_id": identity.scan_id},
        "candidate": {
            "candidate_id": "old" if failure == "payload" else identity.candidate_id
        },
        "preview": {},
        "validation_decision": {
            "candidate_id": "old" if failure == "decision" else identity.candidate_id,
            "decision": "needs_confirmation",
        },
    }
    runtime = SimpleNamespace(
        get_view_publication=MagicMock(
            side_effect=[
                changed if failure == "before" else current,
                changed if failure == "during" else current,
            ]
        ),
        get_interpretation_review=MagicMock(return_value=review),
    )
    _use_runtime(monkeypatch, None if failure == "unavailable" else runtime)
    resume, warning = MagicMock(), MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation, "_continue_data_interpretation_import", resume
    )
    monkeypatch.setattr(modal_presentation, "show_warning", warning)

    outcome = handler.review_current_import(
        expected_identity=None if failure == "decision" else identity
    )

    assert outcome.status is InteractionStatus.BLOCKED
    resume.assert_not_called()
    warning.assert_called_once_with(
        handler.panel, "Import review unavailable", outcome.message
    )
    if failure == "unavailable":
        assert "unavailable" in outcome.message.lower()
    if failure in {"before", "during"}:
        assert "changed" in outcome.message.lower()
    if failure in {"unavailable", "before"}:
        runtime.get_interpretation_review.assert_not_called()
    else:
        runtime.get_interpretation_review.assert_called_once_with(
            expected_identity=identity
        )
    if failure == "during":
        assert runtime.get_view_publication.call_count == 2


def _success_result(command_name: str, **diagnostics: Any) -> CommandResult:
    return CommandResult.success_result(
        command_name=command_name,
        message="ok",
        state=ApplicationStateSnapshot.empty(),
        changed_state=ChangedState(),
        diagnostics=diagnostics,
    )


def _successful_review_result() -> CommandResult:
    return _success_result(
        "review_interpretation",
        scan_result={"scan_id": "scan-1"},
        preview={"summary": "ready"},
        candidate={"candidate_id": "candidate-1"},
        validation_decision={"candidate_id": "candidate-1", "decision": "safe"},
    )


def _cancelled_result(command_name: str = "apply_interpretation") -> CommandResult:
    return CommandResult.failure_result(
        command_name=command_name,
        message="The operation was cancelled.",
        state=ApplicationStateSnapshot.empty(),
        changed_state=ChangedState(),
        error_type=ErrorType.CANCELLED,
        recoverable=True,
        diagnostics={"state_preserved": True},
    )


def _state_preserved_apply_failure_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> CommandResult:
    """Return product diagnostics from a real mixed-placement Apply failure."""
    from scipy.io import savemat

    def hands(left, right):
        return {
            value: {
                "role": "stimulus",
                "keep_event": True,
                "use_as_class": True,
                "class_name": name,
            }
            for value, name in [(left, "Left hand"), (right, "Right hand")]
        }

    source_dir = tmp_path / "mixed_label_placement"
    source_dir.mkdir()
    eeg_path = source_dir / "A01T.gdf"
    second_eeg_path = source_dir / "B01T.gdf"
    sequence_labels = source_dir / "A01T.mat"
    timed_labels = source_dir / "B01T_events.tsv"
    eeg_path.write_bytes(b"reviewed sequence EEG")
    second_eeg_path.write_bytes(b"reviewed timestamp EEG")
    savemat(sequence_labels, {"classlabel": [[1, 2]]})
    timed_labels.write_text(
        "onset\ttrial_type\n0.5\tleft\n1.5\tright\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        data_interpretation_internal_events,
        "_read_internal_events_for_file",
        lambda path: (
            {"events": {"768": {"count": 2, "description": "768"}}}
            if Path(path).name == eeg_path.name
            else {"events": {}}
        ),
    )
    raw_by_path: dict[str, Raw] = {}
    for path in (eeg_path, second_eeg_path):
        raw_by_path[str(path)] = Raw(
            str(path),
            mne.io.RawArray(
                np.zeros((1, 500)),
                mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg"),
                verbose="ERROR",
            ),
        )
    service = ApplicationService(Study())
    service.dataset._read_recording = lambda path: raw_by_path[str(path)]
    review = service.execute(
        ReviewInterpretationCommand(
            source_path=str(source_dir),
            choices={
                "label_carrier_choices": {
                    str(sequence_labels): {
                        "label_field": "classlabel",
                        "target_event_codes": ["768"],
                        "placement_method": "eeg_event",
                        "time_model": "trial_order",
                        "granularity": "trial",
                        "value_decisions": hands("1", "2"),
                    },
                    str(timed_labels): {
                        "label_field": "trial_type",
                        "anchor": "onset",
                        "placement_method": "time_field",
                        "time_model": "seconds",
                        "granularity": "trial",
                        "value_decisions": hands("left", "right"),
                    },
                },
            },
        )
    )
    candidate_id = review.diagnostics["candidate"]["candidate_id"]
    assert service.execute(ValidateInterpretationCommand(candidate_id=candidate_id)).ok
    result = service.execute(
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    )
    assert result.failed
    assert result.error_type is ErrorType.VALIDATION
    assert result.diagnostics["label_apply"]["status"] == "failed"
    assert result.diagnostics["state_preserved"] is True
    return result


def _resource_confirmation_result(
    token: str | None,
    *,
    command_name: str = "apply_interpretation",
    challenge_command_name: str | None = None,
) -> CommandResult:
    applying = command_name == "apply_interpretation"
    message = (
        "Estimated RAM requires confirmation."
        if applying
        else "External label preview may use substantial RAM."
    )
    preflight: dict[str, Any] = {
        "schema_version": 1,
        "risk_level": "warning",
        "requires_confirmation": True,
        "message": message,
    }
    if token is not None:
        preflight["confirmation_challenge"] = {
            "schema_version": 1,
            "challenge_id": token,
            "command_name": challenge_command_name or command_name,
            "scope_fingerprint": "scope-1",
            "ttl_seconds": 120.0,
            "candidate_id": "candidate-1" if applying else None,
            "configuration_fingerprint": None if applying else "configuration-1",
            "preflight_fingerprint": "preflight-1",
        }
    return CommandResult.failure_result(
        command_name=command_name,
        message=message,
        state=ApplicationStateSnapshot.empty(),
        changed_state=ChangedState(),
        error_type=ErrorType.CONFIRMATION_REQUIRED,
        recoverable=True,
        diagnostics={"resource_preflight": preflight},
    )


def _resource_blocking_result(
    command_name: str = "apply_interpretation",
) -> CommandResult:
    message = "Dataset is too large to load safely."
    return CommandResult.failure_result(
        command_name=command_name,
        message=message,
        state=ApplicationStateSnapshot.empty(),
        changed_state=ChangedState(),
        error_type=ErrorType.PRECONDITION,
        recoverable=True,
        diagnostics={
            "resource_preflight": {
                "risk_level": "blocking",
                "requires_confirmation": False,
                "message": message,
            },
        },
    )


def _review_state(
    *,
    publication_generation: int = 0,
) -> _InterpretationReviewState:
    return _InterpretationReviewState(
        scan={"scan_id": "scan-1"},
        preview={},
        candidate={"candidate_id": "candidate-1"},
        identity=InterpretationReviewIdentity(
            publication_generation, "scan-1", "candidate-1"
        ),
        decision={"candidate_id": "candidate-1", "decision": "safe"},
    )


def _visible_apply_handler(qtbot):
    window = QMainWindow()
    panel = QWidget(window)
    window.setCentralWidget(panel)
    cancel = QPushButton("Cancel Import", panel)
    cast(Any, panel).main_window = window
    cast(Any, panel).sidebar = SimpleNamespace(
        import_cancel_btn=cancel,
        _action_buttons=(),
        update_sidebar=lambda: None,
    )
    cast(Any, panel).set_busy = lambda _busy: None
    qtbot.addWidget(window)
    window.show()
    status = window.statusBar()
    assert status is not None
    status.setObjectName("OwnedOperationProgress")
    status.setProperty("operationId", "")
    status.setProperty("operationKind", "")
    status.setProperty("stage", "Idle")
    status.setProperty("operationPhase", "idle")
    return window, DatasetActionHandler(panel), status


@pytest.fixture
def reviewed_bids(tmp_path, monkeypatch):
    """Review a small BrainVision recording with two distinct labeled samples."""
    from tests.integration.io.test_bids_timestamp_label_field import (
        _choices,
        _write_brainvision_bids_with_generic_flash_codes,
    )

    root, eeg, events = _write_brainvision_bids_with_generic_flash_codes(tmp_path)
    choices = _choices(eeg, events)
    service = ApplicationService()
    _use_runtime(monkeypatch, service)
    try:
        initial = service.execute(
            ReviewInterpretationCommand(str(root), source_hint="bids", choices=choices)
        )
        assert initial.ok, initial.message
        yield service, root, events, choices, initial
    finally:
        service.close()


@pytest.fixture
def pause_eeg_read(qtbot, monkeypatch, request):
    """Let Qt drain the handing-off worker while the new Apply is still live."""

    def install(service):
        reading = threading.Event()
        release = threading.Event()
        request.addfinalizer(release.set)
        read = service.dataset._read_recording

        def pause_read(*args, **kwargs):
            reading.set()
            assert release.wait(timeout=10), "The UI never observed the pending read"
            return read(*args, **kwargs)

        monkeypatch.setattr(service.dataset, "_read_recording", pause_read)

        def observe_and_release(status):
            try:
                qtbot.waitUntil(reading.is_set)
                active = service.get_active_owned_operation(OwnedWorkKind.IMPORT_APPLY)
                assert active is not None
                qtbot.waitUntil(
                    lambda: status.property("operationPhase") == "running"
                    and status.property("stage") == active.stage
                )
                assert status.property("operationId") == active.operation_id
                assert status.property("operationKind") == "import_apply"
                assert status.property("operationDetail") == active.stage
                assert (
                    status.currentMessage() == "Importing reviewed EEG data · Working…"
                )
                assert service.study.loaded_data_list == []
            finally:
                release.set()

        return observe_and_release

    return install


@pytest.mark.parametrize("slow_read", [False, True], ids=["fast", "paused-reader"])
def test_confirmed_apply_displays_the_owned_operation_through_completion(
    qtbot, monkeypatch, reviewed_bids, pause_eeg_read, slow_read
):
    service, root, _events, choices, initial = reviewed_bids
    _window, handler, status = _visible_apply_handler(qtbot)
    coordinator = handler._data_interpretation
    _submit_preview_dialog(monkeypatch, {"confirmed": True, "choices": choices})
    observe = pause_eeg_read(service) if slow_read else None
    outcome = coordinator._continue_data_interpretation_import(
        source=_ReviewSource(str(root), "bids"),
        choices=choices,
        review_state=coordinator._review_state_from_review_result(initial),
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    operation_id = status.property("operationId")
    assert operation_id and status.property("operationKind") == "import_apply"
    assert status.property("operationPhase") == "pending"
    assert status.property("stage") == status.property("operationDetail") == "Queued"
    assert status.currentMessage() == "Importing reviewed EEG data · Working…"
    if observe:
        observe(status)
    qtbot.waitUntil(lambda: status.property("operationPhase") == "completed")
    assert status.property("operationId") == operation_id
    assert status.property("stage") == service.get_owned_operation(operation_id).stage
    assert "Working…" not in status.currentMessage()
    data, event_ids = service.study.loaded_data_list[0].get_event_list()
    assert data[data[:, 2] == event_ids["Target 0"], 0].tolist() == [100]


@pytest.mark.parametrize("resume_step", ["Match Labels", "Review and Import", ""])
def test_edited_review_checks_the_admitted_scan_before_apply(monkeypatch, resume_step):
    """Intermediate drafts and changed final confirmations must both revalidate."""
    coordinator = DatasetActionHandler(MagicMock())._data_interpretation
    if resume_step == "Review and Import":
        choices = {
            "label_carrier": "embedded_events",
            "internal_event_selection": {
                "label_event_codes": ["769", "770"],
                "not_label_event_codes": ["768"],
                "class_map": {"769": "left", "770": "right"},
            },
            "event_roles": {
                "769": "class label",
                "770": "class label",
                "768": "not a label",
            },
            "class_map": {"769": "left", "770": "right"},
        }
    else:
        choices = {
            "label_carrier_choices": {
                "/data/sub-01_events.tsv": {"label_field": "value"}
            }
        }
    _submit_preview_dialog(
        monkeypatch,
        {
            "confirmed": resume_step != "Match Labels",
            "choices": choices,
            "resume_step": resume_step,
        },
    )
    loading = _mock_loading_dialog(monkeypatch)
    statuses = []
    monkeypatch.setattr(coordinator, "_show_status", statuses.append)
    execute = MagicMock(return_value=InteractionOutcome.accepted("scheduled"))
    monkeypatch.setattr(coordinator, "_execute_interpretation_command_async", execute)

    outcome = coordinator._continue_data_interpretation_import(
        source=_ReviewSource("/data", "file"),
        choices={},
        review_state=_review_state(publication_generation=17),
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    execute.assert_called_once()
    command = execute.call_args.args[0]
    assert isinstance(command, PreviewInterpretationCommand)
    assert command.scan_id == "scan-1"
    assert command.choices == choices
    assert execute.call_args.kwargs["expected_publication_generation"] == 17
    assert statuses == []
    assert loading.set_stage.called == bool(resume_step)
    assert (execute.call_args.kwargs["loading_token"] is not None) == bool(resume_step)


@pytest.mark.parametrize("resume_step", ["", "Review and Import"])
@pytest.mark.parametrize("accepted", [True, False])
def test_review_continuation_survives_gc_before_deferred_delete(
    qtbot, monkeypatch, allow_real_modals, resume_step, accepted
) -> None:
    """GC must not disconnect an accepted wizard's pending continuation."""
    panel = QWidget()
    qtbot.addWidget(panel)
    handler = DatasetActionHandler(panel)
    events: list[str] = []
    dialogs: list[ref[QDialog]] = []

    class _Dialog(QDialog):
        def __init__(self, parent, **_kwargs) -> None:
            super().__init__(parent)
            # Real wizard widgets/slots form Python cycles too. Do not retain
            # this wrapper in the test: that hid the production failure.
            self._cycle = [self]
            dialogs.append(ref(self))
            self.destroyed.connect(lambda: events.append("destroyed"))
            QTimer.singleShot(0, self.accept if accepted else self.reject)

        @staticmethod
        def get_result() -> dict[str, Any]:
            return {
                "confirmed": True,
                "choices": {"class_map": {"1": "Target"}} if resume_step else {},
                "resume_step": resume_step,
            }

    _use_preview_dialog(monkeypatch, _Dialog)

    def _continued(kind: str) -> InteractionOutcome:
        events.append(kind)
        return InteractionOutcome.accepted("Scheduled.")

    coordinator = handler._data_interpretation
    monkeypatch.setattr(
        coordinator,
        "_apply_interpretation_async",
        lambda *_args, **_kwargs: _continued("apply"),
    )
    monkeypatch.setattr(
        coordinator,
        "_repreview_interpretation_async",
        lambda **_kwargs: _continued("repreview"),
    )
    outcome = coordinator._continue_data_interpretation_import(
        source=_ReviewSource("/data", "bids"),
        choices={},
        review_state=_review_state(publication_generation=17),
    )
    gc.collect()
    assert not {"apply", "repreview"}.intersection(events)
    if accepted:
        assert outcome.status is InteractionStatus.ACCEPTED
        expected = ["destroyed", "repreview" if resume_step else "apply"]
        qtbot.waitUntil(lambda: events == expected, timeout=1_000)
        qtbot.wait(30)
        assert events == expected
    else:
        assert outcome.status is InteractionStatus.CANCELLED
        qtbot.wait(30)
        assert not {"apply", "repreview"}.intersection(events)

    gc.collect()
    assert dialogs[0]() is None


def _observe_pending_command(monkeypatch, handler):
    """Capture progress and let the test deliver one chosen worker outcome."""
    statuses: list[tuple[str, int]] = []
    monkeypatch.setattr(
        handler._data_interpretation,
        "_show_status",
        lambda message, timeout_ms=7000: statuses.append((message, timeout_ms)),
    )
    execute = MagicMock(return_value=InteractionOutcome.accepted("scheduled"))
    monkeypatch.setattr(
        handler._data_interpretation,
        "_execute_interpretation_command_async",
        execute,
    )
    return statuses, execute


def test_confirm_import_revalidation_worker_failure_replaces_preparing_status(
    monkeypatch,
) -> None:
    panel = MagicMock()
    revised_choices = {"class_map": {"1": "Target"}}
    warning = MagicMock()
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    handler = DatasetActionHandler(panel)

    _submit_preview_dialog(monkeypatch, {"confirmed": True, "choices": revised_choices})
    statuses, execute = _observe_pending_command(monkeypatch, handler)

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/data", "file"),
        choices={},
        review_state=_review_state(publication_generation=17),
    )
    execute.call_args.kwargs["on_error"](
        (RuntimeError, RuntimeError("revalidation failed"), None)
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    assert statuses == [
        ("Dataset import failed · Review the import settings", 7000),
    ]
    warning.assert_called_once()
    warning_text = warning.call_args.args[2]
    assert "revalidation failed" in warning_text
    assert "Reopen Import EEG Data" in warning_text


def test_confirm_import_resource_check_cancel_replaces_preparing_status(
    monkeypatch,
) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    revised_choices = {"class_map": {"1": "Target"}}

    _submit_preview_dialog(monkeypatch, {"confirmed": True, "choices": revised_choices})
    statuses, execute = _observe_pending_command(monkeypatch, handler)
    monkeypatch.setattr(
        modal_presentation, "ask_confirmation", lambda *_args, **_kwargs: False
    )

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/data", "file"),
        choices={},
        review_state=_review_state(publication_generation=17),
    )
    terminal = execute.call_args.kwargs["on_result"](
        _resource_confirmation_result(
            "preview-1", command_name="preview_interpretation"
        )
    )

    assert execute.call_count == 1
    assert outcome.status is InteractionStatus.ACCEPTED
    assert terminal.status is InteractionStatus.CANCELLED
    assert statuses == [
        ("Dataset import cancelled", 7000),
    ]


@pytest.mark.parametrize(
    ("entrypoint", "cancelled_phase"),
    [
        ("final_review", None),
        ("final_review", "preview"),
        ("final_review", "validate"),
        ("repreview", "preview"),
        ("repreview", "validate"),
    ],
)
def test_edited_bids_review_applies_only_freshly_validated_choices(
    qtbot, reviewed_bids, monkeypatch, pause_eeg_read, entrypoint, cancelled_phase
) -> None:
    """Confirm through Qt and read the revised class and event from the loaded EEG."""
    from XBrainLab.backend.application.data_interpretation_service import (
        DataInterpretationCommandService,
    )

    service, root, events, original, initial = reviewed_bids
    revised = deepcopy(original)
    revised["label_carrier_choices"][str(events)]["value_decisions"]["0"][
        "class_name"
    ] = "Revised target"
    _window, handler, status = _visible_apply_handler(qtbot)
    coordinator = handler._data_interpretation
    messages: list[str] = []
    status.messageChanged.connect(messages.append)
    warning = MagicMock()
    error = MagicMock()
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    monkeypatch.setattr(modal_presentation, "show_error", error)
    dialogs = []
    applied = []
    commands = []
    execute = service.execute

    def record(command, **kwargs):
        result = execute(command, **kwargs)
        commands.append((command.name.value, result.error_type))
        if isinstance(command, ApplyInterpretationCommand):
            applied.append(kwargs["expected_publication_generation"])
        return result

    class ConfirmDraft(QDialog):
        def __init__(self, parent, **kwargs):
            super().__init__(parent)
            dialogs.append(kwargs)
            self.choices = (
                revised if not kwargs.get("initial_step") else kwargs["choices"]
            )

        @staticmethod
        def exec():
            assert service.study.loaded_data_list == []
            return True

        def get_result(self):
            return {"confirmed": True, "choices": self.choices}

    _use_preview_dialog(monkeypatch, ConfirmDraft)
    if cancelled_phase:
        method = (
            "_prepare_preview_interpretation"
            if cancelled_phase == "preview"
            else "_prepare_validate_interpretation"
        )
        prepare = getattr(DataInterpretationCommandService, method)
        should_cancel = True

        def cancel_once(owner, command):
            nonlocal should_cancel
            if should_cancel:
                should_cancel = False
                raise OwnedOperationCancelledError("test-cancel", cancelled_phase)
            return prepare(owner, command)

        monkeypatch.setattr(DataInterpretationCommandService, method, cancel_once)

    review = coordinator._review_state_from_review_result(initial)
    monkeypatch.setattr(service, "execute", record)
    common = {
        "source": _ReviewSource(str(root), "bids"),
        "review_state": review,
    }
    terminal: list[InteractionCompletionEvent] = []
    completion = InteractionCompletionSession(
        request_id="edited-bids",
        command_name="preview_interpretation",
        on_terminal=terminal.append,
    )
    observe = pause_eeg_read(service) if cancelled_phase is None else None
    with bind_interaction_completion(completion):
        if entrypoint == "final_review":
            outcome = coordinator._start_interpretation_review_async(
                str(root), "bids", original, []
            )
        else:
            outcome = coordinator._repreview_interpretation_async(
                **common, choices=revised, initial_step="Review and Import"
            )
    assert outcome.status is InteractionStatus.ACCEPTED
    if observe:
        observe(status)
    qtbot.waitUntil(lambda: bool(terminal), timeout=10_000)
    assert [item.status for item in terminal] == [InteractionCompletionStatus.COMPLETED]
    assert [name for name, error in commands if error is ErrorType.CANCELLED] == (
        [f"{cancelled_phase}_interpretation"] if cancelled_phase else []
    )
    steps = [dialog.get("initial_step") for dialog in dialogs]
    expected_steps: list[str | None] = [None] if entrypoint == "final_review" else []
    if cancelled_phase:
        expected_steps.append("Review and Import")
        assert "Dataset import cancelled · Review preserved" in messages
    assert steps == [*expected_steps, "Review and Import"]
    warning.assert_not_called()
    error.assert_not_called()
    assert dialogs[-1]["validation_decision"]["decision"] == "safe"
    assert dialogs[-1]["initial_step"] == "Review and Import"
    assert all(
        dialog["choices"] == revised for dialog in dialogs if dialog.get("initial_step")
    )
    [applied_generation] = applied
    assert applied_generation > review.identity.publication_generation
    qtbot.waitUntil(
        lambda: status.property("operationPhase") == "completed"
        and status.property("operationKind") == "import_apply"
    )
    operation = service.get_owned_operation(status.property("operationId"))
    assert operation.kind is OwnedWorkKind.IMPORT_APPLY
    assert status.property("stage") == operation.stage
    data, event_ids = service.study.loaded_data_list[0].get_event_list()
    assert "Target 0" not in event_ids
    assert data[data[:, 2] == event_ids["Revised target"], 0].tolist() == [100]


@pytest.mark.parametrize(
    ("initial_step", "decision", "reopened_step"),
    [
        (None, "safe", "Review and Import"),
        (None, "needs_confirmation", "Review and Import"),
        ("Match Labels", "safe", "Review and Import"),
        ("Match Labels", "needs_confirmation", "Review and Import"),
        ("Load Labels", "safe", "Load Labels"),
    ],
)
def test_changed_choices_reopen_fresh_review_without_applying(
    qtbot, monkeypatch, initial_step, decision, reopened_step
):
    """Only intermediate edits transfer the loading dialog to the new review."""
    coordinator = _real_study_dataset_handler(qtbot)._data_interpretation
    source = _ReviewSource("/data/A01T.gdf", "file")
    choices = {"metadata_overrides": {"A01T.gdf": {"subject": "01"}}}
    refreshed = _review_state(publication_generation=18)
    if decision == "needs_confirmation":
        refreshed = replace(
            refreshed,
            decision={
                "candidate_id": "candidate-1",
                "decision": decision,
                "action_items": [
                    {
                        "target_step": "Match Labels",
                        "issue": "Confirm the selected class events.",
                        "impact": "Training labels remain ambiguous.",
                        "next_action": "Review Match Labels.",
                        "severity": decision,
                    }
                ],
            },
        )
    continuation = (
        InteractionOutcome.cancelled("Preview closed.")
        if initial_step
        else InteractionOutcome.accepted("Review reopened.")
    )
    reopen = MagicMock(return_value=continuation)
    apply_review = MagicMock()
    monkeypatch.setattr(coordinator, "_continue_data_interpretation_import", reopen)
    monkeypatch.setattr(coordinator, "_apply_interpretation_async", apply_review)
    monkeypatch.setattr(
        coordinator,
        "_preview_and_validate_interpretation_async",
        lambda *, on_validated, **_: on_validated(refreshed),
    )

    outcome = coordinator._repreview_interpretation_async(
        source=source,
        choices=choices,
        review_state=_review_state(publication_generation=17),
        initial_step=initial_step,
    )

    assert outcome is continuation
    session = coordinator._loading_session
    if initial_step:
        assert session is not None and session.dialog.isVisible()
    else:
        assert session is None
    reopen.assert_called_once_with(
        source=source,
        choices=choices,
        review_state=refreshed,
        initial_step=reopened_step,
        loading_token=session.token if session else None,
    )
    apply_review.assert_not_called()
    coordinator._close_loading_dialog()


def test_blocked_review_closes_without_a_second_error_dialog(monkeypatch) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)

    _submit_preview_dialog(monkeypatch, {"confirmed": False, "choices": {}})
    present_error = MagicMock()
    monkeypatch.setattr(import_flow, "present_unexpected_error", present_error)
    review_state = replace(
        _review_state(),
        decision={
            "candidate_id": "candidate-1",
            "decision": "blocked",
            "blocked_reasons": ["EEG data has not been selected."],
        },
    )

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/data", "file"),
        choices={},
        review_state=review_state,
    )

    assert outcome.status is InteractionStatus.BLOCKED
    present_error.assert_not_called()


def test_repreview_fresh_blocked_target_reopens_match_labels_without_apply(
    monkeypatch,
) -> None:
    """Fresh blocked validation must route recovery from backend action items."""
    handler = DatasetActionHandler(MagicMock())
    coordinator = handler._data_interpretation
    _mock_loading_dialog(monkeypatch)
    previous_state = _review_state(publication_generation=17)
    preview_state = replace(
        _review_state(publication_generation=18), preview={"summary": "updated"}
    )
    blocked_state = replace(
        preview_state,
        decision={
            "candidate_id": "candidate-1",
            "decision": "blocked",
            "action_items": [
                {
                    "target_step": "Match Labels",
                    "issue": "Confirm the selected SSVEP class events.",
                    "impact": "Training labels remain ambiguous.",
                    "next_action": "Review Match Labels.",
                    "severity": "blocked",
                }
            ],
        },
    )
    execute = MagicMock(return_value=InteractionOutcome.accepted("scheduled"))
    reopened = MagicMock(return_value=InteractionOutcome.accepted("review ready"))
    apply = MagicMock()
    statuses: list[tuple[str, int]] = []
    monkeypatch.setattr(
        application_capabilities,
        "get_application_view_publication",
        lambda _panel: _review_publication(generation=18, candidate_id="candidate-1"),
    )
    monkeypatch.setattr(coordinator, "_continue_data_interpretation_import", reopened)
    monkeypatch.setattr(coordinator, "_apply_interpretation_async", apply)
    monkeypatch.setattr(
        coordinator,
        "_show_status",
        lambda message, timeout_ms=7000: statuses.append((message, timeout_ms)),
    )
    monkeypatch.setattr(
        application_capabilities,
        "execute_application_command_async",
        execute,
    )

    outcome = coordinator._repreview_interpretation_async(
        source=_ReviewSource("/data/ssvep.bdf", "file"),
        choices={"class_map": {"1": "10 Hz"}},
        review_state=previous_state,
        initial_step="Review and Import",
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED
    assert isinstance(execute.call_args_list[0].args[1], PreviewInterpretationCommand)
    preview_terminal = execute.call_args_list[0].kwargs["on_result"](
        _success_result(
            "preview_interpretation",
            preview={"summary": "updated"},
            candidate={"candidate_id": "candidate-1"},
        )
    )
    assert preview_terminal.status is InteractionStatus.ACCEPTED
    assert [type(item.args[1]) for item in execute.call_args_list] == [
        PreviewInterpretationCommand,
        ValidateInterpretationCommand,
    ]

    validation_terminal = execute.call_args_list[1].kwargs["on_result"](
        _success_result(
            "validate_interpretation",
            validation_decision=blocked_state.decision,
        )
    )

    assert validation_terminal.status is InteractionStatus.ACCEPTED
    assert coordinator._loading_session is not None
    reopened.assert_called_once_with(
        source=_ReviewSource("/data/ssvep.bdf", "file"),
        choices={"class_map": {"1": "10 Hz"}},
        review_state=blocked_state,
        initial_step="Match Labels",
        loading_token=coordinator._loading_session.token,
    )
    assert (
        reopened.call_args.kwargs["review_state"].decision["action_items"]
        == (blocked_state.decision["action_items"])
    )
    assert statuses == [("Import review updated · Continue in Match Labels", 7000)]
    apply.assert_not_called()


@pytest.mark.parametrize("restoring", [False, True])
def test_repreview_cancel_reopens_the_preserved_label_draft(
    monkeypatch,
    restoring,
) -> None:
    """Orange Cancel Import must restore the edited review, not its defaults."""
    handler = DatasetActionHandler(MagicMock())
    coordinator = handler._data_interpretation
    _mock_loading_dialog(monkeypatch)
    choices: dict[str, bool | dict[str, str]] = (
        {"skip_labels": False}
        if restoring
        else {"label_carrier_choices": {"events.tsv": "trial_type"}}
    )
    step = "Load Labels" if restoring else "Match Labels"
    review_state = _review_state(publication_generation=17)
    reopened = MagicMock(return_value=InteractionOutcome.accepted("Reopened."))
    continue_flow = MagicMock(return_value=InteractionOutcome.accepted("Review ready."))
    monkeypatch.setattr(coordinator, "_schedule_cancelled_review_reopen", reopened)
    monkeypatch.setattr(
        coordinator, "_continue_data_interpretation_import", continue_flow
    )

    execute = MagicMock(return_value=InteractionOutcome.accepted("scheduled"))
    monkeypatch.setattr(coordinator, "_execute_interpretation_command_async", execute)

    outcome = coordinator._repreview_interpretation_async(
        source=_ReviewSource("/data", "bids", ("events.tsv",)),
        choices=choices,
        review_state=review_state,
        initial_step=step,
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED
    cancelled = execute.call_args.kwargs["on_result"](
        _cancelled_result("preview_interpretation")
    )
    assert cancelled.status is InteractionStatus.ACCEPTED
    retry = reopened.call_args.args[0]
    retry()
    assert continue_flow.call_args.kwargs["initial_step"] == step
    assert continue_flow.call_args.kwargs["choices"] == (
        {"skip_labels": True} if restoring else choices
    )
    assert continue_flow.call_args.kwargs["source"].labels == ("events.tsv",)
    assert continue_flow.call_args.kwargs["review_state"].scan == review_state.scan
    assert (
        continue_flow.call_args.kwargs["review_state"].decision == review_state.decision
    )
    assert (
        reopened.call_args.kwargs["cancelled_message"] == "The operation was cancelled."
    )


def test_repreview_cancelled_worker_queues_exact_match_labels_reopen(
    qtbot, monkeypatch, paused_worker, review_service
) -> None:
    """The real loading dialog cancels the owned preview before a draft reopens."""
    _window, handler, _status = _visible_apply_handler(qtbot)
    coordinator = handler._data_interpretation
    hold, resume_after_heartbeat = paused_worker
    reopened = []
    commands = []

    class ReopenedReview(QDialog):
        def __init__(self, parent, **kwargs):
            super().__init__(parent)
            self.review = kwargs

        def exec(self):
            reopened.append(self.review)
            return QDialog.DialogCode.Rejected

    def preview(command, *, expected_publication_generation, **_kwargs):
        commands.append((command, expected_publication_generation))
        hold()
        owned_work_checkpoint("Reading label choices")
        raise AssertionError("Preview continued after cancellation")

    _use_preview_dialog(monkeypatch, ReopenedReview)
    monkeypatch.setattr(review_service, "_execute_command", preview)
    choices = {
        "label_carrier_choices": {
            "events.tsv": {"label_field": "trial_type", "class_name": "Left"}
        }
    }
    review_state = replace(
        _review_state(publication_generation=17),
        decision={"candidate_id": "candidate-1", "decision": "safe", "keep": True},
    )
    outcome = coordinator._repreview_interpretation_async(
        source=_ReviewSource("/data/source", "bids", ("events.tsv",)),
        choices=choices,
        review_state=review_state,
        initial_step="Match Labels",
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    session = coordinator._loading_session
    assert session is not None
    loading = session.dialog
    assert loading.isVisible()
    resume_after_heartbeat(
        lambda: bool(reopened), while_paused=loading.cancel_button.click
    )

    qtbot.waitUntil(lambda: bool(reopened))
    assert (
        review_service.get_owned_operation(session.operation_id).phase.value
        == "cancelled"
    )
    assert commands == [
        (PreviewInterpretationCommand(scan_id="scan-1", choices=choices), 17)
    ]
    [review] = reopened
    assert review["initial_step"] == "Match Labels"
    assert review["choices"] == choices
    assert review["scan_result"] == review_state.scan
    assert review["validation_decision"] == review_state.decision


def _apply_review(handler, generation=0):
    return handler._data_interpretation._apply_interpretation_async(
        _review_state(publication_generation=generation),
        {"confirmed": True, "save_recipe": False},
    )


def test_apply_uses_the_generation_reviewed_by_the_user(qtbot, monkeypatch):
    handler = _real_study_dataset_handler(qtbot)
    execute = _command_replies(
        monkeypatch, _success_result("apply_interpretation", applied_interpretation={})
    )

    assert _apply_review(handler, 17).status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(handler.panel) == 0
    )
    execute.assert_called_once_with(
        ApplyInterpretationCommand(candidate_id="candidate-1", confirmed=True),
        expected_publication_generation=17,
    )


@pytest.mark.parametrize(
    (
        "completion_point",
        "identity_changes",
        "retry_stales",
        "expected_generations",
    ),
    [
        pytest.param(
            "before-chooser", True, False, [], id="replacement-before-chooser"
        ),
        pytest.param("chooser", False, False, [5, 6], id="completion-during-chooser"),
        pytest.param(
            "admission", False, False, [5, 6], id="completion-before-admission"
        ),
        pytest.param("admission", True, False, [5], id="interpretation-change-blocks"),
        pytest.param("admission", False, True, [5, 6], id="second-stale-stops"),
    ],
)
@pytest.mark.parametrize("handoff", [False, True])
def test_chained_recipe_save_retries_only_same_interpretation_after_stale(
    qtbot,
    monkeypatch,
    handoff,
    completion_point,
    identity_changes,
    retry_stales,
    expected_generations,
):
    """The chooser and worker may both race a BIDS montage update."""
    handler = _real_study_dataset_handler(qtbot)
    current = _review_publication(
        generation=5,
        candidate_id="candidate-1",
        interpretation_id="interpretation-1",
        montage_preparation_state="pending",
    )
    updated = _review_publication(
        generation=6,
        scan_id="scan-2" if identity_changes else "scan-1",
        candidate_id="candidate-2" if identity_changes else "candidate-1",
        interpretation_id="interpretation-2"
        if identity_changes
        else "interpretation-1",
        montage_preparation_state="ready",
    )
    save_generations = []
    saved_paths = []
    recipe = "/tmp/import_recipe.json"

    def choose(*_args, **_kwargs):
        nonlocal current
        if completion_point == "chooser":
            current = updated
        return recipe, ""

    def execute(command, *, expected_publication_generation):
        nonlocal current
        if isinstance(command, ApplyInterpretationCommand):
            assert expected_publication_generation == 5
            if completion_point == "before-chooser":
                current = updated
            return _success_result(
                "apply_interpretation",
                applied_interpretation={"interpretation_id": "interpretation-1"},
            )
        assert isinstance(command, SaveInterpretationRecipeCommand)
        assert command.recipe_path == recipe
        save_generations.append(expected_publication_generation)
        if completion_point == "admission":
            current = updated
        if expected_publication_generation != current.generation or retry_stales:
            return CommandResult.failure_result(
                command_name="save_interpretation_recipe",
                message="Workflow state changed while this confirmed action was pending.",
                state=current.state,
                changed_state=ChangedState(),
                error_type=ErrorType.PRECONDITION,
                recoverable=True,
                diagnostics={"stale_publication": True},
            )
        saved_paths.append(command.recipe_path)
        return _success_result("save_interpretation_recipe")

    chooser = MagicMock(side_effect=choose)
    warning = MagicMock()
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", chooser)
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    runtime = SimpleNamespace(execute=execute, get_view_publication=lambda: current)
    _use_runtime(monkeypatch, runtime)
    terminal = []
    completion = InteractionCompletionSession(
        request_id="bids-recipe-save-retry",
        command_name="apply_interpretation",
        on_terminal=terminal.append,
    )
    with bind_interaction_completion(completion) if handoff else nullcontext():
        outcome = handler._data_interpretation._apply_interpretation_async(
            _review_state(publication_generation=5),
            {"confirmed": True, "save_recipe": True},
        )

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(
        lambda: (warning.called or bool(saved_paths))
        and application_command_registry().active_count(handler.panel) == 0
    )
    assert len(terminal) == int(handoff)
    assert chooser.call_count == int(completion_point != "before-chooser")
    assert save_generations == expected_generations
    if identity_changes or retry_stales:
        assert not saved_paths
        warning.assert_called_once()
        assert warning.call_args.args[1] == "Review Recipe Save Again"
    else:
        assert saved_paths == [recipe]
        if handoff:
            assert terminal[0].status is InteractionCompletionStatus.COMPLETED
        warning.assert_not_called()


def test_apply_leaves_in_flight_status_to_owned_operation_presenter(monkeypatch):
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    statuses, execute = _observe_pending_command(monkeypatch, handler)

    outcome = _apply_review(handler, 17)

    assert outcome.status is InteractionStatus.ACCEPTED
    assert statuses == []

    on_result = execute.call_args.kwargs["on_result"]
    completed = _success_result(
        "apply_interpretation",
        applied_interpretation={},
        success_count=6,
    )
    on_result(completed)

    assert statuses[-1] == (completed.message, 7000)


def test_apply_failure_explains_that_existing_data_was_preserved(
    tmp_path,
    monkeypatch,
):
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    statuses, execute = _observe_pending_command(monkeypatch, handler)
    critical = MagicMock()
    monkeypatch.setattr(modal_presentation, "show_error", critical)

    outcome = _apply_review(handler, 17)
    terminal = execute.call_args.kwargs["on_result"](
        _state_preserved_apply_failure_result(tmp_path, monkeypatch)
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    assert terminal.status is InteractionStatus.BLOCKED
    assert "mixed placement modes" in terminal.message
    assert statuses == [
        ("Dataset import failed · Existing data preserved", 7000),
    ]
    critical.assert_called_once()
    assert critical.call_args.args[1] == "Interpretation apply failed"
    assert "mixed placement modes" in critical.call_args.args[2]
    assert "Existing data was preserved." in critical.call_args.args[2]


def test_apply_replaces_loading_status_when_the_worker_fails(monkeypatch):
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    statuses, execute = _observe_pending_command(monkeypatch, handler)
    present_error = MagicMock()
    monkeypatch.setattr(
        import_flow,
        "present_unexpected_error",
        present_error,
    )

    outcome = _apply_review(handler)
    error = (RuntimeError, RuntimeError("worker failed"), None)
    execute.call_args.kwargs["on_error"](error)

    assert outcome.status is InteractionStatus.ACCEPTED
    assert statuses == [
        ("Dataset import failed · Review the import settings", 7000),
    ]
    assert present_error.call_args.kwargs["error_info"] == error


def test_apply_dispatch_refusal_returns_the_presented_block(monkeypatch):
    handler = DatasetActionHandler(MagicMock())
    warnings = []
    monkeypatch.setattr(
        application_capabilities,
        "execute_application_command_async",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        modal_presentation,
        "show_warning",
        lambda _panel, title, message: warnings.append((title, message)),
    )

    outcome = _apply_review(handler)

    assert outcome.status is InteractionStatus.BLOCKED
    assert outcome.message
    assert warnings == [("Interpretation Blocked", outcome.message)]


def test_apply_owned_cancel_reopens_review_without_presenting_a_failure(
    qtbot,
    monkeypatch,
) -> None:
    _window, handler, status = _visible_apply_handler(qtbot)
    reopened = []
    runtime = SimpleNamespace(execute=lambda *_args, **_kwargs: _cancelled_result())
    _use_runtime(monkeypatch, runtime)

    def retry():
        reopened.append(status.currentMessage())
        return InteractionOutcome.accepted("retry scheduled")

    outcome = handler._data_interpretation._apply_interpretation_async(
        _review_state(publication_generation=17),
        {"confirmed": True, "save_recipe": False},
        retry_cancelled_apply=retry,
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: bool(reopened))
    assert reopened == ["Dataset import cancelled · Review preserved"]


@pytest.mark.parametrize("stage", ["review", "apply", "preview"])
def test_stop_in_modal_does_not_resume_an_abandoned_import(
    qtbot, monkeypatch, stage
) -> None:
    """Stop can be delivered inside exec() or the resource prompt event loop."""
    _window, handler, _status = _visible_apply_handler(qtbot)
    coordinator = handler._data_interpretation
    terminal: list[InteractionCompletionEvent] = []
    resumed = []
    leases = []
    session = InteractionCompletionSession(
        request_id="stopped-import",
        command_name="apply_interpretation",
        on_terminal=terminal.append,
    )

    def reserve(_result):
        leases.append(import_flow.reserve_interaction_continuation())
        return InteractionOutcome.accepted("Reopening import review")

    callbacks = session.prepare_command(
        context=handler.panel, on_result=reserve, on_error=None
    )
    callbacks.mark_started(True)
    callbacks.on_result(_cancelled_result())
    [lease] = leases
    assert lease is not None

    def stop(*_args, **_kwargs):
        session.cancel("Assistant stopped", notify=False)
        return True

    def proceed(*_args, **_kwargs):
        resumed.append(stage)
        return InteractionOutcome.accepted("Unexpected import retry")

    class StoppedDialog(QDialog):
        def exec(self):
            return stop()

        def get_result(self):
            return {"confirmed": True}

    _use_preview_dialog(monkeypatch, lambda parent, **_kwargs: StoppedDialog(parent))
    monkeypatch.setattr(coordinator, "_apply_interpretation_async", proceed)
    monkeypatch.setattr(modal_presentation, "ask_confirmation", stop)

    def reopen():
        if stage == "review":
            return coordinator._continue_data_interpretation_import(
                source=_ReviewSource("/data", "file"),
                choices={},
                review_state=_review_state(),
            )
        applying = stage == "apply"
        result = (
            _resource_confirmation_result("receipt")
            if applying
            else _resource_confirmation_result(
                "review-1", command_name="review_interpretation"
            )
        )
        return coordinator._resource_preflight_outcome(
            result, retry=proceed, applying=applying
        )

    returned = []

    def retry_review():
        outcome = reopen()
        assert outcome is not None
        returned.append(outcome.status)
        return outcome

    assert not lease.start(retry_review)
    assert returned == [InteractionStatus.CANCELLED]
    assert session.is_terminal
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    QtCore.QCoreApplication.processEvents()
    assert resumed == []
    assert terminal == []


@pytest.mark.parametrize("stage", ["review", "retry", "reopen"])
@pytest.mark.parametrize("teardown", ["closing", "deleted"])
@pytest.mark.parametrize("handoff", [True, False])
def test_deferred_import_stops_when_its_surface_closes(qtbot, stage, teardown, handoff):
    window = QMainWindow()
    qtbot.addWidget(window)
    panel = QWidget(window)
    coordinator = DataInterpretationActionCoordinator(panel)
    resumed = []

    def proceed():
        resumed.append(stage)
        return InteractionOutcome.accepted("Unexpected import retry")

    def schedule(_result):
        if stage == "review":
            return coordinator._close_accepted_review(QDialog(panel), proceed)
        return coordinator._schedule_import_retry(
            proceed, reopen_review=stage == "reopen"
        )

    terminal: list[InteractionCompletionEvent] = []
    if handoff:
        session = InteractionCompletionSession(
            request_id="closing-import",
            command_name="apply_interpretation",
            on_terminal=terminal.append,
        )
        callbacks = session.prepare_command(
            context=window, on_result=schedule, on_error=None
        )
        callbacks.mark_started(True)
        callbacks.on_result(_cancelled_result())
    else:
        assert schedule(None).status is InteractionStatus.ACCEPTED
    assert terminal == []
    if teardown == "deleted":
        panel.deleteLater()
    else:
        cast(Any, window)._closing_in_progress = True
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    QtCore.QCoreApplication.processEvents()
    assert resumed == []
    assert [event.status for event in terminal] == (
        [InteractionCompletionStatus.FAILED] if handoff else []
    )


def test_apply_cancel_retry_reopens_the_same_review_without_rescanning(
    monkeypatch,
) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    review_state = _review_state(publication_generation=17)

    _submit_preview_dialog(
        monkeypatch, {"confirmed": True, "choices": {}, "save_recipe": False}
    )
    apply_review = MagicMock(return_value=InteractionOutcome.accepted("scheduled"))
    monkeypatch.setattr(
        handler._data_interpretation,
        "_apply_interpretation_async",
        apply_review,
    )

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/bids/MNE-BIDS-example", "bids"),
        choices={},
        review_state=review_state,
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    retry = apply_review.call_args.kwargs["retry_cancelled_apply"]
    reopen = MagicMock(return_value=InteractionOutcome.accepted("reopened"))
    monkeypatch.setattr(
        handler._data_interpretation,
        "review_current_import",
        reopen,
    )

    assert retry().status is InteractionStatus.ACCEPTED
    reopen.assert_called_once_with(
        initial_step="Review and Import",
        expected_identity=InterpretationReviewIdentity(
            publication_generation=17,
            scan_id="scan-1",
            candidate_id="candidate-1",
        ),
    )


@pytest.mark.parametrize("fail", [False, True])
def test_worker_completion_clears_busy_state_after_a_responsive_wait(
    qtbot, monkeypatch, paused_worker, review_service, fail
):
    handler = _real_study_dataset_handler(qtbot)
    panel = handler.panel
    busy_states = []
    panel.set_busy = busy_states.append
    hold, resume_after_heartbeat = paused_worker
    results = []
    error = RuntimeError("scan failed")
    present_error = MagicMock()
    monkeypatch.setattr(import_flow, "present_unexpected_error", present_error)
    execute = review_service._execute_command

    def query(command, **kwargs):
        assert isinstance(command, QueryStateCommand)
        hold()
        if fail:
            raise error
        return execute(command, **kwargs)

    monkeypatch.setattr(review_service, "_execute_command", query)
    outcome = handler._data_interpretation._execute_interpretation_command_async(
        QueryStateCommand(), on_result=results.append, error_title="Review failed"
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    resume_after_heartbeat(lambda: bool(results) or present_error.called)
    qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)
    assert busy_states == [True, False]
    if fail:
        assert not results
        present_error.assert_called_once()
        assert (
            present_error.call_args.args[1].value.title
            == "Interpretation review failed"
        )
        assert present_error.call_args.kwargs["error_info"][1] is error
    else:
        present_error.assert_not_called()
        [result] = results
        assert result.ok
        assert result.state == review_service.get_view_publication().state


def test_async_dispatch_refusal_blocks_without_delivering_a_sync_result(
    qtbot, monkeypatch
) -> None:
    panel = QWidget()
    qtbot.addWidget(panel)
    handler = DatasetActionHandler(panel)
    warning = MagicMock()
    delivered = MagicMock()
    monkeypatch.setattr(
        application_capabilities,
        "execute_application_command_async",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(modal_presentation, "show_warning", warning)

    outcome = handler._data_interpretation._execute_interpretation_command_async(
        QueryStateCommand(),
        on_result=delivered,
        error_title="Review failed",
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.BLOCKED
    assert delivered.call_count == 0
    warning.assert_called_once()
    assert warning.call_args.args[1] == "Interpretation Blocked"


def test_save_recipe_keeps_gui_responsive_until_worker_finishes(
    qtbot,
    monkeypatch,
    paused_worker,
):
    handler = _real_study_dataset_handler(qtbot)
    hold_worker, resume_after_heartbeat = paused_worker

    def save(command, *, expected_publication_generation):
        assert isinstance(command, SaveInterpretationRecipeCommand)
        assert expected_publication_generation == 13
        hold_worker()
        return _success_result("save_interpretation_recipe")

    publication = _review_publication(generation=13, interpretation_id="applied")
    _use_runtime(
        monkeypatch,
        SimpleNamespace(execute=save, get_view_publication=lambda: publication),
    )
    monkeypatch.setattr(
        QtWidgets.QFileDialog,
        "getSaveFileName",
        lambda *_args: ("/tmp/import_recipe.json", ""),
    )

    handler._data_interpretation._save_interpretation_recipe(
        expected_scan_id="scan-1",
        expected_candidate_id="candidate-2",
        expected_interpretation_id="applied",
    )
    registry = application_command_registry()
    resume_after_heartbeat(lambda: registry.active_count(handler.panel) == 0)
    qtbot.waitUntil(lambda: registry.active_count(handler.panel) == 0)


@pytest.fixture
def review_service(monkeypatch):
    service = ApplicationService()
    _use_runtime(monkeypatch, service)
    try:
        yield service
    finally:
        service.close()


@pytest.mark.parametrize(
    "cancel", [False, True], ids=["completed", "cancelled-with-late-success"]
)
def test_slow_review_keeps_loading_visible_and_discards_cancelled_results(
    qtbot, monkeypatch, paused_worker, rest_eeg, review_service, cancel
):
    handler = _real_study_dataset_handler(qtbot)
    coordinator = handler._data_interpretation
    hold, resume_after_heartbeat = paused_worker
    resume = MagicMock(return_value=InteractionOutcome.accepted("shown"))
    statuses = []
    monkeypatch.setattr(coordinator, "_continue_data_interpretation_import", resume)
    monkeypatch.setattr(coordinator, "_show_status", statuses.append)
    execute = review_service._execute_command

    def pause_review(command, **kwargs):
        assert isinstance(command, ReviewInterpretationCommand)
        assert kwargs["expected_publication_generation"] is None
        hold()
        return execute(command, **kwargs)

    monkeypatch.setattr(review_service, "_execute_command", pause_review)
    cancelled_results = []
    if cancel:
        # A stale success may arrive after the loading surface was cancelled.
        worker = review_service.execute

        def late_success(command, **kwargs):
            cancelled_results.append(worker(command, **kwargs))
            return _successful_review_result()

        monkeypatch.setattr(review_service, "execute", late_success)
    outcome = coordinator._start_interpretation_review_async(
        str(rest_eeg), "auto", {}, []
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    assert statuses == ["Preparing selected EEG data..."]
    session = coordinator._loading_session
    assert session is not None
    loading = session.dialog
    assert loading.isVisible()
    assert loading.cancel_button.isEnabled()
    assert application_command_registry().active_count(handler.panel) == 1

    def inspect_loading():
        operation = review_service.get_owned_operation(session.operation_id)
        assert operation.phase.value == "running"
        assert operation.kind is OwnedWorkKind.IMPORT_REVIEW
        assert loading.progress_bar.property("operationId") == operation.operation_id
        if cancel:
            loading.cancel_button.click()
            assert not loading.isVisible()
            assert review_service.get_owned_operation(
                operation.operation_id
            ).cancel_requested
            # Make the late result admissible except for its cancelled dialog.
            monkeypatch.setattr(
                review_service,
                "get_view_publication",
                lambda: _review_publication(candidate_id="candidate-1"),
            )

    resume_after_heartbeat(lambda: resume.called, while_paused=inspect_loading)
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(handler.panel) == 0
    )

    if cancel:
        [cancelled] = cancelled_results
        assert cancelled.error_type is ErrorType.CANCELLED
        resume.assert_not_called()
        assert (
            review_service.get_owned_operation(session.operation_id).phase.value
            == "cancelled"
        )
    else:
        resume.assert_called_once()
        assert resume.call_args.kwargs["loading_token"] is session.token
        assert loading.isVisible()
        assert statuses == ["Preparing selected EEG data...", "Import review ready."]
        coordinator._close_loading_dialog(session.token)


def test_review_keeps_atomic_loading_ownership_across_slow_preview_construction(
    qtbot, monkeypatch, rest_eeg, review_service
) -> None:
    """A slow constructor must not create a loader-to-preview visibility gap."""
    window = QMainWindow()
    panel = QWidget(window)
    cast(Any, panel).study = Study()
    cast(Any, panel).set_busy = lambda _busy: None
    qtbot.addWidget(window)
    window.show()
    handler = DatasetActionHandler(panel)
    preview_results: list[int] = []
    preview_instances: list[QDialog] = []
    release_visibility: list[bool] = []
    original_close_loading = handler._data_interpretation._close_loading_dialog

    def record_loading_release(token=None) -> None:
        if token is not None and preview_instances:
            release_visibility.append(preview_instances[-1].isVisible())
        original_close_loading(token)

    monkeypatch.setattr(
        handler._data_interpretation,
        "_close_loading_dialog",
        record_loading_release,
    )

    class _SlowPreviewDialog(QDialog):
        def __init__(self, parent, **_kwargs) -> None:
            super().__init__(parent)
            preview_instances.append(self)
            session = handler._data_interpretation._loading_session
            assert session is not None
            loading = session.dialog
            progress = getattr(loading, "progress_bar", None)
            assert loading is not None and loading.isVisible()
            assert progress is not None
            assert progress.property("operationId") == session.operation_id
            operation = review_service.get_owned_operation(session.operation_id)
            assert operation.kind is OwnedWorkKind.IMPORT_REVIEW
            time.sleep(5.1)
            assert handler._data_interpretation._loading_session is session
            assert loading is session.dialog
            assert loading.isVisible()
            assert progress.property("operationId") == session.operation_id

        def exec(self) -> int:
            assert self.isVisible()
            self.reject()
            result = self.result()
            preview_results.append(int(result))
            return result

        @staticmethod
        def get_result() -> dict[str, Any]:
            return {}

    _use_preview_dialog(monkeypatch, _SlowPreviewDialog)
    outcome = handler._data_interpretation._start_interpretation_review_async(
        str(rest_eeg), "auto", {}, []
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: bool(preview_results), timeout=8_000)
    assert preview_results == [int(QDialog.DialogCode.Rejected)]
    assert release_visibility == [True]
    assert handler._data_interpretation._loading_session is None


def test_loading_dialog_projects_owned_operation_kind(qtbot) -> None:
    window = QMainWindow()
    panel = QWidget(window)
    qtbot.addWidget(window)
    window.show()
    handler = DatasetActionHandler(panel)
    coordinator = handler._data_interpretation
    token = coordinator._open_loading_dialog(
        initial_step="",
        retry=lambda: None,
    )
    assert coordinator._loading_session is not None
    coordinator._loading_session.operation_id = "apply-operation-1"
    coordinator._present_loading_operation_snapshot(
        "apply-operation-1",
        SimpleNamespace(kind=OwnedWorkKind.IMPORT_APPLY, phase="running"),
    )

    assert coordinator._loading_session is not None
    loading = coordinator._loading_session.dialog
    assert loading is not None
    assert loading.progress_bar.property("operationKind") == "import_apply"
    coordinator._close_loading_dialog(token)


def test_preview_constructor_failure_keeps_recoverable_loading_error(
    qtbot,
    monkeypatch,
) -> None:
    window = QMainWindow()
    panel = QWidget(window)
    qtbot.addWidget(window)
    window.show()
    handler = DatasetActionHandler(panel)
    token = handler._data_interpretation._open_loading_dialog(
        initial_step="",
        retry=lambda: None,
    )
    assert handler._data_interpretation._loading_session is not None
    loading = handler._data_interpretation._loading_session.dialog
    assert loading is not None

    class _BrokenPreviewDialog:
        def __init__(self, *_args, **_kwargs) -> None:
            raise RuntimeError("preview fixture failed")

    _use_preview_dialog(monkeypatch, _BrokenPreviewDialog)

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/data", "bids"),
        choices={},
        review_state=_review_state(),
        loading_token=token,
    )

    assert outcome.status is InteractionStatus.FAILED
    assert handler._data_interpretation._loading_session is not None
    assert handler._data_interpretation._loading_session.token is token
    assert handler._data_interpretation._loading_session.dialog is loading
    assert loading.isVisible()
    assert loading.status_title.text() == "Import review could not be prepared"
    assert loading.retry_button.isVisible()
    assert not loading.progress_bar.isVisible()
    handler._data_interpretation._close_loading_dialog(token)


@pytest.mark.parametrize("transition", ("cancel", "shutdown", "owned_cancel"))
@pytest.mark.parametrize("phase", ("construct", "show"))
def test_preview_does_not_exec_after_transition_context_is_invalidated(
    transition: str,
    phase: str,
    qtbot,
    monkeypatch,
) -> None:
    window = QMainWindow()
    panel = QWidget(window)
    qtbot.addWidget(window)
    window.show()
    handler = DatasetActionHandler(panel)
    token = handler._data_interpretation._open_loading_dialog(
        initial_step="",
        retry=lambda: None,
    )
    coordinator = handler._data_interpretation
    statuses: list[str] = []
    if transition == "owned_cancel":
        assert coordinator._loading_session is not None
        coordinator._loading_session.operation_id = "review-1"
        monkeypatch.setattr(
            application_capabilities,
            "cancel_application_operation",
            lambda _panel, operation: operation == "review-1",
        )
        monkeypatch.setattr(coordinator, "_show_status", statuses.append)
    exec_calls: list[bool] = []

    class _InvalidatingPreviewDialog(QDialog):
        def __init__(self, parent, **_kwargs) -> None:
            super().__init__(parent)
            if phase == "construct":
                self._invalidate()

        def show(self):
            super().show()
            if phase == "show":
                self._invalidate()

        def _invalidate(self):
            if transition in {"cancel", "owned_cancel"}:
                coordinator._cancel_loading_dialog(token)
            else:
                monkeypatch.setattr(window, "_closing_in_progress", True, raising=False)

        def exec(self) -> int:
            exec_calls.append(True)
            return int(QDialog.DialogCode.Rejected)

    _use_preview_dialog(monkeypatch, _InvalidatingPreviewDialog)

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/data", "bids"),
        choices={},
        review_state=_review_state(),
        loading_token=token,
    )

    assert outcome.status is InteractionStatus.CANCELLED
    assert exec_calls == []
    if transition == "owned_cancel":
        coordinator._handle_owned_operation_terminal("unrelated", "cancelled")
        assert statuses == []
        coordinator._handle_owned_operation_terminal("review-1", "cancelled")
        coordinator._handle_owned_operation_terminal("review-1", "cancelled")
        assert statuses == ["Dataset import cancelled"]
    assert coordinator._loading_session is None


def test_loading_dialog_is_not_disabled_with_the_busy_dataset_panel(qtbot):
    top_level = QWidget()
    panel = QWidget(top_level)
    qtbot.addWidget(top_level)
    top_level.show()
    handler = DatasetActionHandler(panel)

    token = handler._data_interpretation._open_loading_dialog(
        initial_step="",
        retry=lambda: None,
    )
    assert handler._data_interpretation._loading_session is not None
    dialog = handler._data_interpretation._loading_session.dialog
    panel.setEnabled(False)

    assert handler._data_interpretation._active_loading_dialog(token) is dialog
    assert dialog.parentWidget() is top_level
    assert dialog.isEnabled()
    assert dialog.cancel_button.isEnabled()

    handler._data_interpretation._close_loading_dialog(token)


@pytest.mark.parametrize(
    "challenge",
    ["confirmed", "missing", "wrong-command", "blocking"],
)
def test_review_retries_only_with_an_applicable_challenge(
    qtbot, monkeypatch, challenge
):
    handler = _real_study_dataset_handler(qtbot)
    coordinator = handler._data_interpretation
    initial = ReviewInterpretationCommand(
        "/tmp/sub-01_raw.fif", label_sources=["/tmp/sub-01_events.tsv"]
    )
    name = initial.name.value
    receipt = "review-receipt-1"
    response = (
        _resource_blocking_result(name)
        if challenge == "blocking"
        else _resource_confirmation_result(
            None if challenge == "missing" else receipt,
            command_name=name,
            challenge_command_name="preview_interpretation"
            if challenge == "wrong-command"
            else None,
        )
    )
    execute = _command_replies(
        monkeypatch,
        response,
        _successful_review_result(),
        publication=_review_publication(candidate_id="candidate-1"),
    )
    resume, question, critical = MagicMock(), MagicMock(return_value=True), MagicMock()
    monkeypatch.setattr(coordinator, "_continue_data_interpretation_import", resume)
    monkeypatch.setattr(modal_presentation, "ask_confirmation", question)
    monkeypatch.setattr(modal_presentation, "show_error", critical)
    single_shot = MagicMock(wraps=QtCore.QTimer.singleShot)
    monkeypatch.setattr(QtCore.QTimer, "singleShot", single_shot)

    outcome = coordinator._start_interpretation_review_async(
        initial.source_path, "auto", {}, initial.label_sources
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: resume.called or critical.called)
    if challenge == "confirmed":
        confirmed = replace(
            initial, resource_preflight_confirmed=True, resource_preflight_token=receipt
        )
        assert execute.call_args_list == [call(initial), call(confirmed)]
        single_shot.assert_not_called()
        question.assert_called_once()
        critical.assert_not_called()
        resume.assert_called_once()
        assert resume.call_args.kwargs["source"] == _ReviewSource(
            initial.source_path, "auto", tuple(initial.label_sources)
        )
    else:
        execute.assert_called_once_with(initial)
        critical.assert_called_once()
        question.assert_not_called()
        resume.assert_not_called()
    coordinator._close_loading_dialog()


@pytest.mark.parametrize("warning", [False, True], ids=["slow", "confirmed-retry"])
def test_reload_recipe_resumes_once_after_worker_finishes(
    qtbot, monkeypatch, paused_worker, warning
):
    handler = _real_study_dataset_handler(qtbot)
    resume = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation, "_continue_reloaded_interpretation_recipe", resume
    )
    recipe = "/tmp/import_recipe.json"
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getOpenFileName", lambda *_args: (recipe, "")
    )
    hold, resume_after_heartbeat = paused_worker
    initial = ReloadInterpretationRecipeCommand(recipe)
    success = _success_result(initial.name.value)
    publication = _review_publication(generation=21)

    if warning:
        receipt = "reload-receipt-1"
        execute = _command_replies(
            monkeypatch,
            _resource_confirmation_result(receipt, command_name=initial.name.value),
            success,
            publication=publication,
        )
        question = MagicMock(return_value=True)
        monkeypatch.setattr(modal_presentation, "ask_confirmation", question)
        single_shot = MagicMock(wraps=QtCore.QTimer.singleShot)
        monkeypatch.setattr(QtCore.QTimer, "singleShot", single_shot)
    else:

        def delayed(*_args, **_kwargs):
            hold()
            return success

        execute = MagicMock(side_effect=delayed)
        _use_runtime(
            monkeypatch,
            SimpleNamespace(execute=execute, get_view_publication=lambda: publication),
        )

    handler.reload_interpretation_recipe()
    if not warning:
        resume_after_heartbeat(lambda: resume.called)
    qtbot.waitUntil(lambda: resume.called)
    resume.assert_called_once_with(success)
    expected = [call(initial, expected_publication_generation=21)]
    if warning:
        question.assert_called_once()
        single_shot.assert_not_called()
        confirmed = replace(
            initial, resource_preflight_confirmed=True, resource_preflight_token=receipt
        )
        expected.append(call(confirmed, expected_publication_generation=21))
    assert execute.call_args_list == expected


@pytest.fixture
def rest_eeg(tmp_path):
    source = tmp_path / "recordings"
    source.mkdir()
    eeg = source / "sub-01_task-rest_raw.fif"
    mne.io.RawArray(
        np.zeros((1, 128)),
        mne.create_info(["Cz"], sfreq=128, ch_types="eeg"),
        verbose=False,
    ).save(eeg, verbose=False)
    return eeg


def test_restore_labels_in_skipped_recipe_reopens_original_source_before_apply(
    qtbot, monkeypatch, tmp_path: Path, rest_eeg
) -> None:
    from tests.integration.ui.data_import_wizard_harness import build_dataset_panel
    from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
        DataInterpretationPreviewDialog,
    )

    eeg = rest_eeg
    source = eeg.parent
    events = source / "sub-01_task-rest_events.tsv"
    events.write_text("onset\ttrial_type\n0.25\tleft\n", encoding="utf-8")
    recipe_path = tmp_path / "skipped.json"
    ImportRecipe(
        recipe_id="rest-recipe",
        interpretation_id="previous-import",
        source_path=str(source),
        source_kind="folder",
        selected_eeg_files=[str(eeg)],
        metadata=[
            file_metadata_from_dict({"file": str(eeg), "run": {"override": "7"}})
        ],
        skip_labels=True,
    ).write_json(str(recipe_path))
    reviews = []

    class _Review(DataInterpretationPreviewDialog):
        def exec(self) -> int:
            step = self._step_titles[self.step_stack.currentIndex()]
            reviews.append((step, self.scan_result))
            if len(reviews) == 1:
                self._go_to_step(self._step_titles.index("Load Labels"))
                self.skip_labels_btn.click()
            else:
                self.reject()
            return self.result()

    host, panel, runtime = build_dataset_panel(qtbot)
    monkeypatch.setattr(
        data_interpretation_preview_dialog,
        "DataInterpretationPreviewDialog",
        _Review,
    )
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getOpenFileName", lambda *_args: (str(recipe_path), "")
    )
    try:
        panel.action_handler.reload_interpretation_recipe()
        qtbot.waitUntil(lambda: len(reviews) == 2, timeout=5000)

        assert len(reviews) == 2
        (_, skipped_scan), (step, restored_scan) = reviews
        assert skipped_scan["label_carriers"] == []
        assert restored_scan["scan_id"] != skipped_scan["scan_id"]
        assert step == "Load Labels"
        restored = runtime.get_interpretation_review()
        assert restored["choices"]["recipe_id"] == "rest-recipe"
        assert restored["choices"]["selected_eeg_files"] == [str(eeg)]
        assert restored["choices"]["metadata_overrides"][eeg.name]["run"] == "7"
        assert not restored["choices"].get("skip_labels")
        assert Path(restored["source_path"]) == source
        assert str(events) in restored["scan_result"]["label_carriers"]
        assert not host.study.loaded_data_list
    finally:
        runtime.close()


def test_same_named_recordings_keep_independent_subjects_through_review_and_recipe(
    qtbot, monkeypatch, tmp_path
):
    from contextlib import closing

    from tests.integration.ui.data_import_wizard_harness import build_dataset_panel
    from XBrainLab import Session

    source = tmp_path / "recordings"
    raw = mne.io.RawArray(
        np.zeros((1, 128)), mne.create_info(["Cz"], 128, "eeg"), verbose=False
    )
    metadata = []
    for name in ("first", "second"):
        file = source / name / "rest_raw.fif"
        file.parent.mkdir(parents=True)
        raw.save(file, verbose=False)
        row = metadata_for_file(file, source, "folder")
        metadata.append(
            replace(
                row,
                subject=replace(
                    row.subject, value=name, override=name, source="user_override"
                ),
                session=replace(
                    row.session,
                    value="visit-1",
                    override="visit-1",
                    source="user_override",
                ),
            )
        )
    recipe = tmp_path / "same-name.json"
    ImportRecipe(
        recipe_id="same-name",
        interpretation_id="previous",
        source_path=str(source),
        source_kind="folder",
        selected_eeg_files=[row.file for row in metadata],
        skip_labels=True,
        metadata=metadata,
    ).write_json(str(recipe))

    observed = []

    class Review(data_interpretation_preview_dialog.DataInterpretationPreviewDialog):
        def exec(self):
            self._go_to_step(self._step_titles.index("Review Metadata"))
            subjects = []
            for i in range(self.file_tree.topLevelItemCount()):
                row = self.file_tree.topLevelItem(i)
                assert row is not None
                assert row.text(0) == "rest_raw.fif"
                subjects.append(row.text(1))
                if row.text(1) == "second":
                    row.setText(1, "updated")
            observed.append(subjects)
            self._go_to_step(self._step_titles.index("Review and Import"))
            self.save_recipe_check.setChecked(False)
            self.apply_button.click()
            return self.result()

    host, panel, runtime = build_dataset_panel(qtbot)
    _use_preview_dialog(monkeypatch, Review)
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getOpenFileName", lambda *_: (str(recipe), "")
    )
    try:
        panel.action_handler.reload_interpretation_recipe()
        qtbot.waitUntil(lambda: len(host.study.loaded_data_list) == 2, timeout=7000)
        assert sorted(observed[0]) == ["first", "second"]
        assert {raw.get_subject_name() for raw in host.study.loaded_data_list} == {
            "first",
            "updated",
        }
        output = tmp_path / "edited.json"
        assert runtime.execute(
            SaveInterpretationRecipeCommand(recipe_path=str(output))
        ).ok
        assert [raw.get_session_name() for raw in host.study.loaded_data_list] == [
            "visit-1",
            "visit-1",
        ]
        with closing(Session()) as replay:
            replay.load_recipe(output, confirmed=True)
            assert {
                (raw.get_subject_name(), raw.get_session_name())
                for raw in replay.study.loaded_data_list
            } == {("first", "visit-1"), ("updated", "visit-1")}
        choices = choices_from_import_recipe(load_import_recipe(output))
        assert {
            key: fields["subject"]
            for key, fields in choices["metadata_overrides"].items()
        } == {metadata[0].file: "first", metadata[1].file: "updated"}
    finally:
        runtime.close()


@pytest.mark.parametrize("accept_replacement", [False, True])
def test_recipe_remap_requires_review_of_replacement_before_import(
    qtbot, monkeypatch, tmp_path, rest_eeg, accept_replacement
):
    from tests.integration.ui.data_import_wizard_harness import build_dataset_panel

    eeg = rest_eeg
    source = eeg.parent
    previous_eeg = str(source / "missing_raw.fif")
    recipe = tmp_path / "remap.json"
    ImportRecipe(
        recipe_id="moved",
        interpretation_id="previous",
        source_path=str(source),
        source_kind="folder",
        selected_eeg_files=[previous_eeg],
        skip_labels=True,
    ).write_json(str(recipe))

    reviews = []

    class Review(data_interpretation_preview_dialog.DataInterpretationPreviewDialog):
        def exec(self):
            reviews.append(self.decision)
            if len(reviews) == 1:
                self._go_to_step(self._step_titles.index("Review and Import"))
                selector = next(iter(self._eeg_file_remap_widgets.values()))
                assert Path(selector.currentData()) == eeg
                assert self.apply_button.text() == "Apply Remap"
                assert self.apply_button.isEnabled()
                self.apply_button.click()
            else:
                assert (
                    self._step_titles[self.step_stack.currentIndex()]
                    == "Review and Import"
                )
                assert not host.study.loaded_data_list
                assert self.preview["selected_eeg_files"] == [str(eeg)]
                if accept_replacement:
                    assert self.apply_button.isEnabled()
                    self.apply_button.click()
                else:
                    self.reject()
            return self.result()

    host, panel, runtime = build_dataset_panel(qtbot)
    _use_preview_dialog(monkeypatch, Review)
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getOpenFileName", lambda *_: (str(recipe), "")
    )
    try:
        panel.action_handler.reload_interpretation_recipe()
        qtbot.waitUntil(
            lambda: len(reviews) >= 2 or bool(host.study.loaded_data_list), timeout=5000
        )
        assert len(reviews) == 2
        assert reviews[0] == "blocked"
        assert reviews[1] in {"safe", "needs_confirmation"}
        if accept_replacement:
            qtbot.waitUntil(lambda: bool(host.study.loaded_data_list), timeout=5000)
            assert [
                Path(raw.get_filepath()) for raw in host.study.loaded_data_list
            ] == [eeg]
        else:
            assert not host.study.loaded_data_list
            assert runtime.get_interpretation_review()["choices"]["eeg_file_remap"] == {
                previous_eeg: str(eeg)
            }
    finally:
        runtime.close()


def test_changed_choices_repreview_retries_with_receipt_before_validation(
    qtbot, monkeypatch
):
    handler = _real_study_dataset_handler(qtbot)
    coordinator = handler._data_interpretation
    expected_receipt = "preview-receipt-1"
    state = _review_state(publication_generation=22)
    execute = _command_replies(
        monkeypatch,
        _resource_confirmation_result(
            expected_receipt, command_name="preview_interpretation"
        ),
        _success_result("preview_interpretation", candidate=state.candidate),
        _success_result("validate_interpretation", validation_decision=state.decision),
        publication=_review_publication(generation=22, candidate_id="candidate-1"),
    )
    monkeypatch.setattr(
        modal_presentation, "ask_confirmation", lambda *_args, **_kwargs: True
    )

    accepted = []

    def finish(validated):
        accepted.append(validated)
        return InteractionOutcome.accepted("reviewed")

    coordinator._preview_and_validate_interpretation_async(
        choices={"skip_labels": True},
        scan=state.scan,
        identity=state.identity,
        on_validated=finish,
        retry_cancelled=lambda _state: pytest.fail("Unexpected preview cancellation"),
        error_title="Interpretation preview failed",
    )
    qtbot.waitUntil(lambda: bool(accepted), timeout=3000)
    assert accepted == [state]
    initial = PreviewInterpretationCommand(
        scan_id=state.identity.scan_id, choices={"skip_labels": True}
    )
    assert execute.call_args_list == [
        call(initial, expected_publication_generation=22),
        call(
            replace(
                initial,
                resource_preflight_confirmed=True,
                resource_preflight_token=expected_receipt,
            ),
            expected_publication_generation=22,
        ),
        call(
            ValidateInterpretationCommand(candidate_id=state.identity.candidate_id),
            expected_publication_generation=22,
        ),
    ]


@pytest.mark.parametrize(
    ("confirm", "expected_terminal", "expected_status"),
    [
        pytest.param(True, None, "ok", id="standalone-gui-approval"),
        pytest.param(
            True, InteractionCompletionStatus.COMPLETED, "ok", id="handoff-approval"
        ),
        pytest.param(
            False,
            InteractionCompletionStatus.CANCELLED,
            "Dataset import cancelled",
            id="handoff-decline",
        ),
    ],
)
def test_apply_warning_transfers_only_confirmed_receipt_and_settles_once(
    qtbot, monkeypatch, confirm, expected_terminal, expected_status
):
    _window, handler, status = _visible_apply_handler(qtbot)
    messages: list[str] = []
    status.messageChanged.connect(messages.append)
    commands = []
    terminal: list[InteractionCompletionEvent] = []
    expected_receipt = "handoff-receipt"

    def execute(command, *, expected_publication_generation):
        assert expected_publication_generation == 0
        assert isinstance(command, ApplyInterpretationCommand)
        commands.append(
            (command.resource_preflight_confirmed, command.resource_preflight_token)
        )
        if len(commands) == 1:
            return _resource_confirmation_result(expected_receipt)
        return _success_result("apply_interpretation", applied_interpretation={})

    _use_runtime(monkeypatch, SimpleNamespace(execute=execute))
    monkeypatch.setattr(
        modal_presentation, "ask_confirmation", lambda *_args, **_kwargs: confirm
    )
    scope: AbstractContextManager[None] = nullcontext()
    if expected_terminal is not None:
        completion = InteractionCompletionSession(
            request_id="handoff-apply",
            command_name="scan_source",
            on_terminal=terminal.append,
        )
        scope = bind_interaction_completion(completion)

    with scope:
        outcome = _apply_review(handler)
    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(
        lambda: status.currentMessage() == expected_status
        and application_command_registry().active_count(handler.panel) == 0
    )
    if expected_terminal is not None:
        [finished] = terminal
        assert finished.status is expected_terminal
        assert ("ok" if confirm else "cancelled") in finished.message.lower()
    assert messages == [expected_status]
    assert commands == (
        [(False, None), (True, expected_receipt)] if confirm else [(False, None)]
    )


def test_apply_warning_handoff_retry_start_failure_reports_only_failed(
    qtbot,
    monkeypatch,
):
    handler = _real_study_dataset_handler(qtbot)
    terminal: list[InteractionCompletionEvent] = []
    execute = _command_replies(
        monkeypatch, _resource_confirmation_result("start-failure-receipt")
    )
    monkeypatch.setattr(
        modal_presentation,
        "ask_confirmation",
        lambda *_args, **_kwargs: True,
    )
    warning = MagicMock()
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    real_execute_async = application_capabilities.execute_application_command_async

    def _execute_or_reject_retry(context, command, **kwargs):
        if getattr(command, "resource_preflight_confirmed", False):
            return False
        return real_execute_async(context, command, **kwargs)

    monkeypatch.setattr(
        application_capabilities,
        "execute_application_command_async",
        _execute_or_reject_retry,
    )
    completion = InteractionCompletionSession(
        request_id="handoff-start-failed",
        command_name="scan_source",
        on_terminal=terminal.append,
    )

    with bind_interaction_completion(completion):
        outcome = _apply_review(handler)

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: len(terminal) == 1, timeout=2000)

    execute.assert_called_once_with(
        ApplyInterpretationCommand(candidate_id="candidate-1", confirmed=True),
        expected_publication_generation=0,
    )
    assert terminal[0].status is InteractionCompletionStatus.FAILED
    assert terminal[0].message
    assert warning.call_count == 1


def test_apply_resource_callback_is_dropped_after_owner_deletion(
    qtbot, monkeypatch, paused_worker
):
    # The test deletes this owner before the worker returns.
    panel = QWidget()
    cast(Any, panel).study = Study()
    cast(Any, panel).set_busy = lambda _busy: None
    handler = DatasetActionHandler(panel)
    hold, resume_after_heartbeat = paused_worker
    question = MagicMock()

    def execute(command, *, expected_publication_generation):
        assert expected_publication_generation == 0
        assert isinstance(command, ApplyInterpretationCommand)
        hold()
        return _resource_confirmation_result("receipt-deleted")

    _use_runtime(monkeypatch, SimpleNamespace(execute=execute))
    monkeypatch.setattr(modal_presentation, "ask_confirmation", question)
    assert _apply_review(handler).status is InteractionStatus.ACCEPTED

    def delete_owner():
        panel.deleteLater()
        qtbot.waitUntil(lambda: sip.isdeleted(panel))

    resume_after_heartbeat(lambda: question.called, while_paused=delete_owner)
    qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)
    question.assert_not_called()


def test_apply_blocking_resource_result_is_presented_without_resubmit(
    qtbot, monkeypatch
):
    handler = _real_study_dataset_handler(qtbot)
    execute = _command_replies(monkeypatch, _resource_blocking_result())
    critical, question = MagicMock(), MagicMock()
    monkeypatch.setattr(modal_presentation, "show_error", critical)
    monkeypatch.setattr(modal_presentation, "ask_confirmation", question)

    assert _apply_review(handler).status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: critical.called)
    execute.assert_called_once_with(
        ApplyInterpretationCommand(candidate_id="candidate-1", confirmed=True),
        expected_publication_generation=0,
    )
    question.assert_not_called()
    assert critical.call_args.args[1] == "Dataset Resource Check"


def _real_study_dataset_handler(qtbot) -> DatasetActionHandler:
    panel = QWidget()
    qtbot.addWidget(panel)
    cast(Any, panel).study = Study()
    cast(Any, panel).set_busy = lambda _busy: None
    return DatasetActionHandler(panel)


def test_recipe_save_fails_before_chooser_when_review_capability_is_missing(
    qtbot,
    monkeypatch,
):
    handler = _real_study_dataset_handler(qtbot)
    chooser = MagicMock(return_value=("", ""))
    execute = MagicMock()
    warning = MagicMock()
    monkeypatch.setattr(
        application_capabilities,
        "get_application_view_publication",
        lambda *_args: replace(
            _review_publication(interpretation_id="applied"),
            capabilities=CapabilityPolicy({}),
        ),
    )
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", chooser)
    monkeypatch.setattr(
        handler._data_interpretation, "_execute_interpretation_command_async", execute
    )
    monkeypatch.setattr(modal_presentation, "show_warning", warning)

    handler._data_interpretation._save_interpretation_recipe(
        expected_scan_id="scan-1",
        expected_candidate_id="candidate-2",
        expected_interpretation_id="applied",
    )
    chooser.assert_not_called()
    execute.assert_not_called()
    warning.assert_called_once()


def test_recipe_reload_fails_before_chooser_when_product_review_disappears(
    qtbot,
    monkeypatch,
):
    handler = _real_study_dataset_handler(qtbot)
    chooser = MagicMock(return_value=("", ""))
    warning = MagicMock()
    monkeypatch.setattr(
        application_capabilities,
        "get_command_review_context",
        lambda *_args: None,
    )
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", chooser)
    monkeypatch.setattr(modal_presentation, "show_warning", warning)

    handler.reload_interpretation_recipe()

    chooser.assert_not_called()
    warning.assert_called_once()


@pytest.mark.usefixtures("allow_real_modals")
@pytest.mark.parametrize("stage", ["source", "subjects", "save", "reload", "loading"])
@pytest.mark.parametrize("abandon", ["stop", "shutdown"])
def test_abandoned_import_never_dispatches_after_a_modal(
    qtbot, monkeypatch, stage, abandon
) -> None:
    window, handler, _status = _visible_apply_handler(qtbot)
    coordinator = handler._data_interpretation
    session = InteractionCompletionSession(
        request_id="abandoned", command_name="scan_source", on_terminal=MagicMock()
    )
    dispatch = MagicMock(return_value=True)
    monkeypatch.setattr(
        application_capabilities, "execute_application_command_async", dispatch
    )
    publication = _review_publication(interpretation_id="applied")
    monkeypatch.setattr(
        application_capabilities,
        "get_application_view_publication",
        lambda _panel, **_kwargs: publication,
    )

    def stop():
        if abandon == "stop":
            session.cancel("Assistant stopped", notify=False)
        else:
            cast(Any, window)._closing_in_progress = True

    class Chooser(QDialog):
        def __init__(self, parent, **_kwargs):
            super().__init__(parent)

        def exec(self):
            def late_accept():
                stop()
                self.accept()

            QTimer.singleShot(0, late_accept)
            return super().exec()

        def get_result(self):
            if stage == "subjects":
                return ["01"]
            return SimpleNamespace(kind="files", paths=("reviewed.fif",))

    def recipe_path(*_args):
        stop()
        return "import_recipe.json", ""

    with bind_interaction_completion(session):
        if stage == "loading":
            loading_dialog = coordinator._loading_dialog_class()
            show = loading_dialog.show

            def show_then_stop(dialog):
                show(dialog)
                stop()

            monkeypatch.setattr(loading_dialog, "show", show_then_stop)
            outcome = coordinator._start_interpretation_review_async(
                "/data", "file", {}, []
            )
            assert outcome.status is InteractionStatus.CANCELLED
        elif stage == "source":
            monkeypatch.setattr(
                coordinator, "_source_chooser_dialog_class", lambda: Chooser
            )
            assert handler.import_data().status is InteractionStatus.CANCELLED
        elif stage == "subjects":
            monkeypatch.setattr(
                coordinator, "_bids_subject_dialog_class", lambda: Chooser
            )
            outcome = coordinator._present_bids_subject_catalog(
                "/data", {"subjects": ["01"], "eeg_file_count": 1}
            )
            assert outcome.status is InteractionStatus.CANCELLED
        elif stage == "reload":
            monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", recipe_path)
            handler.reload_interpretation_recipe()
        else:
            monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", recipe_path)
            coordinator._save_interpretation_recipe(
                expected_scan_id="scan-1",
                expected_candidate_id="candidate-2",
                expected_interpretation_id="applied",
            )

    assert session.is_terminal or getattr(window, "_closing_in_progress", False)
    dispatch.assert_not_called()
    assert coordinator._loading_session is None


@pytest.mark.parametrize("stage", ["review", "preview", "validate"])
def test_import_dispatch_refusal_dismisses_the_loading_dialog(
    qtbot, monkeypatch, stage
) -> None:
    _window, handler, _status = _visible_apply_handler(qtbot)
    coordinator = handler._data_interpretation
    dialogs: list[QDialog] = []

    def dispatch(_panel, command, *, on_result, **_kwargs):
        if stage == "validate" and isinstance(command, PreviewInterpretationCommand):
            on_result(
                _success_result(
                    "preview_interpretation",
                    candidate={"candidate_id": "candidate-1"},
                    preview={"summary": "ready"},
                )
            )
            return True
        assert command.name.value == f"{stage}_interpretation"
        loading = coordinator._loading_session
        assert loading is not None and loading.dialog.isVisible()
        dialogs.append(loading.dialog)
        return False

    monkeypatch.setattr(
        application_capabilities, "execute_application_command_async", dispatch
    )
    monkeypatch.setattr(
        application_capabilities,
        "get_application_view_publication",
        lambda _panel: _review_publication(candidate_id="candidate-1"),
    )
    warning = MagicMock()
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    if stage == "review":
        coordinator._start_interpretation_review_async("/data", "file", {}, [])
    else:
        coordinator._repreview_interpretation_async(
            source=_ReviewSource("/data", "file"),
            choices={},
            review_state=_review_state(),
            initial_step="Match Labels",
        )

    warning.assert_called_once()
    [dialog] = dialogs
    assert not dialog.isVisible()
    assert coordinator._loading_session is None
