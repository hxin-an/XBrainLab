"""Lifecycle tests for non-blocking Data Interpretation command continuations."""

from __future__ import annotations

import gc
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, call, patch
from weakref import ref

import mne
import numpy as np
import pytest
from PyQt6 import QtCore, QtWidgets, sip
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QDialog, QMainWindow, QWidget

from tests.integration.ui.modal_helpers import answer_dialogs
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    ChangedState,
    CommandName,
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
    owned_work_checkpoint,
)
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    InterpretationStateSnapshot,
    VisualizationStateSnapshot,
)
from XBrainLab.backend.application.view_publication import (
    ApplicationViewPublication,
    InterpretationReviewIdentity,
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
from XBrainLab.ui.components.modal_presentation import AlertSeverity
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
    reserve_interaction_continuation,
)
from XBrainLab.ui.panels.dataset import (
    data_interpretation_action_coordinator as import_flow,
)
from XBrainLab.ui.panels.dataset import (
    import_commands,
    import_surface,
)
from XBrainLab.ui.panels.dataset.actions import DatasetActionHandler
from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
    DataInterpretationActionCoordinator,
    _InterpretationReviewState,
    _ReviewSource,
)
from XBrainLab.ui.panels.dataset.panel import DatasetPanel


class _ImportPanel(QWidget):
    """Minimal dataset surface for tests without the product sidebar."""

    def __init__(self, study: Study):
        super().__init__()
        self.study = study
        self.busy_states: list[bool] = []

    def set_busy(self, busy: bool):
        self.busy_states.append(busy)


def _use_runtime(monkeypatch, runtime):
    monkeypatch.setattr(
        application_capabilities, "application_ui_runtime", lambda _widget: runtime
    )


def _command_replies(monkeypatch, *results, publication=None, pause_last=None):
    """Record exactly what reaches the worker, including generation and retries."""
    commands = []

    def execute(command, **kwargs):
        commands.append(call(command, **kwargs))
        result = results[len(commands) - 1]
        assert command.name.value == result.command_name
        if pause_last and len(commands) == len(results):
            pause_last()
        return result

    _use_runtime(
        monkeypatch,
        SimpleNamespace(execute=execute, get_view_publication=lambda: publication),
    )
    return commands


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


def _use_preview_dialog(monkeypatch, dialog_type):
    monkeypatch.setattr(
        data_interpretation_preview_dialog,
        "DataInterpretationPreviewDialog",
        dialog_type,
    )


def _submit_preview_dialog(monkeypatch, result):
    """Stand in for the modal boundary when testing coordinator continuations."""

    class Submitted(data_interpretation_preview_dialog.DataInterpretationPreviewDialog):
        def exec(self):
            self.accept()
            return self.result()

        def get_result(self):
            return result

    _use_preview_dialog(monkeypatch, Submitted)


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
        coordinator.surface.set_busy(True)
        coordinator.surface.set_busy(True)
        assert coordinator.is_busy
        assert panel.isEnabled()
        assert not panel.sidebar.import_btn.isEnabled()
        assert not panel.table.isEnabled()
        assert cancel.isEnabled()

        coordinator.surface.set_busy(False)
        coordinator.surface.set_busy(False)
        assert not coordinator.is_busy
        assert panel.sidebar.import_btn.isEnabled()
        assert not panel.sidebar.chan_select_btn.isEnabled()
        assert panel.table.isEnabled() is table_enabled
        assert cancel.isEnabled()
    finally:
        coordinator.surface.set_busy(False)
        runtime.close()


@contextmanager
def _record_handoff(request_id, command_name, *, enabled=True):
    """Observe terminal events from the actual Assistant completion session."""
    terminal: list[InteractionCompletionEvent] = []
    if not enabled:
        yield terminal
        return
    session = InteractionCompletionSession(
        request_id=request_id, command_name=command_name, on_terminal=terminal.append
    )
    with bind_interaction_completion(session):
        yield terminal


def test_catalog_scan_can_be_cancelled_before_worker_starts(
    visible_import, qtbot, modal_alerts, monkeypatch, tmp_path, review_service
):
    """The pending catalog is visible and cancellable at the scheduler boundary."""
    _window, handler, status = visible_import
    pool = async_command_runner.QThreadPool.globalInstance()
    assert pool is not None
    pending = []
    subjects = MagicMock()
    coordinator = handler._data_interpretation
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
    messages: list[str] = []
    status.messageChanged.connect(messages.append)
    with _record_handoff("catalog", "scan_source") as terminal:
        outcome = coordinator._start_source_classification_async(str(tmp_path))
    assert outcome.status is InteractionStatus.ACCEPTED
    [(operation_id, queued_message, worker)] = pending
    assert operation_id
    assert queued_message == "Checking selected EEG data · Working…"
    assert status.property("stage") == "Queued"
    assert status.property("operationPhase") == "pending"
    cancel = handler.panel.sidebar.import_cancel_btn
    assert cancel.text() == "Cancel Import"
    assert cancel.isVisible() and cancel.isEnabled()
    cancel.click()
    assert review_service.get_owned_operation(operation_id).cancel_requested
    pool.start(worker)
    qtbot.waitUntil(
        lambda: bool(terminal) and status.property("operationPhase") == "cancelled"
    )
    assert [item.status for item in terminal] == [InteractionCompletionStatus.CANCELLED]
    assert "Checking EEG source…" in messages
    assert "Dataset import cancelled" in messages
    assert not cancel.isEnabled()
    assert not review_service.study.loaded_data_list
    assert not modal_alerts
    subjects.assert_not_called()


def test_label_source_change_invalidates_decisions_from_previous_carrier_set(
    pending_import, monkeypatch
):
    handler, _, execute = pending_import
    _submit_preview_dialog(
        monkeypatch,
        {
            "label_sources_changed": True,
            "label_sources": ["/labels/new.mat"],
            "resume_step": "Match Labels",
        },
    )
    handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/eeg", "bids", ("/labels/old.mat",)),
        review_state=_review_state(17),
        choices={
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
        },
    )

    _drain_deferred_deletes()
    execute.assert_called_once()
    assert execute.call_args.kwargs["expected_publication_generation"] == 17
    assert execute.call_args.args[1] == ReviewInterpretationCommand(
        "/eeg",
        source_hint="bids",
        label_sources=["/labels/new.mat"],
        choices={
            "skip_labels": True,
            "selected_eeg_files": ["/eeg/A01T.gdf"],
            "metadata_overrides": {"A01T.gdf": {"subject": "01"}},
            "excluded_label_carriers": ["/labels/rejected.mat"],
        },
    )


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


@pytest.fixture
def published_review(handler, monkeypatch):
    """Simulate a replacement before or during the backend review read."""
    identity = InterpretationReviewIdentity(9, "scan-1", "candidate-2")
    review = {
        "source_path": "/data/sub-01_task-mi_eeg.edf",
        "scan_result": {"scan_id": identity.scan_id},
        "candidate": {"candidate_id": identity.candidate_id},
        "preview": {},
        "validation_decision": {
            "candidate_id": identity.candidate_id,
            "decision": "needs_confirmation",
        },
    }
    publications = [_review_publication(), _review_publication()]
    reads = []

    def read_publication():
        reads.append("publication")
        return publications.pop(0)

    def read_review(*, expected_identity):
        reads.append(expected_identity)
        return deepcopy(review)

    _use_runtime(
        monkeypatch,
        SimpleNamespace(
            get_view_publication=read_publication,
            get_interpretation_review=read_review,
        ),
    )
    resume = MagicMock(return_value=InteractionOutcome.completed("Applied."))
    monkeypatch.setattr(
        handler._data_interpretation, "_continue_data_interpretation_import", resume
    )
    return identity, review, publications, reads, resume


@pytest.mark.parametrize("with_identity", [False, True])
def test_review_current_import_preserves_the_published_choices_and_step(
    handler, published_review, with_identity
):
    identity, review, _, reads, resume = published_review
    labels = "/labels/sub-01_events.tsv"
    review.update(
        source_hint="file",
        label_sources=[labels],
        choices={} if with_identity else {"label_carrier": labels},
        preview={"preview_id": "preview-3"},
    )
    if with_identity:
        review["validation_decision"]["decision"] = "safe"

    outcome = handler.review_current_import(
        initial_step="Match Labels",
        expected_identity=identity if with_identity else None,
    )

    assert outcome.status is InteractionStatus.COMPLETED
    assert reads == ["publication", identity, "publication"]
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
def test_review_current_import_rejects_superseded_review(
    handler, published_review, modal_alerts, monkeypatch, failure
):
    identity, review, publications, reads, resume = published_review
    if failure == "unavailable":
        _use_runtime(monkeypatch, None)
    elif failure in {"before", "during"}:
        publications[0 if failure == "before" else 1] = _review_publication(
            generation=10, candidate_id="candidate-new"
        )
    else:
        field = "candidate" if failure == "payload" else "validation_decision"
        review[field]["candidate_id"] = "old"

    outcome = handler.review_current_import(
        expected_identity=None if failure == "decision" else identity
    )

    assert outcome.status is InteractionStatus.BLOCKED
    resume.assert_not_called()
    assert modal_alerts == [
        (
            handler.panel,
            AlertSeverity.WARNING,
            "Import review unavailable",
            outcome.message,
        )
    ]
    if failure == "unavailable":
        assert "unavailable" in outcome.message.lower()
        assert not reads
        return
    if failure in {"before", "during"}:
        assert "changed" in outcome.message.lower()
    # A mismatched candidate fails before the second publication read.
    # Its validation decision is checked later, when rebuilding the review.
    if failure == "before":
        assert reads == ["publication"]
    elif failure == "payload":
        assert reads == ["publication", identity]
    else:
        assert reads == ["publication", identity, "publication"]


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


def _recoverable_failure(command_name, error_type, message, **diagnostics):
    return CommandResult.failure_result(
        command_name=command_name,
        message=message,
        state=ApplicationStateSnapshot.empty(),
        changed_state=ChangedState(),
        error_type=error_type,
        recoverable=True,
        diagnostics=diagnostics,
    )


def _cancelled_result(command_name: str = "apply_interpretation") -> CommandResult:
    return _recoverable_failure(
        command_name,
        ErrorType.CANCELLED,
        "The operation was cancelled.",
        state_preserved=True,
    )


def _state_preserved_apply_failure_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> CommandResult:
    """Return product diagnostics from a real mixed-placement Apply failure."""
    from tests.unit.backend.application.application_test_support import (
        mixed_placement_sources,
    )
    from tests.unit.backend.application.preprocess_test_support import _minimal_raw

    first, second, choices = mixed_placement_sources(tmp_path, monkeypatch)
    raw_by_path = {str(path): _minimal_raw(path) for path in (first, second)}
    with closing(ApplicationService(Study())) as service:
        service.dataset._read_recording = lambda path: raw_by_path[str(path)]
        review = service.execute(
            ReviewInterpretationCommand(source_path=str(first.parent), choices=choices)
        )
        candidate_id = review.diagnostics["candidate"]["candidate_id"]
        assert service.execute(
            ValidateInterpretationCommand(candidate_id=candidate_id)
        ).ok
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
    return _recoverable_failure(
        command_name,
        ErrorType.CONFIRMATION_REQUIRED,
        message,
        resource_preflight=preflight,
    )


def _confirmed_retry(command, token):
    return replace(
        command, resource_preflight_confirmed=True, resource_preflight_token=token
    )


def _resource_blocking_result(
    command_name: str = "apply_interpretation",
) -> CommandResult:
    message = "Dataset is too large to load safely."
    return _recoverable_failure(
        command_name,
        ErrorType.PRECONDITION,
        message,
        resource_preflight={
            "risk_level": "blocking",
            "requires_confirmation": False,
            "message": message,
        },
    )


def _review_state(generation: int = 0) -> _InterpretationReviewState:
    return _InterpretationReviewState(
        scan={"scan_id": "scan-1"},
        preview={},
        candidate={"candidate_id": "candidate-1"},
        identity=InterpretationReviewIdentity(generation, "scan-1", "candidate-1"),
        decision={"candidate_id": "candidate-1", "decision": "safe"},
    )


class _ImportWindow(QMainWindow):
    def __init__(self, study: Study):
        super().__init__()
        self.study = study
        self.resize(1180, 760)


@pytest.fixture
def import_window(qtbot, review_service):
    window = _ImportWindow(review_service.study)
    qtbot.addWidget(window)
    return window


@pytest.fixture
def visible_import(import_window):
    """Use the product sidebar and presenter with the same Study as the worker."""
    panel = DatasetPanel(parent=import_window)
    import_window.setCentralWidget(panel)
    status = import_window.statusBar()
    assert status is not None
    status.setObjectName("OwnedOperationProgress")
    status.setProperty("operationPhase", "idle")
    import_window.show()
    try:
        yield import_window, panel.action_handler, status
    finally:
        panel.cleanup()


@pytest.fixture
def loading_import(import_window):
    """The loading dialog owns progress when there is no sidebar presenter."""
    panel = QWidget(import_window)
    import_window.setCentralWidget(panel)
    import_window.show()
    status = import_window.statusBar()
    assert status is not None
    return import_window, DatasetActionHandler(panel), status


@pytest.fixture
def reviewed_bids(tmp_path, review_service):
    """Review a small BrainVision recording with two distinct labeled samples."""
    from tests.integration.data_interpretation_support import (
        flash_trial_choices,
        write_flash_bids,
    )

    root, eeg, events = write_flash_bids(tmp_path)
    choices = flash_trial_choices(eeg, events)
    initial = review_service.execute(
        ReviewInterpretationCommand(str(root), source_hint="bids", choices=choices)
    )
    assert initial.ok, initial.message
    return review_service, root, events, choices, initial


@pytest.fixture
def pause_eeg_read(qtbot, monkeypatch, paused_worker, review_service):
    """Observe the owned Apply operation before allowing the EEG read to finish."""
    hold, resume_after_heartbeat = paused_worker

    def install():
        read = review_service.dataset._read_recording

        def pause_read(*args, **kwargs):
            hold()
            return read(*args, **kwargs)

        monkeypatch.setattr(review_service.dataset, "_read_recording", pause_read)
        return observe_and_release

    def observe_and_release(status):
        def observe():
            active = review_service.get_active_owned_operation(
                OwnedWorkKind.IMPORT_APPLY
            )
            assert active is not None
            qtbot.waitUntil(
                lambda: status.property("operationPhase") == "running"
                and status.property("stage") == active.stage
            )
            assert status.property("operationId") == active.operation_id
            assert status.property("operationKind") == "import_apply"
            assert status.property("operationDetail") == active.stage
            assert status.currentMessage() == "Importing reviewed EEG data · Working…"
            assert review_service.study.loaded_data_list == []

        resume_after_heartbeat(
            lambda: status.property("operationPhase") == "completed",
            while_paused=observe,
        )

    return install


@pytest.mark.parametrize("slow_read", [False, True], ids=["fast", "paused-reader"])
def test_confirmed_apply_displays_the_owned_operation_through_completion(
    visible_import, qtbot, monkeypatch, reviewed_bids, pause_eeg_read, slow_read
):
    service, root, _events, choices, initial = reviewed_bids
    _window, handler, status = visible_import
    coordinator = handler._data_interpretation
    _submit_preview_dialog(monkeypatch, {"confirmed": True, "choices": choices})
    observe = pause_eeg_read() if slow_read else None
    outcome = coordinator._continue_data_interpretation_import(
        source=_ReviewSource(str(root), "bids"),
        choices=choices,
        review_state=import_flow.verified_review(handler.panel, initial),
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    _drain_deferred_deletes()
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
def test_edited_review_checks_the_admitted_scan_before_apply(
    monkeypatch, pending_import, resume_step
):
    """Intermediate drafts and changed final confirmations must both revalidate."""
    handler, statuses, execute = pending_import
    if resume_step == "Review and Import":
        from tests.unit.ui.dialogs.dataset.import_wizard.controls import (
            _embedded_choices,
        )

        choices = _embedded_choices()
    else:
        choices = {
            "label_carrier_choices": {
                "/data/sub-01_events.tsv": {"label_field": "value"}
            }
        }
    _submit_edit(monkeypatch, handler, choices, resume_step)
    execute.assert_called_once()
    command = execute.call_args.args[1]
    assert isinstance(command, PreviewInterpretationCommand)
    assert command.scan_id == "scan-1"
    assert command.choices == choices
    assert execute.call_args.kwargs["expected_publication_generation"] == 17
    assert statuses == []
    loading = handler._data_interpretation.surface.loading
    assert (loading is not None) == bool(resume_step)
    if loading:
        assert loading.dialog.isVisible()
        assert loading.dialog.status_title.text() == "Checking selected EEG data"


@pytest.mark.parametrize("resume_step", ["", "Review and Import"])
@pytest.mark.parametrize("accepted", [True, False])
def test_review_continuation_survives_gc_before_deferred_delete(
    handler, qtbot, monkeypatch, allow_real_modals, resume_step, accepted
) -> None:
    """GC must not disconnect an accepted wizard's pending continuation."""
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

    def record_command(_panel, command, **_kwargs):
        events.append(command.name.value)
        return True

    coordinator = handler._data_interpretation
    monkeypatch.setattr(
        application_capabilities, "execute_application_command_async", record_command
    )
    outcome = coordinator._continue_data_interpretation_import(
        source=_ReviewSource("/data", "bids"),
        choices={},
        review_state=_review_state(17),
    )
    gc.collect()
    assert (
        "apply_interpretation" not in events and "preview_interpretation" not in events
    )
    if accepted:
        assert outcome.status is InteractionStatus.ACCEPTED
        expected = [
            "destroyed",
            "preview_interpretation" if resume_step else "apply_interpretation",
        ]
        if resume_step:
            qtbot.waitUntil(lambda: coordinator.surface.loading is not None)
            coordinator.surface.close_loading()
        qtbot.waitUntil(lambda: events == expected, timeout=1_000)
        qtbot.wait(30)
        assert events == expected
    else:
        assert outcome.status is InteractionStatus.CANCELLED
        qtbot.wait(30)
        assert (
            "apply_interpretation" not in events
            and "preview_interpretation" not in events
        )

    gc.collect()
    assert dialogs[0]() is None


@pytest.fixture
def pending_import(handler, monkeypatch):
    """Let a test deliver a worker result or exception after dispatch."""
    statuses: list[tuple[str, int]] = []
    monkeypatch.setattr(
        handler._data_interpretation.surface,
        "status",
        lambda message, timeout_ms=7000: statuses.append((message, timeout_ms)),
    )
    execute = MagicMock(return_value=True)
    monkeypatch.setattr(
        application_capabilities, "execute_application_command_async", execute
    )
    yield handler, statuses, execute
    handler._data_interpretation.surface.close_loading()


def _submit_edit(monkeypatch, handler, choices, resume_step=None):
    result = {"confirmed": resume_step != "Match Labels", "choices": choices}
    if resume_step is not None:
        result["resume_step"] = resume_step
    _submit_preview_dialog(monkeypatch, result)
    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/data", "file"),
        choices={},
        review_state=_review_state(17),
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    _drain_deferred_deletes()


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            (
                RuntimeError,
                RuntimeError("Import failed for /srv/private/sub-P0491/recording.edf"),
                None,
            ),
            "Import failed",
        ),
        (
            (ValueError, "Invalid file /srv/private/sub-P0491/recording.edf"),
            "Invalid file",
        ),
        (
            (
                PermissionError,
                PermissionError(
                    13, "Permission denied", "/srv/private/sub-P0491/recording.edf"
                ),
                None,
            ),
            "Permission denied",
        ),
        ((), "The import review failed."),
    ],
)
def test_import_review_worker_keeps_private_sources_out_of_loading_text(
    pending_import, error, reason
):
    handler, _, execute = pending_import
    coordinator = handler._data_interpretation
    coordinator._prepare_review_async(source=_ReviewSource("/data", "file"), choices={})
    execute.call_args.kwargs["on_error"](error)
    dialog = coordinator.surface.loading.dialog
    message = dialog.status_detail.text()
    assert reason in message
    assert dialog.retry_button.isEnabled()
    assert not dialog.retry_button.isHidden()
    assert "/srv/private" not in message and "P0491" not in message


def test_confirm_import_revalidation_worker_failure_replaces_preparing_status(
    monkeypatch, pending_import, modal_alerts
) -> None:
    handler, statuses, execute = pending_import
    _submit_edit(monkeypatch, handler, {"class_map": {"1": "Target"}})
    execute.call_args.kwargs["on_error"](
        (
            RuntimeError,
            RuntimeError(
                "revalidation failed for /srv/private/sub-P0491/recording.edf"
            ),
            None,
        )
    )

    assert statuses == [("Dataset import failed · Review the import settings", 7000)]
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING
    warning_text = alert[3]
    assert "revalidation failed" in warning_text
    assert "/srv/private" not in warning_text and "P0491" not in warning_text
    assert "Reopen Import EEG Data" in warning_text


def test_confirm_import_resource_check_cancel_replaces_preparing_status(
    monkeypatch, pending_import
) -> None:
    handler, statuses, execute = pending_import
    questions = _answer_resource_question(monkeypatch, confirm=False)
    _submit_edit(monkeypatch, handler, {"class_map": {"1": "Target"}})
    terminal = execute.call_args.kwargs["on_result"](
        _resource_confirmation_result(
            "preview-1", command_name="preview_interpretation"
        )
    )

    assert questions == [("Dataset Resource Check", "Cancel")]
    assert execute.call_count == 1
    assert terminal.status is InteractionStatus.CANCELLED
    assert statuses == [("Dataset import cancelled", 7000)]


def _cancel_first_discovery(service, phase, monkeypatch):
    prepare = service.interpretation.prepare_interpretation_discovery

    cancelled = False

    def cancel_once(plan):
        nonlocal cancelled
        if not cancelled and plan.command.name.value == f"{phase}_interpretation":
            cancelled = True
            raise OwnedOperationCancelledError("test-cancel", phase)
        return prepare(plan)

    monkeypatch.setattr(
        service.interpretation, "prepare_interpretation_discovery", cancel_once
    )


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
    visible_import,
    qtbot,
    modal_alerts,
    reviewed_bids,
    monkeypatch,
    pause_eeg_read,
    entrypoint,
    cancelled_phase,
) -> None:
    """Confirm through Qt and read the revised class and event from the loaded EEG."""
    service, root, events, original, initial = reviewed_bids
    revised = deepcopy(original)
    revised["label_carrier_choices"][str(events)]["value_decisions"]["0"][
        "class_name"
    ] = "Revised target"
    _window, handler, status = visible_import
    coordinator = handler._data_interpretation
    messages: list[str] = []
    status.messageChanged.connect(messages.append)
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
        _cancel_first_discovery(service, cancelled_phase, monkeypatch)

    review = import_flow.verified_review(handler.panel, initial)
    monkeypatch.setattr(service, "execute", record)
    common = {
        "source": _ReviewSource(str(root), "bids"),
        "review_state": review,
    }
    observe = pause_eeg_read() if cancelled_phase is None else None
    with _record_handoff("edited-bids", "preview_interpretation") as terminal:
        if entrypoint == "final_review":
            outcome = coordinator._prepare_review_async(
                source=_ReviewSource(str(root), "bids"), choices=original
            )
        else:
            outcome = coordinator._prepare_review_async(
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
    assert not modal_alerts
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
        ("Review and Import", "blocked", "Match Labels"),
    ],
)
def test_changed_choices_reopen_fresh_review_without_applying(
    loading_import,
    qtbot,
    monkeypatch,
    dismissed_previews,
    initial_step,
    decision,
    reopened_step,
):
    """Only intermediate edits transfer the loading dialog to the new review."""
    _window, handler, status = loading_import
    messages: list[str] = []
    status.messageChanged.connect(messages.append)
    coordinator = handler._data_interpretation
    refreshed = _review_state(18)
    if decision == "blocked":
        source = _ReviewSource("/data/ssvep.bdf", "file")
        choices = {"class_map": {"1": "10 Hz"}}
        refreshed = replace(refreshed, preview={"summary": "updated"})
    else:
        source = _ReviewSource("/data/A01T.gdf", "file")
        choices = {"metadata_overrides": {"A01T.gdf": {"subject": "01"}}}
    if decision != "safe":
        issue = "SSVEP class" if decision == "blocked" else "class"
        action = {
            "target_step": "Match Labels",
            "issue": f"Confirm the selected {issue} events.",
            "impact": "Training labels remain ambiguous.",
            "next_action": "Review Match Labels.",
            "severity": decision,
        }
        refreshed = replace(
            refreshed,
            decision=dict(refreshed.decision, decision=decision, action_items=[action]),
        )

    commands = _command_replies(
        monkeypatch,
        _success_result(
            "preview_interpretation",
            preview=refreshed.preview,
            candidate=refreshed.candidate,
        ),
        _success_result(
            "validate_interpretation", validation_decision=refreshed.decision
        ),
        publication=_review_publication(generation=18, candidate_id="candidate-1"),
    )
    with _record_handoff(
        "edited-review", "preview_interpretation", enabled=bool(initial_step)
    ) as terminal:
        outcome = coordinator._prepare_review_async(
            source=source,
            choices=choices,
            review_state=_review_state(17),
            initial_step=initial_step,
        )
        assert outcome.status is InteractionStatus.ACCEPTED
        session = coordinator.surface.loading
        if initial_step:
            assert session is not None and session.dialog.isVisible()
            qtbot.waitUntil(lambda: bool(terminal))
            [completion] = terminal
            assert completion.status is InteractionCompletionStatus.CANCELLED
            assert completion.message == "Data interpretation review was cancelled."
            assert (
                messages.count(f"Import review updated · Continue in {reopened_step}")
                == 1
            )
        else:
            assert session is None
        qtbot.waitUntil(lambda: bool(dismissed_previews))

    assert coordinator.surface.loading is None
    assert dismissed_previews == [
        (refreshed.scan, refreshed.preview, refreshed.decision, choices, reopened_step)
    ]
    assert commands == [
        call(
            PreviewInterpretationCommand(scan_id="scan-1", choices=choices),
            expected_publication_generation=17,
        ),
        call(
            ValidateInterpretationCommand(candidate_id="candidate-1"),
            expected_publication_generation=18,
        ),
    ]


def test_blocked_review_closes_without_a_second_error_dialog(
    handler, monkeypatch, modal_alerts
) -> None:
    _submit_preview_dialog(monkeypatch, {"confirmed": False, "choices": {}})
    # Inspect the blocked result itself, before it is consumed by the Qt callback.
    monkeypatch.setattr(
        handler._data_interpretation.surface,
        "close_review",
        lambda dialog, proceed: proceed(),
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
        source=_ReviewSource("/data", "file"),
        choices={},
        review_state=review_state,
    )

    assert outcome.status is InteractionStatus.BLOCKED
    assert not modal_alerts


@pytest.fixture
def dismissed_previews(monkeypatch):
    """Inspect the real wizard draft at the modal boundary and decline Apply."""
    previews = []

    def dismiss(dialog):
        previews.append(
            (
                dialog.scan_result,
                dialog.preview,
                dialog.validation_decision,
                dialog._initial_choices,
                dialog._initial_step,
            )
        )
        dialog.reject()
        return dialog.result()

    monkeypatch.setattr(
        data_interpretation_preview_dialog.DataInterpretationPreviewDialog,
        "exec",
        dismiss,
    )
    return previews


@pytest.mark.parametrize("restoring", [False, True])
def test_repreview_cancel_reopens_the_preserved_label_draft(
    qtbot,
    dismissed_previews,
    pending_import,
    restoring,
) -> None:
    """Orange Cancel Import must restore the edited review, not its defaults."""
    handler, _, execute = pending_import
    coordinator = handler._data_interpretation
    choices: dict[str, bool | dict[str, str]] = (
        {"skip_labels": False}
        if restoring
        else {"label_carrier_choices": {"events.tsv": "trial_type"}}
    )
    step = "Load Labels" if restoring else "Match Labels"
    review_state = _review_state(17)
    source = _ReviewSource("/data", "bids", ("events.tsv",))
    outcome = coordinator._prepare_review_async(
        source=source,
        choices=deepcopy(choices),
        review_state=deepcopy(review_state),
        initial_step=step,
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    cancelled = execute.call_args.kwargs["on_result"](
        _cancelled_result("preview_interpretation")
    )
    assert cancelled.status is InteractionStatus.ACCEPTED
    assert not dismissed_previews
    qtbot.waitUntil(lambda: bool(dismissed_previews))
    assert dismissed_previews == [
        (
            review_state.scan,
            review_state.preview,
            review_state.decision,
            {"skip_labels": True} if restoring else choices,
            step,
        )
    ]
    execute.assert_called_once()


def test_repreview_cancelled_worker_queues_exact_match_labels_reopen(
    visible_import,
    qtbot,
    monkeypatch,
    paused_worker,
    review_service,
    dismissed_previews,
) -> None:
    """The real loading dialog cancels the owned preview before a draft reopens."""
    _window, handler, _status = visible_import
    coordinator = handler._data_interpretation
    hold, resume_after_heartbeat = paused_worker
    commands = []

    def preview(command, *, expected_publication_generation, **_kwargs):
        commands.append((command, expected_publication_generation))
        hold()
        owned_work_checkpoint("Reading label choices")
        raise AssertionError("Preview continued after cancellation")

    monkeypatch.setattr(review_service, "_execute_command", preview)
    choices = {
        "label_carrier_choices": {
            "events.tsv": {"label_field": "trial_type", "class_name": "Left"}
        }
    }
    review_state = replace(
        _review_state(17),
        decision={"candidate_id": "candidate-1", "decision": "safe", "keep": True},
    )
    outcome = coordinator._prepare_review_async(
        source=_ReviewSource("/data/source", "bids", ("events.tsv",)),
        choices=choices,
        review_state=review_state,
        initial_step="Match Labels",
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    session = coordinator.surface.loading
    assert session is not None
    loading = session.dialog
    assert loading.isVisible()
    resume_after_heartbeat(
        lambda: bool(dismissed_previews), while_paused=loading.cancel_button.click
    )

    qtbot.waitUntil(lambda: bool(dismissed_previews))
    assert (
        review_service.get_owned_operation(session.operation_id).phase.value
        == "cancelled"
    )
    assert commands == [
        (PreviewInterpretationCommand(scan_id="scan-1", choices=choices), 17)
    ]
    assert dismissed_previews == [
        (
            review_state.scan,
            review_state.preview,
            review_state.decision,
            choices,
            "Match Labels",
        )
    ]


def _apply_review(handler, generation=0, *, save_recipe=False):
    return handler._data_interpretation._apply_interpretation_async(
        _review_state(generation),
        {"confirmed": True, "save_recipe": save_recipe},
    )


def _assert_only_initial_apply(commands, generation=0):
    assert commands == [
        call(
            ApplyInterpretationCommand(candidate_id="candidate-1", confirmed=True),
            expected_publication_generation=generation,
        )
    ]


def test_apply_uses_the_generation_reviewed_by_the_user(handler, qtbot, monkeypatch):
    commands = _command_replies(
        monkeypatch, _success_result("apply_interpretation", applied_interpretation={})
    )

    assert _apply_review(handler, 17).status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(handler.panel) == 0
    )
    _assert_only_initial_apply(commands, generation=17)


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
    handler,
    qtbot,
    modal_alerts,
    monkeypatch,
    handoff,
    completion_point,
    identity_changes,
    retry_stales,
    expected_generations,
):
    """The chooser and worker may both race a BIDS montage update."""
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
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", chooser)
    runtime = SimpleNamespace(execute=execute, get_view_publication=lambda: current)
    _use_runtime(monkeypatch, runtime)
    with _record_handoff(
        "bids-recipe-save-retry", "apply_interpretation", enabled=handoff
    ) as terminal:
        outcome = _apply_review(handler, 5, save_recipe=True)

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(
        lambda: (bool(modal_alerts) or bool(saved_paths))
        and application_command_registry().active_count(handler.panel) == 0
    )
    assert len(terminal) == int(handoff)
    assert chooser.call_count == int(completion_point != "before-chooser")
    assert save_generations == expected_generations
    if identity_changes or retry_stales:
        assert not saved_paths
        [alert] = modal_alerts
        assert alert[1:3] == (AlertSeverity.WARNING, "Review Recipe Save Again")
    else:
        assert saved_paths == [recipe]
        if handoff:
            assert terminal[0].status is InteractionCompletionStatus.COMPLETED
        assert not modal_alerts


def test_apply_leaves_in_flight_status_to_owned_operation_presenter(pending_import):
    handler, statuses, execute = pending_import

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
    tmp_path, monkeypatch, pending_import, modal_alerts
):
    handler, statuses, execute = pending_import

    outcome = _apply_review(handler, 17)
    terminal = execute.call_args.kwargs["on_result"](
        _state_preserved_apply_failure_result(tmp_path, monkeypatch)
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    assert terminal.status is InteractionStatus.BLOCKED
    assert "mixed placement modes" in terminal.message
    assert statuses == [("Dataset import failed · Existing data preserved", 7000)]
    [alert] = modal_alerts
    assert alert[1:3] == (AlertSeverity.CRITICAL, "Interpretation apply failed")
    assert "mixed placement modes" in alert[3]
    assert "Existing data was preserved." in alert[3]


def test_apply_replaces_loading_status_when_the_worker_fails(
    monkeypatch, pending_import
):
    handler, statuses, execute = pending_import
    present_error = MagicMock()
    monkeypatch.setattr(
        import_commands,
        "present_unexpected_error",
        present_error,
    )

    outcome = _apply_review(handler)
    error = (RuntimeError, RuntimeError("worker failed"), None)
    execute.call_args.kwargs["on_error"](error)

    assert outcome.status is InteractionStatus.ACCEPTED
    assert statuses == [("Dataset import failed · Review the import settings", 7000)]
    assert present_error.call_args.kwargs["error_info"] == error


def test_apply_owned_cancel_reopens_review_without_presenting_a_failure(
    visible_import,
    qtbot,
    monkeypatch,
) -> None:
    _window, handler, status = visible_import
    reopened = []
    _command_replies(monkeypatch, _cancelled_result())

    def retry(**_kwargs):
        reopened.append(status.currentMessage())
        return InteractionOutcome.accepted("retry scheduled")

    monkeypatch.setattr(handler._data_interpretation, "review_current_import", retry)
    outcome = _apply_review(handler, 17)

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: bool(reopened))
    assert reopened == ["Dataset import cancelled · Review preserved"]


def _drain_deferred_deletes():
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    QtCore.QCoreApplication.processEvents()


@pytest.mark.parametrize("stage", ["review", "apply", "preview"])
def test_stop_in_modal_does_not_resume_an_abandoned_import(
    visible_import, monkeypatch, stage
) -> None:
    """Stop can be delivered inside exec() or the resource prompt event loop."""
    _window, handler, _status = visible_import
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
        leases.append(reserve_interaction_continuation())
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
        return import_commands.resource_preflight_outcome(
            coordinator.surface,
            result,
            retry=proceed,
            command=CommandName(result.command_name),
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
    _drain_deferred_deletes()
    assert resumed == []
    assert terminal == []


@pytest.mark.parametrize("stage", ["review", "retry", "reopen"])
@pytest.mark.parametrize("teardown", ["closing", "deleted", "replaced"])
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
            return coordinator.surface.close_review(QDialog(panel), proceed)
        return coordinator.surface.schedule_retry(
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
    if teardown == "replaced":
        coordinator.surface.open_loading(initial_step="", retry=lambda: None)
    elif teardown == "deleted":
        panel.deleteLater()
    else:
        cast(Any, window)._closing_in_progress = True
    _drain_deferred_deletes()
    if teardown == "replaced":
        coordinator.surface.close_loading()
    assert resumed == []
    expected = (
        InteractionCompletionStatus.CANCELLED
        if teardown == "replaced"
        else InteractionCompletionStatus.FAILED
    )
    assert [event.status for event in terminal] == ([expected] if handoff else [])


def test_apply_cancel_retry_reopens_the_same_review_without_rescanning(
    handler,
    qtbot,
    monkeypatch,
) -> None:
    source = "/bids/MNE-BIDS-example"
    commands = _command_replies(
        monkeypatch,
        _successful_review_result(),
        _cancelled_result(),
        publication=_review_publication(generation=17, candidate_id="candidate-1"),
    )
    coordinator = handler._data_interpretation
    reopen = MagicMock(return_value=InteractionOutcome.completed("reopened"))
    monkeypatch.setattr(coordinator, "review_current_import", reopen)
    _submit_preview_dialog(monkeypatch, {"confirmed": True, "choices": {}})
    with _record_handoff("cancel-reopen", "apply_interpretation") as terminal:
        outcome = coordinator._prepare_review_async(
            source=_ReviewSource(source, "bids"), choices={}
        )
    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(
        lambda: bool(terminal)
        and application_command_registry().active_count(handler.panel) == 0
    )
    [completion] = terminal
    assert completion.status is InteractionCompletionStatus.COMPLETED
    assert completion.message == "reopened"
    assert commands == [
        call(
            ReviewInterpretationCommand(
                source_path=source, source_hint="bids", choices={}, label_sources=[]
            )
        ),
        call(
            ApplyInterpretationCommand(candidate_id="candidate-1", confirmed=True),
            expected_publication_generation=17,
        ),
    ]
    reopen.assert_called_once_with(
        initial_step="Review and Import",
        expected_identity=InterpretationReviewIdentity(17, "scan-1", "candidate-1"),
    )


@pytest.mark.parametrize("fail", [False, True])
def test_worker_completion_clears_busy_state_after_a_responsive_wait(
    handler, qtbot, monkeypatch, paused_worker, review_service, fail
):
    panel = handler.panel
    assert isinstance(panel, _ImportPanel)
    hold, resume_after_heartbeat = paused_worker
    results = []
    error = RuntimeError("scan failed")
    present_error = MagicMock()
    monkeypatch.setattr(import_commands, "present_unexpected_error", present_error)
    execute = review_service._execute_command

    def query(command, **kwargs):
        assert isinstance(command, QueryStateCommand)
        hold()
        if fail:
            raise error
        return execute(command, **kwargs)

    monkeypatch.setattr(review_service, "_execute_command", query)
    outcome = import_commands.ImportCommand(
        QueryStateCommand(), on_result=results.append, error_title="Review failed"
    ).start(handler._data_interpretation.surface)
    assert outcome.status is InteractionStatus.ACCEPTED

    resume_after_heartbeat(lambda: bool(results) or present_error.called)
    assert panel.busy_states == [True]
    qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)
    assert panel.busy_states == [True, False]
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


@pytest.mark.parametrize("apply", [False, True], ids=["read", "apply"])
def test_async_dispatch_refusal_blocks_without_delivering_a_sync_result(
    handler, review_service, modal_alerts, monkeypatch, apply
) -> None:
    def reject_sync(*args, **kwargs):
        pytest.fail("Refused async dispatch must not execute synchronously")

    monkeypatch.setattr(review_service, "execute", reject_sync)
    monkeypatch.setattr(
        application_capabilities,
        "execute_application_command_async",
        lambda *_args, **_kwargs: False,
    )

    if apply:
        outcome = _apply_review(handler)
    else:
        delivered = []
        outcome = import_commands.ImportCommand(
            QueryStateCommand(), on_result=delivered.append, error_title="Review failed"
        ).start(handler._data_interpretation.surface)
        assert not delivered

    assert outcome.status is InteractionStatus.BLOCKED
    assert outcome.message
    assert modal_alerts == [
        (
            handler.panel,
            AlertSeverity.WARNING,
            "Interpretation Blocked",
            outcome.message,
        )
    ]


def _save_reviewed_recipe(handler):
    import_commands.save_recipe(
        handler._data_interpretation.surface,
        InterpretationReviewIdentity(9, "scan-1", "candidate-2"),
        "applied",
    )


def test_save_recipe_keeps_gui_responsive_until_worker_finishes(
    handler,
    qtbot,
    monkeypatch,
    paused_worker,
):
    hold_worker, resume_after_heartbeat = paused_worker

    recipe = "/tmp/import_recipe.json"
    commands = _command_replies(
        monkeypatch,
        _success_result("save_interpretation_recipe"),
        publication=_review_publication(generation=13, interpretation_id="applied"),
        pause_last=hold_worker,
    )
    monkeypatch.setattr(
        QtWidgets.QFileDialog,
        "getSaveFileName",
        lambda *_args: (recipe, ""),
    )

    _save_reviewed_recipe(handler)
    registry = application_command_registry()
    resume_after_heartbeat(lambda: registry.active_count(handler.panel) == 0)
    qtbot.waitUntil(lambda: registry.active_count(handler.panel) == 0)
    assert commands == [
        call(
            SaveInterpretationRecipeCommand(recipe), expected_publication_generation=13
        )
    ]


@pytest.fixture
def review_service():
    with closing(get_application_service()) as service:
        yield service


@pytest.mark.parametrize(
    "cancel", [False, True], ids=["completed", "cancelled-with-late-success"]
)
def test_slow_review_keeps_loading_visible_and_discards_cancelled_results(
    loading_import, qtbot, monkeypatch, paused_worker, rest_eeg, review_service, cancel
):
    _window, handler, status = loading_import
    coordinator = handler._data_interpretation
    hold, resume_after_heartbeat = paused_worker
    statuses = []
    status.messageChanged.connect(statuses.append)
    loading_at_preview = []

    class InspectLoading(
        data_interpretation_preview_dialog.DataInterpretationPreviewDialog
    ):
        def __init__(self, parent, **kwargs):
            current = coordinator.surface.loading
            assert current is not None
            loading_at_preview.append((current, current.dialog.isVisible()))
            super().__init__(parent, **kwargs)

        def exec(self):
            self.reject()
            return self.result()

    _use_preview_dialog(monkeypatch, InspectLoading)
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
    outcome = coordinator._prepare_review_async(
        source=_ReviewSource(str(rest_eeg), "auto"), choices={}
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    assert statuses == ["Preparing selected EEG data..."]
    session = coordinator.surface.loading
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

    resume_after_heartbeat(
        lambda: bool(loading_at_preview), while_paused=inspect_loading
    )
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(handler.panel) == 0
    )

    if cancel:
        [cancelled] = cancelled_results
        assert cancelled.error_type is ErrorType.CANCELLED
        assert not loading_at_preview
        assert (
            review_service.get_owned_operation(session.operation_id).phase.value
            == "cancelled"
        )
    else:
        assert loading_at_preview == [(session, True)]
        assert coordinator.surface.loading is None
        assert statuses == ["Preparing selected EEG data...", "Import review ready."]


def test_review_keeps_atomic_loading_ownership_across_slow_preview_construction(
    loading_import, qtbot, monkeypatch, rest_eeg, review_service
) -> None:
    """A slow constructor must not create a loader-to-preview visibility gap."""
    _window, handler, _status = loading_import
    preview_results: list[int] = []
    release_visibility: list[bool] = []

    class _SlowPreviewDialog(QDialog):
        def __init__(self, parent, **_kwargs) -> None:
            super().__init__(parent)
            session = handler._data_interpretation.surface.loading
            assert session is not None
            loading = session.dialog
            loading.accepted.connect(
                lambda: release_visibility.append(self.isVisible())
            )
            progress = getattr(loading, "progress_bar", None)
            assert loading is not None and loading.isVisible()
            assert progress is not None
            assert progress.property("operationId") == session.operation_id
            operation = review_service.get_owned_operation(session.operation_id)
            assert operation.kind is OwnedWorkKind.IMPORT_REVIEW
            time.sleep(5.1)
            assert handler._data_interpretation.surface.loading is session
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
    outcome = handler._data_interpretation._prepare_review_async(
        source=_ReviewSource(str(rest_eeg), "auto"), choices={}
    )

    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: bool(preview_results), timeout=8_000)
    assert preview_results == [int(QDialog.DialogCode.Rejected)]
    assert release_visibility == [True]
    assert handler._data_interpretation.surface.loading is None


@pytest.fixture
def active_loader(loading_import):
    """A real loader and its owner immediately before opening the review."""
    window, handler, _status = loading_import
    coordinator = handler._data_interpretation
    token = coordinator.surface.open_loading(initial_step="", retry=lambda: None)
    assert coordinator.surface.loading is not None
    try:
        yield window, coordinator, token
    finally:
        coordinator.surface.close_loading(token)


def test_loading_cancel_settles_if_worker_finishes_during_request(
    visible_import, review_service
):
    """The presenter's synchronous refresh may deliver the only terminal signal."""
    _window, handler, status = visible_import
    coordinator = handler._data_interpretation
    coordinator.surface.open_loading(initial_step="", retry=lambda: None)
    session = coordinator.surface.loading
    assert session is not None
    registry = review_service.owned_work
    operation = registry.begin(OwnedWorkKind.IMPORT_REVIEW, cancellable=True)
    operation_id = operation.operation_id
    registry.claim_start(operation_id)
    registry.on_cancel(operation_id, lambda: registry.finish_cancelled(operation_id))
    coordinator.surface.bind_operation(operation_id, session)
    presenter = coordinator.surface.presenter
    assert presenter is not None
    messages: list[str] = []
    status.messageChanged.connect(messages.append)

    session.dialog.cancel_button.click()

    assert presenter.active_operation_id is None
    assert coordinator.surface.loading is None
    assert messages.count("Dataset import cancelled") == 1


def test_terminal_refresh_preserves_loading_error_and_retry(
    visible_import, review_service
) -> None:
    """The worker's failure can reach the modal before the presenter's next poll."""
    _window, handler, _status = visible_import
    surface = handler._data_interpretation.surface
    retried = []
    session = surface.open_loading(initial_step="", retry=lambda: retried.append(True))
    dialog = session.dialog
    assert dialog is not None
    registry = review_service.owned_work
    operation = registry.begin(OwnedWorkKind.IMPORT_REVIEW, cancellable=True)
    registry.claim_start(operation.operation_id)
    surface.bind_operation(operation.operation_id, session)
    presenter = surface.presenter
    assert presenter is not None
    message = "The selected EEG file is unavailable."
    registry.fail(operation.operation_id, message=message)
    surface.finish_preparation(InteractionOutcome.failed(message), session)
    assert dialog.retry_button.isVisible()

    presenter.refresh()

    assert presenter.active_operation_id is None
    assert dialog.status_detail.text() == message
    assert not dialog.progress_bar.isVisible()
    assert dialog.retry_button.isVisible()
    dialog.retry_button.click()
    assert retried == [True]
    surface.close_loading(session)


def test_loading_dialog_projects_owned_operation_kind(active_loader) -> None:
    _window, coordinator, _token = active_loader
    registry = OwnedWorkRegistry()
    operation = registry.begin(OwnedWorkKind.IMPORT_APPLY, cancellable=True)
    coordinator.surface.loading.operation_id = operation.operation_id
    coordinator.surface._present_loading_operation_snapshot(
        operation.operation_id, registry.claim_start(operation.operation_id)
    )

    assert coordinator.surface.loading is not None
    loading = coordinator.surface.loading.dialog
    assert loading is not None
    assert loading.progress_bar.property("operationKind") == "import_apply"


def _continue_loading_review(coordinator, token):
    return coordinator._continue_data_interpretation_import(
        source=_ReviewSource("/data", "bids"),
        choices={},
        review_state=_review_state(),
        loading=token,
    )


def test_preview_constructor_failure_keeps_recoverable_loading_error(
    active_loader, monkeypatch
) -> None:
    _window, coordinator, token = active_loader
    loading = coordinator.surface.loading.dialog
    assert loading is not None

    def fail_preview(*_args, **_kwargs):
        raise RuntimeError("preview fixture failed")

    _use_preview_dialog(monkeypatch, fail_preview)

    outcome = _continue_loading_review(coordinator, token)

    assert outcome.status is InteractionStatus.FAILED
    assert coordinator.surface.loading is not None
    assert coordinator.surface.loading is token
    assert coordinator.surface.loading.dialog is loading
    assert loading.isVisible()
    assert loading.status_title.text() == "Import review could not be prepared"
    assert loading.retry_button.isVisible()
    assert not loading.progress_bar.isVisible()


@pytest.mark.parametrize("transition", ("cancel", "shutdown", "owned_cancel"))
@pytest.mark.parametrize("phase", ("construct", "show"))
def test_preview_does_not_exec_after_transition_context_is_invalidated(
    transition: str,
    phase: str,
    active_loader,
    monkeypatch,
) -> None:
    window, coordinator, token = active_loader
    statuses: list[str] = []
    if transition == "owned_cancel":
        assert coordinator.surface.loading is not None
        coordinator.surface.loading.operation_id = "review-1"
        monkeypatch.setattr(
            application_capabilities,
            "cancel_application_operation",
            lambda _panel, operation: operation == "review-1",
        )
        monkeypatch.setattr(coordinator.surface, "status", statuses.append)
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
                coordinator.surface._cancel_loading_dialog(token)
            else:
                monkeypatch.setattr(window, "_closing_in_progress", True, raising=False)

        def exec(self) -> int:
            exec_calls.append(True)
            return int(QDialog.DialogCode.Rejected)

    _use_preview_dialog(monkeypatch, _InvalidatingPreviewDialog)

    outcome = _continue_loading_review(coordinator, token)

    assert outcome.status is InteractionStatus.CANCELLED
    assert exec_calls == []
    if transition == "owned_cancel":
        coordinator.surface._handle_owned_operation_terminal("unrelated", "cancelled")
        assert statuses == []
        coordinator.surface._handle_owned_operation_terminal("review-1", "cancelled")
        coordinator.surface._handle_owned_operation_terminal("review-1", "cancelled")
        assert statuses == ["Dataset import cancelled"]
    assert coordinator.surface.loading is None


def test_loading_dialog_is_not_disabled_with_the_busy_dataset_panel(active_loader):
    window, coordinator, token = active_loader
    dialog = coordinator.surface.loading.dialog
    coordinator.panel.setEnabled(False)

    assert coordinator.surface.active_dialog(token) is dialog
    assert dialog.parentWidget() is window
    assert dialog.isEnabled()
    assert dialog.cancel_button.isEnabled()


def _answer_resource_question(monkeypatch, *, confirm=True):
    """Drive the product confirmation buttons, leaving other alerts untouched."""
    questions = []
    original = modal_presentation.ModalAlertDialog.exec

    def answer(dialog):
        if not dialog.is_confirmation:
            return original(dialog)
        button = dialog.confirm_button if confirm else dialog.cancel_button
        assert button is not None and button.isEnabled()
        questions.append((dialog.windowTitle(), button.text()))
        button.click()
        return dialog.result()

    monkeypatch.setattr(modal_presentation.ModalAlertDialog, "exec", answer)
    return questions


@pytest.mark.parametrize(
    "challenge",
    ["confirmed", "missing", "wrong-command", "blocking"],
)
def test_review_retries_only_with_an_applicable_challenge(
    handler,
    qtbot,
    modal_alerts,
    monkeypatch,
    challenge,
    dismissed_previews,
):
    resource_questions = _answer_resource_question(monkeypatch)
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
    commands = _command_replies(
        monkeypatch,
        response,
        _successful_review_result(),
        publication=_review_publication(candidate_id="candidate-1"),
    )
    with (
        patch.object(
            coordinator,
            "_continue_data_interpretation_import",
            wraps=coordinator._continue_data_interpretation_import,
        ) as resume,
        # Observe the coordinator only. The actual wizard queues layout timers.
        patch.object(import_surface, "QTimer", wraps=QTimer) as timer,
    ):
        outcome = coordinator._prepare_review_async(
            source=_ReviewSource(
                initial.source_path, "auto", tuple(initial.label_sources)
            ),
            choices={},
        )
        assert outcome.status is InteractionStatus.ACCEPTED
        qtbot.waitUntil(lambda: bool(dismissed_previews) or bool(modal_alerts))
    timer.singleShot.assert_not_called()
    if challenge == "confirmed":
        confirmed = _confirmed_retry(initial, receipt)
        assert commands == [call(initial), call(confirmed)]
        assert resource_questions == [("Dataset Resource Check", "Continue")]
        assert len(dismissed_previews) == 1
        assert not modal_alerts
        resume.assert_called_once()
        assert resume.call_args.kwargs["source"] == _ReviewSource(
            initial.source_path, "auto", tuple(initial.label_sources)
        )
    else:
        assert commands == [call(initial)]
        [alert] = modal_alerts
        assert alert[1] is AlertSeverity.CRITICAL
        assert not resource_questions
        assert not dismissed_previews
        resume.assert_not_called()
    coordinator.surface.close_loading()


@pytest.mark.parametrize("warning", [False, True], ids=["slow", "confirmed-retry"])
def test_reload_recipe_resumes_once_after_worker_finishes(
    handler,
    qtbot,
    monkeypatch,
    paused_worker,
    warning,
    dismissed_previews,
):
    resource_questions = _answer_resource_question(monkeypatch)
    recipe = "/tmp/import_recipe.json"
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getOpenFileName", lambda *_args: (recipe, "")
    )
    hold, resume_after_heartbeat = paused_worker
    initial = ReloadInterpretationRecipeCommand(recipe)
    receipt = "reload-receipt-1"
    scan = {
        "scan_id": "scan-1",
        "source_path": "/tmp/rest.fif",
        "source_hint": "file",
        "label_sources": [],
    }
    choices = {"skip_labels": True}
    decision = {"candidate_id": "candidate-1", "decision": "safe"}
    success = _success_result(
        initial.name.value,
        scan_result=scan,
        preview={"summary": "rest"},
        candidate={"candidate_id": "candidate-1", "choices": choices},
        validation_decision=decision,
    )
    replies = [success]
    if warning:
        replies.insert(
            0, _resource_confirmation_result(receipt, command_name=initial.name.value)
        )
    commands = _command_replies(
        monkeypatch,
        *replies,
        publication=_review_publication(generation=21, candidate_id="candidate-1"),
        pause_last=hold,
    )
    with patch.object(import_surface, "QTimer", wraps=QTimer) as timer:
        handler.reload_interpretation_recipe()
        resume_after_heartbeat(lambda: bool(dismissed_previews))
        qtbot.waitUntil(lambda: bool(dismissed_previews))
    timer.singleShot.assert_not_called()
    assert dismissed_previews == [(scan, {"summary": "rest"}, decision, choices, "")]
    expected = [call(initial, expected_publication_generation=21)]
    if warning:
        assert resource_questions == [("Dataset Resource Check", "Continue")]
        confirmed = _confirmed_retry(initial, receipt)
        expected.append(call(confirmed, expected_publication_generation=21))
    else:
        assert not resource_questions
    assert commands == expected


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


@contextmanager
def _reloaded_recipe(qtbot, monkeypatch, path, dialog_type):
    """Load a recipe in the real dataset panel, closing its runtime on every exit."""
    from tests.integration.ui.data_import_wizard_harness import build_dataset_panel

    host, panel, runtime = build_dataset_panel(qtbot)
    with closing(runtime):
        _use_preview_dialog(monkeypatch, dialog_type)
        monkeypatch.setattr(
            QtWidgets.QFileDialog, "getOpenFileName", lambda *_: (str(path), "")
        )
        panel.action_handler.reload_interpretation_recipe()
        yield host, runtime


def test_restore_labels_in_skipped_recipe_reopens_original_source_before_apply(
    qtbot, monkeypatch, tmp_path: Path, rest_eeg
) -> None:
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

    class Review(data_interpretation_preview_dialog.DataInterpretationPreviewDialog):
        def exec(self) -> int:
            step = self._step_titles[self.step_stack.currentIndex()]
            reviews.append((step, self.scan_result))
            if len(reviews) == 1:
                self._go_to_step(self._step_titles.index("Load Labels"))
                self.labels.skip_labels_btn.click()
            else:
                self.reject()
            return self.result()

    with _reloaded_recipe(qtbot, monkeypatch, recipe_path, Review) as (host, runtime):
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


def test_same_named_recordings_keep_independent_subjects_through_review_and_recipe(
    qtbot, monkeypatch, tmp_path
):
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

    with _reloaded_recipe(qtbot, monkeypatch, recipe, Review) as (host, runtime):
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


@pytest.mark.parametrize("accept_replacement", [False, True])
def test_recipe_remap_requires_review_of_replacement_before_import(
    qtbot, monkeypatch, tmp_path, rest_eeg, accept_replacement
):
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

    with _reloaded_recipe(qtbot, monkeypatch, recipe, Review) as (host, runtime):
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


def test_changed_choices_repreview_retries_with_receipt_before_validation(
    handler, qtbot, monkeypatch, dismissed_previews
):
    coordinator = handler._data_interpretation
    expected_receipt = "preview-receipt-1"
    state = _review_state(22)
    commands = _command_replies(
        monkeypatch,
        _resource_confirmation_result(
            expected_receipt, command_name="preview_interpretation"
        ),
        _success_result("preview_interpretation", candidate=state.candidate),
        _success_result("validate_interpretation", validation_decision=state.decision),
        publication=_review_publication(generation=22, candidate_id="candidate-1"),
    )
    questions = _answer_resource_question(monkeypatch)

    coordinator._prepare_review_async(
        source=_ReviewSource("/data", "file"),
        choices={"skip_labels": True},
        review_state=state,
        initial_step=None,
    )
    qtbot.waitUntil(lambda: bool(dismissed_previews), timeout=3000)
    assert questions == [("Dataset Resource Check", "Continue")]
    assert dismissed_previews == [
        (
            state.scan,
            state.preview,
            state.decision,
            {"skip_labels": True},
            "Review and Import",
        )
    ]
    initial = PreviewInterpretationCommand(
        scan_id=state.identity.scan_id, choices={"skip_labels": True}
    )
    assert commands == [
        call(initial, expected_publication_generation=22),
        call(
            _confirmed_retry(initial, expected_receipt),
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
    visible_import, qtbot, monkeypatch, confirm, expected_terminal, expected_status
):
    _window, handler, status = visible_import
    messages: list[str] = []
    status.messageChanged.connect(messages.append)
    expected_receipt = "handoff-receipt"
    commands = _command_replies(
        monkeypatch,
        _resource_confirmation_result(expected_receipt),
        _success_result("apply_interpretation", applied_interpretation={}),
    )
    questions = _answer_resource_question(monkeypatch, confirm=confirm)
    with _record_handoff(
        "handoff-apply", "scan_source", enabled=expected_terminal is not None
    ) as terminal:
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
    assert questions == [
        ("Dataset Resource Check", "Continue" if confirm else "Cancel")
    ]
    assert messages == [expected_status]
    initial = ApplyInterpretationCommand(candidate_id="candidate-1", confirmed=True)
    expected = [call(initial, expected_publication_generation=0)]
    if confirm:
        confirmed = _confirmed_retry(initial, expected_receipt)
        expected.append(call(confirmed, expected_publication_generation=0))
    assert commands == expected


def test_apply_warning_handoff_retry_start_failure_reports_only_failed(
    handler,
    qtbot,
    modal_alerts,
    monkeypatch,
):
    commands = _command_replies(
        monkeypatch, _resource_confirmation_result("start-failure-receipt")
    )
    questions = _answer_resource_question(monkeypatch)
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
    with _record_handoff("handoff-start-failed", "scan_source") as terminal:
        outcome = _apply_review(handler)

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: len(terminal) == 1, timeout=2000)

    _assert_only_initial_apply(commands)
    assert questions == [("Dataset Resource Check", "Continue")]
    assert terminal[0].status is InteractionCompletionStatus.FAILED
    assert terminal[0].message
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING


def test_apply_resource_callback_is_dropped_after_owner_deletion(
    qtbot, monkeypatch, paused_worker
):
    # The test deletes this owner before the worker returns.
    panel = _ImportPanel(Study())
    handler = DatasetActionHandler(panel)
    hold, resume_after_heartbeat = paused_worker
    question = MagicMock()

    commands = _command_replies(
        monkeypatch, _resource_confirmation_result("receipt-deleted"), pause_last=hold
    )
    monkeypatch.setattr(modal_presentation, "ask_confirmation", question)
    assert _apply_review(handler).status is InteractionStatus.ACCEPTED

    def delete_owner():
        panel.deleteLater()
        qtbot.waitUntil(lambda: sip.isdeleted(panel))

    resume_after_heartbeat(lambda: question.called, while_paused=delete_owner)
    qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)
    question.assert_not_called()
    _assert_only_initial_apply(commands)


@pytest.mark.parametrize(
    "wrong_command", [False, True], ids=["blocking", "wrong-command"]
)
def test_apply_resource_rejection_is_presented_without_resubmit(
    handler, qtbot, modal_alerts, monkeypatch, wrong_command
):
    questions = _answer_resource_question(monkeypatch, confirm=False)
    result = (
        _resource_confirmation_result(
            "wrong", challenge_command_name="preview_interpretation"
        )
        if wrong_command
        else _resource_blocking_result()
    )
    commands = _command_replies(monkeypatch, result)
    assert _apply_review(handler).status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: bool(modal_alerts) or bool(questions))
    _assert_only_initial_apply(commands)
    assert not questions
    [alert] = modal_alerts
    assert alert[1:3] == (AlertSeverity.CRITICAL, "Dataset Resource Check")


@pytest.fixture
def handler(qtbot, review_service) -> DatasetActionHandler:
    panel = _ImportPanel(review_service.study)
    qtbot.addWidget(panel)
    return DatasetActionHandler(panel)


@pytest.mark.parametrize("action", ["save", "reload", "blocked_reload"])
def test_recipe_requires_review_before_chooser_and_dispatch(
    handler, review_service, modal_alerts, monkeypatch, action
):
    def unexpected(*_args, **_kwargs):
        pytest.fail("Missing review must block both chooser and dispatch")

    # Save has an applied interpretation but no capability. Reload loses
    # the entire publication before it can read a review context.
    publication = None
    if action == "save":
        publication = replace(
            _review_publication(interpretation_id="applied"),
            capabilities=CapabilityPolicy({}),
        )
    elif action == "blocked_reload":
        name = CommandName.RELOAD_INTERPRETATION_RECIPE
        capability = CommandCapability(
            name, enabled=False, reasons=["Recipe reload is unavailable."]
        )
        publication = replace(
            _review_publication(),
            capabilities=CapabilityPolicy({name.value: capability}),
        )
    monkeypatch.setattr(review_service, "get_view_publication", lambda: publication)
    method = "getSaveFileName" if action == "save" else "getOpenFileName"
    monkeypatch.setattr(QtWidgets.QFileDialog, method, unexpected)
    monkeypatch.setattr(
        application_capabilities, "execute_application_command_async", unexpected
    )

    if action == "save":
        _save_reviewed_recipe(handler)
    else:
        handler.reload_interpretation_recipe()
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING
    if action != "save":
        assert alert[2] == "Recipe Reload Blocked"
        assert alert[3] == (
            "Recipe reload is unavailable."
            if publication is not None
            else "Data interpretation availability is unavailable right now."
        )


def _abandon_recipe_picker(handler, stage, stop, monkeypatch):
    def recipe_path(*_args):
        stop()
        return "import_recipe.json", ""

    method = "getOpenFileName" if stage == "reload" else "getSaveFileName"
    monkeypatch.setattr(QtWidgets.QFileDialog, method, recipe_path)
    if stage == "reload":
        handler.reload_interpretation_recipe()
    else:
        _save_reviewed_recipe(handler)


@pytest.mark.usefixtures("allow_real_modals")
@pytest.mark.parametrize("stage", ["source", "subjects", "save", "reload", "loading"])
@pytest.mark.parametrize("abandon", ["stop", "shutdown"])
def test_abandoned_import_never_dispatches_after_a_modal(
    visible_import, monkeypatch, stage, abandon
) -> None:
    window, handler, _status = visible_import
    coordinator = handler._data_interpretation
    terminal = []
    session = InteractionCompletionSession(
        request_id="abandoned", command_name="scan_source", on_terminal=terminal.append
    )

    commands = _command_replies(
        monkeypatch, publication=_review_publication(interpretation_id="applied")
    )

    def stop():
        if abandon == "stop":
            session.cancel("Assistant stopped", notify=False)
        else:
            cast(Any, window)._closing_in_progress = True

    def choose(dialog):
        if stage == "source":
            dialog.path_edit.setText("reviewed.fif")
            button = dialog.button_box.button(
                QtWidgets.QDialogButtonBox.StandardButton.Ok
            )
        else:
            button = dialog.continue_button
        assert button.isEnabled()
        stop()
        button.click()
        assert dialog.get_result()
        return dialog.result()

    with bind_interaction_completion(session):
        if stage == "loading":
            loading_dialog = (
                data_interpretation_loading_dialog.DataInterpretationLoadingDialog
            )
            show = loading_dialog.show

            def show_then_stop(dialog):
                show(dialog)
                stop()

            monkeypatch.setattr(loading_dialog, "show", show_then_stop)
            outcome = coordinator._prepare_review_async(
                source=_ReviewSource("/data", "file"), choices={}
            )
            assert outcome.status is InteractionStatus.CANCELLED
        elif stage in {"source", "subjects"}:
            from XBrainLab.ui.dialogs.dataset.bids_subject_selection_dialog import (
                BidsSubjectSelectionDialog,
            )
            from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (
                EegSourceChooserDialog,
            )

            chooser = (
                EegSourceChooserDialog
                if stage == "source"
                else BidsSubjectSelectionDialog
            )
            with answer_dialogs((chooser, choose)):
                if stage == "source":
                    outcome = handler.import_data()
                else:
                    outcome = coordinator._present_bids_subject_catalog(
                        "/data",
                        {
                            "subjects": [{"subject": "01", "eeg_file_count": 1}],
                            "eeg_file_count": 1,
                        },
                    )
            assert outcome.status is InteractionStatus.CANCELLED
        else:
            _abandon_recipe_picker(handler, stage, stop, monkeypatch)

    assert session.is_terminal or getattr(window, "_closing_in_progress", False)
    assert application_command_registry().active_count(handler.panel) == 0
    assert not terminal
    assert not commands
    assert coordinator.surface.loading is None


@pytest.mark.parametrize("stage", ["review", "preview", "validate"])
def test_import_dispatch_refusal_dismisses_the_loading_dialog(
    visible_import, modal_alerts, monkeypatch, stage
) -> None:
    _window, handler, _status = visible_import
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
        loading = coordinator.surface.loading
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
    if stage == "review":
        coordinator._prepare_review_async(
            source=_ReviewSource("/data", "file"), choices={}
        )
    else:
        coordinator._prepare_review_async(
            source=_ReviewSource("/data", "file"),
            choices={},
            review_state=_review_state(),
            initial_step="Match Labels",
        )

    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING
    [dialog] = dialogs
    assert not dialog.isVisible()
    assert coordinator.surface.loading is None


def test_retry_after_failed_validation_uses_the_preview_generation(
    handler, qtbot, monkeypatch, dismissed_previews
):
    coordinator = handler._data_interpretation
    state = _review_state(18)
    preview = _success_result("preview_interpretation", candidate=state.candidate)
    commands = _command_replies(
        monkeypatch,
        preview,
        _recoverable_failure("validate_interpretation", ErrorType.VALIDATION, "Retry"),
        preview,
        _success_result("validate_interpretation", validation_decision=state.decision),
        publication=_review_publication(generation=18, candidate_id="candidate-1"),
    )
    coordinator._prepare_review_async(
        source=_ReviewSource("/data", "file"),
        choices={},
        review_state=_review_state(17),
        initial_step="Match Labels",
    )
    retry = coordinator.surface.loading.dialog.retry_button
    qtbot.waitUntil(retry.isVisible)
    retry.click()
    qtbot.waitUntil(lambda: bool(dismissed_previews))
    assert [entry.kwargs["expected_publication_generation"] for entry in commands] == [
        17,
        18,
        18,
        18,
    ]


@pytest.mark.parametrize("late", ["cancelled", "warning", "success", "queued-reopen"])
def test_replaced_preview_cannot_interrupt_a_new_import(
    pending_import, monkeypatch, late, dismissed_previews
):
    handler, _, execute = pending_import
    coordinator = handler._data_interpretation
    questions = _answer_resource_question(monkeypatch)
    coordinator._prepare_review_async(
        source=_ReviewSource("/old", "file"),
        choices={},
        review_state=_review_state(17),
        initial_step="Match Labels",
    )
    deliver = execute.call_args.kwargs["on_result"]
    name = "preview_interpretation"
    if late == "queued-reopen":
        assert deliver(_cancelled_result(name)).status is InteractionStatus.ACCEPTED
    coordinator._prepare_review_async(source=_ReviewSource("/new", "file"), choices={})
    current = coordinator.surface.loading
    if late != "queued-reopen":
        result = {
            "cancelled": _cancelled_result(name),
            "warning": _resource_confirmation_result("old", command_name=name),
            "success": _success_result(name, candidate=_review_state().candidate),
        }[late]
        assert deliver(result).status is InteractionStatus.CANCELLED
    _drain_deferred_deletes()
    assert coordinator.surface.loading is current and current.dialog.isVisible()
    assert not dismissed_previews and not questions
    assert execute.call_count == 2
