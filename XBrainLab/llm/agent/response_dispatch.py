"""Dispatch one parsed generation to desktop or non-executing replay callbacks."""

from typing import Any, Protocol

from XBrainLab.llm.core.config import ActionConfirmation
from XBrainLab.llm.tools.result_contract import ToolCommandResult

from .conversation import ConversationHistory
from .parser import CommandParser, ToolCommand, ToolEnvelopeParseResult
from .strict_envelope_recovery import (
    DEFAULT_STRICT_ENVELOPE_RECOVERY_POLICY,
    STRICT_ENVELOPE_EXHAUSTED_MESSAGE,
    StrictEnvelopeRecoveryAction,
    StrictEnvelopeRecoveryDecision,
    StrictEnvelopeRecoveryRequest,
)
from .tool_attempt_coordinator import (
    ToolAttemptAction,
    ToolAttemptCoordinator,
    ToolAttemptDecision,
    ToolAttemptFeedback,
    ToolAttemptRequest,
)
from .turn_orchestrator import AssistantToolAttemptSession, AssistantTurnOrchestrator


class _ResponseHost(Protocol):
    """Only the live host has a worker, display and execution capability."""

    _conversation: ConversationHistory
    _tool_attempt_coordinator: ToolAttemptCoordinator
    _turn_orchestrator: AssistantTurnOrchestrator
    _tool_attempt_session: AssistantToolAttemptSession
    _action_confirmation: ActionConfirmation

    def _observe_decision(self, kind: str, **details: Any) -> None: ...
    def _retry_format(self, error: str | None) -> None: ...
    def _format_exhausted(self, message: str) -> None: ...
    def _finalize_turn(self, response_text: str) -> None: ...
    def _finalize_turn_after_tool(self) -> None: ...
    def _request_tool_confirmation(self, decision: ToolAttemptDecision) -> None: ...
    def _execute_tool_attempt(self, decision: ToolAttemptDecision) -> None: ...
    def _handle_tool_attempt_blocked(
        self,
        command_name: str,
        result: ToolCommandResult,
        *,
        feedback: ToolAttemptFeedback,
    ) -> None: ...


def dispatch_response(
    host: _ResponseHost,
    response: str,
) -> tuple[
    ToolEnvelopeParseResult, StrictEnvelopeRecoveryDecision, ToolAttemptDecision | None
]:
    """Route a nonempty generation and return the decisions actually used."""
    session = host._tool_attempt_session
    envelope = CommandParser.parse_product(response)
    decision = DEFAULT_STRICT_ENVELOPE_RECOVERY_POLICY.decide(
        StrictEnvelopeRecoveryRequest(envelope, session.retry_count)
    )
    host._observe_decision(
        "envelope",
        status=envelope.status.value,
        error=envelope.error,
        proposal=envelope.proposal_dict(),
        recovery_action=decision.action.value,
    )
    proposal = None
    if decision.action is StrictEnvelopeRecoveryAction.RETRY_FORMAT:
        session.record_format_retry(decision.recovery_attempts_after)
        host._retry_format(envelope.error)
    elif decision.action is StrictEnvelopeRecoveryAction.EXHAUSTED:
        host._format_exhausted(STRICT_ENVELOPE_EXHAUSTED_MESSAGE)
    else:
        session.clear_format_retries()
        if decision.action is StrictEnvelopeRecoveryAction.CHOOSE_ONE:
            if decision.message is None:
                raise RuntimeError("Choose-one decision is missing its trusted message")
            host._finalize_turn(decision.message.content)
        elif decision.action is StrictEnvelopeRecoveryAction.ACCEPT_NO_TOOL:
            host._finalize_turn(envelope.message)
        elif (
            decision.action is StrictEnvelopeRecoveryAction.ACCEPT_TOOL
            and envelope.command is not None
        ):
            proposal = dispatch_tool_call(host, envelope.command, response)
        else:
            raise RuntimeError("A valid tool envelope must carry a command.")
    return envelope, decision, proposal


def dispatch_tool_call(
    host: _ResponseHost,
    command: ToolCommand,
    response_text: str,
) -> ToolAttemptDecision | None:
    """Admit the exact proposal against the prompt's publication, at most once."""
    admitted = host._tool_attempt_coordinator.admit_proposal(
        command,
        execution_count=host._tool_attempt_session.execution_count,
        cancelled=host._turn_orchestrator.cancelled,
    )
    if admitted is None:
        host._finalize_turn_after_tool()
        return None
    cmd, params = admitted
    host._conversation.append("internal", response_text)
    publication = host._turn_orchestrator.active_publication
    decision = host._tool_attempt_coordinator.evaluate(
        ToolAttemptRequest(
            command_name=cmd,
            params=params,
            publication=publication,
            latest_user_text=host._conversation.latest_user_request_text(),
            action_confirmation=host._action_confirmation,
        )
    )
    host._observe_decision(
        "admission",
        action=decision.action.value,
        command_name=decision.command_name,
        params=decision.params,
        message=decision.message,
        publication_generation=publication.backend_generation,
    )
    if not present_tool_boundary(host, decision):
        host._execute_tool_attempt(decision)
    return decision


def present_tool_boundary(host: _ResponseHost, decision: ToolAttemptDecision) -> bool:
    """Present a terminal or confirmation. Only an execution decision may pass."""
    if decision.action is ToolAttemptAction.EXECUTE:
        return False
    if decision.action is ToolAttemptAction.RESPOND:
        host._finalize_turn(decision.message or "Please provide the required values.")
    elif decision.action is ToolAttemptAction.CONFIRMATION_REQUIRED:
        host._request_tool_confirmation(decision)
    else:
        if decision.result is None:
            raise RuntimeError("Blocked tool attempt has no result.")
        host._handle_tool_attempt_blocked(
            decision.command_name,
            decision.result,
            feedback=decision.feedback,
        )
    return True
