"""Regression contracts for target lifecycle confirmation correlation."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from XBrainLab.llm.agent import confirmation
from XBrainLab.llm.agent.pending_interaction import (
    PendingConfirmationDecision,
    PendingInteractionCoordinator,
)

from .controller_support import confirmation_decision

_TARGET_CONFIRMATIONS = (
    ("reset_preprocessing", {}),
    ("clear_training_history", {}),
    ("start_training", {}),
)


@pytest.mark.parametrize(("tool_name", "params"), _TARGET_CONFIRMATIONS)
@pytest.mark.parametrize(
    ("resolution_case", "expected", "consumed"),
    [
        ("approve", PendingConfirmationDecision.APPROVE, True),
        ("cancel", PendingConfirmationDecision.CANCEL, True),
        ("stale", PendingConfirmationDecision.STALE, False),
        ("mismatched_fingerprint", PendingConfirmationDecision.STALE, False),
    ],
)
def test_confirmation_resolution_is_correlated_for_target_lifecycle_action(
    tool_name: str,
    params: dict[str, Any],
    resolution_case: str,
    expected: PendingConfirmationDecision,
    consumed: bool,
) -> None:
    decision = confirmation_decision(tool_name, params)
    request = confirmation.AgentConfirmationRequest.for_action(
        command_name=tool_name,
        params=params,
        action_label="Apply change",
        description="Apply the reviewed change.",
        destructive=tool_name in {"reset_preprocessing", "clear_training_history"},
        publication_generation=41,
        request_id=f"{tool_name}-request",
    )
    session = PendingInteractionCoordinator()
    session.begin_confirmation(decision, request)

    status = (
        confirmation.AgentConfirmationResolutionStatus.CANCELLED
        if resolution_case == "cancel"
        else confirmation.AgentConfirmationResolutionStatus.APPROVED
    )
    resolution = confirmation.AgentConfirmationResolution.for_request(
        request, status=status
    )
    if resolution_case == "stale":
        resolution = replace(resolution, request_id=f"{tool_name}-stale")
    elif resolution_case == "mismatched_fingerprint":
        resolution = replace(resolution, params_fingerprint="0" * 64)

    result = session.resolve_confirmation(resolution)

    assert result.decision is expected
    assert (session.confirmation is None) is consumed
