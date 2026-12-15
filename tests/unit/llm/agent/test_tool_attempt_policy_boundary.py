"""Behavior tests for the assistant tool-attempt policy boundary."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import pytest

from XBrainLab.backend.application.resource_preflight import (
    ResourceConfirmationChallenge,
)
from XBrainLab.backend.training.state import TrainingRunIdentity
from XBrainLab.llm.agent.assembler import PromptToolPublication
from XBrainLab.llm.agent.tool_attempt_coordinator import (
    ToolAttemptAction,
    ToolAttemptCoordinator,
    ToolAttemptDecision,
    ToolAttemptRequest,
)
from XBrainLab.llm.agent.verifier import VerificationResult
from XBrainLab.llm.core.config import ActionConfirmation
from XBrainLab.llm.tools.application_surface import (
    ToolAvailability,
    ToolAvailabilityContext,
)
from XBrainLab.llm.tools.base import BaseTool
from XBrainLab.llm.tools.result_contract import ToolCommandResult


class _Probe(Mapping[str, BaseTool]):
    """Record admission order, including reads that must never happen."""

    def __init__(self, context, *, error=None, confirmation=False):
        self.context = context
        self.error = error
        self.confirmation = confirmation
        self.calls = []
        self.coordinator = ToolAttemptCoordinator(
            registry=self, verifier=self, context_source=self
        )

    def get_context(self, tool_name):
        self.calls.append(("context", tool_name))
        return self.context

    def verify_tool_call(self, tool_call):
        self.calls.append(("verify", tool_call))
        return VerificationResult(self.error is None, self.error)

    def __iter__(self):
        if self.context is not None:
            yield self.context.availability.tool_name

    def __len__(self):
        return int(self.context is not None)

    def __getitem__(self, name: str) -> BaseTool:
        self.calls.append(("registry", name))
        if self.context is None or name != self.context.availability.tool_name:
            raise KeyError(name)
        return BaseTool(name, "Test tool", requires_confirmation=self.confirmation)


def _blocked_result(
    decision: ToolAttemptDecision, action: ToolAttemptAction
) -> ToolCommandResult:
    assert decision.action is action
    assert decision.result is not None
    return decision.result


def _context(
    tool_name: str,
    *,
    enabled: bool = True,
    generation: int = 21,
    **availability: Any,
) -> ToolAvailabilityContext:
    return ToolAvailabilityContext(
        availability=ToolAvailability(
            tool_name=tool_name,
            enabled=enabled,
            reasons=() if enabled else ("Dataset is not ready.",),
            **availability,
        ),
        state={"state_reliable": True},
        generation=generation,
    )


def _request(
    tool_name: str,
    *,
    params: dict[str, Any] | None = None,
    text: str,
    publication: PromptToolPublication | None = None,
) -> ToolAttemptRequest:
    return ToolAttemptRequest(
        command_name=tool_name,
        params=params or {},
        publication=publication
        or PromptToolPublication(
            tool_names=frozenset({tool_name}),
            backend_generation=21,
        ),
        latest_user_text=text,
    )


@pytest.mark.parametrize(
    ("name", "text", "published", "generation", "reason"),
    [
        ("start_training", "Start training", ("query_state",), 47, None),
        (
            "create_epochs",
            "Create epochs now.",
            ("import_eeg_data", "switch_panel"),
            48,
            "Load raw data before creating EEG epochs.",
        ),
        (
            "unregistered_tool",
            "Run this command",
            ("scan_source", "preview_interpretation"),
            47,
            None,
        ),
    ],
)
def test_unpublished_actions_block_before_context_or_verifier(
    name, text, published, generation, reason
):
    probe = _Probe(_context(name))
    publication = PromptToolPublication(
        tool_names=frozenset(published),
        backend_generation=generation,
        blocked_reasons=((name, reason),) if reason else (),
    )
    decision = probe.coordinator.evaluate(
        _request(name, text=text, publication=publication)
    )
    assert probe.calls == []
    result = _blocked_result(decision, ToolAttemptAction.PUBLICATION_BLOCKED)
    assert result.error_type == ("precondition" if reason else "tool_not_published")
    assert result.blocked_reason == reason
    assert result.diagnostics == {
        "publication_generation": generation,
        "published_tool_count": len(published),
    }


@pytest.mark.parametrize(
    "name",
    [
        "validate_interpretation",
        "apply_bandpass_filter",
        "start_training",
        "reset_preprocessing",
    ],
)
@pytest.mark.parametrize("mode", list(ActionConfirmation))
def test_stale_prompt_generation_blocks_immediate_execution(name, mode):
    probe = _Probe(_context(name, generation=22))
    request = _request(name, text="Run the requested action.")
    decision = probe.coordinator.evaluate(replace(request, action_confirmation=mode))
    assert probe.calls == [("context", name)]
    result = _blocked_result(decision, ToolAttemptAction.PUBLICATION_BLOCKED)
    assert result.error_type == "stale_publication"
    assert result.diagnostics == {
        "prompt_generation": 21,
        "current_generation": 22,
    }


def _evaluate(context, text, params, *, error=None, confirmation=False, other_tools=()):
    """Verify the exact inputs and short circuit order, not just the final action."""
    probe = _Probe(context, error=error, confirmation=confirmation)
    name = context.availability.tool_name
    proposal = _request(
        name,
        text=text,
        params=dict(params),
        publication=PromptToolPublication(
            tool_names=frozenset((name, *other_tools)),
            backend_generation=context.generation,
        ),
    )
    expected = [("context", name), ("verify", (name, dict(params)))]
    decision = probe.coordinator.evaluate(proposal)
    if decision.action in {
        ToolAttemptAction.CONFIRMATION_REQUIRED,
        ToolAttemptAction.EXECUTE,
    }:
        expected.append(("registry", name))
    assert probe.calls == expected
    assert decision.context is context
    assert decision.params == params
    return decision


@pytest.mark.parametrize(
    ("name", "command", "text", "params"),
    [
        ("select_model", "configure_training", "Start training", {}),
        (
            "resample_data",
            "preprocess",
            "Resample the EEG data to 128 Hz.",
            {"rate": 128},
        ),
        ("import_eeg_data", "scan_source", "I want to import data.", {}),
        ("set_reference", "preprocess", "average", {"method": "average"}),
        ("normalize_data", "preprocess", "z-score", {"method": "z-score"}),
        (
            "apply_bandpass_filter",
            "preprocess",
            "low 1 Hz, high 38 Hz",
            {"low_freq": 1, "high_freq": 40},
        ),
    ],
)
def test_published_action_keeps_verifier_inputs(name, command, text, params):
    decision = _evaluate(_context(name, command_name=command), text, params)
    assert decision.action is ToolAttemptAction.EXECUTE


@pytest.mark.parametrize(
    ("name", "generation", "text", "others"),
    [
        (
            "preview_interpretation",
            48,
            "Load /data/S04.edf and continue until a decision is needed.",
            (),
        ),
        (
            "apply_interpretation",
            49,
            "Continue with the reviewed recording.",
            ("scan_source",),
        ),
    ],
)
def test_continue_wording_cannot_reclassify_a_published_action(
    name, generation, text, others
):
    context = _context(name, command_name=name, generation=generation)
    assert (
        _evaluate(context, text, {}, other_tools=others).action
        is ToolAttemptAction.EXECUTE
    )


def test_explicit_dataset_info_request_authorizes_normalized_query_state():
    context = _context(
        "query_state", command_name="query_state", read_only=True, can_auto_execute=True
    )
    decision = _evaluate(context, "Show dataset info.", {"query": "state"})
    assert decision.action is ToolAttemptAction.EXECUTE


@pytest.mark.parametrize(
    ("name", "method", "text"),
    [
        ("set_reference", "average", "Set the EEG reference."),
        ("normalize_data", "z-score", "Normalize the EEG data."),
    ],
)
def test_unprovided_direct_method_is_rejected_without_execution(name, method, text):
    decision = _evaluate(
        _context(name, command_name="preprocess"), text, {"method": method}
    )
    assert decision.action is ToolAttemptAction.RESPOND
    assert decision.message
    assert decision.result is None


@pytest.mark.parametrize(
    ("name", "params", "text"),
    [
        ("apply_bandpass_filter", {"high_freq": 20}, "20 Hz"),
        ("apply_bandpass_filter", {"high_freq": 20, "unexpected": 1}, "20 Hz"),
        ("apply_bandpass_filter", {"low_freq": 40, "high_freq": 10}, "10 Hz 40 Hz"),
        ("resample_data", {"rate": 128}, "Resample to 128 Hz."),
    ],
)
def test_current_turn_values_cannot_bypass_verification(name, params, text):
    context = _context(name, command_name="preprocess")
    decision = _evaluate(context, text, params, error="schema mismatch")
    result = _blocked_result(decision, ToolAttemptAction.VERIFICATION_BLOCKED)
    assert result.message == "schema mismatch"


@pytest.mark.parametrize(
    ("name", "command", "params", "text"),
    [
        ("resample_data", "preprocess", {"rate": 128}, "Resample the EEG data."),
        ("start_training", "train", {}, "Start training"),
    ],
)
def test_disabled_capability_returns_generation_bound_block_result(
    name, command, params, text
):
    context = _context(name, enabled=False, command_name=command)
    decision = _evaluate(context, text, params)
    result = _blocked_result(decision, ToolAttemptAction.CAPABILITY_BLOCKED)
    assert result.blocked_reason == "Dataset is not ready."
    assert result.diagnostics == {"publication_generation": 21}


def test_long_running_capability_requires_confirmation_from_single_context():
    context = _context("start_training", command_name="train", long_running=True)
    decision = _evaluate(context, "Start training", {})
    assert decision.action is ToolAttemptAction.CONFIRMATION_REQUIRED
    assert decision.context is not None
    assert decision.context.generation == 21


def test_confirmation_fields_are_owned_by_coordinator() -> None:
    coordinator = _Probe(
        _context("start_training", requires_confirmation=True)
    ).coordinator
    params = {"append": True}
    decision = coordinator.evaluate(
        _request("start_training", params=params, text="Start training")
    )
    pending = replace(
        decision,
        confirmation_kind="resource_preflight",
        resource_preflight_receipt=ResourceConfirmationChallenge(
            challenge_id="receipt-1",
            command_name="start_training",
            configuration_fingerprint="configuration-1",
            preflight_fingerprint="preflight-1",
            scope_fingerprint="scope-1",
            ttl_seconds=120.0,
        ),
    )
    assert coordinator.approved_params(pending) == {
        "append": True,
        "confirmed": True,
        "resource_preflight_confirmed": True,
        "resource_preflight_token": "receipt-1",
    }
    assert params == {"append": True}


@pytest.mark.parametrize(
    ("risk", "automatic", "blocked"),
    [
        (None, False, False),
        (None, True, True),
        ("blocking", False, True),
        ("blocking", True, True),
        ("warning", True, False),
        ("unknown", True, False),
    ],
)
def test_training_receipt_requires_an_eligible_risk_for_auto_approval(
    risk, automatic, blocked
) -> None:
    context = _context("start_training", command_name="train", long_running=True)
    initial = _evaluate(context, "Start training", {"append": True})
    assert initial.action is ToolAttemptAction.CONFIRMATION_REQUIRED
    warning = ToolCommandResult.failure(
        "start_training",
        "Training may exceed available GPU memory.",
        command_name="train",
        error_type="confirmation_required",
        diagnostics={
            "resource_preflight": {
                **({"risk_level": risk} if risk else {}),
                "requires_confirmation": True,
                "confirmation_token": "receipt-1",
                "confirmation_command": "start_training",
                "configuration_fingerprint": "configuration-1",
                "preflight_fingerprint": "preflight-1",
                "scope_fingerprint": "scope-1",
                "confirmation_ttl_seconds": 120.0,
            },
        },
    )

    confirmation = ToolAttemptCoordinator.resource_confirmation(
        replace(initial, auto_approve=automatic), warning
    )
    assert confirmation is not None
    if blocked:
        result = _blocked_result(
            confirmation, ToolAttemptAction.RESOURCE_CONFIRMATION_BLOCKED
        )
        assert result.error_type == "precondition"
        assert confirmation.resource_preflight_receipt is None
        return
    assert confirmation.auto_approve is automatic
    assert confirmation.action is ToolAttemptAction.CONFIRMATION_REQUIRED
    assert confirmation.confirmation_kind == "resource_preflight"
    assert confirmation.resource_preflight_receipt == ResourceConfirmationChallenge(
        challenge_id="receipt-1",
        command_name="start_training",
        configuration_fingerprint="configuration-1",
        preflight_fingerprint="preflight-1",
        scope_fingerprint="scope-1",
        ttl_seconds=120.0,
    )
    assert confirmation.command_name == "start_training"
    assert confirmation.params == initial.params == {"append": True}
    assert confirmation.context is initial.context
    assert confirmation.context is not None
    assert confirmation.context.generation == 21
    assert confirmation.message == warning.message


def test_resource_warning_without_backend_receipt_fails_closed() -> None:
    coordinator = _Probe(_context("start_training")).coordinator
    initial = coordinator.evaluate(_request("start_training", text="Start training"))
    warning = ToolCommandResult.failure(
        "start_training",
        "Training configuration may exceed available GPU memory.",
        error_type="confirmation_required",
        diagnostics={
            "resource_preflight": {"requires_confirmation": True},
        },
    )

    blocked = coordinator.resource_confirmation(initial, warning)

    assert blocked is not None
    assert blocked.action is ToolAttemptAction.RESOURCE_CONFIRMATION_BLOCKED
    assert blocked.result is not None
    assert blocked.result.error_type == "contract"
    assert blocked.resource_preflight_receipt is None


@pytest.mark.parametrize("generation", [21, 22])
@pytest.mark.parametrize(
    "condition",
    [
        "same_run",
        "missing_identity",
        "replacement",
        "completed",
        "unreliable",
        "policy_error",
        "disabled",
    ],
)
def test_stop_proposal_requires_the_verified_prompt_run(generation, condition):
    original = TrainingRunIdentity(trainer_id="original-trainer", run_id=1)
    current = (
        TrainingRunIdentity(trainer_id="replacement-trainer", run_id=1)
        if condition == "replacement"
        else original
    )
    context = replace(
        _context(
            "stop_training",
            enabled=condition != "disabled",
            generation=generation,
            requires_confirmation=True,
        ),
        state={
            "state_reliable": True,
            "training_liveness_reliable": condition != "unreliable",
            "training": {
                "is_running": condition != "completed",
                "terminal_outcome": {
                    "state": "completed" if condition == "completed" else "running",
                    "run": current.to_dict(),
                },
            },
        },
        policy_error="publication unavailable" if condition == "policy_error" else None,
    )
    coordinator = _Probe(context).coordinator
    publication = PromptToolPublication(
        tool_names=frozenset({"stop_training"}),
        backend_generation=21,
        training_run=None if condition == "missing_identity" else original,
    )
    decision = coordinator.evaluate(
        _request("stop_training", text="Stop training", publication=publication)
    )
    if condition == "same_run":
        assert decision.action is ToolAttemptAction.CONFIRMATION_REQUIRED
        confirmation = coordinator.build_confirmation_request(decision)
        assert confirmation.expected_training_run == original
    else:
        assert decision.action in {
            ToolAttemptAction.PUBLICATION_BLOCKED,
            ToolAttemptAction.CAPABILITY_BLOCKED,
        }
        assert decision.result is not None
        assert not decision.result.ok


def _query_context(**policy):
    return _context("query_state", command_name="query_state", generation=17, **policy)


def test_schema_rejection_prevents_registry_and_confirmation_checks():
    context = _query_context()
    decision = _evaluate(
        context, "Show current workflow state", {}, error="schema mismatch"
    )
    result = _blocked_result(decision, ToolAttemptAction.VERIFICATION_BLOCKED)
    assert result.message == "schema mismatch"
    assert result.error_type == "input"
    assert result.state == {"state_reliable": True}
    assert result.capability == context.availability.to_dict()
    assert result.diagnostics == {"publication_generation": 17}


def test_capability_block_prevents_registry_lookup():
    decision = _evaluate(
        _query_context(enabled=False), "Show current workflow state", {}
    )
    result = _blocked_result(decision, ToolAttemptAction.CAPABILITY_BLOCKED)
    assert result.diagnostics["publication_generation"] == 17


def test_tool_and_backend_confirmation_metadata_share_one_boundary():
    decision = _evaluate(
        _query_context(requires_confirmation=True),
        "Show current workflow state",
        {},
        confirmation=True,
    )
    assert decision.action is ToolAttemptAction.CONFIRMATION_REQUIRED
    assert decision.context is not None
    assert decision.context.generation == 17


def test_missing_context_fails_closed_without_controller_fallback():
    probe = _Probe(None)
    publication = PromptToolPublication(
        tool_names=frozenset({"query_state"}), backend_generation=17
    )
    decision = probe.coordinator.evaluate(
        _request(
            "query_state", text="Show current workflow state", publication=publication
        )
    )
    assert decision.action is ToolAttemptAction.CAPABILITY_BLOCKED
    assert decision.context is not None and decision.context.policy_error is not None
    assert decision.result is not None and decision.result.error_type == "runtime"
    assert probe.calls == [("context", "query_state"), ("verify", ("query_state", {}))]


def test_schema_rejection_does_not_rewrite_verifier_message_from_prompt(tmp_path):
    eeg_path = tmp_path / "A01T.gdf"
    eeg_path.touch()
    context = _context("scan_source", generation=17, command_name="scan_source")
    decision = _evaluate(
        context,
        f"Load {eeg_path}",
        {"source_path": str(eeg_path)},
        error="Missing required parameter(s): source_path",
    )
    result = _blocked_result(decision, ToolAttemptAction.VERIFICATION_BLOCKED)
    assert result.message == "Required input: source_path"


def test_admission_preserves_the_exact_proposal_and_detaches_parameters():
    params = {"rate": 128}
    command = _Probe(_query_context()).coordinator.admit_proposal(
        ("resample_data", params), execution_count=0, cancelled=False
    )
    assert command is not None
    assert command == ("resample_data", {"rate": 128})
    assert command[1] is not params


@pytest.mark.parametrize(
    ("name", "params", "text"),
    [
        (
            "apply_bandpass_filter",
            {"low_freq": 4.0, "high_freq": 38.0},
            "Apply a 4 to 38 Hz bandpass filter.",
        ),
        (
            "apply_bandpass_filter",
            {"low_freq": 4, "high_freq": 18},
            "Band-pass filter the recording between four hertz and eighteen hertz.",
        ),
        ("apply_notch_filter", {"freq": 50}, "Notch filter at fifty hertz."),
        ("resample_data", {"rate": 128}, "Resample to one hundred twenty-eight Hz."),
        ("apply_notch_filter", {"freq": 50}, "Apply the requested notch filter."),
    ],
)
def test_numeric_admission_does_not_reparse_user_numbers(name, params, text):
    decision = _evaluate(_context(name, command_name=name, generation=17), text, params)
    assert decision.action is ToolAttemptAction.EXECUTE
