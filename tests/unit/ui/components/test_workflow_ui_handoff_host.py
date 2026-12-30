"""Product-host contract for typed assistant workflow handoffs."""

from __future__ import annotations

from operator import attrgetter
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from tests.unit.llm.tools.real.dispatch import dispatch_ui_tool
from XBrainLab.backend.application.commands import CommandName
from XBrainLab.backend.application.results import ChangedState, CommandResult
from XBrainLab.llm.agent.ui_handoff import (
    WorkflowUiHandoffRequest,
    WorkflowUiHandoffResolutionStatus,
    WorkflowUiHandoffSurfaceKind,
    build_tool_workflow_handoff,
    workflow_ui_handoff_routes,
)
from XBrainLab.llm.tools.result_contract import UiRequest, UiRequestKind
from XBrainLab.ui.components.workflow_surface_router import WorkflowPanel
from XBrainLab.ui.components.workflow_ui_handoff_host import WorkflowUiHandoffHost
from XBrainLab.ui.interaction_outcome import (
    InteractionCommandCallbacks,
    InteractionCompletionEvent,
    InteractionCompletionStatus,
    InteractionOutcome,
    current_interaction_completion,
)


@pytest.fixture
def window(make_lazy_window):
    """Record navigation while keeping the desktop and its typed panel ports."""
    from XBrainLab.ui.main_window import MainWindow

    class ObservedWindow(MainWindow):
        def switch_page(self, index, **kwargs):
            self.navigation_calls.append(index)
            return super().switch_page(index, **kwargs)

    desktop = make_lazy_window(ObservedWindow)
    desktop.navigation_calls = []
    return desktop


def _surface(window, index, method):
    """Stop at the requested dialog or action, leaving actual routing in place."""
    assert window._materialize_panel(index) is not None
    parent, name = method.rsplit(".", 1)
    owner = attrgetter(parent)(window)
    if name == "compute_saliency":
        owner.sidebar.set_saliency = lambda: pytest.fail("Unexpected saliency settings")
    action = MagicMock(
        spec=getattr(owner, name), return_value=InteractionOutcome.completed()
    )
    setattr(owner, name, action)
    return action


@pytest.fixture
def epoch_action(window):
    return _surface(window, 1, "preprocess_panel.sidebar.open_epoching")


@pytest.fixture
def montage_action(window):
    return _surface(window, 0, "dataset_panel.sidebar.open_electrode_layout")


def _registered_tool_handoff(tool_name: str) -> WorkflowUiHandoffRequest:
    outcome = dispatch_ui_tool(tool_name, {})
    assert outcome.success
    assert isinstance(outcome.result, UiRequest)
    assert outcome.result.kind is UiRequestKind.WORKFLOW_HANDOFF
    request = build_tool_workflow_handoff(outcome.result.params)
    assert request is not None
    return request


@pytest.mark.parametrize(
    ("tool_name", "command", "panel_index", "expected_method"),
    [
        (
            "import_eeg_data",
            CommandName.SCAN_SOURCE,
            0,
            "dataset_panel.action_handler.import_data",
        ),
        (
            "select_channels",
            CommandName.PREPROCESS,
            0,
            "dataset_panel.sidebar.open_channel_selection",
        ),
        (
            "set_montage",
            CommandName.APPLY_MONTAGE,
            0,
            "dataset_panel.sidebar.open_electrode_layout",
        ),
        (
            "create_epochs",
            CommandName.CREATE_EPOCH,
            1,
            "preprocess_panel.sidebar.open_epoching",
        ),
        (
            "configure_dataset_split",
            CommandName.CONFIGURE_DATASET_SPLIT,
            2,
            "training_panel.sidebar.split_data",
        ),
        (
            "select_model",
            CommandName.CONFIGURE_TRAINING,
            2,
            "training_panel.sidebar.select_model",
        ),
        (
            "configure_training",
            CommandName.CONFIGURE_TRAINING,
            2,
            "training_panel.sidebar.training_setting",
        ),
        (
            "compute_saliency",
            CommandName.SALIENCY,
            4,
            "visualization_panel.compute_saliency",
        ),
    ],
)
def test_registered_gui_tools_reach_their_existing_surface(
    window,
    tool_name,
    command,
    panel_index,
    expected_method,
) -> None:
    """Use real tool producers, not hand-authored legacy handoff payloads."""
    request = _registered_tool_handoff(tool_name)
    assert request.command is command
    assert request.tool_name == tool_name
    action = _surface(window, panel_index, expected_method)
    host = WorkflowUiHandoffHost(window)

    result = host.open(request)

    assert result.status is WorkflowUiHandoffResolutionStatus.COMPLETED
    assert result.matches(request)
    assert host.active_request is None
    assert window.navigation_calls == [panel_index]
    action.assert_called_once_with()
    assert window.stack.currentIndex() == panel_index


def test_auto_approval_scoped_to_saliency_handoff(window):
    host = WorkflowUiHandoffHost(window)
    compute = _surface(window, 4, "visualization_panel.compute_saliency")
    host.open(
        WorkflowUiHandoffRequest.for_action(
            "saliency", auto_accept_resource_warning=True
        )
    )
    host.open(WorkflowUiHandoffRequest.for_action("saliency"))
    from unittest.mock import call

    assert compute.call_args_list == [call(auto_accept_resource_warning=True), call()]


def test_host_route_table_is_derived_from_typed_handoff_descriptors(window) -> None:
    host = WorkflowUiHandoffHost(window)

    for descriptor in workflow_ui_handoff_routes():
        route = host._router.route_for(descriptor.command.value)

        assert route is not None
        assert route.panel.value == descriptor.target_panel.value
        assert (route.open_surface is not None) is (
            descriptor.surface_kind
            in {
                WorkflowUiHandoffSurfaceKind.DIALOG,
                WorkflowUiHandoffSurfaceKind.ACTION,
            }
        )


def _scheduled_acceptance(
    scheduled_callbacks: list[InteractionCommandCallbacks] | None = None,
) -> InteractionOutcome:
    completion = current_interaction_completion()
    assert completion is not None
    callbacks = completion.prepare_command(
        context=object(),
        on_result=lambda _result: None,
        on_error=None,
    )
    callbacks.mark_started(True)
    if scheduled_callbacks is not None:
        scheduled_callbacks.append(callbacks)
    return InteractionOutcome.accepted("Epoch creation was scheduled.")


@pytest.mark.parametrize(
    ("command", "fields", "index", "panel", "method"),
    [
        (
            "create_epoch",
            ("epoch_window",),
            1,
            "Preprocess",
            "preprocess_panel.sidebar.open_epoching",
        ),
        (
            "apply_montage",
            ("channel_mapping",),
            0,
            "Dataset",
            "dataset_panel.sidebar.open_electrode_layout",
        ),
        (
            "configure_dataset_split",
            ("split_strategy",),
            2,
            "Training",
            "training_panel.sidebar.split_data",
        ),
        (
            "configure_dataset_split",
            (),
            2,
            "Training",
            "training_panel.sidebar.split_data",
        ),
        (
            "configure_training",
            ("training_options",),
            2,
            "Training",
            "training_panel.sidebar.training_setting",
        ),
        ("scan_source", (), 0, "Dataset", "dataset_panel.action_handler.import_data"),
        ("saliency", (), 4, "Visualization", "visualization_panel.compute_saliency"),
    ],
)
def test_modal_decisions_route_without_supplying_choices(
    window, command, fields, index, panel, method
):
    action = _surface(window, index, method)
    host = WorkflowUiHandoffHost(window)
    request = (
        WorkflowUiHandoffRequest.for_action(command)
        if command == "saliency"
        else WorkflowUiHandoffRequest.for_decision(command, decision_fields=fields)
    )
    outcome = host.open(request)
    assert outcome.status is WorkflowUiHandoffResolutionStatus.COMPLETED
    assert outcome.matches(request)
    assert outcome.command_name == command
    assert outcome.decision_fields == fields
    assert window.navigation_calls == [index]
    action.assert_called_once_with()
    assert window.stack.currentIndex() == index
    if command == "apply_montage":
        route = host._router.route_for(command)
        assert route is not None and route.panel is WorkflowPanel.DATASET
    if command in {"create_epoch", "apply_montage"}:
        assert window.statusBar().currentMessage() == f"Opened {panel} panel."


def test_unmaterialized_modal_handoff_defers_without_touching_placeholder(
    window,
) -> None:
    """Workflow routing must not inspect a panel until async preparation completes."""
    window._request_panel_prepare = lambda index: None
    assert 1 not in window._loaded_panel_indices
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision(
        "create_epoch",
        decision_fields=("epoch_window",),
    )

    outcome = host.open(request)

    assert outcome.status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
    assert host.active_request is request
    assert window.navigation_calls == [1]
    [(ready, failed)] = window._panel_callbacks[1]
    assert callable(ready) and callable(failed)
    assert window.statusBar().currentMessage() == "Opening Preprocess..."


@pytest.mark.parametrize(
    ("tool", "selected", "other"),
    [
        ("select_model", "select_model", "training_setting"),
        ("configure_training", "training_setting", "select_model"),
    ],
)
def test_cancelled_training_handoff_stops_at_requested_dialog(
    window, tool, selected, other
):
    method = _surface(window, 2, f"training_panel.sidebar.{selected}")
    unused = _surface(window, 2, f"training_panel.sidebar.{other}")
    method.return_value = InteractionOutcome.cancelled("Training setup cancelled.")
    host = WorkflowUiHandoffHost(window)
    request = _registered_tool_handoff(tool)
    outcome = host.open(request)
    assert outcome.status is WorkflowUiHandoffResolutionStatus.CANCELLED
    assert outcome.matches(request)
    assert host.active_request is None
    method.assert_called_once_with()
    unused.assert_not_called()


@pytest.mark.parametrize(
    ("command", "abandon", "status"),
    [
        ("create_epoch", False, WorkflowUiHandoffResolutionStatus.COMPLETED),
        ("configure_dataset_split", False, WorkflowUiHandoffResolutionStatus.FAILED),
        ("create_epoch", True, None),
    ],
)
def test_pending_epoch_command_resolves_only_the_active_handoff(
    window, epoch_action, command, abandon, status
):
    scheduled = []
    epoch_action.side_effect = lambda: _scheduled_acceptance(scheduled)
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("create_epoch")
    terminal = []
    initial = host.open(request, on_terminal=terminal.append)
    assert initial.status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
    assert host.active_request is request
    if abandon:
        host.abandon_active()
    changed = (
        ChangedState(epoch_changed=True)
        if command == "create_epoch"
        else ChangedState(datasets_changed=True)
    )
    scheduled[0].on_result(
        CommandResult.success_result(
            command_name=command,
            message="Command completed.",
            state={},
            changed_state=changed,
        )
    )
    assert host.active_request is None
    if abandon:
        assert terminal == []
    else:
        [outcome] = terminal
        assert outcome.status is status
        assert outcome.matches(request)


def test_mismatched_async_callback_is_rejected_without_resolving_current_request(
    window, epoch_action
) -> None:
    epoch_action.side_effect = _scheduled_acceptance
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("create_epoch")
    terminal = []
    host.open(request, on_terminal=terminal.append)

    for request_id, command in (
        ("stale-request", request.command_name),
        (request.request_id, "configure_dataset_split"),
    ):
        accepted = host.resolve_terminal(
            InteractionCompletionEvent(
                request_id=request_id,
                command_name=command,
                status=InteractionCompletionStatus.COMPLETED,
            )
        )
        assert accepted is False
        assert terminal == []
        assert host.active_request is request


def test_malformed_async_callback_fails_current_request_instead_of_sticking(
    window, epoch_action
) -> None:
    epoch_action.side_effect = _scheduled_acceptance
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("create_epoch")
    terminal = []
    host.open(request, on_terminal=terminal.append)

    accepted = host.resolve_terminal({"status": "completed"})

    assert accepted is True
    assert terminal[0].status is WorkflowUiHandoffResolutionStatus.FAILED
    assert host.active_request is None


def test_rejected_terminal_callback_retains_delivery_for_explicit_retry(
    window, epoch_action
) -> None:
    epoch_action.side_effect = _scheduled_acceptance
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("create_epoch")
    deliveries = []

    def _reject_once(resolution):
        deliveries.append(resolution)
        return len(deliveries) > 1

    host.open(request, on_terminal=_reject_once)

    assert (
        host.resolve_terminal(
            InteractionCompletionEvent(
                request_id=request.request_id,
                command_name=request.command_name,
                status=InteractionCompletionStatus.COMPLETED,
            )
        )
        is False
    )
    assert host.active_request is request

    assert host.retry_terminal_delivery() is True
    assert deliveries[0] is deliveries[1]
    assert host.active_request is None


def test_epoch_handoff_without_registered_command_returns_failed_resolution(
    window, epoch_action
) -> None:
    epoch_action.return_value = InteractionOutcome.accepted(
        "No applicable change was selected."
    )
    host = WorkflowUiHandoffHost(window)

    outcome = host.open(WorkflowUiHandoffRequest.for_decision("create_epoch"))

    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert host.active_request is None


def test_montage_navigation_failure_returns_correlated_failed_resolution(
    window, montage_action
) -> None:
    window.switch_page = MagicMock(
        side_effect=RuntimeError("private navigation detail")
    )
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("apply_montage")

    outcome = host.open(request)

    assert outcome.request_id == request.request_id
    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert "private navigation detail" not in outcome.message
    montage_action.assert_not_called()


def test_montage_handoff_preserves_cancelled_dataset_outcome(
    window, montage_action
) -> None:
    montage_action.return_value = InteractionOutcome.cancelled(
        "Electrode layout was cancelled."
    )
    host = WorkflowUiHandoffHost(window)

    outcome = host.open(WorkflowUiHandoffRequest.for_decision("apply_montage"))

    assert outcome.status is WorkflowUiHandoffResolutionStatus.CANCELLED
    montage_action.assert_called_once_with()


def test_montage_dialog_failure_returns_correlated_failed_resolution(
    window, montage_action
) -> None:
    montage_action.side_effect = RuntimeError("private montage detail")
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("apply_montage")

    outcome = host.open(request)

    assert outcome.request_id == request.request_id
    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert "private montage detail" not in outcome.message


def test_invalid_dialog_outcome_fails_closed(window, epoch_action) -> None:
    epoch_action.return_value = True
    host = WorkflowUiHandoffHost(window)

    outcome = host.open(WorkflowUiHandoffRequest.for_decision("create_epoch"))

    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert "valid outcome" in outcome.message


def test_failed_modal_outcome_is_preserved_without_claiming_completion(
    window, epoch_action
) -> None:
    epoch_action.return_value = InteractionOutcome.failed(
        "Epoch settings could not be opened."
    )
    host = WorkflowUiHandoffHost(window)

    outcome = host.open(WorkflowUiHandoffRequest.for_decision("create_epoch"))

    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert outcome.message == "Epoch settings could not be opened."


def test_host_rejects_untyped_payload_instead_of_inferring_command_text(window) -> None:
    host = WorkflowUiHandoffHost(window)

    with pytest.raises(TypeError, match="WorkflowUiHandoffRequest"):
        cast(Any, host).open(
            {"tool_name": "create_epoch", "command": "configure_dataset_split"}
        )
