"""Product-host contract for typed assistant workflow handoffs."""

from __future__ import annotations

from operator import attrgetter
from types import SimpleNamespace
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


def _main_window() -> Any:
    def completed(message):
        return MagicMock(return_value=InteractionOutcome.completed(message))

    window = SimpleNamespace(
        statusBar=MagicMock(),
        dataset_panel=SimpleNamespace(
            action_handler=SimpleNamespace(
                import_data=completed("Data imported."),
                review_current_import=completed("Data imported."),
            ),
            sidebar=SimpleNamespace(
                open_channel_selection=completed("Channels selected."),
                open_electrode_layout=completed("Electrode layout applied."),
            ),
        ),
        preprocess_panel=SimpleNamespace(
            sidebar=SimpleNamespace(
                open_epoching=completed("Epoch settings were saved.")
            )
        ),
        training_panel=SimpleNamespace(
            sidebar=SimpleNamespace(
                split_data=completed("Dataset created."),
                training_setting=completed("Training settings were saved."),
                select_model=completed("Model selected."),
            )
        ),
        visualization_panel=SimpleNamespace(
            compute_saliency=completed("Saliency ready."),
            sidebar=SimpleNamespace(
                set_saliency=MagicMock(
                    return_value=InteractionOutcome.cancelled(
                        "Saliency settings were cancelled."
                    )
                )
            ),
        ),
    )
    window.navigation_calls = []
    window.navigation_callbacks = []
    window.navigation_error = None

    def switch_page(index: int, *, on_ready, on_failed) -> bool:
        window.navigation_calls.append(index)
        window.navigation_callbacks.append((on_ready, on_failed))
        if window.navigation_error is not None:
            raise window.navigation_error
        on_ready(None)
        return True

    window.switch_page = switch_page
    return window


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
    tool_name,
    command,
    panel_index,
    expected_method,
) -> None:
    """Use real tool producers, not hand-authored legacy handoff payloads."""
    request = _registered_tool_handoff(tool_name)
    assert request.command is command
    assert request.tool_name == tool_name
    window = _main_window()
    host = WorkflowUiHandoffHost(window)

    result = host.open(request)

    assert result.status is WorkflowUiHandoffResolutionStatus.COMPLETED
    assert result.matches(request)
    assert host.active_request is None
    assert window.navigation_calls == [panel_index]
    attrgetter(expected_method)(window).assert_called_once_with()


def test_auto_approval_scoped_to_saliency_handoff():
    window = _main_window()
    host = WorkflowUiHandoffHost(window)
    compute = window.visualization_panel.compute_saliency
    host.open(
        WorkflowUiHandoffRequest.for_action(
            "saliency", auto_accept_resource_warning=True
        )
    )
    compute.assert_called_once_with(auto_accept_resource_warning=True)
    compute.reset_mock()
    host.open(WorkflowUiHandoffRequest.for_action("saliency"))
    compute.assert_called_once_with()


def test_host_route_table_is_derived_from_typed_handoff_descriptors() -> None:
    host = WorkflowUiHandoffHost(_main_window())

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
    command, fields, index, panel, method
):
    window = _main_window()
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
    attrgetter(method)(window).assert_called_once_with()
    if command == "saliency":
        window.visualization_panel.sidebar.set_saliency.assert_not_called()
    if command == "apply_montage":
        route = host._router.route_for(command)
        assert route is not None and route.panel is WorkflowPanel.DATASET
    if command in {"create_epoch", "apply_montage"}:
        window.statusBar.return_value.showMessage.assert_called_with(
            f"Opened {panel} panel."
        )


def test_unmaterialized_modal_handoff_defers_without_touching_placeholder() -> None:
    """Workflow routing must not inspect a panel until async preparation completes."""
    window = _main_window()
    navigation_calls = []

    def _switch_page(index: int, *, on_ready, on_failed) -> bool:
        navigation_calls.append((index, on_ready, on_failed))
        return False

    window.switch_page = _switch_page
    window.preprocess_panel = SimpleNamespace()
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision(
        "create_epoch",
        decision_fields=("epoch_window",),
    )

    outcome = host.open(request)

    assert outcome.status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
    assert host.active_request is request
    assert len(navigation_calls) == 1
    assert navigation_calls[0][0] == 1
    assert callable(navigation_calls[0][1])
    assert callable(navigation_calls[0][2])
    window.statusBar.return_value.showMessage.assert_called_with(
        "Opening Preprocess..."
    )


@pytest.mark.parametrize(
    ("tool", "selected", "other"),
    [
        ("select_model", "select_model", "training_setting"),
        ("configure_training", "training_setting", "select_model"),
    ],
)
def test_cancelled_training_handoff_stops_at_requested_dialog(tool, selected, other):
    window = _main_window()
    sidebar = window.training_panel.sidebar
    method = getattr(sidebar, selected)
    method.return_value = InteractionOutcome.cancelled("Training setup cancelled.")
    host = WorkflowUiHandoffHost(window)
    request = _registered_tool_handoff(tool)
    outcome = host.open(request)
    assert outcome.status is WorkflowUiHandoffResolutionStatus.CANCELLED
    assert outcome.matches(request)
    assert host.active_request is None
    method.assert_called_once_with()
    getattr(sidebar, other).assert_not_called()


@pytest.mark.parametrize(
    ("command", "abandon", "status"),
    [
        ("create_epoch", False, WorkflowUiHandoffResolutionStatus.COMPLETED),
        ("configure_dataset_split", False, WorkflowUiHandoffResolutionStatus.FAILED),
        ("create_epoch", True, None),
    ],
)
def test_pending_epoch_command_resolves_only_the_active_handoff(
    command, abandon, status
):
    window = _main_window()
    scheduled = []
    window.preprocess_panel.sidebar.open_epoching.side_effect = (
        lambda: _scheduled_acceptance(scheduled)
    )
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


def test_mismatched_async_callback_is_rejected_without_resolving_current_request() -> (
    None
):
    window = _main_window()
    window.preprocess_panel.sidebar.open_epoching.side_effect = _scheduled_acceptance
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


def test_malformed_async_callback_fails_current_request_instead_of_sticking() -> None:
    window = _main_window()
    window.preprocess_panel.sidebar.open_epoching.side_effect = _scheduled_acceptance
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("create_epoch")
    terminal = []
    host.open(request, on_terminal=terminal.append)

    accepted = host.resolve_terminal({"status": "completed"})

    assert accepted is True
    assert terminal[0].status is WorkflowUiHandoffResolutionStatus.FAILED
    assert host.active_request is None


def test_rejected_terminal_callback_retains_delivery_for_explicit_retry() -> None:
    window = _main_window()
    window.preprocess_panel.sidebar.open_epoching.side_effect = _scheduled_acceptance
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


def test_epoch_handoff_without_registered_command_returns_failed_resolution() -> None:
    window = _main_window()
    window.preprocess_panel.sidebar.open_epoching.return_value = (
        InteractionOutcome.accepted("No applicable change was selected.")
    )
    host = WorkflowUiHandoffHost(window)

    outcome = host.open(WorkflowUiHandoffRequest.for_decision("create_epoch"))

    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert host.active_request is None


def test_montage_navigation_failure_returns_correlated_failed_resolution() -> None:
    window = _main_window()
    window.navigation_error = RuntimeError("private navigation detail")
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("apply_montage")

    outcome = host.open(request)

    assert outcome.request_id == request.request_id
    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert "private navigation detail" not in outcome.message
    window.dataset_panel.sidebar.open_electrode_layout.assert_not_called()


def test_montage_handoff_preserves_cancelled_dataset_outcome() -> None:
    window = _main_window()
    window.dataset_panel.sidebar.open_electrode_layout.return_value = (
        InteractionOutcome.cancelled("Electrode layout was cancelled.")
    )
    host = WorkflowUiHandoffHost(window)

    outcome = host.open(WorkflowUiHandoffRequest.for_decision("apply_montage"))

    assert outcome.status is WorkflowUiHandoffResolutionStatus.CANCELLED
    window.dataset_panel.sidebar.open_electrode_layout.assert_called_once_with()


def test_montage_dialog_failure_returns_correlated_failed_resolution() -> None:
    window = _main_window()
    window.dataset_panel.sidebar.open_electrode_layout.side_effect = RuntimeError(
        "private montage detail"
    )
    host = WorkflowUiHandoffHost(window)
    request = WorkflowUiHandoffRequest.for_decision("apply_montage")

    outcome = host.open(request)

    assert outcome.request_id == request.request_id
    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert "private montage detail" not in outcome.message


def test_invalid_dialog_outcome_fails_closed() -> None:
    window = _main_window()
    window.preprocess_panel.sidebar.open_epoching.return_value = True
    host = WorkflowUiHandoffHost(window)

    outcome = host.open(WorkflowUiHandoffRequest.for_decision("create_epoch"))

    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert "valid outcome" in outcome.message


def test_failed_modal_outcome_is_preserved_without_claiming_completion() -> None:
    window = _main_window()
    window.preprocess_panel.sidebar.open_epoching.return_value = (
        InteractionOutcome.failed("Epoch settings could not be opened.")
    )
    host = WorkflowUiHandoffHost(window)

    outcome = host.open(WorkflowUiHandoffRequest.for_decision("create_epoch"))

    assert outcome.status is WorkflowUiHandoffResolutionStatus.FAILED
    assert outcome.message == "Epoch settings could not be opened."


def test_host_rejects_untyped_payload_instead_of_inferring_command_text() -> None:
    host = WorkflowUiHandoffHost(_main_window())

    with pytest.raises(TypeError, match="WorkflowUiHandoffRequest"):
        cast(Any, host).open(
            {"tool_name": "create_epoch", "command": "configure_dataset_split"}
        )
