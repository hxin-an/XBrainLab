"""Deterministic policy boundary for model-proposed assistant tools.

The controller owns turn orchestration and UI signals.  This module owns the
policy decision for a proposal: prompt publication, parameter origin, schema
verification, backend capability, confirmation, and one-action admission.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Protocol

from XBrainLab.backend.application.resource_preflight import (
    ResourceConfirmationChallenge,
    ResourcePreflightContractError,
    ResourcePreflightView,
)
from XBrainLab.backend.training.state import TrainingRunIdentity
from XBrainLab.llm.core.config import ActionConfirmation
from XBrainLab.llm.tools.application_surface import (
    TOOL_TO_COMMAND,
    CapabilityPolicyUnavailableError,
    ToolAvailability,
    ToolAvailabilityContext,
    blocked_tool_result,
    get_application_context,
)
from XBrainLab.llm.tools.base import BaseTool
from XBrainLab.llm.tools.result_contract import (
    ToolCommandResult,
    redact_public_text,
    safe_unexpected_failure,
)
from XBrainLab.product_language import tool_action_label

from .assembler import PromptToolPublication
from .confirmation import (
    AgentConfirmationRequest,
    AgentConfirmationRisk,
    running_training_identity,
)
from .parser import ToolCommand
from .verifier import (
    VerificationResult,
    add_start_training_confirmation_details,
    verify_direct_parameter_origins,
)

logger = logging.getLogger(__name__)


def _needs_confirmation(
    tool: BaseTool | None, availability: ToolAvailability | None
) -> bool:
    if tool is not None and tool.requires_confirmation:
        return True
    if availability is None:
        return False
    return (
        availability.requires_confirmation
        or availability.confirmation_required
        or availability.long_running
        or availability.destructive
        or not availability.can_auto_execute
    )


def _resource_receipt_contract_error(
    command_name: str,
    receipt: ResourceConfirmationChallenge,
) -> str | None:
    """Check the command-bound training receipt after resource-tool admission."""
    if receipt.command_name != command_name:
        return "Resource receipt command does not match the pending action."
    if not receipt.configuration_fingerprint or not receipt.preflight_fingerprint:
        return "Resource receipt is missing its configuration or preflight fingerprint."
    return None


class ToolAttemptAction(str, Enum):
    """Controller action selected for one model proposal."""

    RESPOND = "respond"
    PUBLICATION_BLOCKED = "publication_blocked"
    VERIFICATION_BLOCKED = "verification_blocked"
    CAPABILITY_BLOCKED = "capability_blocked"
    RESOURCE_CONFIRMATION_BLOCKED = "resource_confirmation_blocked"
    CONFIRMATION_REQUIRED = "confirmation_required"
    EXECUTE = "execute"


class ToolAttemptFeedback(str, Enum):
    """History feedback shape retained by the presentation boundary."""

    SYSTEM_REJECTION = "system_rejection"
    TOOL_OUTPUT = "tool_output"


@dataclass(frozen=True)
class ToolAttemptRequest:
    """Complete immutable input for one model-proposed tool attempt."""

    command_name: str
    params: dict[str, Any]
    publication: PromptToolPublication
    latest_user_text: str
    enforce_direct_parameter_origins: bool = True
    action_confirmation: ActionConfirmation = ActionConfirmation.STANDARD


@dataclass(frozen=True)
class ToolAttemptDecision:
    """Complete decision for one command proposal and publication context."""

    action: ToolAttemptAction
    command_name: str
    params: dict[str, Any]
    context: ToolAvailabilityContext | None = None
    result: ToolCommandResult | None = None
    message: str | None = None
    tool: BaseTool | None = None
    confirmation_kind: str | None = None
    auto_approve: bool = False
    resource_preflight_receipt: ResourceConfirmationChallenge | None = None
    feedback: ToolAttemptFeedback = ToolAttemptFeedback.SYSTEM_REJECTION


class ToolContextSource(Protocol):
    """Read one backend publication-backed context for a tool."""

    def get_context(self, tool_name: str) -> ToolAvailabilityContext | None: ...


@dataclass(frozen=True)
class ApplicationToolContextSource:
    """Production context source backed by the current Study runtime."""

    study: Any

    def get_context(self, tool_name: str) -> ToolAvailabilityContext | None:
        return get_application_context(self.study, tool_name)


class ToolCallVerifier(Protocol):
    """Schema/semantic verifier surface needed by tool-attempt policy."""

    def verify_tool_call(
        self,
        tool_call: tuple[str, dict[str, Any]],
    ) -> VerificationResult: ...


class ToolAttemptCoordinator:
    """Own all deterministic policy for one assistant tool attempt.

    The coordinator has no dependency on ``LLMController`` and emits no UI
    signals.  It consumes explicit turn inputs and returns typed decisions for
    the controller to present or execute.
    """

    def __init__(
        self,
        *,
        registry: Mapping[str, BaseTool],
        verifier: ToolCallVerifier,
        context_source: ToolContextSource,
    ) -> None:
        self._registry = registry
        self._verifier = verifier
        self._context_source = context_source

    def admit_proposal(
        self,
        command: ToolCommand,
        *,
        execution_count: int,
        cancelled: bool,
    ) -> ToolCommand | None:
        """Admit the parser's single proposal under cancellation and turn limits."""
        if cancelled or execution_count >= 1:
            logger.info(
                "Host policy rejected tool proposal: %s",
                "cancelled" if cancelled else "tool_cap",
            )
            return None
        tool_name, params = command
        return tool_name, dict(params)

    @staticmethod
    def build_confirmation_request(
        decision: ToolAttemptDecision,
    ) -> AgentConfirmationRequest:
        """Bind the request to the same publication that admitted the decision."""
        cmd = decision.command_name
        tool_context = decision.context
        label = tool_action_label(cmd)
        availability = tool_context.availability if tool_context is not None else None
        risk = AgentConfirmationRisk.from_policy(
            command_name=cmd,
            destructive=bool(availability and availability.destructive),
            high_impact=False,
            long_running=bool(availability and availability.long_running),
            decision_boundary=(
                availability.decision_boundary if availability is not None else None
            ),
        )
        return AgentConfirmationRequest.for_action(
            command_name=cmd,
            params=decision.params,
            action_label=label,
            description=decision.message
            or (decision.tool.description if decision.tool else label),
            destructive=risk.destructive,
            publication_generation=(tool_context.generation if tool_context else None),
            confirmation_kind=decision.confirmation_kind,
            risk=risk,
            expected_training_run=(
                running_training_identity(tool_context.state)
                if cmd == "stop_training" and tool_context is not None
                else None
            ),
        )

    def evaluate(self, request: ToolAttemptRequest) -> ToolAttemptDecision:
        """Evaluate one proposal against one immutable prompt publication."""
        command_name = request.command_name
        params = request.params
        publication_result = self._publication_result(
            command_name,
            request.publication,
        )
        if publication_result is not None:
            return ToolAttemptDecision(
                ToolAttemptAction.PUBLICATION_BLOCKED,
                command_name,
                params,
                result=publication_result,
            )

        context = self.context_for(command_name)
        prompt_generation = request.publication.backend_generation
        current_generation = context.generation
        stale = (
            type(prompt_generation) is int
            and type(current_generation) is int
            and prompt_generation != current_generation
        )
        if command_name == "stop_training":
            # Progress changes publication generations without changing the run.
            # Bind to the prompt's run; never retarget delayed output to a new run.
            prompt_run = request.publication.training_run
            stale = (
                not isinstance(prompt_run, TrainingRunIdentity)
                or prompt_run != running_training_identity(context.state)
                or context.policy_error is not None
            )
        if stale:
            mapped_command = TOOL_TO_COMMAND.get(command_name)
            return ToolAttemptDecision(
                ToolAttemptAction.PUBLICATION_BLOCKED,
                command_name,
                params,
                context=context,
                result=ToolCommandResult.failure(
                    command_name,
                    (
                        "Workflow state changed while the assistant was preparing "
                        "this action. Review the current step and try again."
                    ),
                    command_name=(
                        mapped_command.value if mapped_command is not None else None
                    ),
                    state=context.state,
                    error_type="stale_publication",
                    recoverable=True,
                    diagnostics={
                        "prompt_generation": prompt_generation,
                        "current_generation": current_generation,
                    },
                ),
            )
        if command_name == "start_training":
            add_start_training_confirmation_details(params, state=context.state)

        # The model extracts numeric arguments; the verifier below checks their
        # contract. Literal number matching remains a RAG-example policy only.
        origin_validation = (
            VerificationResult(True)
            if not request.enforce_direct_parameter_origins
            or command_name
            in {"apply_bandpass_filter", "apply_notch_filter", "resample_data"}
            else verify_direct_parameter_origins(
                command_name,
                params,
                request.latest_user_text,
            )
        )
        validation = self._verifier.verify_tool_call(
            (command_name, params),
        )
        if not validation.is_valid:
            message = validation.error_message or "Tool call did not pass validation."
            return ToolAttemptDecision(
                ToolAttemptAction.VERIFICATION_BLOCKED,
                command_name,
                params,
                context=context,
                result=self._verification_result(
                    request,
                    context,
                    message,
                ),
                feedback=ToolAttemptFeedback.TOOL_OUTPUT,
            )

        if not origin_validation.is_valid:
            return ToolAttemptDecision(
                ToolAttemptAction.RESPOND,
                command_name,
                params,
                context=context,
                message=(
                    (origin_validation.error_message or "Required values are missing.")
                    + " Please restate the complete action with all required values."
                ),
            )

        if not context.availability.enabled:
            return ToolAttemptDecision(
                ToolAttemptAction.CAPABILITY_BLOCKED,
                command_name,
                params,
                context=context,
                result=self.blocked_result(command_name, context),
            )

        tool = self._registry.get(command_name)
        params = dict(params)
        action = (
            ToolAttemptAction.CONFIRMATION_REQUIRED
            if request.action_confirmation is ActionConfirmation.ALWAYS
            or _needs_confirmation(tool, context.availability)
            else ToolAttemptAction.EXECUTE
        )
        return ToolAttemptDecision(
            action,
            command_name,
            params,
            context=context,
            tool=tool,
            auto_approve=request.action_confirmation is ActionConfirmation.NEVER,
        )

    def context_for(self, command_name: str) -> ToolAvailabilityContext:
        """Read one context or return a fail-closed typed context."""
        try:
            context = self._context_source.get_context(command_name)
        except CapabilityPolicyUnavailableError as exc:
            safe_detail = redact_public_text(exc)
            return self.unavailable_context(
                command_name,
                "Backend capability policy is unavailable; execution is blocked "
                f"until workflow state can be verified. ({safe_detail})",
            )
        except Exception as exc:
            failure = safe_unexpected_failure(
                logger,
                exc,
                boundary="tool_attempt_coordinator",
                operation=command_name,
            )
            return self.unavailable_context(
                command_name,
                failure.message,
            )
        if context is None:
            return self.unavailable_context(
                command_name,
                "Backend capability policy is unavailable; execution is blocked "
                "until workflow state can be verified.",
            )
        return context

    @staticmethod
    def unavailable_context(
        command_name: str,
        message: str,
    ) -> ToolAvailabilityContext:
        """Build a fail-closed context when no publication can be read."""
        mapped_command = TOOL_TO_COMMAND.get(command_name)
        return ToolAvailabilityContext(
            availability=ToolAvailability(
                tool_name=command_name,
                enabled=False,
                reasons=(message,),
                command_name=(
                    mapped_command.value if mapped_command is not None else None
                ),
                can_auto_execute=False,
            ),
            state=None,
            generation=None,
            policy_error=message,
        )

    @staticmethod
    def blocked_result(
        command_name: str,
        context: ToolAvailabilityContext,
    ) -> ToolCommandResult:
        """Convert a capability block or context failure to a typed result."""
        diagnostics = {"publication_generation": context.generation}
        if context.policy_error is None:
            return blocked_tool_result(
                command_name,
                context.availability,
                state=context.state,
                diagnostics=diagnostics,
            )
        return ToolCommandResult.failure(
            command_name,
            context.policy_error,
            command_name=context.availability.command_name,
            state=context.state,
            error_type="runtime",
            recoverable=True,
            capability=context.availability.to_dict(),
            diagnostics=diagnostics,
        )

    @staticmethod
    def confirmation_context(
        decision: ToolAttemptDecision,
        request: AgentConfirmationRequest,
        current: ToolAvailabilityContext,
    ) -> ToolAvailabilityContext | None:
        """Recheck approval against the live publication before dispatch."""
        if decision.command_name != "stop_training":
            return (
                current
                if current.generation == request.publication_generation
                else None
            )

        # Progress can advance the publication. Stop must still address exactly
        # the run that was reviewed, including at the final locked service check.
        reviewed = decision.context
        run = request.expected_training_run
        if reviewed is None or run is None:
            return None
        for context in (reviewed, current):
            if (
                not context.availability.enabled
                or context.policy_error is not None
                or running_training_identity(context.state) != run
            ):
                return None
        return reviewed

    @staticmethod
    def approved_params(decision: ToolAttemptDecision) -> dict[str, Any]:
        """Supply only backend-required fields after manual or configured approval."""
        confirmed = dict(decision.params)
        context = decision.context
        availability = context.availability if context is not None else None
        if _needs_confirmation(decision.tool, availability):
            confirmed["confirmed"] = True
        if decision.confirmation_kind != "resource_preflight":
            return confirmed
        receipt = decision.resource_preflight_receipt
        if receipt is None:
            raise ValueError("Resource confirmation requires an authoritative receipt.")
        if decision.command_name != "start_training":
            raise ValueError(
                f"Tool '{decision.command_name}' does not support "
                "receipt-bound resource confirmation."
            )
        contract_error = _resource_receipt_contract_error(
            decision.command_name, receipt
        )
        if contract_error is not None:
            raise ValueError(contract_error)

        confirmed["resource_preflight_confirmed"] = True
        confirmed["resource_preflight_token"] = receipt.challenge_id
        return confirmed

    @staticmethod
    def resource_confirmation(
        decision: ToolAttemptDecision,
        result: object,
    ) -> ToolAttemptDecision | None:
        """Convert a backend resource warning into a typed confirmation."""
        if not isinstance(result, ToolCommandResult) or decision.context is None:
            return None
        if result.error_type != "confirmation_required":
            return None
        if decision.command_name != "start_training":
            return ToolAttemptCoordinator._resource_confirmation_blocked(
                decision,
                result,
                message=(
                    f"Tool '{decision.command_name}' does not support "
                    "receipt-bound resource confirmation."
                ),
                contract_reason="unsupported_command",
            )
        try:
            preflight = ResourcePreflightView.from_diagnostics(result.diagnostics)
        except ResourcePreflightContractError:
            return ToolAttemptCoordinator._resource_confirmation_blocked(
                decision,
                result,
                message=(
                    "Backend resource confirmation returned an invalid contract. "
                    "The action remains blocked."
                ),
                contract_reason="invalid_contract",
            )
        if preflight is None or not preflight.requires_confirmation:
            return None
        # A receipt can require manual review without a risk classification.
        # Automatic approval is limited to the first overridable warning.
        if preflight.risk_level == "blocking" or (
            decision.auto_approve
            and (
                preflight.risk_level not in {"warning", "unknown"}
                or decision.resource_preflight_receipt is not None
            )
        ):
            return ToolAttemptCoordinator._resource_confirmation_blocked(
                decision,
                result,
                message="Training stopped at the resource check. Review the settings.",
                error_type="precondition",
                contract_reason="resource_approval_unavailable",
            )
        receipt = preflight.challenge
        contract_error = (
            _resource_receipt_contract_error(decision.command_name, receipt)
            if receipt is not None
            else "Backend resource confirmation did not provide a receipt."
        )
        if contract_error is not None:
            message = (
                "Backend resource confirmation did not provide a complete "
                "command-bound receipt. "
                f"{contract_error} The action remains blocked."
            )
            return ToolAttemptCoordinator._resource_confirmation_blocked(
                decision,
                result,
                message=message,
                contract_reason="missing_receipt",
            )
        return replace(
            decision,
            action=ToolAttemptAction.CONFIRMATION_REQUIRED,
            params=dict(decision.params),
            result=result,
            message=result.message,
            confirmation_kind="resource_preflight",
            resource_preflight_receipt=receipt,
            feedback=ToolAttemptFeedback.TOOL_OUTPUT,
        )

    @staticmethod
    def _resource_confirmation_blocked(
        decision: ToolAttemptDecision,
        result: ToolCommandResult,
        *,
        message: str,
        contract_reason: str,
        error_type: str = "contract",
    ) -> ToolAttemptDecision:
        return ToolAttemptDecision(
            action=ToolAttemptAction.RESOURCE_CONFIRMATION_BLOCKED,
            command_name=decision.command_name,
            params=dict(decision.params),
            context=decision.context,
            result=ToolCommandResult.failure(
                decision.command_name,
                message,
                command_name=result.command_name,
                state=result.state,
                capability=result.capability,
                error_type=error_type,
                recoverable=False,
                diagnostics={
                    **dict(result.diagnostics),
                    "resource_confirmation_contract": contract_reason,
                },
            ),
            message=message,
            tool=decision.tool,
            feedback=ToolAttemptFeedback.TOOL_OUTPUT,
        )

    def _publication_result(
        self,
        tool_name: str,
        publication: PromptToolPublication,
    ) -> ToolCommandResult | None:
        if publication.permits(tool_name):
            return None
        mapped_command = TOOL_TO_COMMAND.get(tool_name)
        blocked_reason = publication.blocked_reason(tool_name)
        if blocked_reason is None and mapped_command is not None:
            blocked_reason = publication.blocked_reason(mapped_command.value)
        diagnostics = {
            "publication_generation": publication.backend_generation,
            "published_tool_count": len(publication.tool_names),
        }
        if blocked_reason:
            return ToolCommandResult(
                ok=False,
                tool_name=tool_name,
                command_name=(
                    mapped_command.value if mapped_command is not None else None
                ),
                message=(
                    "This assistant tool was not published because the workflow "
                    f"step is blocked: {blocked_reason}"
                ),
                error_type="precondition",
                recoverable=True,
                blocked_reason=blocked_reason,
                diagnostics=diagnostics,
            )
        return ToolCommandResult.failure(
            tool_name,
            "This assistant tool was not published for the current model turn.",
            command_name=(mapped_command.value if mapped_command is not None else None),
            error_type="tool_not_published",
            recoverable=True,
            diagnostics=diagnostics,
        )

    @staticmethod
    def _verification_result(
        request: ToolAttemptRequest,
        context: ToolAvailabilityContext,
        message: str,
    ) -> ToolCommandResult:
        mapped_command = TOOL_TO_COMMAND.get(request.command_name)
        return ToolCommandResult.failure(
            request.command_name,
            ToolAttemptCoordinator._verification_failure_message(
                message,
            ),
            command_name=(mapped_command.value if mapped_command is not None else None),
            state=context.state,
            raw_result=message,
            error_type="input",
            recoverable=True,
            capability=context.availability.to_dict(),
            diagnostics={"publication_generation": context.generation},
        )

    @staticmethod
    def _verification_failure_message(
        message: str,
    ) -> str:
        lower = message.lower()
        if "missing required parameter" in lower:
            return message.replace("Missing required parameter(s)", "Required input")
        return message
