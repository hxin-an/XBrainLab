"""Loading surfaces, owned progress and cancellation during review transitions."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6.QtWidgets import QDialog, QMainWindow, QWidget

from XBrainLab.backend.application import (
    CommandName,
    ErrorType,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
)
from XBrainLab.backend.application.owned_work import (
    OwnedWorkKind,
    OwnedWorkRegistry,
)
from XBrainLab.ui import application_capabilities, async_command_runner
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.components import modal_presentation
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.dialogs.dataset import (
    data_interpretation_preview_dialog,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionEvent,
    InteractionCompletionSession,
    InteractionCompletionStatus,
    InteractionOutcome,
    InteractionStatus,
    reserve_interaction_continuation,
)
from XBrainLab.ui.panels.dataset import (
    data_interpretation_action_coordinator as import_flow,
)
from XBrainLab.ui.panels.dataset import (
    import_commands,
)
from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
    DataInterpretationActionCoordinator,
    _ReviewSource,
)

from .interpretation_support import (
    _cancelled_result,
    _drain_deferred_deletes,
    _record_handoff,
    _resource_confirmation_result,
    _review_publication,
    _review_state,
    _submit_preview_dialog,
    _success_result,
    _use_preview_dialog,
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


def test_catalog_scan_can_be_cancelled_before_worker_starts(
    visible_import, qtbot, modal_alerts, monkeypatch, tmp_path, review_service
):
    """The pending catalog is visible and cancellable at the scheduler boundary."""
    _window, handler, status = visible_import
    pool = async_command_runner.QThreadPool.globalInstance()
    assert pool is not None
    pending = []
    coordinator = handler._data_interpretation
    # An empty catalog would raise a warning. The suite's modal guard also
    # fails if the cancelled request opens the actual subject chooser.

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


@pytest.mark.parametrize(
    "cancel", [False, True], ids=["completed", "cancelled-with-late-success"]
)
def test_slow_review_keeps_loading_visible_and_discards_cancelled_results(
    visible_import, qtbot, monkeypatch, paused_worker, rest_eeg, review_service, cancel
):
    _window, handler, status = visible_import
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
        if not isinstance(command, ReviewInterpretationCommand):
            return execute(command, **kwargs)
        assert kwargs["expected_publication_generation"] is None
        hold()
        return execute(command, **kwargs)

    cancelled_results = []
    if cancel:
        # Keep an admissible real result to deliver after cancelling the next
        # worker. A mismatched publication could hide a stale-dialog bug.
        worker = review_service.execute
        previous = worker(ReviewInterpretationCommand(str(rest_eeg)))
        assert previous.ok, previous.message

        def late_success(command, **kwargs):
            if not isinstance(command, ReviewInterpretationCommand):
                return worker(command, **kwargs)
            cancelled_results.append(worker(command, **kwargs))
            return previous

        monkeypatch.setattr(review_service, "execute", late_success)
    monkeypatch.setattr(review_service, "_execute_command", pause_review)
    outcome = coordinator._prepare_review_async(
        source=_ReviewSource(str(rest_eeg), "auto"), choices={}
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    assert statuses[0] == "Preparing selected EEG data..."
    assert "Import review ready." not in statuses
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

    resume_after_heartbeat(
        lambda: bool(loading_at_preview), while_paused=inspect_loading
    )
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(handler.panel) == 0
    )

    if cancel:
        [cancelled] = cancelled_results
        assert cancelled.error_type is ErrorType.CANCELLED
        import_flow.verified_review(handler.panel, previous)
        assert not loading_at_preview
        assert (
            review_service.get_owned_operation(session.operation_id).phase.value
            == "cancelled"
        )
    else:
        assert loading_at_preview == [(session, True)]
        assert coordinator.surface.loading is None
        assert statuses.count("Import review ready.") == 1


def test_review_keeps_atomic_loading_ownership_across_slow_preview_construction(
    visible_import, qtbot, monkeypatch, rest_eeg, review_service
) -> None:
    """A slow constructor must not create a loader-to-preview visibility gap."""
    _window, handler, _status = visible_import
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
def active_loader(visible_import):
    """A real loader and its owner immediately before opening the review."""
    window, handler, _status = visible_import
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
    review_service,
) -> None:
    window, coordinator, token = active_loader
    statuses: list[str] = []
    window.statusBar().messageChanged.connect(statuses.append)
    registry = review_service.owned_work
    if transition == "owned_cancel":
        operation = registry.begin(OwnedWorkKind.IMPORT_REVIEW, cancellable=True)
        operation_id = operation.operation_id
        registry.claim_start(operation_id)
        coordinator.surface.bind_operation(operation_id, token)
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
                cast(Any, window)._closing_in_progress = True

        def exec(self) -> int:
            exec_calls.append(True)
            return int(QDialog.DialogCode.Rejected)

    _use_preview_dialog(monkeypatch, _InvalidatingPreviewDialog)

    outcome = _continue_loading_review(coordinator, token)

    assert outcome.status is InteractionStatus.CANCELLED
    assert exec_calls == []
    if transition == "owned_cancel":
        assert registry.snapshot(operation_id).cancel_requested
        registry.finish_cancelled(operation_id)
        statuses.clear()
        coordinator.surface._handle_owned_operation_terminal("unrelated", "cancelled")
        assert statuses == []
        coordinator.surface._handle_owned_operation_terminal(operation_id, "cancelled")
        coordinator.surface._handle_owned_operation_terminal(operation_id, "cancelled")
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
