"""Receipt validation and approval after backend resource warnings."""

from __future__ import annotations

from typing import Any

import pytest

from XBrainLab.backend.application.resource_preflight import (
    ResourceConfirmationChallenge,
)
from XBrainLab.llm.agent.tool_attempt_coordinator import (
    ToolAttemptAction,
    ToolAttemptCoordinator,
    ToolAttemptDecision,
)
from XBrainLab.llm.tools.application_surface import (
    ToolAvailability,
    ToolAvailabilityContext,
)
from XBrainLab.llm.tools.result_contract import ToolCommandResult


def _execution(name="start_training", *, confirmation=False, **params):
    return ToolAttemptDecision(
        ToolAttemptAction.EXECUTE,
        name,
        params,
        context=ToolAvailabilityContext(
            availability=ToolAvailability(
                tool_name=name,
                enabled=True,
                command_name=name,
                requires_confirmation=confirmation,
            ),
            state={"state_reliable": True},
            generation=17,
        ),
    )


def _training_preflight() -> dict[str, Any]:
    return {
        "payload_type": "training_resource_preflight",
        "risk_level": "warning",
        "requires_confirmation": True,
        "message": "Training may use most available memory.",
        "model_name": "EEGNet",
        "training_batch_size": 32,
        "estimated_gpu_batch_working_set_bytes": 4_096,
        "available_vram_bytes": 8_192,
        "confirmation_token": "training-receipt-1",
        "confirmation_command": "start_training",
        "configuration_fingerprint": "configuration-1",
        "preflight_fingerprint": "preflight-1",
        "scope_fingerprint": "scope-1",
        "confirmation_ttl_seconds": 120.0,
    }


@pytest.mark.parametrize("confirmation", [False, True])
def test_resource_receipt_only_confirms_reviewed_fields(confirmation):
    preflight = _training_preflight()
    initial = _execution(confirmation=confirmation, append=True)
    warning = ToolCommandResult.failure(
        "start_training",
        preflight["message"],
        command_name="train",
        error_type="confirmation_required",
        diagnostics={"resource_preflight": preflight},
    )
    pending = ToolAttemptCoordinator.resource_confirmation(initial, warning)

    assert pending is not None
    assert pending.action is ToolAttemptAction.CONFIRMATION_REQUIRED
    assert pending.resource_preflight_receipt == ResourceConfirmationChallenge(
        command_name="start_training",
        challenge_id="training-receipt-1",
        candidate_id=None,
        configuration_fingerprint="configuration-1",
        preflight_fingerprint="preflight-1",
        scope_fingerprint="scope-1",
        ttl_seconds=120.0,
    )
    expected = {
        "append": True,
        "resource_preflight_confirmed": True,
        "resource_preflight_token": "training-receipt-1",
    }
    if confirmation:
        expected["confirmed"] = True
    assert ToolAttemptCoordinator.approved_params(pending) == expected
    assert pending.params == initial.params == {"append": True}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("confirmation_command", "saliency"),
        ("configuration_fingerprint", ""),
        ("preflight_fingerprint", ""),
        ("confirmation_token", ""),
    ],
)
def test_training_resource_warning_requires_complete_matching_receipt(
    field: str, value: str
) -> None:
    preflight = {**_training_preflight(), field: value}
    initial = _execution()
    warning = ToolCommandResult.failure(
        "start_training",
        "Training needs resource confirmation.",
        error_type="confirmation_required",
        diagnostics={"resource_preflight": preflight},
    )

    blocked = ToolAttemptCoordinator.resource_confirmation(initial, warning)

    assert blocked is not None
    assert blocked.action is ToolAttemptAction.RESOURCE_CONFIRMATION_BLOCKED
    assert blocked.resource_preflight_receipt is None
    assert blocked.result is not None
    assert blocked.result.error_type == "contract"


def test_blocking_resource_result_never_becomes_approvable_confirmation() -> None:
    initial = _execution()
    blocking = ToolCommandResult.failure(
        "start_training",
        "Training exceeds available GPU memory.",
        command_name="start_training",
        error_type="precondition",
        recoverable=True,
        diagnostics={
            "resource_preflight": {
                "schema_version": 1,
                "risk_level": "blocking",
                "requires_confirmation": False,
                "message": "Training exceeds available GPU memory.",
            },
        },
    )

    assert ToolAttemptCoordinator.resource_confirmation(initial, blocking) is None


def test_resource_receipts_are_restricted_to_explicit_command_allowlist() -> None:
    initial = _execution("resample_data", rate=128)
    warning = ToolCommandResult.failure(
        "resample_data",
        "Loading may use most available memory.",
        error_type="confirmation_required",
        diagnostics={
            "resource_preflight": {
                "requires_confirmation": True,
                "confirmation_token": "receipt-1",
                "candidate_id": "candidate-1",
                "scope_fingerprint": "scope-1",
            }
        },
    )

    blocked = ToolAttemptCoordinator.resource_confirmation(initial, warning)

    assert blocked is not None
    assert blocked.action is ToolAttemptAction.RESOURCE_CONFIRMATION_BLOCKED
    assert blocked.result is not None
    assert blocked.result.error_type == "contract"
    assert "does not support receipt-bound" in blocked.result.message
    assert (
        blocked.result.diagnostics["resource_confirmation_contract"]
        == "unsupported_command"
    )
