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
from unittest.mock import MagicMock
from weakref import ref

import mne
import numpy as np
import pytest
from PyQt6 import QtCore, QtWidgets, sip
from PyQt6.QtCore import QTimer, pyqtSignal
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
    CommandCapability,
    build_capability_policy,
)
from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
    OwnedWorkKind,
    OwnedWorkRegistry,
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
from XBrainLab.backend.study import Study
from XBrainLab.ui import application_capabilities, async_command_runner
from XBrainLab.ui.application_capabilities import CommandReviewContext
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
)


def _use_runtime_factory(monkeypatch, factory):
    monkeypatch.setattr(
        application_capabilities, "application_ui_runtime", lambda _widget: factory()
    )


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

    def resume_after_heartbeat(completed: Callable[[], bool]):
        qtbot.waitUntil(entered.is_set)
        assert worker_thread is not ui_thread, "Backend work ran on the GUI thread"
        heartbeat = threading.Event()
        QTimer.singleShot(0, heartbeat.set)
        qtbot.waitUntil(heartbeat.is_set)
        assert not completed(), "Completion was delivered while the backend was paused"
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


class _InterpretationReviewRuntime:
    def __init__(
        self,
        publication: ApplicationViewPublication,
        review: dict[str, Any],
    ) -> None:
        self.publication = publication
        self.review = review
        self.view_reads = 0
        self.review_reads = 0

    def get_view_publication(self) -> ApplicationViewPublication:
        self.view_reads += 1
        return self.publication

    def get_interpretation_review(
        self,
        *,
        expected_identity: InterpretationReviewIdentity | None = None,
    ) -> dict[str, Any]:
        self.review_reads += 1
        if expected_identity is not None:
            assert (
                expected_identity.publication_generation == self.publication.generation
            )
        return self.review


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
    _use_runtime_factory(monkeypatch, lambda: service)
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


@pytest.mark.parametrize("validated_candidate", ["candidate-2", "superseded"])
def test_review_current_import_reopens_published_candidate_at_requested_step(
    monkeypatch,
    validated_candidate,
) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    publication = {
        "source_path": "/data/sub-01_task-mi_eeg.edf",
        "source_hint": "file",
        "label_sources": ["/labels/sub-01_events.tsv"],
        "choices": {"label_carrier": "/labels/sub-01_events.tsv"},
        "scan_result": {"scan_id": "scan-1"},
        "candidate": {"candidate_id": "candidate-2"},
        "preview": {"preview_id": "preview-3"},
        "validation_decision": {
            "candidate_id": validated_candidate,
            "decision": "needs_confirmation",
        },
    }
    runtime = _InterpretationReviewRuntime(_review_publication(), publication)
    monkeypatch.setattr(
        application_capabilities,
        "application_ui_runtime",
        lambda _panel: runtime,
    )
    continue_review = MagicMock(return_value=InteractionOutcome.completed("Applied."))
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        continue_review,
    )

    monkeypatch.setattr(modal_presentation, "show_warning", MagicMock())
    outcome = handler.review_current_import(initial_step="Match Labels")

    if validated_candidate != "candidate-2":
        assert outcome.status is InteractionStatus.BLOCKED
        continue_review.assert_not_called()
        return
    assert outcome.status is InteractionStatus.COMPLETED
    continue_review.assert_called_once()
    kwargs = continue_review.call_args.kwargs
    assert kwargs["source_path"] == publication["source_path"]
    assert kwargs["source_hint"] == publication["source_hint"]
    assert kwargs["choices"] == publication["choices"]
    assert kwargs["label_sources"] == publication["label_sources"]
    assert kwargs["initial_step"] == "Match Labels"
    review = kwargs["review_state"]
    assert isinstance(review, _InterpretationReviewState)
    assert review.scan == publication["scan_result"]
    assert review.preview == publication["preview"]
    assert review.candidate == publication["candidate"]
    assert review.identity == InterpretationReviewIdentity(9, "scan-1", "candidate-2")
    assert review.decision == publication["validation_decision"]


def test_review_current_import_opens_identity_checked_runtime_publication(
    monkeypatch,
) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    publication = {
        "source_path": "/data/sub-01_task-mi_eeg.edf",
        "source_hint": "file",
        "label_sources": ["/labels/sub-01_events.tsv"],
        "choices": {},
        "scan_result": {"scan_id": "scan-1"},
        "candidate": {"candidate_id": "candidate-2"},
        "preview": {"preview_id": "preview-3"},
        "validation_decision": {
            "candidate_id": "candidate-2",
            "decision": "safe",
        },
    }
    runtime = _InterpretationReviewRuntime(_review_publication(), publication)
    monkeypatch.setattr(
        application_capabilities,
        "application_ui_runtime",
        lambda _panel: runtime,
    )
    continue_review = MagicMock(return_value=InteractionOutcome.completed("Applied."))
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        continue_review,
    )
    identity = InterpretationReviewIdentity(
        publication_generation=9,
        scan_id="scan-1",
        candidate_id="candidate-2",
    )

    outcome = handler.review_current_import(
        initial_step="Match Labels",
        expected_identity=identity,
    )

    assert outcome.status is InteractionStatus.COMPLETED
    assert runtime.view_reads == 2
    assert runtime.review_reads == 1
    continue_review.assert_called_once()
    assert (
        continue_review.call_args.kwargs["review_state"].identity.publication_generation
        == identity.publication_generation
    )


def test_review_current_import_identity_mismatch_fails_closed(
    monkeypatch,
) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    runtime = _InterpretationReviewRuntime(
        _review_publication(generation=10, candidate_id="candidate-new"),
        {
            "scan_result": {"scan_id": "scan-1"},
            "candidate": {"candidate_id": "candidate-new"},
        },
    )
    monkeypatch.setattr(
        application_capabilities,
        "application_ui_runtime",
        lambda _panel: runtime,
    )
    warning = MagicMock()
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    continue_review = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        continue_review,
    )

    outcome = handler.review_current_import(
        expected_identity=InterpretationReviewIdentity(
            publication_generation=9,
            scan_id="scan-1",
            candidate_id="candidate-2",
        )
    )

    assert outcome.status is InteractionStatus.BLOCKED
    assert "changed" in outcome.message.lower()
    assert runtime.review_reads == 0
    continue_review.assert_not_called()
    warning.assert_called_once()


def test_review_current_import_rejects_identity_change_during_read(
    monkeypatch,
) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    matching = _review_publication()
    changed = _review_publication(generation=10, candidate_id="candidate-new")
    review = {
        "source_path": "/data/sub-01_task-mi_eeg.edf",
        "scan_result": {"scan_id": "scan-1"},
        "candidate": {"candidate_id": "candidate-2"},
        "preview": {},
        "validation_decision": {},
    }

    class _ChangingRuntime(_InterpretationReviewRuntime):
        def get_view_publication(self) -> ApplicationViewPublication:
            self.view_reads += 1
            return matching if self.view_reads == 1 else changed

    runtime = _ChangingRuntime(matching, review)
    monkeypatch.setattr(
        application_capabilities,
        "application_ui_runtime",
        lambda _panel: runtime,
    )
    monkeypatch.setattr(modal_presentation, "show_warning", MagicMock())
    continue_review = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        continue_review,
    )

    outcome = handler.review_current_import(
        expected_identity=InterpretationReviewIdentity(
            publication_generation=9,
            scan_id="scan-1",
            candidate_id="candidate-2",
        )
    )

    assert outcome.status is InteractionStatus.BLOCKED
    assert runtime.view_reads == 2
    assert runtime.review_reads == 1
    continue_review.assert_not_called()


def test_review_current_import_without_runtime_fails_closed(monkeypatch) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    monkeypatch.setattr(
        application_capabilities,
        "application_ui_runtime",
        lambda _panel: None,
    )
    warning = MagicMock()
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    continue_review = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        continue_review,
    )

    outcome = handler.review_current_import(
        expected_identity=InterpretationReviewIdentity(
            publication_generation=9,
            scan_id="scan-1",
            candidate_id="candidate-2",
        )
    )

    assert outcome.status is InteractionStatus.BLOCKED
    assert "unavailable" in outcome.message.lower()
    continue_review.assert_not_called()
    warning.assert_called_once()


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
                        "value_decisions": {
                            "1": {
                                "role": "stimulus",
                                "keep_event": True,
                                "use_as_class": True,
                                "class_name": "Left hand",
                            },
                            "2": {
                                "role": "stimulus",
                                "keep_event": True,
                                "use_as_class": True,
                                "class_name": "Right hand",
                            },
                        },
                    },
                    str(timed_labels): {
                        "label_field": "trial_type",
                        "anchor": "onset",
                        "placement_method": "time_field",
                        "time_model": "seconds",
                        "granularity": "trial",
                        "value_decisions": {
                            "left": {
                                "role": "stimulus",
                                "keep_event": True,
                                "use_as_class": True,
                                "class_name": "Left hand",
                            },
                            "right": {
                                "role": "stimulus",
                                "keep_event": True,
                                "use_as_class": True,
                                "class_name": "Right hand",
                            },
                        },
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


def _resource_confirmation_result(token: str) -> CommandResult:
    message = "Estimated RAM requires confirmation."
    return CommandResult.failure_result(
        command_name="apply_interpretation",
        message=message,
        state=ApplicationStateSnapshot.empty(),
        changed_state=ChangedState(),
        error_type=ErrorType.CONFIRMATION_REQUIRED,
        recoverable=True,
        diagnostics={
            "resource_preflight": {
                "schema_version": 1,
                "risk_level": "warning",
                "requires_confirmation": True,
                "message": message,
                "confirmation_challenge": {
                    "schema_version": 1,
                    "challenge_id": token,
                    "command_name": "apply_interpretation",
                    "scope_fingerprint": "scope-1",
                    "ttl_seconds": 120.0,
                    "candidate_id": "candidate-1",
                    "configuration_fingerprint": None,
                    "preflight_fingerprint": "preflight-1",
                },
            },
        },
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


def _review_resource_confirmation_result(
    challenge_id: str = "review-receipt-1",
    *,
    command_name: str = "review_interpretation",
    challenge_command_name: str | None = None,
) -> CommandResult:
    message = "External label preview may use substantial RAM."
    return CommandResult.failure_result(
        command_name=command_name,
        message=message,
        state=ApplicationStateSnapshot.empty(),
        changed_state=ChangedState(),
        error_type=ErrorType.CONFIRMATION_REQUIRED,
        recoverable=True,
        diagnostics={
            "resource_preflight": {
                "risk_level": "warning",
                "requires_confirmation": True,
                "message": message,
                "confirmation_challenge": {
                    "schema_version": 1,
                    "challenge_id": challenge_id,
                    "command_name": challenge_command_name or command_name,
                    "scope_fingerprint": "scope-1",
                    "ttl_seconds": 120.0,
                    "candidate_id": None,
                    "configuration_fingerprint": "configuration-1",
                    "preflight_fingerprint": "preflight-1",
                },
            },
        },
    )


def _resource_confirmation_without_challenge_result(
    command_name: str,
) -> CommandResult:
    message = "External label preview may use substantial RAM."
    return CommandResult.failure_result(
        command_name=command_name,
        message=message,
        state=ApplicationStateSnapshot.empty(),
        changed_state=ChangedState(),
        error_type=ErrorType.CONFIRMATION_REQUIRED,
        recoverable=True,
        diagnostics={
            "resource_preflight": {
                "schema_version": 1,
                "risk_level": "warning",
                "requires_confirmation": True,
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
    _use_runtime_factory(monkeypatch, lambda: service)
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
        source_path=str(root),
        source_hint="bids",
        choices=choices,
        label_sources=[],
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


def test_label_field_repreview_reopens_match_labels_instead_of_applying(
    monkeypatch,
) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    revised_choices = {
        "label_carrier_choices": {"/data/sub-01_events.tsv": {"label_field": "value"}}
    }

    _submit_preview_dialog(
        monkeypatch,
        {"confirmed": False, "choices": revised_choices, "resume_step": "Match Labels"},
    )
    repreview = MagicMock(
        return_value=InteractionOutcome.accepted("Preview refresh scheduled.")
    )
    apply_review = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation, "_repreview_interpretation_async", repreview
    )
    monkeypatch.setattr(
        handler._data_interpretation,
        "_review_interpretation_for_apply_async",
        apply_review,
    )
    review_state = _review_state()

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source_path="/data",
        source_hint="bids",
        choices={},
        label_sources=[],
        review_state=review_state,
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    repreview.assert_called_once_with(
        source_path="/data",
        source_hint="bids",
        choices=revised_choices,
        label_sources=[],
        review_state=review_state,
        initial_step="Match Labels",
        pending_review_state=None,
    )


def test_complete_match_draft_repreviews_before_first_final_review(monkeypatch) -> None:
    """A Match Labels decision reaches Review only after backend revalidation."""
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    coordinator = handler._data_interpretation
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

    _submit_preview_dialog(
        monkeypatch,
        {"confirmed": True, "choices": choices, "resume_step": "Review and Import"},
    )
    repreview = MagicMock(return_value=InteractionOutcome.accepted("refresh"))
    apply_review = MagicMock()
    monkeypatch.setattr(coordinator, "_repreview_interpretation_async", repreview)
    monkeypatch.setattr(
        coordinator, "_review_interpretation_for_apply_async", apply_review
    )
    review_state = _review_state()

    outcome = coordinator._continue_data_interpretation_import(
        source_path="/data/A01T.gdf",
        source_hint="file",
        choices={},
        label_sources=[],
        review_state=review_state,
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    repreview.assert_called_once_with(
        source_path="/data/A01T.gdf",
        source_hint="file",
        choices=choices,
        label_sources=[],
        review_state=review_state,
        initial_step="Review and Import",
        pending_review_state=None,
    )
    apply_review.assert_not_called()


def test_confirm_import_does_not_mask_owned_status_before_async_revalidation(
    monkeypatch,
) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    revised_choices = {
        "label_carrier_choices": {"/data/sub-01_events.tsv": {"label_field": "value"}}
    }
    statuses: list[tuple[str, int]] = []

    _submit_preview_dialog(monkeypatch, {"confirmed": True, "choices": revised_choices})
    monkeypatch.setattr(
        handler._data_interpretation,
        "_show_status",
        lambda message, timeout_ms=7000: statuses.append((message, timeout_ms)),
    )

    def _start_revalidation(**_kwargs):
        assert statuses == []
        return InteractionOutcome.accepted("Import revalidation scheduled.")

    revalidate = MagicMock(side_effect=_start_revalidation)
    monkeypatch.setattr(
        handler._data_interpretation,
        "_review_interpretation_for_apply_async",
        revalidate,
    )

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source_path="/data",
        source_hint="bids",
        choices={},
        label_sources=[],
        review_state=_review_state(publication_generation=17),
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    assert statuses == []
    revalidate.assert_called_once()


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
        source_path="/data",
        source_hint="bids",
        choices={},
        label_sources=[],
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


def test_confirm_import_revalidation_worker_failure_replaces_preparing_status(
    monkeypatch,
) -> None:
    panel = MagicMock()
    revised_choices = {"class_map": {"1": "Target"}}
    statuses: list[tuple[str, int]] = []
    warning = MagicMock()
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    handler = DatasetActionHandler(panel)

    _submit_preview_dialog(monkeypatch, {"confirmed": True, "choices": revised_choices})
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

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source_path="/data",
        source_hint="file",
        choices={},
        label_sources=[],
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
    statuses: list[tuple[str, int]] = []

    _submit_preview_dialog(monkeypatch, {"confirmed": True, "choices": revised_choices})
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
    monkeypatch.setattr(
        modal_presentation, "ask_confirmation", lambda *_args, **_kwargs: False
    )

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source_path="/data",
        source_hint="file",
        choices={},
        label_sources=[],
        review_state=_review_state(publication_generation=17),
    )
    terminal = execute.call_args.kwargs["on_result"](
        _review_resource_confirmation_result(command_name="preview_interpretation")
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
        "source_path": str(root),
        "source_hint": "bids",
        "label_sources": [],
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


@pytest.mark.parametrize("decision", ["needs_confirmation", "safe"])
def test_final_changed_choices_require_a_fresh_review(
    monkeypatch,
    decision,
) -> None:
    """A stale Confirm never authorizes applying the refreshed choices."""
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
    coordinator = handler._data_interpretation
    previous_state = _review_state(publication_generation=17)
    refreshed_state = _review_state(publication_generation=18)
    if decision == "needs_confirmation":
        refreshed_state = replace(
            refreshed_state,
            decision={
                "candidate_id": "candidate-1",
                "decision": "needs_confirmation",
                "action_items": [
                    {
                        "target_step": "Match Labels",
                        "issue": "Confirm the selected EEG events.",
                        "impact": "Training labels remain ambiguous.",
                        "next_action": "Review Match Labels.",
                        "severity": "needs_confirmation",
                    }
                ],
            },
        )
    choices = {"metadata_overrides": {"A01T.gdf": {"subject": "01"}}}
    reopen = MagicMock(return_value=InteractionOutcome.accepted("review reopened"))
    apply_review = MagicMock()

    def _validate(**kwargs):
        return kwargs["on_validated"](refreshed_state)

    monkeypatch.setattr(
        coordinator, "_preview_and_validate_interpretation_async", _validate
    )
    monkeypatch.setattr(coordinator, "_continue_data_interpretation_import", reopen)
    monkeypatch.setattr(coordinator, "_apply_interpretation_async", apply_review)

    outcome = coordinator._review_interpretation_for_apply_async(
        source_path="/data/A01T.gdf",
        source_hint="file",
        choices=choices,
        validated_choices={},
        label_sources=[],
        review_state=previous_state,
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED
    reopen.assert_called_once_with(
        source_path="/data/A01T.gdf",
        source_hint="file",
        choices=choices,
        label_sources=[],
        review_state=refreshed_state,
        initial_step="Review and Import",
        validated_choices=choices,
    )
    apply_review.assert_not_called()


def test_blocked_review_closes_without_a_second_error_dialog(monkeypatch) -> None:
    panel = MagicMock()
    handler = DatasetActionHandler(panel)

    _submit_preview_dialog(monkeypatch, {"confirmed": False, "choices": {}})
    present_error = MagicMock(
        return_value=(
            "XBrainLab could not prepare the Data Import review. "
            "Reopen the source and try again."
        )
    )
    monkeypatch.setattr(
        import_flow,
        "present_unexpected_error",
        present_error,
    )
    review_state = replace(
        _review_state(),
        decision={
            "candidate_id": "candidate-1",
            "decision": "blocked",
            "blocked_reasons": ["EEG data has not been selected."],
        },
    )

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source_path="/data",
        source_hint="file",
        choices={},
        label_sources=[],
        review_state=review_state,
    )

    assert outcome.status is InteractionStatus.BLOCKED
    present_error.assert_not_called()


def test_choice_repreview_uses_existing_scan_without_rescanning(monkeypatch) -> None:
    handler = DatasetActionHandler(MagicMock())
    _mock_loading_dialog(monkeypatch)
    execute = MagicMock(
        return_value=InteractionOutcome.accepted("Preview refresh scheduled.")
    )
    monkeypatch.setattr(
        handler._data_interpretation, "_execute_interpretation_command_async", execute
    )

    outcome = handler._data_interpretation._repreview_interpretation_async(
        source_path="/data",
        source_hint="bids",
        choices={"label_carrier_choices": {}},
        label_sources=[],
        review_state=_review_state(publication_generation=17),
        initial_step="Match Labels",
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED
    command = execute.call_args.args[0]
    assert isinstance(command, PreviewInterpretationCommand)
    assert command.scan_id == "scan-1"
    assert command.choices == {"label_carrier_choices": {}}
    assert execute.call_args.kwargs["expected_publication_generation"] == 17


@pytest.mark.parametrize(
    ("requested_step", "reopened_step"),
    [("Match Labels", "Review and Import"), ("Load Labels", "Load Labels")],
)
def test_repreview_safe_result_hands_loading_ownership_to_review(
    monkeypatch,
    requested_step,
    reopened_step,
) -> None:
    handler = DatasetActionHandler(MagicMock())
    loading = _mock_loading_dialog(monkeypatch)
    continue_flow = MagicMock(
        return_value=InteractionOutcome.cancelled("Preview closed.")
    )
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        continue_flow,
    )

    def validate(*, on_validated, **_kwargs):
        return on_validated(_review_state(publication_generation=17))

    monkeypatch.setattr(
        handler._data_interpretation,
        "_preview_and_validate_interpretation_async",
        validate,
    )

    outcome = handler._data_interpretation._repreview_interpretation_async(
        source_path="/data",
        source_hint="bids",
        choices={"label_carrier_choices": {}},
        label_sources=[],
        review_state=_review_state(publication_generation=17),
        initial_step=requested_step,
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.CANCELLED
    loading.accept.assert_not_called()
    loading_token = continue_flow.call_args.kwargs["loading_token"]
    assert handler._data_interpretation._loading_session is not None
    assert loading_token is handler._data_interpretation._loading_session.token
    assert continue_flow.call_args.kwargs["initial_step"] == reopened_step


def test_repreview_needs_confirmation_reopens_final_review(monkeypatch) -> None:
    handler = DatasetActionHandler(MagicMock())
    coordinator = handler._data_interpretation
    _mock_loading_dialog(monkeypatch)
    fresh_state = replace(
        _review_state(publication_generation=17),
        decision={
            "candidate_id": "candidate-1",
            "decision": "needs_confirmation",
            "action_items": [
                {
                    "target_step": "Match Labels",
                    "issue": "Confirm the selected class events.",
                    "impact": "Training labels remain ambiguous.",
                    "next_action": "Review Match Labels.",
                    "severity": "needs_confirmation",
                }
            ],
        },
    )
    continue_flow = MagicMock(return_value=InteractionOutcome.cancelled("closed"))
    monkeypatch.setattr(
        coordinator, "_continue_data_interpretation_import", continue_flow
    )
    monkeypatch.setattr(
        coordinator,
        "_preview_and_validate_interpretation_async",
        lambda *, on_validated, **_kwargs: on_validated(fresh_state),
    )

    outcome = coordinator._repreview_interpretation_async(
        source_path="/data/source",
        source_hint="file",
        choices={"class_map": {"1": "10 Hz"}},
        label_sources=[],
        review_state=_review_state(publication_generation=17),
        initial_step="Match Labels",
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.CANCELLED
    assert continue_flow.call_args.kwargs["initial_step"] == "Review and Import"


def test_repreview_fresh_blocked_target_reopens_match_labels_without_apply(
    monkeypatch,
) -> None:
    """Fresh blocked validation must route recovery from backend action items."""
    handler = DatasetActionHandler(MagicMock())
    coordinator = handler._data_interpretation
    _mock_loading_dialog(monkeypatch)
    previous_state = _review_state(publication_generation=17)
    preview_state = _review_state(publication_generation=18)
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
        coordinator,
        "_review_state_from_parts",
        MagicMock(side_effect=[preview_state, blocked_state]),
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
    monkeypatch.setattr(modal_presentation, "show_warning", MagicMock())
    monkeypatch.setattr(modal_presentation, "show_error", MagicMock())

    outcome = coordinator._repreview_interpretation_async(
        source_path="/data/ssvep.bdf",
        source_hint="file",
        choices={"class_map": {"1": "10 Hz"}},
        label_sources=[],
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
        source_path="/data/ssvep.bdf",
        source_hint="file",
        choices={"class_map": {"1": "10 Hz"}},
        label_sources=[],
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
        source_path="/data",
        source_hint="bids",
        choices=choices,
        label_sources=["events.tsv"],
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
    assert continue_flow.call_args.kwargs["label_sources"] == ["events.tsv"]
    assert continue_flow.call_args.kwargs["review_state"].scan == review_state.scan
    assert (
        continue_flow.call_args.kwargs["review_state"].decision == review_state.decision
    )
    assert (
        reopened.call_args.kwargs["cancelled_message"] == "The operation was cancelled."
    )


def test_repreview_cancelled_worker_queues_exact_match_labels_reopen(
    qtbot,
    monkeypatch,
) -> None:
    """A real coordinator must reopen its preserved draft after worker cancellation."""
    window = QMainWindow()
    panel = QWidget(window)
    cancel = QPushButton("Cancel Import", panel)
    qtbot.addWidget(window)
    window.show()
    cast(Any, panel).study = Study()
    cast(Any, panel).main_window = window
    cast(Any, panel).sidebar = SimpleNamespace(
        import_cancel_btn=cancel, update_sidebar=lambda: None
    )
    cast(Any, panel).set_busy = lambda _busy: None
    handler = DatasetActionHandler(panel)
    coordinator = handler._data_interpretation
    worker_started = threading.Event()
    worker_release = threading.Event()
    reopened: list[dict[str, Any]] = []
    commands: list[object] = []

    class _LoadingDialog(QDialog):
        retry_requested = pyqtSignal()

        def __init__(self, parent, *, initial_step="") -> None:
            super().__init__(parent)
            self.initial_step = initial_step
            self.cancelled_by_user = False

        def set_stage(self, _title, _detail) -> None:
            return None

        def show_error(self, _message, *, retry_available=True) -> None:
            del retry_available

    class _ReopenedReview(QDialog):
        def __init__(self, parent, **kwargs) -> None:
            super().__init__(parent)
            reopened.append(kwargs)

        @staticmethod
        def exec() -> int:
            return int(QDialog.DialogCode.Rejected)

        @staticmethod
        def get_result() -> dict[str, Any]:
            return {}

    class _Runtime:
        def __init__(self) -> None:
            self.registry = OwnedWorkRegistry()

        def begin_owned_operation(self, command):
            commands.append(command)
            assert isinstance(command, PreviewInterpretationCommand)
            return self.registry.begin(OwnedWorkKind.IMPORT_REVIEW, cancellable=True)

        def cancel_owned_operation(self, operation_id):
            return self.registry.cancel(operation_id)

        def get_owned_operation(self, operation_id):
            return self.registry.snapshot(operation_id)

        def fail_owned_operation(self, operation_id, *, message):
            return self.registry.fail(operation_id, message=message)

        def execute(
            self,
            command,
            *,
            expected_publication_generation=None,
            operation_id=None,
        ):
            assert isinstance(command, PreviewInterpretationCommand)
            assert expected_publication_generation == 17
            assert operation_id is not None
            worker_started.set()
            assert worker_release.wait(timeout=2.0)
            self.registry.finish_cancelled(operation_id)
            return _cancelled_result("preview_interpretation")

    runtime = _Runtime()
    _use_loading_dialog(monkeypatch, _LoadingDialog)
    _use_preview_dialog(monkeypatch, _ReopenedReview)
    monkeypatch.setattr(
        application_capabilities,
        "application_ui_runtime",
        lambda _context: runtime,
    )
    choices = {
        "label_carrier_choices": {
            "events.tsv": {"label_field": "trial_type", "class_name": "Left"}
        }
    }
    review_state = _review_state(publication_generation=17)
    review_state = replace(
        review_state,
        decision={"candidate_id": "candidate-1", "decision": "safe", "keep": True},
    )

    outcome = coordinator._repreview_interpretation_async(
        source_path="/data/source",
        source_hint="bids",
        choices=choices,
        label_sources=["events.tsv"],
        review_state=review_state,
        initial_step="Match Labels",
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED
    assert worker_started.wait(timeout=1.0)
    assert coordinator._loading_session is not None
    loading = coordinator._loading_session.dialog
    assert isinstance(loading, _LoadingDialog)
    loading.cancelled_by_user = True
    loading.reject()
    worker_release.set()

    qtbot.waitUntil(lambda: len(reopened) == 1, timeout=2_000)
    assert [type(command) for command in commands] == [PreviewInterpretationCommand]
    assert reopened[0]["initial_step"] == "Match Labels"
    assert reopened[0]["choices"] == choices
    assert reopened[0]["scan_result"] == review_state.scan
    assert reopened[0]["validation_decision"] == review_state.decision


def test_apply_uses_the_generation_reviewed_by_the_user(qtbot, monkeypatch):
    handler = _real_study_dataset_handler(qtbot)
    observed_generations: list[int | None] = []

    class _Service:
        def execute(
            self,
            command,
            *,
            expected_publication_generation=None,
        ):
            assert isinstance(command, ApplyInterpretationCommand)
            observed_generations.append(expected_publication_generation)
            return _success_result(
                "apply_interpretation",
                applied_interpretation={},
            )

    _use_runtime_factory(monkeypatch, _Service)

    outcome = handler._data_interpretation._apply_interpretation_async(
        _review_state(publication_generation=17),
        {"confirmed": True, "save_recipe": False},
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: observed_generations == [17], timeout=1000)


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
def test_chained_recipe_save_retries_only_same_interpretation_after_stale(
    monkeypatch,
    completion_point: str,
    identity_changes: bool,
    retry_stales: bool,
    expected_generations: list[int],
) -> None:
    """Only advisory BIDS publication drift may retry the chained recipe save."""
    handler = DatasetActionHandler(MagicMock())
    coordinator = handler._data_interpretation
    current = {
        "publication": _review_publication(
            generation=5,
            scan_id="scan-1",
            candidate_id="candidate-1",
            interpretation_id="interpretation-1",
            montage_preparation_state="pending",
        )
    }
    save_generations: list[int | None] = []
    saved_paths: list[str | None] = []
    warning = MagicMock()

    def _settle_montage() -> None:
        current["publication"] = _review_publication(
            generation=6,
            scan_id="scan-2" if identity_changes else "scan-1",
            candidate_id="candidate-2" if identity_changes else "candidate-1",
            interpretation_id=(
                "interpretation-2" if identity_changes else "interpretation-1"
            ),
            montage_preparation_state="ready",
        )

    def _choose_recipe_path(*_args, **_kwargs) -> tuple[str, str]:
        if completion_point == "chooser":
            _settle_montage()
        return "/tmp/import_recipe.json", ""

    def _execute(
        command, *, on_result, expected_publication_generation=None, **_kwargs
    ):
        if isinstance(command, ApplyInterpretationCommand):
            if completion_point == "before-chooser":
                _settle_montage()
            on_result(
                _success_result(
                    "apply_interpretation",
                    applied_interpretation={"interpretation_id": "interpretation-1"},
                )
            )
        else:
            save_generations.append(expected_publication_generation)
            if completion_point == "admission" and len(save_generations) == 1:
                _settle_montage()
            if expected_publication_generation != current["publication"].generation or (
                retry_stales and len(save_generations) == 2
            ):
                on_result(
                    SimpleNamespace(
                        failed=True,
                        message="Workflow state changed while this confirmed action was pending.",
                        diagnostics={"stale_publication": True},
                    )
                )
            else:
                saved_paths.append(command.recipe_path)
                on_result(_success_result("save_interpretation_recipe"))
        return InteractionOutcome.accepted("scheduled")

    chooser = MagicMock(side_effect=_choose_recipe_path)
    monkeypatch.setattr(
        application_capabilities,
        "get_application_view_publication",
        lambda _panel: current["publication"],
    )
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", chooser)
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    monkeypatch.setattr(coordinator, "_execute_interpretation_command_async", _execute)

    outcome = coordinator._apply_interpretation_async(
        _review_state(publication_generation=5),
        {"confirmed": True, "save_recipe": True},
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    assert chooser.call_count == int(completion_point != "before-chooser")
    assert save_generations == expected_generations
    assert saved_paths == (
        ["/tmp/import_recipe.json"] if not identity_changes and not retry_stales else []
    )
    assert warning.call_count == int(identity_changes or retry_stales)
    if identity_changes or retry_stales:
        assert warning.call_args.args[1] == "Review Recipe Save Again"


def test_chained_recipe_save_stale_retry_keeps_interaction_session_open(
    qtbot,
    monkeypatch,
) -> None:
    """The first stale callback hands off to the retry instead of failing UI handoff."""
    handler = _real_study_dataset_handler(qtbot)
    coordinator = handler._data_interpretation
    current = {
        "publication": _review_publication(
            generation=5,
            scan_id="scan-1",
            candidate_id="candidate-1",
            interpretation_id="interpretation-1",
            montage_preparation_state="pending",
        )
    }
    save_generations: list[int | None] = []
    terminal: list[InteractionCompletionEvent] = []
    warning = MagicMock()

    class _Service:
        def execute(
            self,
            command,
            *,
            expected_publication_generation=None,
        ):
            if isinstance(command, ApplyInterpretationCommand):
                return _success_result(
                    "apply_interpretation",
                    applied_interpretation={"interpretation_id": "interpretation-1"},
                )
            assert isinstance(command, SaveInterpretationRecipeCommand)
            save_generations.append(expected_publication_generation)
            if len(save_generations) == 1:
                current["publication"] = _review_publication(
                    generation=6,
                    scan_id="scan-1",
                    candidate_id="candidate-1",
                    interpretation_id="interpretation-1",
                    montage_preparation_state="ready",
                )
                return CommandResult.failure_result(
                    command_name="save_interpretation_recipe",
                    message=(
                        "Workflow state changed while this confirmed action was "
                        "pending."
                    ),
                    state=ApplicationStateSnapshot.empty(),
                    changed_state=ChangedState(),
                    error_type=ErrorType.PRECONDITION,
                    recoverable=True,
                    diagnostics={"stale_publication": True},
                )
            return _success_result("save_interpretation_recipe")

    monkeypatch.setattr(
        application_capabilities,
        "get_application_view_publication",
        lambda _panel: current["publication"],
    )
    monkeypatch.setattr(
        QtWidgets.QFileDialog,
        "getSaveFileName",
        lambda *_args, **_kwargs: ("/tmp/import_recipe.json", ""),
    )
    monkeypatch.setattr(modal_presentation, "show_warning", warning)
    _use_runtime_factory(monkeypatch, _Service)
    completion = InteractionCompletionSession(
        request_id="bids-recipe-save-retry",
        command_name="apply_interpretation",
        on_terminal=terminal.append,
    )

    with bind_interaction_completion(completion):
        outcome = coordinator._apply_interpretation_async(
            _review_state(publication_generation=5),
            {"confirmed": True, "save_recipe": True},
        )

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: len(terminal) == 1, timeout=2_000)
    assert save_generations == [5, 6]
    assert terminal[0].status is InteractionCompletionStatus.COMPLETED
    assert warning.call_count == 0


def test_apply_leaves_in_flight_status_to_owned_operation_presenter(monkeypatch):
    panel = MagicMock()
    handler = DatasetActionHandler(panel)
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

    outcome = handler._data_interpretation._apply_interpretation_async(
        _review_state(publication_generation=17),
        {"confirmed": True, "save_recipe": False},
    )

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
    critical = MagicMock()
    monkeypatch.setattr(modal_presentation, "show_error", critical)

    outcome = handler._data_interpretation._apply_interpretation_async(
        _review_state(publication_generation=17),
        {"confirmed": True, "save_recipe": False},
    )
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
    present_error = MagicMock()
    monkeypatch.setattr(
        import_flow,
        "present_unexpected_error",
        present_error,
    )

    outcome = handler._data_interpretation._apply_interpretation_async(
        _review_state(),
        {"confirmed": True, "save_recipe": False},
    )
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

    outcome = handler._data_interpretation._apply_interpretation_async(
        _review_state(),
        {"confirmed": True, "save_recipe": False},
    )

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
    _use_runtime_factory(monkeypatch, lambda: runtime)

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
                source_path="/data",
                source_hint="file",
                choices={},
                label_sources=[],
                review_state=_review_state(),
            )
        applying = stage == "apply"
        result = (
            _resource_confirmation_result("receipt")
            if applying
            else _review_resource_confirmation_result()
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
        source_path="/bids/MNE-BIDS-example",
        source_hint="bids",
        choices={},
        label_sources=[],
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


def test_real_study_command_returns_immediately_and_continues_on_result(
    qtbot,
    monkeypatch,
    paused_worker,
):
    panel = QWidget()
    qtbot.addWidget(panel)
    cast(Any, panel).study = Study()
    busy_states: list[bool] = []
    cast(Any, panel).set_busy = lambda busy: busy_states.append(bool(busy))
    handler = DatasetActionHandler(panel)
    hold_worker, resume_after_heartbeat = paused_worker
    results: list[CommandResult] = []
    expected = _success_result("query_state")

    class _Service:
        def execute(self, command):
            assert isinstance(command, QueryStateCommand)
            hold_worker()
            return expected

    _use_runtime_factory(monkeypatch, _Service)

    started = handler._data_interpretation._execute_interpretation_command_async(
        QueryStateCommand(),
        on_result=results.append,
        error_title="Review failed",
    )

    assert started is not None
    assert started.status is InteractionStatus.ACCEPTED

    resume_after_heartbeat(lambda: bool(results))
    qtbot.waitUntil(lambda: results == [expected], timeout=1000)

    assert busy_states == [True, False]
    assert application_command_registry().active_count(panel) == 0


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


def test_worker_exception_cleans_up_and_reports_without_nested_wait(
    qtbot,
    monkeypatch,
):
    panel = QWidget()
    qtbot.addWidget(panel)
    cast(Any, panel).study = Study()
    cast(Any, panel).set_busy = MagicMock()
    handler = DatasetActionHandler(panel)

    class _Service:
        def execute(self, _command):
            raise RuntimeError("scan failed")

    _use_runtime_factory(monkeypatch, _Service)
    present_error = MagicMock(
        return_value=(
            "XBrainLab could not prepare the Data Import review. "
            "Reopen the source and try again."
        )
    )
    monkeypatch.setattr(
        import_flow,
        "present_unexpected_error",
        present_error,
    )

    outcome = handler._data_interpretation._execute_interpretation_command_async(
        QueryStateCommand(),
        on_result=MagicMock(),
        error_title="Review failed",
    )
    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED

    qtbot.waitUntil(lambda: present_error.call_count == 1, timeout=1000)
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=1000,
    )
    assert present_error.call_args.args[1].value.title == "Interpretation review failed"
    assert present_error.return_value == (
        "XBrainLab could not prepare the Data Import review. "
        "Reopen the source and try again."
    )
    assert cast(Any, panel).set_busy.call_args_list == [((True,),), ((False,),)]


def test_save_recipe_keeps_gui_responsive_until_worker_finishes(
    qtbot,
    monkeypatch,
    paused_worker,
):
    handler = _real_study_dataset_handler(qtbot)
    hold_worker, resume_after_heartbeat = paused_worker
    expected = _success_result("save_interpretation_recipe")

    class _Service:
        def execute(
            self,
            command,
            *,
            expected_publication_generation=None,
        ):
            assert isinstance(command, SaveInterpretationRecipeCommand)
            assert expected_publication_generation == 13
            hold_worker()
            return expected

    _use_runtime_factory(monkeypatch, _Service)
    monkeypatch.setattr(
        application_capabilities,
        "get_application_view_publication",
        lambda _panel: _review_publication(generation=13, interpretation_id="applied"),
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


def test_review_flow_uses_slow_worker_without_blocking_gui(
    qtbot, monkeypatch, paused_worker
):
    panel = QWidget()
    qtbot.addWidget(panel)
    cast(Any, panel).study = Study()
    cast(Any, panel).set_busy = lambda _busy: None
    loading_dialogs: list[Any] = []

    class _LoadingDialog:
        def __init__(self, _parent, *, initial_step=""):
            self.initial_step = initial_step
            self.visible = False
            self.closed = False
            self.cancelled_by_user = False
            self.rejected = SimpleNamespace(connect=lambda _callback: None)
            self.retry_requested = SimpleNamespace(connect=lambda _callback: None)
            loading_dialogs.append(self)

        def show(self):
            self.visible = True

        def close(self):
            self.visible = False
            self.closed = True

        def accept(self):
            self.visible = False
            self.closed = True

        def deleteLater(self):
            return None

        def set_stage(self, _title, _detail):
            return None

        def show_error(self, _message, *, retry_available=True):
            return None

    handler = DatasetActionHandler(panel)
    _use_loading_dialog(monkeypatch, _LoadingDialog)
    statuses: list[str] = []
    monkeypatch.setattr(handler._data_interpretation, "_show_status", statuses.append)
    continue_flow = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        continue_flow,
    )
    hold_worker, resume_after_heartbeat = paused_worker
    result = _successful_review_result()

    class _Service:
        def execute(self, command):
            assert isinstance(command, ReviewInterpretationCommand)
            hold_worker()
            return result

        def get_view_publication(self):
            return _review_publication(candidate_id="candidate-1")

    _use_runtime_factory(monkeypatch, _Service)

    started = handler._data_interpretation._start_interpretation_review_async(
        "/tmp/sub-01_raw.fif",
        "auto",
        {},
        [],
    )

    assert started is not None
    assert started.status is InteractionStatus.ACCEPTED
    assert statuses == ["Preparing selected EEG data..."]
    assert len(loading_dialogs) == 1
    assert loading_dialogs[0].visible is True

    assert handler._data_interpretation._loading_session is not None
    loading_token = handler._data_interpretation._loading_session.token
    resume_after_heartbeat(lambda: continue_flow.called)
    qtbot.waitUntil(lambda: continue_flow.call_count == 1, timeout=1000)
    assert loading_dialogs[0].closed is False
    assert continue_flow.call_args.kwargs["loading_token"] is loading_token
    assert statuses == ["Preparing selected EEG data...", "Import review ready."]
    handler._data_interpretation._close_loading_dialog(loading_token)


def test_review_keeps_atomic_loading_ownership_across_slow_preview_construction(
    qtbot,
    monkeypatch,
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
            assert progress.property("operationId") == "review-operation-1"
            time.sleep(5.1)
            assert handler._data_interpretation._loading_session is session
            assert loading is session.dialog
            assert loading.isVisible()
            assert progress.property("operationId") == "review-operation-1"

        def exec(self) -> int:
            assert self.isVisible()
            self.reject()
            result = self.result()
            preview_results.append(int(result))
            return result

        @staticmethod
        def get_result() -> dict[str, Any]:
            return {}

    result = _successful_review_result()

    class _Service:
        @staticmethod
        def begin_owned_operation(command):
            assert isinstance(command, ReviewInterpretationCommand)
            return SimpleNamespace(operation_id="review-operation-1")

        @staticmethod
        def get_owned_operation(operation_id):
            assert operation_id == "review-operation-1"
            return SimpleNamespace(
                phase=SimpleNamespace(value="running"),
                stage="Building import review",
                completed=None,
                total=None,
                cancel_requested=False,
                cancellable=True,
            )

        @staticmethod
        def cancel_owned_operation(_operation_id):
            return True

        @staticmethod
        def fail_owned_operation(operation_id, *, message):
            raise AssertionError((operation_id, message))

        @staticmethod
        def execute(
            command,
            *,
            expected_publication_generation=None,
            operation_id=None,
        ):
            assert isinstance(command, ReviewInterpretationCommand)
            assert expected_publication_generation is None
            assert operation_id == "review-operation-1"
            return result

        @staticmethod
        def get_view_publication():
            return _review_publication(candidate_id="candidate-1")

    _use_preview_dialog(monkeypatch, _SlowPreviewDialog)
    _use_runtime_factory(monkeypatch, _Service)

    outcome = handler._data_interpretation._start_interpretation_review_async(
        "/tmp/sub-01_raw.fif",
        "auto",
        {},
        [],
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
        source_path="/data",
        source_hint="bids",
        choices={},
        label_sources=[],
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
        source_path="/data",
        source_hint="bids",
        choices={},
        label_sources=[],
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

    assert handler._data_interpretation._loading_dialog_is_active(token)
    assert dialog.parentWidget() is top_level
    assert dialog.isEnabled()
    assert dialog.cancel_button.isEnabled()

    handler._data_interpretation._close_loading_dialog(token)


def test_cancelled_review_loading_does_not_reopen_wizard(qtbot, monkeypatch):
    panel = QWidget()
    qtbot.addWidget(panel)
    cast(Any, panel).study = Study()
    cast(Any, panel).set_busy = lambda _busy: None
    handler = DatasetActionHandler(panel)
    continue_flow = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        continue_flow,
    )
    worker_started = threading.Event()
    worker_release = threading.Event()
    result = _successful_review_result()
    cancelled_operations: list[str] = []

    class _Service:
        def begin_owned_operation(self, command):
            assert isinstance(command, ReviewInterpretationCommand)
            return SimpleNamespace(operation_id="review-operation-1")

        def cancel_owned_operation(self, operation_id):
            cancelled_operations.append(operation_id)
            return True

        def get_owned_operation(self, operation_id):
            assert operation_id == "review-operation-1"
            return SimpleNamespace(
                phase=SimpleNamespace(value="running"),
                stage="Reading BIDS events",
                completed=2,
                total=5,
                cancel_requested=False,
            )

        def fail_owned_operation(self, operation_id, *, message):
            raise AssertionError((operation_id, message))

        def execute(
            self,
            command,
            *,
            expected_publication_generation=None,
            operation_id=None,
        ):
            assert isinstance(command, ReviewInterpretationCommand)
            assert expected_publication_generation is None
            assert operation_id == "review-operation-1"
            worker_started.set()
            assert worker_release.wait(timeout=2.0)
            return result

        def get_view_publication(self):
            return _review_publication(candidate_id="candidate-1")

    class _Signal:
        def __init__(self):
            self.callback = None

        def connect(self, callback):
            self.callback = callback

        def emit(self):
            if self.callback is not None:
                self.callback()

    class _LoadingDialog:
        def __init__(self, _parent, *, initial_step=""):
            self.initial_step = initial_step
            self.cancelled_by_user = False
            self.stages: list[tuple[str, str]] = []
            self.rejected = _Signal()
            self.retry_requested = _Signal()

        def show(self):
            return None

        def close(self):
            return None

        def accept(self):
            return None

        def deleteLater(self):
            return None

        def set_stage(self, _title, _detail):
            self.stages.append((_title, _detail))

        def show_error(self, _message, *, retry_available=True):
            return None

    _use_loading_dialog(monkeypatch, _LoadingDialog)
    _use_runtime_factory(monkeypatch, _Service)

    outcome = handler._data_interpretation._start_interpretation_review_async(
        "/tmp/sub-01_raw.fif",
        "auto",
        {},
        [],
    )

    try:
        assert outcome is not None
        assert worker_started.wait(timeout=1.0)
        assert application_command_registry().active_count(panel) == 1
        assert handler._data_interpretation._loading_session is not None
        loading = handler._data_interpretation._loading_session.dialog
        loading.cancelled_by_user = True
        loading.rejected.emit()
        assert cancelled_operations == ["review-operation-1"]
    finally:
        worker_release.set()
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=2000,
    )
    assert continue_flow.call_count == 0


def test_review_warning_confirmation_retries_before_opening_preview(
    qtbot,
    monkeypatch,
):
    handler = _real_study_dataset_handler(qtbot)
    continue_flow = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        continue_flow,
    )
    commands: list[ReviewInterpretationCommand] = []
    expected_receipt = "review-receipt-1"
    success = _successful_review_result()

    class _Service:
        def execute(self, command):
            assert isinstance(command, ReviewInterpretationCommand)
            commands.append(command)
            return (
                _review_resource_confirmation_result(expected_receipt)
                if len(commands) == 1
                else success
            )

        def get_view_publication(self):
            return _review_publication(candidate_id="candidate-1")

    _use_runtime_factory(monkeypatch, _Service)
    monkeypatch.setattr(
        modal_presentation,
        "ask_confirmation",
        lambda *_args, **_kwargs: True,
    )
    single_shot = MagicMock(side_effect=lambda _delay, callback: callback())
    monkeypatch.setattr(QtCore.QTimer, "singleShot", single_shot)

    outcome = handler._data_interpretation._start_interpretation_review_async(
        "/tmp/sub-01_raw.fif",
        "auto",
        {},
        ["/tmp/sub-01_events.tsv"],
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: len(commands) == 2, timeout=2000)
    qtbot.waitUntil(lambda: continue_flow.call_count == 1, timeout=2000)
    assert commands[0].resource_preflight_confirmed is False
    assert commands[1].resource_preflight_confirmed is True
    assert commands[1].resource_preflight_token == expected_receipt
    assert single_shot.call_count == 0
    continue_flow.assert_called_once()
    assert continue_flow.call_args.kwargs["source_path"] == "/tmp/sub-01_raw.fif"
    assert continue_flow.call_args.kwargs["label_sources"] == ["/tmp/sub-01_events.tsv"]


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(
            _resource_confirmation_without_challenge_result("review_interpretation"),
            id="missing-challenge",
        ),
        pytest.param(
            _review_resource_confirmation_result(
                challenge_command_name="preview_interpretation"
            ),
            id="wrong-command",
        ),
        pytest.param(
            _resource_blocking_result("review_interpretation"), id="blocking-resource"
        ),
    ],
)
def test_review_cannot_retry_without_an_applicable_challenge(
    response,
    qtbot,
    monkeypatch,
):
    handler = _real_study_dataset_handler(qtbot)
    commands: list[ReviewInterpretationCommand] = []
    continue_flow = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        continue_flow,
    )

    class _Service:
        def execute(self, command):
            assert isinstance(command, ReviewInterpretationCommand)
            commands.append(command)
            return response

    _use_runtime_factory(monkeypatch, _Service)
    question = MagicMock()
    critical = MagicMock()
    monkeypatch.setattr(modal_presentation, "ask_confirmation", question)
    monkeypatch.setattr(modal_presentation, "show_error", critical)

    outcome = handler._data_interpretation._start_interpretation_review_async(
        "/tmp/sub-01_raw.fif",
        "auto",
        {},
        [],
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: critical.call_count == 1, timeout=2000)
    assert len(commands) == 1
    assert question.call_count == 0
    assert continue_flow.call_count == 0


def test_reload_warning_confirmation_retries_with_receipt_and_same_continuation(
    qtbot,
    monkeypatch,
):
    handler = _real_study_dataset_handler(qtbot)
    continue_reload = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_reloaded_interpretation_recipe",
        continue_reload,
    )
    monkeypatch.setattr(
        QtWidgets.QFileDialog,
        "getOpenFileName",
        lambda *_args: ("/tmp/import_recipe.json", ""),
    )
    expected_receipt = "reload-receipt-1"
    commands: list[ReloadInterpretationRecipeCommand] = []
    success = _success_result("reload_interpretation_recipe")

    class _Service:
        def execute(
            self,
            command,
            *,
            expected_publication_generation=None,
        ):
            assert isinstance(command, ReloadInterpretationRecipeCommand)
            assert expected_publication_generation == 21
            commands.append(command)
            return (
                _review_resource_confirmation_result(
                    expected_receipt,
                    command_name="reload_interpretation_recipe",
                )
                if len(commands) == 1
                else success
            )

    _use_runtime_factory(monkeypatch, _Service)
    monkeypatch.setattr(
        application_capabilities,
        "get_command_review_context",
        lambda *_args, **_kwargs: CommandReviewContext(
            capability=CommandCapability(
                command_name="reload_interpretation_recipe",
                enabled=True,
            ),
            publication_generation=21,
        ),
    )
    monkeypatch.setattr(
        modal_presentation,
        "ask_confirmation",
        lambda *_args, **_kwargs: True,
    )
    single_shot = MagicMock(side_effect=lambda _delay, callback: callback())
    monkeypatch.setattr(QtCore.QTimer, "singleShot", single_shot)

    handler.reload_interpretation_recipe()

    qtbot.waitUntil(lambda: len(commands) == 2, timeout=2000)
    qtbot.waitUntil(lambda: continue_reload.call_count == 1, timeout=2000)
    assert commands[1].resource_preflight_confirmed is True
    assert commands[1].resource_preflight_token == expected_receipt
    assert single_shot.call_count == 0


def test_restore_labels_in_skipped_recipe_reopens_original_source_before_apply(
    qtbot, monkeypatch, tmp_path: Path
) -> None:
    from tests.integration.ui.data_import_wizard_harness import build_dataset_panel
    from XBrainLab.backend.load_data.metadata import (
        file_metadata_from_dict,
    )
    from XBrainLab.backend.load_data.recipe import ImportRecipe
    from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
        DataInterpretationPreviewDialog,
    )

    source = tmp_path / "recordings"
    source.mkdir()
    eeg = source / "sub-01_task-rest_raw.fif"
    mne.io.RawArray(
        np.zeros((1, 128)),
        mne.create_info(["Cz"], sfreq=128, ch_types="eeg"),
        verbose=False,
    ).save(eeg, verbose=False)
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
    from XBrainLab.backend.load_data.metadata import metadata_for_file
    from XBrainLab.backend.load_data.recipe import (
        ImportRecipe,
        choices_from_import_recipe,
        load_import_recipe,
    )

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
    qtbot, monkeypatch, tmp_path, accept_replacement
):
    from tests.integration.ui.data_import_wizard_harness import build_dataset_panel
    from XBrainLab.backend.load_data.recipe import ImportRecipe

    source = tmp_path / "recordings"
    source.mkdir()
    eeg = source / "sub-01_task-rest_raw.fif"
    mne.io.RawArray(
        np.zeros((1, 128)),
        mne.create_info(["Cz"], sfreq=128, ch_types="eeg"),
        verbose=False,
    ).save(eeg, verbose=False)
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
    commands = []
    state = _review_state(publication_generation=22)

    class Service:
        def execute(self, command, *, expected_publication_generation=None):
            assert expected_publication_generation == 22
            commands.append(command)
            if len(commands) == 1:
                return _review_resource_confirmation_result(
                    expected_receipt, command_name="preview_interpretation"
                )
            if isinstance(command, PreviewInterpretationCommand):
                return _success_result(
                    "preview_interpretation", candidate=state.candidate
                )
            assert isinstance(command, ValidateInterpretationCommand)
            return _success_result(
                "validate_interpretation", validation_decision=state.decision
            )

    _use_runtime_factory(monkeypatch, Service)
    monkeypatch.setattr(coordinator, "_review_state_from_parts", lambda **_: state)
    monkeypatch.setattr(
        modal_presentation, "ask_confirmation", lambda *_args, **_kwargs: True
    )

    accepted = []

    def finish(validated):
        accepted.append(validated)
        return InteractionOutcome.accepted("reviewed")

    coordinator._preview_and_validate_interpretation_async(
        choices={"skip_labels": True},
        review_state=state,
        on_validated=finish,
        retry_cancelled=lambda _state: pytest.fail("Unexpected preview cancellation"),
        error_title="Interpretation preview failed",
    )
    qtbot.waitUntil(lambda: bool(accepted), timeout=3000)
    assert accepted == [state]
    assert [type(command) for command in commands] == [
        PreviewInterpretationCommand,
        PreviewInterpretationCommand,
        ValidateInterpretationCommand,
    ]
    assert commands[1].resource_preflight_confirmed is True
    assert commands[1].resource_preflight_token == expected_receipt
    assert commands[2].candidate_id == state.identity.candidate_id


def test_reload_recipe_uses_slow_worker_without_blocking_gui(
    qtbot, monkeypatch, paused_worker
):
    handler = _real_study_dataset_handler(qtbot)
    continue_reload = MagicMock()
    monkeypatch.setattr(
        handler._data_interpretation,
        "_continue_reloaded_interpretation_recipe",
        continue_reload,
    )
    monkeypatch.setattr(
        QtWidgets.QFileDialog,
        "getOpenFileName",
        lambda *_args: ("/tmp/import_recipe.json", ""),
    )
    hold_worker, resume_after_heartbeat = paused_worker
    result = _success_result("reload_interpretation_recipe")

    class _Service:
        def execute(
            self,
            command,
            *,
            expected_publication_generation=None,
        ):
            assert isinstance(command, ReloadInterpretationRecipeCommand)
            assert expected_publication_generation == 23
            hold_worker()
            return result

    _use_runtime_factory(monkeypatch, _Service)
    monkeypatch.setattr(
        application_capabilities,
        "get_command_review_context",
        lambda *_args, **_kwargs: CommandReviewContext(
            capability=CommandCapability(
                command_name="reload_interpretation_recipe",
                enabled=True,
            ),
            publication_generation=23,
        ),
    )

    handler.reload_interpretation_recipe()

    resume_after_heartbeat(lambda: continue_reload.called)
    qtbot.waitUntil(lambda: continue_reload.call_count == 1, timeout=1000)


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

    _use_runtime_factory(monkeypatch, lambda: SimpleNamespace(execute=execute))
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
        outcome = handler._data_interpretation._apply_interpretation_async(
            _review_state(),
            {"confirmed": True, "save_recipe": False},
        )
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
    commands: list[ApplyInterpretationCommand] = []
    terminal: list[InteractionCompletionEvent] = []

    class _Service:
        def execute(self, command, *, expected_publication_generation):
            assert expected_publication_generation == 0
            assert isinstance(command, ApplyInterpretationCommand)
            commands.append(command)
            return _resource_confirmation_result("start-failure-receipt")

    _use_runtime_factory(monkeypatch, _Service)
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
        outcome = handler._data_interpretation._apply_interpretation_async(
            _review_state(),
            {"confirmed": True, "save_recipe": False},
        )

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: len(terminal) == 1, timeout=2000)

    assert len(commands) == 1
    assert terminal[0].status is InteractionCompletionStatus.FAILED
    assert terminal[0].message
    assert warning.call_count == 1


def test_apply_resource_callback_is_dropped_after_owner_deletion(qtbot, monkeypatch):
    panel = QWidget()
    cast(Any, panel).study = Study()
    cast(Any, panel).set_busy = lambda _busy: None
    handler = DatasetActionHandler(panel)
    worker_started = threading.Event()
    worker_release = threading.Event()
    question = MagicMock()

    class _Service:
        def execute(self, command, *, expected_publication_generation):
            assert expected_publication_generation == 0
            assert isinstance(command, ApplyInterpretationCommand)
            worker_started.set()
            assert worker_release.wait(timeout=2.0)
            return _resource_confirmation_result("receipt-deleted")

    _use_runtime_factory(monkeypatch, _Service)
    monkeypatch.setattr(modal_presentation, "ask_confirmation", question)

    outcome = handler._data_interpretation._apply_interpretation_async(
        _review_state(),
        {"confirmed": True, "save_recipe": False},
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    assert worker_started.wait(timeout=1.0)

    panel.deleteLater()
    qtbot.waitUntil(lambda: sip.isdeleted(panel), timeout=1000)
    worker_release.set()
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=2000,
    )
    assert question.call_count == 0


def test_apply_blocking_resource_result_is_presented_without_resubmit(
    qtbot,
    monkeypatch,
):
    handler = _real_study_dataset_handler(qtbot)
    commands: list[ApplyInterpretationCommand] = []

    class _Service:
        def execute(self, command, *, expected_publication_generation):
            assert expected_publication_generation == 0
            assert isinstance(command, ApplyInterpretationCommand)
            commands.append(command)
            return _resource_blocking_result()

    _use_runtime_factory(monkeypatch, _Service)
    critical = MagicMock()
    question = MagicMock()
    monkeypatch.setattr(modal_presentation, "show_error", critical)
    monkeypatch.setattr(modal_presentation, "ask_confirmation", question)

    outcome = handler._data_interpretation._apply_interpretation_async(
        _review_state(),
        {"confirmed": True, "save_recipe": False},
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: critical.call_count == 1, timeout=1000)
    assert len(commands) == 1
    assert question.call_count == 0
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
            source_path="/data",
            source_hint="file",
            choices={},
            label_sources=[],
            review_state=_review_state(),
            initial_step="Match Labels",
        )

    warning.assert_called_once()
    [dialog] = dialogs
    assert not dialog.isVisible()
    assert coordinator._loading_session is None
