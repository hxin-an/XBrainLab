"""Approved Stable-v2 GUI handoff and exact runtime surface contracts."""

from __future__ import annotations

from tests.unit.llm.tools.real.dispatch import dispatch_ui_tool
from XBrainLab.backend.application.commands import CommandName
from XBrainLab.llm.tools import tool_catalog
from XBrainLab.llm.tools.result_contract import (
    ToolCommandResult,
    UiRequest,
    UiRequestKind,
)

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
        outcome = dispatch_ui_tool(tool_name, {})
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
    outcome = dispatch_ui_tool(
        "switch_panel", {"panel_name": "visualization", "view_mode": "spectrogram"}
    )
    assert outcome.success
    assert outcome.result == UiRequest(
        kind=UiRequestKind.SWITCH_PANEL,
        params={"panel": "visualization", "view_mode": "spectrogram"},
    )
    failure = dispatch_ui_tool("switch_panel", {})
    assert not failure.success
    assert isinstance(failure.result, ToolCommandResult)
    assert failure.result.error_type == "input"
    assert (
        failure.result.message
        == failure.result.blocked_reason
        == "A panel name is required."
    )
