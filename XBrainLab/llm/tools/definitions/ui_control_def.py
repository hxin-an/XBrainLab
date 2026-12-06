"""GUI requests and lifecycle command adapters for the Assistant."""

from typing import Any

from XBrainLab.backend.application.commands import CommandName
from XBrainLab.llm.action_contracts import (
    AGENT_ACTION_CONTRACTS,
    AgentExecutionKind,
)

from ..base import BaseTool
from ..result_contract import ToolCommandResult, UiRequest, UiRequestKind


class WorkflowHandoffTool(BaseTool):
    """Zero-parameter request for one existing product-owned GUI decision."""

    def __init__(
        self, tool_name: str, description: str, *, requires_confirmation: bool = False
    ) -> None:
        contract = AGENT_ACTION_CONTRACTS.contract_for(tool_name)
        if (
            contract is None
            or contract.execution_kind is not AgentExecutionKind.UI_REQUEST
            or not isinstance(contract.action, CommandName)
        ):
            raise ValueError(
                f"Workflow handoff tool is not registered as a UI request: {tool_name}"
            )
        super().__init__(
            tool_name, description, requires_confirmation=requires_confirmation
        )
        self._command = contract.action
        self._decision_fields = contract.ui_decision_fields

    def execute(self, study: Any, **kwargs: Any) -> UiRequest:
        del study, kwargs
        return UiRequest(
            kind=UiRequestKind.WORKFLOW_HANDOFF,
            params={
                "tool_name": self.name,
                "command": self._command.value,
                "decision_fields": self._decision_fields,
            },
        )


class ApplicationCommandTool(BaseTool):
    """Zero-parameter adapter for one existing ApplicationService command."""

    def __init__(self, tool_name: str, description: str) -> None:
        contract = AGENT_ACTION_CONTRACTS.contract_for(tool_name)
        if (
            contract is None
            or contract.execution_kind is not AgentExecutionKind.APPLICATION_COMMAND
            or not isinstance(contract.action, CommandName)
        ):
            raise ValueError(f"Mapped application tool is not registered: {tool_name}")
        super().__init__(tool_name, description)
        self._command_name = contract.action.value

    def execute(self, study: Any, **kwargs: Any) -> ToolCommandResult:
        del study, kwargs
        message = f"{self.name} must execute through ApplicationService."
        return ToolCommandResult(
            ok=False,
            tool_name=self.name,
            message=message,
            command_name=self._command_name,
            blocked_reason=message,
            error_type="contract",
            recoverable=False,
        )


class BaseSwitchPanelTool(BaseTool):
    def __init__(self) -> None:
        super().__init__(
            "switch_panel",
            "Switch the main window view to a specific panel (e.g., to show results or "
            "training status).",
            {
                "type": "object",
                "properties": {
                    "panel_name": {
                        "type": "string",
                        "enum": [
                            "dataset",
                            "preprocess",
                            "training",
                            "visualization",
                            "evaluation",
                        ],
                        "description": "The name of the panel to switch to.",
                    },
                    "view_mode": {
                        "type": "string",
                        "enum": [
                            "saliency_map",
                            "spectrogram",
                            "topographic_map",
                            "3d_plot",
                        ],
                        "description": (
                            "Optional sub-view to display. "
                            "For 'visualization': ['saliency_map', 'spectrogram', "
                            "'topographic_map', '3d_plot']."
                        ),
                    },
                },
                "required": ["panel_name"],
                "additionalProperties": False,
            },
        )

    def execute(
        self,
        study: Any,
        panel_name: str | None = None,
        view_mode: str | None = None,
        **kwargs: Any,
    ) -> ToolCommandResult | UiRequest:
        """Return a typed request; only the existing UI host applies the effect."""
        if panel_name is None:
            return ToolCommandResult(
                ok=False,
                tool_name=self.name,
                message="A panel name is required.",
                blocked_reason="A panel name is required.",
                error_type="input",
            )
        return UiRequest(
            kind=UiRequestKind.SWITCH_PANEL,
            params={"panel": panel_name, "view_mode": view_mode},
        )
