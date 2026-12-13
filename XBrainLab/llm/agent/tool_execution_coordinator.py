"""Execution boundary for one verified assistant tool command."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from XBrainLab.backend.utils.public_diagnostics import (
    PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER,
    PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER,
    DiagnosticTextLayout,
    public_diagnostic_text,
)
from XBrainLab.llm.action_contracts import (
    AGENT_ACTION_CONTRACTS,
    AgentActionContract,
    AgentExecutionKind,
    AgentUiAction,
)
from XBrainLab.llm.tools.application_surface import (
    TOOL_TO_COMMAND,
    ApplicationToolRuntime,
    ToolAvailabilityContext,
    application_tool_runtime,
    checked_application_result,
    execute_application_tool_command,
)
from XBrainLab.llm.tools.base import BaseTool
from XBrainLab.llm.tools.result_contract import (
    SafeUnexpectedFailure,
    ToolCommandResult,
    UiRequest,
    UiRequestKind,
    recover_authoritative_failure_state,
    redact_public_text,
    safe_unexpected_failure,
)

from .confirmation import running_training_identity
from .metrics import AgentMetricsTracker
from .tool_attempt_coordinator import ToolAttemptCoordinator
from .tool_feedback import summarize_tool_result

logger = logging.getLogger(__name__)
_PUBLIC_TOOL_NAME_MAX_BYTES = 1024


def _public_tool_name(value: object) -> str:
    if type(value) is not str:
        return PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER
    rendered = public_diagnostic_text(
        value,
        layout=DiagnosticTextLayout.SINGLE_LINE,
    )
    encoded = rendered.encode("utf-8")
    if len(encoded) <= _PUBLIC_TOOL_NAME_MAX_BYTES:
        return rendered
    marker = PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER.encode("utf-8")
    prefix = encoded[: _PUBLIC_TOOL_NAME_MAX_BYTES - len(marker)].decode(
        "utf-8", errors="ignore"
    )
    return f"{prefix}{PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER}"


def _ui_request(
    contract: AgentActionContract, params: dict[str, Any]
) -> ToolCommandResult | UiRequest:
    if contract.action is AgentUiAction.NAVIGATE:
        panel = params.get("panel_name")
        if panel is None:
            message = "A panel name is required."
            return ToolCommandResult(
                False,
                contract.canonical_tool,
                message,
                error_type="input",
                blocked_reason=message,
            )
        return UiRequest(
            kind=UiRequestKind.SWITCH_PANEL,
            params={"panel": panel, "view_mode": params.get("view_mode")},
        )
    return UiRequest(
        kind=UiRequestKind.WORKFLOW_HANDOFF,
        params={
            "tool_name": contract.canonical_tool,
            "command": contract.action.value,
            "decision_fields": contract.ui_decision_fields,
        },
    )


@dataclass(frozen=True)
class ToolExecutionOutcome:
    """One typed tool execution result returned to the turn coordinator."""

    success: bool
    result: ToolCommandResult | UiRequest


class ToolExecutionCoordinator:
    """Execute one already-verified command and normalize its result envelope."""

    def __init__(
        self,
        study: Any,
        registry: Mapping[str, BaseTool],
        metrics: AgentMetricsTracker,
        *,
        emit_status: Callable[[str], None],
        emit_application_command_started: Callable[[], None],
        emit_application_command_completed: Callable[[ToolCommandResult], None],
    ) -> None:
        self.study = study
        self.registry = registry
        self.metrics = metrics
        self._emit_status = emit_status
        self._emit_application_command_started = emit_application_command_started
        self._emit_application_command_completed = emit_application_command_completed

    def execute(
        self,
        command_name: str,
        params: dict[str, Any],
        *,
        context: ToolAvailabilityContext,
        expected_publication_generation: int | None = None,
    ) -> ToolExecutionOutcome:
        command_name = _public_tool_name(command_name)
        if self.registry.get(command_name) is None:
            self._record(command_name, False, 0, "unknown tool")
            self._emit_status(f"Unknown tool: {command_name}")
            return ToolExecutionOutcome(
                False,
                ToolCommandResult.failure(
                    command_name,
                    "The requested assistant tool is unavailable.",
                    error_type="input",
                ),
            )

        contract = AGENT_ACTION_CONTRACTS.contract_for(command_name)
        if contract is None:
            message = (
                f"Assistant tool '{command_name}' is not classified by the "
                "canonical action registry."
            )
            self._record(command_name, False, 0, message)
            self._emit_status(message)
            return ToolExecutionOutcome(
                False,
                ToolCommandResult.failure(
                    command_name,
                    message,
                    error_type="contract",
                    recoverable=False,
                    diagnostics={"boundary": "agent_action_contract"},
                ),
            )

        is_application_command = (
            contract.execution_kind is AgentExecutionKind.APPLICATION_COMMAND
        )
        generation = expected_publication_generation
        if generation is None:
            generation = context.generation
        if (
            is_application_command
            and context.availability.enabled
            and generation is None
        ):
            context = ToolAttemptCoordinator.unavailable_context(
                command_name,
                "Backend publication generation is unavailable; execution is "
                "blocked until workflow state can be verified.",
            )
        if not context.availability.enabled:
            blocked_result = ToolAttemptCoordinator.blocked_result(
                command_name, context
            )
            logger.warning(redact_public_text(blocked_result.message))
            self._record(command_name, False, 0, blocked_result.message)
            self._emit_status(
                summarize_tool_result(command_name, False, blocked_result)
            )
            return ToolExecutionOutcome(False, blocked_result)

        # Pin before notifying observers. A started callback may replace the
        # Study's active service, but cannot redirect this admitted command.
        runtime = None
        if is_application_command:
            runtime = application_tool_runtime(
                self.study,
                generation=generation,
                expected_training_run=(
                    running_training_identity(context.state)
                    if command_name == "stop_training"
                    else None
                ),
            )
        return self._dispatch(contract, params, context, runtime)

    def _dispatch(
        self,
        contract: AgentActionContract,
        params: dict[str, Any],
        context: ToolAvailabilityContext,
        runtime: ApplicationToolRuntime | None,
    ) -> ToolExecutionOutcome:
        """Pair each started command with its single terminal publication."""
        command_name = contract.canonical_tool
        is_application_command = (
            contract.execution_kind is AgentExecutionKind.APPLICATION_COMMAND
        )
        started_at = time.monotonic()
        if is_application_command:
            self._emit_application_command_started()
        terminal_result: ToolCommandResult | None = None
        try:
            execution_result: ToolCommandResult | UiRequest
            if is_application_command:
                raw_result = execute_application_tool_command(
                    self.study,
                    command_name,
                    params,
                    availability=context.availability,
                    state=context.state,
                    runtime=runtime,
                )
                terminal_result = checked_application_result(
                    self.study, command_name, raw_result, context, runtime
                )
                execution_result = terminal_result
            else:
                execution_result = _ui_request(contract, params)
            failure_code = None
            success = True
            if type(execution_result) is ToolCommandResult:
                success = execution_result.ok
                if not success:
                    failure_code = execution_result.error_code
            elapsed = (time.monotonic() - started_at) * 1000
            self._record(command_name, success, elapsed, failure_code)
            if not success:
                self._emit_status(
                    summarize_tool_result(command_name, success, execution_result)
                )
            return ToolExecutionOutcome(success, execution_result)
        except Exception as exc:
            elapsed = (time.monotonic() - started_at) * 1000
            failure = safe_unexpected_failure(
                logger,
                exc,
                boundary="tool_execution_coordinator",
                operation=command_name,
            )
            result = self._unexpected_failure_result(
                command_name,
                failure=failure,
                context=context,
                is_application_command=is_application_command,
                runtime=runtime,
            )
            if is_application_command:
                terminal_result = result
            self._record(command_name, False, elapsed, failure.error_code)
            self._emit_status(failure.message)
            return ToolExecutionOutcome(False, result)
        finally:
            if is_application_command:
                if terminal_result is None:
                    missing_result = RuntimeError(
                        "Application command ended without a terminal result"
                    )
                    failure = safe_unexpected_failure(
                        logger,
                        missing_result,
                        boundary="tool_execution_coordinator",
                        operation=command_name,
                    )
                    terminal_result = self._unexpected_failure_result(
                        command_name,
                        failure=failure,
                        context=context,
                        is_application_command=True,
                        runtime=runtime,
                    )
                self._emit_application_command_completed(terminal_result)

    @staticmethod
    def _unexpected_failure_result(
        command_name: str,
        *,
        failure: SafeUnexpectedFailure,
        context: ToolAvailabilityContext,
        is_application_command: bool,
        runtime: ApplicationToolRuntime | None,
    ) -> ToolCommandResult:
        if is_application_command:
            recovery = recover_authoritative_failure_state(
                runtime,
                logger,
                operation=command_name,
                boundary="tool_execution_state_recovery",
            )
            state = recovery.state
            capability = None
            changed_state = recovery.changed_state
            diagnostics = {
                **failure.diagnostics,
                **recovery.diagnostics,
            }
        else:
            state = context.state
            capability = context.availability.to_dict()
            changed_state = {}
            diagnostics = {
                **failure.diagnostics,
                "state_source": "pre_execution",
                "refresh_required": False,
            }

        return ToolCommandResult.failure(
            command_name,
            failure.message,
            command_name=(
                TOOL_TO_COMMAND[command_name].value if is_application_command else None
            ),
            state=state,
            capability=capability,
            error_type=failure.error_type,
            error_code=failure.error_code,
            recovery_action=failure.recovery_action,
            recoverable=failure.recoverable,
            diagnostics=diagnostics,
            changed_state=changed_state,
        )

    def _record(
        self,
        command_name: str,
        success: bool,
        elapsed_ms: float,
        error: str | None,
    ) -> None:
        current_turn = self.metrics.current_turn
        if current_turn:
            current_turn.record_tool(command_name, success, elapsed_ms, error)
