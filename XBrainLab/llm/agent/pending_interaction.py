"""Single owner for assistant confirmations and product-UI handoffs.

The coordinator is intentionally Qt-free. It owns pending interaction state,
request correlation, duplicate suppression, and typed resolution decisions.
The controller remains responsible for signals, verified command execution,
history, and product presentation.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

from XBrainLab.backend.application.serialization import fingerprint_value

from .confirmation import (
    AgentConfirmationRequest,
    AgentConfirmationResolution,
)
from .interaction import AgentInteractionOutcome, AgentInteractionStatus
from .tool_attempt_coordinator import ToolAttemptDecision
from .ui_handoff import (
    WorkflowUiHandoffRequest,
    WorkflowUiHandoffResolution,
    WorkflowUiHandoffResolutionStatus,
    WorkflowUiHandoffSession,
    WorkflowUiHandoffTransitionStatus,
)


class PendingConfirmationDecision(str, Enum):
    """Host action produced by resolving one confirmation callback."""

    APPROVE = "approve"
    CANCEL = "cancel"
    INVALID = "invalid"
    NO_PENDING = "no_pending"
    STALE = "stale"
    DUPLICATE = "duplicate"


@dataclass(frozen=True, slots=True)
class PendingConfirmation:
    """One policy decision paired with its exact visible confirmation request."""

    decision: ToolAttemptDecision
    request: AgentConfirmationRequest


@dataclass(frozen=True, slots=True)
class PendingConfirmationResolutionResult:
    """Exact host decision for one confirmation callback."""

    decision: PendingConfirmationDecision
    pending: PendingConfirmation | None = None
    resolution: AgentConfirmationResolution | None = None
    outcome: AgentInteractionOutcome | None = None


@dataclass(frozen=True, slots=True)
class PendingWorkflowHandoffResolutionResult:
    """Exact host decision for one product-UI handoff callback."""

    decision: WorkflowUiHandoffTransitionStatus
    request: WorkflowUiHandoffRequest | None = None
    resolution: WorkflowUiHandoffResolution | None = None
    outcome: AgentInteractionOutcome | None = None


class PendingInteractionCoordinator:
    """Own and resolve one pending confirmation or UI handoff at a time."""

    def __init__(self) -> None:
        self._pending: PendingConfirmation | WorkflowUiHandoffSession | None = None
        self._last_confirmation_request_id: str | None = None
        self._last_workflow_handoff_request_id: str | None = None

    @property
    def confirmation(self) -> PendingConfirmation | None:
        return self._pending if isinstance(self._pending, PendingConfirmation) else None

    @property
    def workflow_handoff(self) -> WorkflowUiHandoffRequest | None:
        pending = self._pending
        return (
            pending.request if isinstance(pending, WorkflowUiHandoffSession) else None
        )

    @property
    def has_pending(self) -> bool:
        """Return whether a blocking confirmation or UI handoff is pending."""
        return self._pending is not None

    def begin_confirmation(
        self,
        decision: ToolAttemptDecision,
        request: AgentConfirmationRequest,
    ) -> PendingConfirmation:
        """Store one decision/request pair without allowing silent replacement."""
        pending = self._validated_confirmation(decision, request)
        if isinstance(self._pending, WorkflowUiHandoffSession):
            raise RuntimeError(
                "Cannot begin confirmation while a workflow handoff is already pending."
            )
        if self.confirmation is not None:
            raise RuntimeError("An assistant confirmation is already pending.")
        self._pending = pending
        return pending

    def begin_workflow_handoff(
        self,
        request: WorkflowUiHandoffRequest,
    ) -> WorkflowUiHandoffRequest:
        """Store one typed UI handoff without allowing silent replacement."""
        if not isinstance(request, WorkflowUiHandoffRequest):
            raise TypeError("Pending workflow handoff requires a typed request.")
        if self.confirmation is not None:
            raise RuntimeError(
                "Cannot begin workflow handoff while a confirmation is already pending."
            )
        if isinstance(self._pending, WorkflowUiHandoffSession):
            raise RuntimeError("A workflow handoff is already pending.")
        self._pending = WorkflowUiHandoffSession(request)
        return request

    def resolve_confirmation(
        self,
        resolution: object,
    ) -> PendingConfirmationResolutionResult:
        """Resolve one callback into approve/cancel or an ignored condition."""
        if not isinstance(resolution, AgentConfirmationResolution):
            return PendingConfirmationResolutionResult(
                PendingConfirmationDecision.INVALID
            )
        pending = self.confirmation
        if pending is None:
            decision = (
                PendingConfirmationDecision.DUPLICATE
                if resolution.request_id == self._last_confirmation_request_id
                else PendingConfirmationDecision.NO_PENDING
            )
            return PendingConfirmationResolutionResult(
                decision,
                resolution=resolution,
            )
        if not resolution.matches(pending.request):
            return PendingConfirmationResolutionResult(
                PendingConfirmationDecision.STALE,
                resolution=resolution,
            )
        self._pending = None
        self._last_confirmation_request_id = pending.request.request_id
        decision = (
            PendingConfirmationDecision.APPROVE
            if resolution.approved
            else PendingConfirmationDecision.CANCEL
        )
        interaction_status = (
            AgentInteractionStatus.CONFIRMED
            if resolution.approved
            else AgentInteractionStatus.CANCELLED
        )
        return PendingConfirmationResolutionResult(
            decision=decision,
            pending=pending,
            resolution=resolution,
            outcome=AgentInteractionOutcome(
                status=interaction_status,
                command_name=pending.request.command_name,
                request_id=pending.request.request_id,
            ),
        )

    def resolve_workflow_handoff(
        self,
        resolution: object,
    ) -> PendingWorkflowHandoffResolutionResult:
        """Resolve progress/terminal UI callbacks without guessing identity."""
        pending = self._pending
        if not isinstance(pending, WorkflowUiHandoffSession):
            if not isinstance(resolution, WorkflowUiHandoffResolution):
                return PendingWorkflowHandoffResolutionResult(
                    WorkflowUiHandoffTransitionStatus.INVALID
                )
            decision = (
                WorkflowUiHandoffTransitionStatus.DUPLICATE
                if resolution.request_id == self._last_workflow_handoff_request_id
                else WorkflowUiHandoffTransitionStatus.NO_PENDING
            )
            return PendingWorkflowHandoffResolutionResult(
                decision,
                resolution=resolution,
            )
        if not isinstance(resolution, WorkflowUiHandoffResolution):
            resolution = WorkflowUiHandoffResolution.for_request(
                pending.request,
                status=WorkflowUiHandoffResolutionStatus.FAILED,
                message=("The settings command returned an invalid completion result."),
            )
        transition = pending.resolve(resolution)
        if transition is WorkflowUiHandoffTransitionStatus.TERMINATED:
            self._pending = None
            self._last_workflow_handoff_request_id = pending.request.request_id
        elif transition is not WorkflowUiHandoffTransitionStatus.ADVANCED:
            return PendingWorkflowHandoffResolutionResult(
                transition, resolution=resolution
            )
        return self._workflow_handoff_result(transition, pending.request, resolution)

    def clear_workflow_handoff(self) -> WorkflowUiHandoffRequest | None:
        """Remove an unresolved UI handoff without marking it consumed."""
        request = self.workflow_handoff
        if request is not None:
            self.clear()
        return request

    def clear(self) -> None:
        """Remove all pending interactions while retaining duplicate memory."""
        self._pending = None

    def reset(self) -> None:
        """Clear pending state and correlation history for a new conversation."""
        self.clear()
        self._last_confirmation_request_id = None
        self._last_workflow_handoff_request_id = None

    @staticmethod
    def _validated_confirmation(
        decision: ToolAttemptDecision,
        request: AgentConfirmationRequest,
    ) -> PendingConfirmation:
        if not isinstance(decision, ToolAttemptDecision):
            raise TypeError("Pending confirmation requires a tool attempt decision.")
        if not isinstance(request, AgentConfirmationRequest):
            raise TypeError("Pending confirmation requires a typed request.")
        if decision.command_name != request.command_name:
            raise ValueError(
                "Pending confirmation decision and request must use the same command."
            )
        if not isinstance(decision.params, Mapping):
            raise TypeError("Confirmation params must be a mapping.")
        if fingerprint_value(decision.params) != request.params_fingerprint:
            raise ValueError(
                "Pending confirmation decision and request must use the same "
                "parameters."
            )
        return PendingConfirmation(decision=decision, request=request)

    @staticmethod
    def _workflow_handoff_result(
        decision: WorkflowUiHandoffTransitionStatus,
        request: WorkflowUiHandoffRequest,
        resolution: WorkflowUiHandoffResolution,
    ) -> PendingWorkflowHandoffResolutionResult:
        interaction_status = {
            WorkflowUiHandoffResolutionStatus.COMMAND_PENDING: (
                AgentInteractionStatus.DEFERRED_TO_UI
            ),
            WorkflowUiHandoffResolutionStatus.COMPLETED: (
                AgentInteractionStatus.COMPLETED_IN_UI
            ),
            WorkflowUiHandoffResolutionStatus.CANCELLED: (
                AgentInteractionStatus.CANCELLED
            ),
            WorkflowUiHandoffResolutionStatus.BLOCKED: AgentInteractionStatus.BLOCKED,
            WorkflowUiHandoffResolutionStatus.UNAVAILABLE: (
                AgentInteractionStatus.UNAVAILABLE
            ),
            WorkflowUiHandoffResolutionStatus.FAILED: AgentInteractionStatus.FAILED,
        }[resolution.status]
        return PendingWorkflowHandoffResolutionResult(
            decision=decision,
            request=request,
            resolution=resolution,
            outcome=AgentInteractionOutcome(
                status=interaction_status,
                command_name=request.tool_name,
                request_id=request.request_id,
                decision_fields=request.decision_fields,
                message=resolution.message,
            ),
        )
