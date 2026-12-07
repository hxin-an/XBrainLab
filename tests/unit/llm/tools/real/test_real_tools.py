"""Approved Stable-v2 GUI handoff and exact runtime surface contracts."""

from __future__ import annotations

from XBrainLab.backend.application.commands import CommandName
from XBrainLab.llm.agent.metrics import AgentMetricsTracker
from XBrainLab.llm.agent.tool_attempt_coordinator import ToolAttemptCoordinator
from XBrainLab.llm.agent.tool_execution_coordinator import ToolExecutionCoordinator
from XBrainLab.llm.tools import tool_catalog
from XBrainLab.llm.tools.application_surface import (
    ToolAvailability,
    ToolAvailabilityContext,
)
from XBrainLab.llm.tools.result_contract import UiRequest, UiRequestKind

_TARGET_GUI_HANDOFFS = {
    "import_eeg_data": (CommandName.SCAN_SOURCE, ()),
    "select_channels": (CommandName.PREPROCESS, ("channels",)),
    "set_montage": (CommandName.APPLY_MONTAGE, ()),
    "create_epochs": (CommandName.CREATE_EPOCH, ()),
    "configure_dataset_split": (CommandName.CONFIGURE_DATASET_SPLIT, ()),
    "select_model": (CommandName.CONFIGURE_TRAINING, ("model",)),
    "configure_training": (
        CommandName.CONFIGURE_TRAINING,
        ("training_options",),
    ),
    "compute_saliency": (CommandName.SALIENCY, ()),
}


def _dispatch(tool_name, params):
    def unexpected_publication(*_):
        raise AssertionError(
            "UI requests must not start or complete application commands"
        )

    coordinator = ToolExecutionCoordinator(
        object(),
        tool_catalog(),
        AgentMetricsTracker(),
        block_policy=ToolAttemptCoordinator,
        emit_status=lambda _: None,
        emit_application_command_started=unexpected_publication,
        emit_application_command_completed=unexpected_publication,
    )
    return coordinator.execute(
        tool_name,
        params,
        context=ToolAvailabilityContext(
            ToolAvailability(tool_name=tool_name, enabled=True),
            state={},
            generation=None,
        ),
    )


def test_target_gui_tools_are_zero_parameter_typed_handoffs() -> None:
    tools = tool_catalog()

    for tool_name, (command, decision_fields) in _TARGET_GUI_HANDOFFS.items():
        tool = tools[tool_name]
        assert tool.parameters == {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }
        assert tool.requires_confirmation == (tool_name == "compute_saliency")
        outcome = _dispatch(tool_name, {})
        assert outcome.success
        result = outcome.result
        assert result == UiRequest(
            kind=UiRequestKind.WORKFLOW_HANDOFF,
            params={
                "tool_name": tool_name,
                "command": command.value,
                "decision_fields": decision_fields,
            },
        )


def test_switch_panel_dispatches_optional_subview_and_rejects_missing_panel():
    outcome = _dispatch(
        "switch_panel", {"panel_name": "visualization", "view_mode": "spectrogram"}
    )
    assert outcome.success
    assert outcome.result == UiRequest(
        kind=UiRequestKind.SWITCH_PANEL,
        params={"panel": "visualization", "view_mode": "spectrogram"},
    )
    failure = _dispatch("switch_panel", {})
    assert not failure.success
    assert failure.result.error_type == "input"
    assert (
        failure.result.message
        == failure.result.blocked_reason
        == "A panel name is required."
    )
