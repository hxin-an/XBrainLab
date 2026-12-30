"""Lifecycle outcomes for modal handoffs deferred by lazy panel loading."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtWidgets import QStatusBar

from XBrainLab.backend.application.results import ChangedState, CommandResult
from XBrainLab.llm.agent.ui_handoff import (
    WorkflowUiHandoffRequest,
    WorkflowUiHandoffResolution,
    WorkflowUiHandoffResolutionStatus,
)
from XBrainLab.ui.components.workflow_ui_handoff_host import WorkflowUiHandoffHost
from XBrainLab.ui.interaction_outcome import (
    InteractionOutcome,
    current_interaction_completion,
)
from XBrainLab.ui.panel_navigation import PanelPreparationFailure


@pytest.fixture(autouse=True)
def _qt(qapp):
    """Construct the production status surface under Qt."""


class _DeferredWindow:
    def __init__(self, open_epoching: Callable[[], InteractionOutcome]) -> None:
        self.ready_callbacks: list[Callable[[object], None]] = []
        self.failed_callbacks: list[Callable[[object], None]] = []
        self.navigation_calls: list[int] = []
        self.navigation_sessions: list[Any] = []
        self.status_bar = QStatusBar()
        self.opened = []

        def show_dialog():
            self.opened.append(current_interaction_completion())
            return open_epoching()

        self.preprocess_panel = SimpleNamespace(
            sidebar=SimpleNamespace(open_epoching=show_dialog)
        )

    def switch_page(
        self,
        index: int,
        *,
        on_ready: Callable[[object], None] | None = None,
        on_failed: Callable[[object], None] | None = None,
    ) -> bool:
        self.navigation_calls.append(index)
        self.navigation_sessions.append(current_interaction_completion())
        if on_ready is not None:
            self.ready_callbacks.append(on_ready)
        if on_failed is not None:
            self.failed_callbacks.append(on_failed)
        return False

    def statusBar(self) -> Any:
        return self.status_bar

    def deliver_ready(self) -> None:
        self.ready_callbacks[0](self.preprocess_panel)


class _FailingDeferredWindow(_DeferredWindow):
    def switch_page(self, index, **callbacks):
        super().switch_page(index, **callbacks)
        raise RuntimeError("panel preparation could not start")


class _SynchronouslyFailedWindow(_DeferredWindow):
    def switch_page(self, index, **callbacks):
        super().switch_page(index, **callbacks)
        self.failed_callbacks[0](
            PanelPreparationFailure(
                panel_index=index,
                panel_name="Preprocess",
                message="Could not open Preprocess.",
            )
        )
        return False


def _epoch_request():
    return WorkflowUiHandoffRequest.for_decision(
        "create_epoch", decision_fields=("epoch_window",)
    )


@pytest.mark.parametrize("detach", [True, False])
def test_deferred_completion_preserves_desktop_delivery_across_restart(detach):
    callbacks = []
    desktop = []

    def schedule():
        session = current_interaction_completion()
        assert session is not None
        command = session.prepare_command(
            context=object(), on_result=desktop.append, on_error=None
        )
        command.mark_started(True)
        callbacks.append(command)
        return InteractionOutcome.accepted("Epoch creation was scheduled.")

    window = _DeferredWindow(schedule)
    host = WorkflowUiHandoffHost(window)
    request = _epoch_request()
    terminal = []
    initial = host.open(request, on_terminal=terminal.append)
    assert initial.status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
    assert not initial.status.is_terminal
    assert host.active_request is request
    assert not terminal and not window.opened
    window.deliver_ready()
    assert host.active_request is request
    assert not terminal
    (session,) = window.opened
    assert session is window.navigation_sessions[0]
    assert session.request_id == request.request_id
    assert session.command_name == request.command_name
    if detach:
        host.detach_assistant()
        assert host.active_request is None
        new = _epoch_request()
        new_results = []
        host.open(new, on_terminal=new_results.append)

    def completed(message):
        return CommandResult.success_result(
            command_name="create_epoch",
            message=message,
            state={},
            changed_state=ChangedState(epoch_changed=True),
        )

    result = completed("Epoch creation completed.")
    (command,) = callbacks
    command.on_result(result)
    window.deliver_ready()
    command.on_result(result if detach else completed("Duplicate epoch completion."))
    assert desktop == [result]
    assert len(window.opened) == 1
    if detach:
        assert not terminal and not new_results
        assert host.active_request is new
    else:
        (outcome,) = terminal
        assert outcome.status is WorkflowUiHandoffResolutionStatus.COMPLETED
        assert outcome.matches(request)
        assert host.active_request is None


def test_restart_detach_prevents_unstarted_deferred_dialog_from_opening():
    window = _DeferredWindow(lambda: InteractionOutcome.cancelled())
    host = WorkflowUiHandoffHost(window)
    host.open(_epoch_request())
    host.detach_assistant()
    window.deliver_ready()
    assert not window.opened
    assert host.active_request is None


@pytest.mark.parametrize(
    ("modal_outcome", "expected_status"),
    [
        (
            InteractionOutcome.completed("Epoch settings were applied."),
            WorkflowUiHandoffResolutionStatus.COMPLETED,
        ),
        (
            InteractionOutcome.cancelled("Epoch settings were cancelled."),
            WorkflowUiHandoffResolutionStatus.CANCELLED,
        ),
        (
            InteractionOutcome.accepted("Epoch settings were accepted."),
            WorkflowUiHandoffResolutionStatus.FAILED,
        ),
        (
            InteractionOutcome.failed("Epoch settings could not be opened."),
            WorkflowUiHandoffResolutionStatus.FAILED,
        ),
    ],
)
def test_deferred_modal_delivers_one_immediate_terminal_outcome(
    modal_outcome: InteractionOutcome,
    expected_status: WorkflowUiHandoffResolutionStatus,
) -> None:
    window = _DeferredWindow(lambda: modal_outcome)
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("create_epoch")
    terminal: list[WorkflowUiHandoffResolution] = []

    initial = host.open(request, on_terminal=terminal.append)
    window.deliver_ready()
    window.deliver_ready()

    assert initial.status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
    assert len(terminal) == 1
    assert terminal[0].status is expected_status
    assert terminal[0].matches(request)
    assert host.active_request is None
    assert len(window.opened) == 1


@pytest.mark.parametrize("abandon", [True, False])
def test_late_ready_after_preparation_failure_never_opens_dialog(abandon):
    window = _DeferredWindow(
        lambda: InteractionOutcome.completed("Epoch settings were applied.")
    )
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("create_epoch")
    terminal: list[WorkflowUiHandoffResolution] = []

    initial = host.open(request, on_terminal=terminal.append)

    assert initial.status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
    assert len(window.failed_callbacks) == 1
    if abandon:
        host.abandon_active()

    window.failed_callbacks[0](
        PanelPreparationFailure(
            panel_index=1,
            panel_name="Preprocess",
            message="Could not open Preprocess.",
        )
    )
    window.deliver_ready()

    if abandon:
        assert terminal == []
    else:
        [outcome] = terminal
        assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
        assert outcome.matches(request)
    assert host.active_request is None
    assert not window.opened


@pytest.mark.parametrize(
    "window_type", [_SynchronouslyFailedWindow, _FailingDeferredWindow]
)
def test_synchronous_prepare_start_failure_returns_correlated_terminal(window_type):
    window = window_type(
        lambda: InteractionOutcome.completed("Epoch settings were applied.")
    )
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("create_epoch")

    outcome = host.open(request)
    window.deliver_ready()

    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert outcome.matches(request)
    assert host.active_request is None
    assert not window.opened
