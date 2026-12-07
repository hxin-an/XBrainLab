"""Run a GUI tool through the Assistant execution path with an admitted context."""

from XBrainLab.llm.agent.metrics import AgentMetricsTracker
from XBrainLab.llm.agent.tool_attempt_coordinator import ToolAttemptCoordinator
from XBrainLab.llm.agent.tool_execution_coordinator import ToolExecutionCoordinator
from XBrainLab.llm.tools import tool_catalog
from XBrainLab.llm.tools.application_surface import (
    ToolAvailability,
    ToolAvailabilityContext,
)


def dispatch_ui_tool(tool_name, params):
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
