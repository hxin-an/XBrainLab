"""Fresh cancelled requests for the two delivery boundaries."""

from XBrainLab.llm.agent.confirmation import (
    AgentConfirmationRequest,
    AgentConfirmationResolution,
    AgentConfirmationResolutionStatus,
)
from XBrainLab.llm.agent.ui_handoff import (
    WorkflowUiHandoffRequest,
    WorkflowUiHandoffResolution,
    WorkflowUiHandoffResolutionStatus,
)


def reset_request() -> AgentConfirmationRequest:
    return AgentConfirmationRequest.for_action(
        command_name="reset_preprocess",
        params={},
        action_label="Clear dataset",
        description="Clear the current dataset.",
        destructive=True,
        publication_generation=1,
    )


def cancelled_confirmation() -> AgentConfirmationResolution:
    return AgentConfirmationResolution.for_request(
        reset_request(),
        status=AgentConfirmationResolutionStatus.CANCELLED,
    )


def cancelled_handoff() -> WorkflowUiHandoffResolution:
    request = WorkflowUiHandoffRequest.for_decision("create_epoch")
    return WorkflowUiHandoffResolution.for_request(
        request,
        status=WorkflowUiHandoffResolutionStatus.CANCELLED,
    )
