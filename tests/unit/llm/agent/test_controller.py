"""Controller decisions, confirmation, handoff and response publication."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from tests.assistant_runtime import ready_local_runtime
from tests.qt_lifecycle import EmptyRagLifecycle, close_controller_and_wait
from tests.split_data import configured_trial_split
from tests.unit.llm.examples import with_loaded_recording
from XBrainLab.backend.application import (
    CommandName,
    get_application_service,
)
from XBrainLab.backend.application.resource_preflight import (
    ResourceConfirmationChallenge,
)
from XBrainLab.backend.application.state import ApplicationStateSnapshot
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import TrainingRunIdentity
from XBrainLab.llm.agent.assembler import PromptToolPublication
from XBrainLab.llm.agent.assistant_activity import (
    AssistantAttentionKind,
    AssistantDecisionOwner,
    AssistantTurnActivityPhase,
)
from XBrainLab.llm.agent.confirmation import (
    AgentConfirmationRequest,
    AgentConfirmationResolution,
    AgentConfirmationResolutionStatus,
)
from XBrainLab.llm.agent.controller import LLMController
from XBrainLab.llm.agent.interaction import (
    AgentInteractionOutcome,
    AgentInteractionStatus,
)
from XBrainLab.llm.agent.pending_interaction import (
    PendingConfirmation,
    PendingInteractionCoordinator,
)
from XBrainLab.llm.agent.response_presentation import (
    AssistantPanelNavigationRequest,
    AssistantPanelTarget,
    AssistantResponseKind,
    AssistantResponsePresentation,
)
from XBrainLab.llm.agent.tool_attempt_coordinator import (
    ApplicationToolContextSource,
    ToolAttemptAction,
    ToolAttemptDecision,
    ToolAttemptRequest,
)
from XBrainLab.llm.agent.tool_execution_coordinator import (
    ToolExecutionCoordinator,
    ToolExecutionOutcome,
)
from XBrainLab.llm.agent.turn import (
    AssistantDebugToolRequest,
    AssistantGenerationEvent,
    AssistantGenerationEventPhase,
    AssistantTurnCorrelation,
    AssistantTurnDeliveryPhase,
    AssistantTurnRequest,
    AssistantTurnTerminal,
)
from XBrainLab.llm.agent.ui_handoff import (
    WorkflowUiHandoffKind,
    WorkflowUiHandoffRequest,
    WorkflowUiHandoffResolution,
    WorkflowUiHandoffResolutionStatus,
)
from XBrainLab.llm.agent.verifier import VerificationResult
from XBrainLab.llm.core.config import ActionConfirmation, LLMConfig
from XBrainLab.llm.tools import application_surface
from XBrainLab.llm.tools.application_surface import (
    CapabilityPolicyUnavailableError,
    ToolAvailability,
    ToolAvailabilityContext,
)
from XBrainLab.llm.tools.base import BaseTool
from XBrainLab.llm.tools.result_contract import (
    ToolCommandResult,
    UiRequest,
    UiRequestKind,
)
from XBrainLab.product_language import tool_action_label

from .controller_support import DeferredRagLifecycle, runtime_launch_spec

_FIRST_TURN = AssistantTurnCorrelation(generation=1, turn_id=1)


def _response(tool_name, parameters):
    return json.dumps({"tool_name": tool_name, "parameters": parameters})


def _submit_user_turn(
    ctrl: Any, text: str, mode: ActionConfirmation = ActionConfirmation.STANDARD
) -> None:
    """Enter controller behavior through the host-admitted turn contract."""
    ctrl.handle_user_turn(
        AssistantTurnRequest(
            correlation=_FIRST_TURN, text=text, action_confirmation=mode
        )
    )


def _use_execution_study(ctrl: Any, study: object) -> None:
    """Replace the fixture's explicitly composed study dependency."""
    ctrl.study = study
    ctrl._tool_execution_coordinator = ToolExecutionCoordinator(
        ctrl.study,
        ctrl.registry,
        ctrl.metrics,
        emit_status=ctrl.status_update.emit,
        emit_application_command_started=ctrl.application_command_started.emit,
        emit_application_command_completed=ctrl.application_command_completed.emit,
    )


def _tool_outcome(
    message: str, *, ok: bool = True, tool_name: str = "cmd"
) -> ToolExecutionOutcome:
    result = ToolCommandResult(
        ok=ok,
        tool_name=tool_name,
        message=message,
        error_type="none" if ok else "runtime",
    )
    return ToolExecutionOutcome(ok, result)


def _epoch_handoff():
    return WorkflowUiHandoffRequest.for_decision(
        "create_epoch", decision_fields=("epoch_window",)
    )


def _reset_request(generation):
    return AgentConfirmationRequest.for_action(
        command_name="reset_preprocess",
        params={},
        action_label="Clear dataset",
        description="Clear dataset",
        destructive=True,
        publication_generation=generation,
    )


def _resolve_ui_handoff(
    ctrl: Any,
    status: WorkflowUiHandoffResolutionStatus,
    *,
    request: WorkflowUiHandoffRequest | None = None,
    message: str = "",
) -> WorkflowUiHandoffResolution:
    active_request = request or ctrl.pending_interactions.workflow_handoff
    assert isinstance(active_request, WorkflowUiHandoffRequest)
    resolution = WorkflowUiHandoffResolution.for_request(
        active_request,
        status=status,
        message=message,
    )
    ctrl.on_workflow_ui_handoff_resolved(resolution)
    return resolution


def _begin_confirmation(
    ctrl: Any,
    decision: ToolAttemptDecision,
    request: AgentConfirmationRequest | None = None,
) -> PendingConfirmation:
    paired_request = (
        request or ctrl._tool_attempt_coordinator.build_confirmation_request(decision)
    )
    return ctrl.pending_interactions.begin_confirmation(decision, paired_request)


def _assert_confirmation_prompt(
    ctrl: Any,
    *,
    tool_name: str,
    params: dict[str, Any],
    description: str,
    destructive: bool = False,
) -> ToolAttemptDecision:
    pending_pair = ctrl.pending_interactions.confirmation
    assert isinstance(pending_pair, PendingConfirmation)
    pending = pending_pair.decision
    request = pending_pair.request
    assert pending.action is ToolAttemptAction.CONFIRMATION_REQUIRED
    assert pending.command_name == tool_name
    assert pending.params == params
    assert request.command_name == tool_name
    assert request.action_label == tool_action_label(tool_name)
    assert request.description == description
    assert request.destructive is destructive
    assert request.parameter_rows == tuple(
        (str(key).replace("_", " ").capitalize(), str(value))
        for key, value in sorted(params.items())
    )
    assert f"Waiting for confirmation: {tool_name}" in ctrl.observed.status_update
    assert ctrl.observed.confirmation_requested == [request]
    activity = ctrl.observed.activity_changed[-1]
    assert activity.decision_owner is AssistantDecisionOwner.CONFIRMATION_CARD
    assert activity.request_id == request.request_id
    return pending


def _answer_confirmation(
    ctrl: Any,
    request: AgentConfirmationRequest | None = None,
    *,
    approved: bool = True,
) -> AgentConfirmationRequest:
    if request is None:
        pending = ctrl.pending_interactions.confirmation
        assert isinstance(pending, PendingConfirmation)
        request = pending.request
    status = (
        AgentConfirmationResolutionStatus.APPROVED
        if approved
        else AgentConfirmationResolutionStatus.CANCELLED
    )
    ctrl.on_user_confirmation_resolved(
        AgentConfirmationResolution.for_request(request, status=status)
    )
    return request


def _publish_tool(ctrl: Any, name: str, generation: int | None = 1) -> None:
    assert generation is not None
    ctrl._turn_orchestrator.set_active_publication(
        PromptToolPublication(
            tool_names=frozenset({name}), backend_generation=generation
        )
    )


def _set_context_reader(
    ctrl,
    context: ToolAvailabilityContext | CapabilityPolicyUnavailableError | None = None,
    *,
    refreshed: ToolAvailabilityContext | None = None,
) -> list[str]:
    """Record policy reads, optionally returning a different snapshot on approval."""
    reads: list[str] = []

    def get_context(tool_name: str) -> ToolAvailabilityContext:
        reads.append(tool_name)
        if isinstance(context, CapabilityPolicyUnavailableError):
            raise context
        if refreshed is not None and len(reads) > 1:
            return refreshed
        return context if context is not None else _enabled_tool_context(tool_name)

    ctrl._tool_attempt_coordinator._context_source = SimpleNamespace(
        get_context=get_context
    )
    return reads


def _evaluate_policy(ctrl: Any, tool_name: str, context: Any) -> ToolAttemptDecision:
    _set_context_reader(ctrl, context)
    return ctrl._tool_attempt_coordinator.evaluate(
        ToolAttemptRequest(
            command_name=tool_name,
            params={},
            publication=ctrl._turn_orchestrator.active_publication,
            latest_user_text=ctrl._conversation.latest_user_request_text(),
        )
    )


def _enabled_tool_context(
    tool_name: str, *, generation: int = 1, confirmation: bool = False
):
    return ToolAvailabilityContext(
        availability=ToolAvailability(
            tool_name=tool_name,
            enabled=True,
            destructive=False,
            confirmation_required=confirmation,
            requires_confirmation=confirmation,
            can_auto_execute=not confirmation,
        ),
        state={"pipeline_stage": "empty", "generation_marker": generation},
        generation=generation,
    )


def _pending_decision(
    tool_name: str, *, context: Any | None = None
) -> ToolAttemptDecision:
    return ToolAttemptDecision(
        action=ToolAttemptAction.CONFIRMATION_REQUIRED,
        command_name=tool_name,
        params={},
        context=context or _enabled_tool_context(tool_name),
        tool=BaseTool(tool_name, tool_name, requires_confirmation=True),
    )


def _training_resource_preflight(
    *,
    batch_size: int = 32,
    receipt_suffix: str = "1",
) -> dict[str, Any]:
    return {
        "payload_type": "training_resource_preflight",
        "risk_level": "warning",
        "requires_confirmation": True,
        "message": "Training may use most available memory.",
        "model_name": "EEGNet",
        "training_batch_size": batch_size,
        "estimated_gpu_batch_working_set_bytes": 4_096,
        "available_vram_bytes": 8_192,
        "confirmation_token": f"training-receipt-{receipt_suffix}",
        "confirmation_command": "start_training",
        "configuration_fingerprint": f"configuration-{receipt_suffix}",
        "preflight_fingerprint": f"preflight-{receipt_suffix}",
        "scope_fingerprint": f"scope-{receipt_suffix}",
        "confirmation_ttl_seconds": 120.0,
    }


def _training_warning(
    preflight: dict[str, Any] | None = None,
    *,
    command_name: str = "train",
    message: str = "Training may use most available memory.",
) -> ToolCommandResult:
    if preflight is None:
        preflight = {"risk_level": "warning", "requires_confirmation": True}
    return ToolCommandResult.failure(
        "start_training",
        message,
        command_name=command_name,
        error_type="confirmation_required",
        diagnostics={"resource_preflight": preflight},
    )


def _pending_training_resource_confirmation(
    ctrl: Any, *, params: dict[str, Any] | None = None
) -> ToolAttemptDecision:
    context = _enabled_tool_context(
        "start_training",
        generation=91,
        confirmation=True,
    )
    initial = ToolAttemptDecision(
        action=ToolAttemptAction.EXECUTE,
        command_name="start_training",
        params=dict(params or {}),
        context=context,
    )
    resource_preflight = _training_resource_preflight()
    warning = _training_warning(resource_preflight)
    pending = ctrl._tool_attempt_coordinator.resource_confirmation(
        initial,
        warning,
    )
    assert isinstance(pending, ToolAttemptDecision)
    assert pending.action is ToolAttemptAction.CONFIRMATION_REQUIRED
    assert pending.command_name == "start_training"
    assert pending.params == dict(params or {})
    assert pending.context == context
    assert isinstance(pending.result, ToolCommandResult)
    assert pending.result.ok is False
    assert pending.result.tool_name == "start_training"
    assert pending.result.command_name == "train"
    assert pending.result.message == "Training may use most available memory."
    assert pending.result.error_type == "confirmation_required"
    assert pending.result.blocked_reason is None
    assert pending.result.state is None
    assert pending.result.capability is None
    assert pending.result.diagnostics == {"resource_preflight": resource_preflight}
    receipt = pending.resource_preflight_receipt
    assert isinstance(receipt, ResourceConfirmationChallenge)
    assert receipt.command_name == "start_training"
    assert receipt.challenge_id == resource_preflight["confirmation_token"]
    assert receipt.candidate_id is None
    assert (
        receipt.configuration_fingerprint
        == resource_preflight["configuration_fingerprint"]
    )
    assert receipt.preflight_fingerprint == resource_preflight["preflight_fingerprint"]
    assert receipt.scope_fingerprint == resource_preflight["scope_fingerprint"]
    assert receipt.ttl_seconds == 120.0
    return pending


def _assert_training_resource_context(context: object) -> ToolAvailabilityContext:
    assert isinstance(context, ToolAvailabilityContext)
    assert context.availability.tool_name == "start_training"
    assert context.availability.enabled is True
    assert context.availability.command_name is None
    assert context.availability.reason_text == ""
    assert context.state == {"pipeline_stage": "empty", "generation_marker": 91}
    assert context.generation == 91
    assert context.policy_error is None
    return context


def _use_rag_probe(ctrl: Any):
    lifecycle = DeferredRagLifecycle([True])
    ctrl._rag_lifecycle = lifecycle
    return lifecycle


class _ObservedController(LLMController):
    observed: SimpleNamespace


@pytest.fixture
def idle_controller(qtbot, monkeypatch):
    """Keep the native worker lifecycle and drive model responses from the tests."""

    c = _ObservedController(SimpleNamespace(), rag_lifecycle=EmptyRagLifecycle())
    try:
        assert isinstance(c.pending_interactions, PendingInteractionCoordinator)
        # Disconnect model work before delivering any request. Shutdown stays wired.
        c.sig_initialize.disconnect()
        c.sig_reinit.disconnect()
        c._sig_dispatch_generation.disconnect()
        c.sig_cancel_generation.disconnect()
        events_by_signal = {}
        for name in (
            "response_presentation_ready",
            "generation_event",
            "decision_observed",
            "turn_finished",
            "status_update",
            "error_occurred",
            "panel_navigation_requested",
            "sig_initialize",
            "sig_generate",
            "sig_reinit",
            "application_command_completed",
            "runtime_state_changed",
            "interaction_resolved",
            "confirmation_requested",
            "activity_changed",
            "workflow_ui_handoff_requested",
        ):
            events = []
            getattr(c, name).connect(events.append)
            events_by_signal[name] = events
        c.observed = SimpleNamespace(**events_by_signal)
        c.observed.processing_finished = []
        c.processing_finished.connect(lambda: c.observed.processing_finished.append(()))
        yield c
    finally:
        # The finished signal can precede native thread exit. Probe again on the
        # next timer tick without changing the shutdown deadline or success gate.
        monkeypatch.setattr(
            "XBrainLab.llm.agent.controller.WORKER_SHUTDOWN_RETRY_INTERVAL_MS", 1
        )
        with qtbot.waitSignal(c.shutdown_finished, timeout=2_000) as terminal:
            assert c.close() is False
        assert terminal.args == [True, ""]
        assert c.worker is None and c.close() is True
        c.deleteLater()
        qtbot.wait(0)


@pytest.fixture
def ctrl(idle_controller):
    """Bind a host turn for tests entering at model response or tool delivery."""
    idle_controller._turn_orchestrator.bind_correlation(_FIRST_TURN)
    _set_context_reader(idle_controller)
    idle_controller.observed.turn_metrics = idle_controller.metrics.start_turn()
    return idle_controller


@pytest.fixture
def blocked_attempt(ctrl):
    """Inspect diagnostics before the real presenter turns them into public copy."""
    with patch.object(
        ctrl, "_handle_tool_attempt_blocked", wraps=ctrl._handle_tool_attempt_blocked
    ) as handle:
        yield handle
        handle.assert_called_once()


def _assert_no_execution(ctrl, *, prior_count=0):
    assert not ctrl.observed.turn_metrics.tool_executions
    assert ctrl._tool_attempt_session.execution_count == prior_count
    assert not ctrl.observed.application_command_completed
    assert all(
        activity.phase is not AssistantTurnActivityPhase.RUNNING_COMMAND
        for activity in ctrl.observed.activity_changed
    )


def _assert_terminal(ctrl, outcome, *, correlation=_FIRST_TURN):
    assert ctrl.observed.processing_finished == [()]
    assert ctrl.observed.turn_finished == [AssistantTurnTerminal(correlation, outcome)]
    assert ctrl._turn_orchestrator.correlation is None
    assert not ctrl.is_processing


def _finish_generation(ctrl, generation, response):
    ctrl.is_processing = True
    ctrl._turn_orchestrator.active_generation_id = generation
    ctrl.current_response = response
    ctrl._on_generation_finished(generation, [])


def test_runtime_snapshot_is_typed_and_republished(ctrl):
    snapshot = ready_local_runtime("test-model", activation_id=17)

    ctrl._on_runtime_snapshot_changed(snapshot)

    assert ctrl.runtime_snapshot() is snapshot
    assert ctrl.observed.runtime_state_changed == [snapshot]


def test_runtime_snapshot_rejects_untyped_payload_without_losing_truth(ctrl):
    previous = ctrl.runtime_snapshot()

    ctrl._on_runtime_snapshot_changed(object())

    assert ctrl.runtime_snapshot() is previous
    assert not ctrl.observed.runtime_state_changed


# --- handle_user_input ---
class TestHandleUserInput:
    def test_empty_turn_request_is_rejected(self):
        with pytest.raises(ValueError, match="must not be empty"):
            AssistantTurnRequest(
                correlation=_FIRST_TURN,
                text="   ",
            )

    @pytest.mark.parametrize(
        ("text", "features", "error"),
        [
            ("run analysis", "", "Qdrant connection refused"),
            ("Preview the interpretation.", "RAG info", ""),
        ],
    )
    def test_rag_completion_generates_once_with_only_retrieved_context(
        self, idle_controller, text, features, error
    ):
        lifecycle = _use_rag_probe(idle_controller)
        _submit_user_turn(idle_controller, text)
        lifecycle.complete(features=features, error=error)
        assert len(idle_controller.observed.sig_generate) == 1
        assert not idle_controller.observed.error_occurred
        assert idle_controller.assembler.context_notes == (
            [features] if features else []
        )
        assert idle_controller.is_processing

    @pytest.mark.parametrize(
        ("tool", "error", "message"),
        [
            ("start_training", "precondition", "Training settings are incomplete."),
            (
                "evaluate",
                "precondition",
                "Create a training plan before evaluating results.",
            ),
            *(
                ("configure_training", error, "The action failed before completion.")
                for error in ("runtime", "contract", "internal")
            ),
        ],
    )
    def test_rejected_tool_publishes_one_typed_response_and_terminal(
        self, ctrl, tool, error, message
    ):
        blocked = error == "precondition"
        result = ToolCommandResult.failure(
            tool, message, error_type=error, recoverable=blocked
        )
        ctrl._handle_tool_attempt_blocked(tool, result)

        assert len(ctrl.observed.response_presentation_ready) == 1
        presentation = ctrl.observed.response_presentation_ready[-1]
        assert isinstance(presentation, AssistantResponsePresentation)
        assert presentation.kind is (
            AssistantResponseKind.BLOCKED if blocked else AssistantResponseKind.ERROR
        )
        assert not hasattr(presentation, "actions")
        if blocked:
            assert message.rstrip(".") in presentation.text
        attention = [
            event.attention_kind
            for event in ctrl.observed.activity_changed
            if event.phase is AssistantTurnActivityPhase.NEEDS_ATTENTION
        ]
        assert attention == [
            AssistantAttentionKind.ATTENTION
            if blocked
            else AssistantAttentionKind.ERROR
        ]
        _assert_terminal(ctrl, "blocked" if blocked else "failed")

    def test_terminal_recoverable_failure_does_not_start_host_retry(
        self,
        ctrl,
    ) -> None:
        ctrl.history = [
            {"role": "user", "content": "Configure training for 20 epochs."}
        ]
        result = ToolCommandResult.failure(
            "configure_training",
            "Training configuration failed.",
            error_type="runtime",
            recoverable=True,
        )
        ctrl._present_tool_execution_outcome(
            ToolAttemptDecision(ToolAttemptAction.EXECUTE, "configure_training", {}),
            ToolExecutionOutcome(False, result),
        )
        assert len(ctrl.observed.response_presentation_ready) == 1
        assert not ctrl.observed.sig_generate
        assert ctrl.observed.turn_finished[-1].outcome == "failed"

    def test_stop_while_waiting_for_rag_ignores_stale_result(self, idle_controller):
        lifecycle = _use_rag_probe(idle_controller)

        _submit_user_turn(idle_controller, "load data")
        idle_controller.stop_generation()
        lifecycle.complete(features="stale RAG")

        assert not idle_controller.observed.sig_generate
        assert not idle_controller.assembler.context_notes
        assert not idle_controller.is_processing
        presentation = idle_controller.observed.response_presentation_ready[-1]
        assert presentation.kind is AssistantResponseKind.CANCELLED
        assert idle_controller.history[-1]["content"] == presentation.text


def test_handle_user_input_does_not_block_qt_event_loop_during_rag(qtbot):
    from PyQt6.QtCore import QTimer

    from tests.unit.llm.agent.test_rag_process_lifecycle import _stuck_worker
    from XBrainLab.llm.agent.rag_process_lifecycle import (
        ProcessRAGRetrieverLifecycle,
    )

    lifecycle = ProcessRAGRetrieverLifecycle(
        process_target=_stuck_worker,
        retrieval_timeout_seconds=5.0,
        shutdown_wait_seconds=0.5,
    )
    ctrl = LLMController(Study(), rag_lifecycle=lifecycle)
    requests = []
    ctrl.sig_generate.connect(requests.append)
    ticks: list[bool] = []
    tick = QTimer()
    tick.setInterval(1)
    tick.timeout.connect(lambda: ticks.append(True))
    tick.start()
    try:
        _submit_user_turn(ctrl, "do something")

        qtbot.waitUntil(
            lambda: bool(ticks),
            timeout=2_000,
        )
        assert lifecycle.has_active_process is True
        assert requests == []
    finally:
        tick.stop()
        close_controller_and_wait(ctrl, qtbot)
        assert lifecycle.has_active_process is False


# --- _on_chunk_received ---
class TestOnChunkReceived:
    def test_ignores_empty_stream_chunk(self, ctrl):
        ctrl.is_processing = True
        ctrl._turn_orchestrator.active_generation_id = 1
        turn = ctrl.metrics.start_turn()

        ctrl._on_chunk_received(1, "")

        assert ctrl.current_response == ""
        assert not ctrl.observed.generation_event
        assert turn.output_chars == 0

    @pytest.mark.parametrize(
        ("generation", "prefix", "chunks"),
        [
            (1, "", ["hi"]),
            (2, "a" * 10, [" more text"]),
            (3, '{"tool": "x"', ["}"]),
            (
                4,
                "",
                [
                    "Sure, I will do that.\n",
                    '{"tool_name":"query_',
                    'state","parameters":{}}',
                ],
            ),
        ],
        ids=["short", "prose", "json", "prose-before-split-tool"],
    )
    def test_buffers_chunks_in_order_without_presenting_unclassified_text(
        self, ctrl, generation, prefix, chunks
    ):
        ctrl.is_processing = True
        ctrl._turn_orchestrator.active_generation_id = generation
        ctrl.current_response = prefix
        for chunk in chunks:
            ctrl._on_chunk_received(generation, chunk)
            assert not ctrl.observed.response_presentation_ready

        assert ctrl.current_response == prefix + "".join(chunks)
        assert ctrl.observed.generation_event == [
            (
                AssistantGenerationEvent(
                    generation_id=generation,
                    phase=AssistantGenerationEventPhase.CHUNK,
                    text=chunk,
                )
            )
            for chunk in chunks
        ]


@pytest.mark.parametrize(
    ("active", "prefix", "deliver"),
    [
        (6, "", lambda ctrl: ctrl._on_chunk_received(5, "stale")),
        (41, "active response", lambda ctrl: ctrl._on_generation_finished(40, [])),
        (53, "", lambda ctrl: ctrl._on_generation_error(52, "stale failure")),
        (54, "", lambda ctrl: ctrl._on_runtime_error("uncorrelated failure")),
    ],
    ids=["chunk", "finish", "generation-error", "runtime-error"],
)
def test_stale_events_cannot_mutate_or_end_an_active_generation(
    ctrl, active, prefix, deliver
):
    ctrl.current_response = prefix
    ctrl.is_processing = True
    ctrl._turn_orchestrator.active_generation_id = active
    deliver(ctrl)
    assert ctrl.current_response == prefix
    assert ctrl._turn_orchestrator.active_generation_id == active
    assert ctrl.is_processing is True
    assert not ctrl.observed.generation_event
    assert not ctrl.observed.error_occurred
    assert not ctrl.observed.processing_finished
    assert not ctrl.observed.turn_finished
    assert not ctrl.observed.response_presentation_ready


class TestOnGenerationFinished:
    @pytest.mark.parametrize(
        ("generation", "message", "user_input"),
        [
            (10, "Just a regular reply, nothing special", None),
            (11, "Request: review the current EEG workflow.", None),
            (12, "Load EEG data before training.", None),
            (
                121,
                "Please provide a complete bandpass request with both cutoffs.",
                "Bandpass with lower cutoff 7 Hz.",
            ),
        ],
    )
    def test_reply_delivers_only_the_opaque_message_without_execution(
        self, ctrl, generation, message, user_input
    ):
        if user_input:
            ctrl._append_history("user", user_input)
        ctrl._turn_orchestrator.active_publication = PromptToolPublication.empty()
        _finish_generation(
            ctrl, generation, _response("respond_to_user", {"message": message})
        )

        assert not ctrl.is_processing
        assert ctrl.observed.generation_event == [
            AssistantGenerationEvent(
                generation_id=generation, phase=AssistantGenerationEventPhase.FINISHED
            )
        ]
        presentation = ctrl.observed.response_presentation_ready[-1]
        assert isinstance(presentation, AssistantResponsePresentation)
        assert presentation.kind is AssistantResponseKind.MESSAGE
        assert presentation.text == message
        _assert_no_execution(ctrl)
        assert not ctrl.observed.confirmation_requested

    @pytest.mark.parametrize(
        "response_text",
        (
            "Request: review the current EEG workflow.",
            "[{'note': 'Visible explanatory copy.'}]",
            '```json\n{"note": "Visible explanatory copy."}\n```',
        ),
    )
    def test_typed_copy_preserves_internal_looking_prefixes(
        self,
        ctrl,
        response_text,
    ):
        ctrl._publish_response(response_text)

        presentation = ctrl.observed.response_presentation_ready[-1]
        assert presentation.text == response_text
        assert len(ctrl.observed.response_presentation_ready) == 1

    def test_empty_response_emits_visible_error(self, ctrl):
        _finish_generation(ctrl, 13, "   ")
        assert len(ctrl.observed.error_occurred) == 1
        assert "empty response" in ctrl.observed.error_occurred[-1]
        presentation = ctrl.observed.response_presentation_ready[-1]
        assert not hasattr(presentation, "actions")
        assert ctrl.observed.processing_finished

    @pytest.mark.parametrize("marker", ["tool_name", "decision"])
    def test_retry_exhausted_broken_tool_marker_finishes_without_raw_trace(
        self, ctrl, marker
    ):
        ctrl._tool_attempt_session.retry_count = (
            ctrl._strict_envelope_recovery_policy.max_recovery_attempts
        )
        _finish_generation(ctrl, 16, 'Sure, I will check.\n{"' + marker + '":')

        visible = ctrl.observed.response_presentation_ready[-1].text
        assert "valid assistant action" in visible
        assert marker not in visible
        assert ctrl.is_processing is False
        _assert_no_execution(ctrl)

    def test_malformed_generations_stop_at_bounded_retry_limit_without_execution(
        self,
        ctrl,
    ):
        malformed = '```json\n{"tool_name":"query_state"}\n```'
        retry_limit = ctrl._strict_envelope_recovery_policy.max_recovery_attempts
        _finish_generation(ctrl, 20, malformed)
        for retry in range(retry_limit):
            assert ctrl.is_processing is True
            generation_id = ctrl.observed.sig_generate[retry].generation_id
            assert generation_id == ctrl._turn_orchestrator.active_generation_id
            ctrl.current_response = malformed
            ctrl._on_generation_finished(generation_id, [])

        _assert_terminal(ctrl, "invalid_action")
        _assert_no_execution(ctrl)
        assert len(ctrl.observed.sig_generate) == retry_limit
        assert not ctrl.assembler.context_notes
        assert all(
            event["kind"] != "admission" for event in ctrl.observed.decision_observed
        )

    @pytest.mark.parametrize(
        "response",
        [
            '```json\n{"broken',
            'Sure, I will check.\n{"tool_name":',
            'Sure, I will check that.\n{"tool_name":"query_state","parameters":{"query":"state"}}',
            '{"workflow_stage":"empty","tool_name":"respond_to_user",'
            '"parameters":{"message":"Load EEG data before training."}}',
            '```json\n{"tool_name":"query_state"}\n```',
            "query_state\nBlocked reasons: None.",
            '{"tool_name":"query_state","parameters":',
            '{"command":"query_state","parameters":{}}',
            '[{"tool_name":"query_state","parameters":{}}]',
            '{"decision":"reply","mode":null,"action":null,"changes":{},'
            '"message":"Legacy proposal."}',
            '{"decision":"reply","request":null,"message":"Legacy proposal."}',
        ],
    )
    def test_non_contract_tool_output_never_reaches_execution(self, ctrl, response):
        ctrl._turn_orchestrator.active_publication = PromptToolPublication.empty()
        _finish_generation(ctrl, 31, response)

        _assert_no_execution(ctrl)
        assert ctrl._tool_attempt_session.retry_count == 1
        assert not ctrl.observed.response_presentation_ready
        assert not ctrl.assembler.context_notes
        assert all(
            event["kind"] != "admission" for event in ctrl.observed.decision_observed
        )
        assert len(ctrl.observed.sig_generate) == 1


class TestGenerationErrors:
    def test_active_generation_publishes_correlated_typed_error(self, ctrl):
        ctrl.is_processing = True
        ctrl._turn_orchestrator.active_generation_id = 51

        ctrl._on_generation_error(51, "generation failed")

        assert ctrl.observed.generation_event == [
            AssistantGenerationEvent(
                generation_id=51,
                phase=AssistantGenerationEventPhase.ERROR,
                text="generation failed",
            )
        ]
        assert ctrl._turn_orchestrator.active_generation_id is None
        presentation = ctrl.observed.response_presentation_ready[-1]
        assert presentation.kind is AssistantResponseKind.ERROR
        assert "could not complete the request" in presentation.text
        assert "generation failed" not in presentation.text
        assert not hasattr(presentation, "actions")
        activity = ctrl.observed.activity_changed[-1]
        assert activity.attention_kind is AssistantAttentionKind.ERROR


class TestRuntimeErrors:
    def test_startup_error_uses_runtime_state_without_chat_copy(self, ctrl):
        ctrl.is_processing = False
        ctrl._turn_orchestrator.active_generation_id = None

        ctrl._on_runtime_error("model load failed")

        assert not ctrl.observed.response_presentation_ready
        assert ctrl.observed.error_occurred == ["model load failed"]
        assert ctrl.is_processing is False
        assert len(ctrl.observed.processing_finished) == 1


class TestToolDispatch:
    def test_unknown_tool(self, ctrl):
        outcome = ctrl._tool_execution_coordinator.execute(
            "bogus", {}, context=_enabled_tool_context("bogus")
        )
        assert not outcome.success
        assert "unavailable" in outcome.result.message

    def test_navigation_returns_requested_panel(self, ctrl):
        _publish_tool(ctrl, "switch_panel")
        outcome = ctrl._tool_execution_coordinator.execute(
            "switch_panel",
            {"panel_name": "dataset"},
            context=_enabled_tool_context("switch_panel"),
        )
        assert outcome.success
        assert outcome.result == UiRequest(
            kind=UiRequestKind.SWITCH_PANEL,
            params={"panel": "dataset", "view_mode": None},
        )


# --- _dispatch_ui_request ---
class TestHandleToolResultLogic:
    @pytest.mark.parametrize(
        ("tool_name", "command", "decision_fields"),
        (
            ("import_eeg_data", CommandName.SCAN_SOURCE, ()),
            ("select_channels", CommandName.PREPROCESS, ("channels",)),
            ("set_montage", CommandName.APPLY_MONTAGE, ()),
            ("create_epochs", CommandName.CREATE_EPOCH, ()),
            (
                "configure_dataset_split",
                CommandName.CONFIGURE_DATASET_SPLIT,
                (),
            ),
            ("select_model", CommandName.CONFIGURE_TRAINING, ("model",)),
            (
                "configure_training",
                CommandName.CONFIGURE_TRAINING,
                ("training_options",),
            ),
        ),
    )
    def test_workflow_handoff_uses_registered_target_contract(
        self,
        ctrl,
        tool_name,
        command,
        decision_fields,
    ):
        result = ctrl._dispatch_ui_request(
            UiRequest(
                UiRequestKind.WORKFLOW_HANDOFF,
                {
                    "tool_name": tool_name,
                    "command": command.value,
                    "decision_fields": decision_fields,
                },
            )
        )

        assert result is True
        request = ctrl.observed.workflow_ui_handoff_requested[-1]
        assert request.command is command
        assert request.tool_name == tool_name
        assert request.decision_fields == decision_fields
        assert ctrl.pending_interactions.workflow_handoff is request
        activity = ctrl.observed.activity_changed[-1]
        assert activity.decision_owner is AssistantDecisionOwner.GUI_DIALOG
        assert activity.command_name == tool_name

    def test_workflow_handoff_rejects_forged_contract_fields(self, ctrl):
        result = ctrl._dispatch_ui_request(
            UiRequest(
                UiRequestKind.WORKFLOW_HANDOFF,
                {
                    "tool_name": "select_model",
                    "command": CommandName.CONFIGURE_TRAINING.value,
                    "decision_fields": ("training_options",),
                },
            )
        )

        assert result is False
        assert not ctrl.observed.workflow_ui_handoff_requested
        presentation = ctrl.observed.response_presentation_ready[-1]
        assert presentation.kind is AssistantResponseKind.BLOCKED

    def test_compute_saliency_handoff_is_a_correlated_action(self, ctrl):
        result = ctrl._dispatch_ui_request(
            UiRequest(
                UiRequestKind.WORKFLOW_HANDOFF,
                {
                    "tool_name": "compute_saliency",
                    "command": CommandName.SALIENCY.value,
                    "decision_fields": (),
                },
            )
        )

        assert result is True
        request = ctrl.observed.workflow_ui_handoff_requested[-1]
        assert request.kind is WorkflowUiHandoffKind.ACTION_REQUESTED
        assert request.command is CommandName.SALIENCY
        activity = ctrl.observed.activity_changed[-1]
        assert activity.phase is AssistantTurnActivityPhase.RUNNING_COMMAND
        assert activity.decision_owner is None

    @pytest.mark.parametrize(
        ("params", "expected_text"),
        [
            (
                {"panel": "dataset"},
                "Opened Dataset panel.",
            ),
            (
                {"panel": "preprocess"},
                "Opened Preprocess panel.",
            ),
            (
                {"panel": "training"},
                "Opened Training panel.",
            ),
            (
                {"panel": "evaluation"},
                "Opened Evaluation panel.",
            ),
            (
                {"panel": "visualization"},
                "Opened Visualization panel.",
            ),
            (
                {"panel": "visualization", "view_mode": "saliency_map"},
                "Opened Saliency Map in Visualization panel.",
            ),
            (
                {"panel": "visualization", "view_mode": "spectrogram"},
                "Opened Spectrogram in Visualization panel.",
            ),
            (
                {"panel": "visualization", "view_mode": "topographic_map"},
                "Opened Topographic Map in Visualization panel.",
            ),
            (
                {"panel": "visualization", "view_mode": "3d_plot"},
                "Opened 3D Plot in Visualization panel.",
            ),
        ],
    )
    def test_switch_panel_names_the_panel_or_visualization_view(
        self,
        ctrl,
        params,
        expected_text,
    ):
        result = ctrl._dispatch_ui_request(
            UiRequest(
                UiRequestKind.SWITCH_PANEL,
                params,
            )
        )
        assert result
        request = ctrl.observed.panel_navigation_requested[-1]
        assert request.correlation == ctrl._turn_orchestrator.correlation

        ctrl.on_panel_navigation_resolved(request, success=True)

        presentation = ctrl.observed.response_presentation_ready[-1]
        assert presentation.text == expected_text
        assert presentation.kind is AssistantResponseKind.TOOL_RESULT
        terminal = ctrl.observed.turn_finished[-1]
        assert terminal.correlation == request.correlation
        assert terminal.outcome == "completed"

    @pytest.mark.parametrize("success", [True, False])
    def test_switch_panel_terminal_finishes_active_metrics_turn(self, ctrl, success):
        turn = ctrl.metrics.start_turn()
        request = AssistantPanelNavigationRequest(
            target=AssistantPanelTarget.TRAINING,
            correlation=ctrl._turn_orchestrator.correlation,
        )

        current = request.correlation
        assert current is not None
        for stale in (
            replace(current, generation=current.generation + 1),
            replace(current, turn_id=current.turn_id + 1),
        ):
            ctrl.on_panel_navigation_resolved(
                replace(request, correlation=stale), success=True
            )
        assert not ctrl.observed.response_presentation_ready
        assert not ctrl.observed.turn_finished
        assert ctrl.metrics.current_turn is turn

        ctrl.on_panel_navigation_resolved(request, success=success)

        assert len(ctrl.observed.response_presentation_ready) == 1
        assert len(ctrl.observed.turn_finished) == 1
        terminal = ctrl.observed.turn_finished[-1]
        assert terminal.correlation == current
        assert terminal.outcome == (
            "completed" if success else "panel_navigation_failed"
        )
        assert ctrl.metrics.current_turn is None
        assert turn.end_time >= turn.start_time

    def test_duplicate_navigation_terminal_cannot_finish_newer_metrics_turn(self, ctrl):
        request = AssistantPanelNavigationRequest(
            target=AssistantPanelTarget.TRAINING,
            correlation=ctrl._turn_orchestrator.correlation,
        )
        ctrl.metrics.start_turn()
        ctrl.on_panel_navigation_resolved(request, success=True)
        newer_correlation = AssistantTurnCorrelation(generation=2, turn_id=2)
        ctrl._turn_orchestrator.bind_correlation(newer_correlation)
        newer_turn = ctrl.metrics.start_turn()

        ctrl.on_panel_navigation_resolved(request, success=True)

        assert ctrl.metrics.current_turn is newer_turn
        assert ctrl._turn_orchestrator.correlation == newer_correlation

    @pytest.mark.parametrize(
        "params",
        [
            {"panel": "dashboard"},
            {"panel": "training", "view_mode": "metrics"},
        ],
    )
    def test_switch_panel_rejects_unavailable_product_surface(self, ctrl, params):
        ctrl._present_tool_execution_outcome(
            ToolAttemptDecision(ToolAttemptAction.EXECUTE, "switch_panel", params),
            ToolExecutionOutcome(True, UiRequest(UiRequestKind.SWITCH_PANEL, params)),
        )

        assert ctrl.observed.turn_finished[-1].outcome == "blocked"
        assert not ctrl.observed.panel_navigation_requested
        presentation = ctrl.observed.response_presentation_ready[-1]
        assert presentation.kind is AssistantResponseKind.BLOCKED
        assert "not available" in presentation.text

    def test_failure_is_presented_by_terminal_path_not_ui_handoff(self, ctrl):
        ctrl._present_tool_execution_outcome(
            ToolAttemptDecision(ToolAttemptAction.EXECUTE, "start_training", {}),
            ToolExecutionOutcome(
                False, ToolCommandResult.failure("start_training", "some error")
            ),
        )
        assert not ctrl.observed.workflow_ui_handoff_requested
        assert not ctrl.observed.panel_navigation_requested
        [response] = ctrl.observed.response_presentation_ready
        assert response.kind is AssistantResponseKind.ERROR
        assert ctrl.observed.turn_finished[-1].outcome == "failed"

    def test_finalize_after_tool_emits_visible_summary(self, ctrl):
        ctrl._tool_attempt_session.visible_response_sent = False
        ctrl._tool_attempt_session.last_tool_summary = "Dataset summary is ready."
        ctrl._finalize_turn_after_tool()
        presentation = ctrl.observed.response_presentation_ready[-1]
        assert presentation.text == "Dataset summary is ready."
        assert ctrl.observed.processing_finished

    def test_finalize_after_failed_tool_uses_blocked_presentation(self, ctrl):
        ctrl._tool_attempt_session.visible_response_sent = False
        ctrl._tool_attempt_session.last_tool_summary = (
            "The requested command could not run."
        )
        ctrl._tool_attempt_session.last_tool_summary_kind = (
            AssistantResponseKind.BLOCKED
        )

        ctrl._finalize_turn_after_tool()

        presentation = ctrl.observed.response_presentation_ready[-1]
        assert presentation.kind is AssistantResponseKind.BLOCKED

    def test_finalize_after_tool_retries_when_terminal_publication_fails(self, ctrl):
        ctrl._tool_attempt_session.visible_response_sent = False
        ctrl._tool_attempt_session.last_tool_summary = "Dataset summary is ready."
        ctrl.response_presentation_ready = MagicMock()
        publish = ctrl.response_presentation_ready.emit
        publish.side_effect = [RuntimeError("emit failed"), None]

        with pytest.raises(RuntimeError, match="emit failed"):
            ctrl._finalize_turn_after_tool()

        assert ctrl._tool_attempt_session.visible_response_sent is False
        assert not ctrl.observed.processing_finished
        ctrl._finalize_turn_after_tool()

        assert publish.call_count == 2
        first, retry = publish.call_args_list
        assert first == retry
        assert retry.args[0].text == "Dataset summary is ready."
        assert ctrl._tool_attempt_session.visible_response_sent is True
        assert len(ctrl.observed.processing_finished) == 1


# --- _process_tool_call ---
class TestProcessToolCalls:
    @pytest.mark.parametrize(
        ("execution_count", "cancelled"), [(0, True), (1, False), (2, False)]
    )
    def test_cancelled_or_spent_turn_never_evaluates_another_proposal(
        self, ctrl, execution_count, cancelled
    ):
        ctrl._tool_attempt_session.execution_count = execution_count
        ctrl._turn_orchestrator.cancelled = cancelled
        ctrl._process_tool_call(("resample_data", {"rate": 128}), "proposal")

        assert not ctrl.observed.decision_observed
        assert not ctrl.history
        _assert_no_execution(ctrl, prior_count=execution_count)
        _assert_terminal(ctrl, "completed")

    def test_ui_request_stops_before_workflow_continuation(self, ctrl):
        _publish_tool(ctrl, "set_montage")

        ctrl._process_tool_call(
            ("set_montage", {}),
            '{"tool_name": "set_montage"}',
        )

        assert not ctrl.observed.turn_finished
        assert ctrl.pending_interactions.workflow_handoff is not None
        assert (
            ctrl.pending_interactions.workflow_handoff.command
            is CommandName.APPLY_MONTAGE
        )

    @pytest.mark.parametrize(
        ("command", "params", "outcome", "terminal"),
        [
            (
                "set_montage",
                {},
                _tool_outcome("ok", tool_name="set_montage"),
                "completed",
            ),
            (
                "resample_data",
                {"rate": 128},
                _tool_outcome("ok", tool_name="resample_data"),
                "completed",
            ),
            (
                "import_eeg_data",
                {},
                _tool_outcome("ok", tool_name="import_eeg_data"),
                "completed",
            ),
            (
                "select_channels",
                {},
                _tool_outcome("err", ok=False, tool_name="select_channels"),
                "failed",
            ),
            (
                "select_channels",
                {},
                ToolExecutionOutcome(
                    False,
                    ToolCommandResult.failure(
                        "select_channels",
                        "Temporary runtime failure",
                        state=ApplicationStateSnapshot.empty().to_dict(),
                        error_type="runtime",
                        recoverable=True,
                    ),
                ),
                "failed",
            ),
            (
                "select_channels",
                {},
                ToolExecutionOutcome(
                    False,
                    ToolCommandResult.failure(
                        "select_channels",
                        "Updated state could not be verified.",
                        command_name="train",
                        state={"state_reliable": False},
                        error_type="internal",
                        recoverable=False,
                    ),
                ),
                "failed",
            ),
        ],
        ids=[
            "single",
            "parameters",
            "no-followup",
            "missing-state",
            "recoverable",
            "unreliable",
        ],
    )
    def test_one_command_finishes_the_correlated_turn_without_followup(
        self, ctrl, command, params, outcome, terminal
    ):
        context = _enabled_tool_context(command, generation=12)
        reads = _set_context_reader(ctrl, context)
        ctrl._tool_execution_coordinator.execute = MagicMock(return_value=outcome)
        correlation = ctrl._turn_orchestrator.correlation
        _publish_tool(ctrl, command, context.generation)
        ctrl._process_tool_call((command, params), _response(command, params))

        ctrl._tool_execution_coordinator.execute.assert_called_once_with(
            command, params, context=context, expected_publication_generation=None
        )
        assert reads == [command]
        assert not ctrl.observed.sig_generate
        assert not ctrl.observed.workflow_ui_handoff_requested
        _assert_terminal(ctrl, terminal, correlation=correlation)

    def test_verification_rejected(self, ctrl, blocked_attempt):
        _publish_tool(ctrl, "resample_data")
        params = {"rate": "fast"}
        rejected = ctrl.verifier.verify_tool_call(("resample_data", params))
        assert isinstance(rejected, VerificationResult) and not rejected.is_valid
        ctrl._process_tool_call(
            ("resample_data", params), _response("resample_data", params)
        )
        command_name, result = blocked_attempt.call_args.args
        assert command_name == "resample_data"
        _assert_terminal(ctrl, "blocked")
        assert result.message == rejected.error_message
        assert result.error_type == "input"
        assert not ctrl.observed.sig_generate

    def test_unpublished_model_tool_is_presented_after_repair_boundary(
        self,
        ctrl,
    ):
        _publish_tool(ctrl, "validate_interpretation", generation=3)
        result = ToolCommandResult.failure(
            "eegdatapreparationtool",
            "This assistant tool was not published for the current model turn.",
            error_type="tool_not_published",
            recoverable=True,
        )

        handled = ctrl._present_tool_attempt_boundary(
            ToolAttemptDecision(
                ToolAttemptAction.PUBLICATION_BLOCKED,
                "eegdatapreparationtool",
                {},
                result=result,
            )
        )

        assert handled is True
        assert not ctrl.observed.sig_generate
        assert (
            ctrl.history[-1]["content"]
            == f"System: Tool call REJECTED: {result.message}"
        )
        assert ctrl.observed.activity_changed[0].command_name == result.tool_name
        _assert_terminal(ctrl, "blocked")

    @pytest.mark.parametrize(
        "tool_name",
        (
            "apply_bandpass_filter",
            "apply_notch_filter",
            "resample_data",
            "normalize_data",
            "set_reference",
            "select_channels",
            "get_dataset_info",
        ),
    )
    def test_tool_not_published_for_active_generation_fails_closed(
        self,
        ctrl,
        tool_name,
    ):
        _publish_tool(ctrl, "query_state", generation=12)

        result = _evaluate_policy(
            ctrl,
            tool_name,
            _enabled_tool_context(tool_name, generation=12),
        ).result

        assert isinstance(result, ToolCommandResult)
        assert result.error_type == "tool_not_published"
        assert result.recoverable is True
        assert result.diagnostics["publication_generation"] == 12

    def test_unpublished_intent_tool_keeps_same_generation_backend_blocker(
        self,
        ctrl,
    ):
        ctrl._turn_orchestrator.active_publication = PromptToolPublication(
            tool_names=frozenset({"scan_source"}),
            backend_generation=13,
            blocked_reasons=(
                (
                    "train",
                    "Save a valid data splitting specification before training",
                ),
            ),
        )

        matching = _evaluate_policy(
            ctrl,
            "start_training",
            _enabled_tool_context("start_training", generation=13),
        ).result
        unrelated = _evaluate_policy(
            ctrl,
            "stop_training",
            _enabled_tool_context("stop_training", generation=13),
        ).result

        assert isinstance(matching, ToolCommandResult)
        assert matching.error_type == "precondition"
        assert matching.blocked_reason == (
            "Save a valid data splitting specification before training"
        )
        assert isinstance(unrelated, ToolCommandResult)
        assert unrelated.error_type == "tool_not_published"


# --- close ---
@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("apply_bandpass_filter", {"low_freq": 4, "high_freq": 38}),
        ("apply_bandpass_filter", {"low_frequency": 4, "extra": None}),
        ("create_epoch", {"confirmed": True}),
        ("create_epochs", {}),
        ("switch_panel", {"panel_name": "visualization", "view_mode": "3d_plot"}),
    ],
)
def test_controller_preserves_exact_proposal_and_detaches_parameters(
    ctrl, name, params
):
    ctrl.history = [{"role": "user", "content": "Use a 1 to 40 Hz filter instead"}]
    original = dict(params)
    with patch.object(
        ctrl, "_evaluate_tool_proposal", wraps=ctrl._evaluate_tool_proposal
    ) as evaluate:
        ctrl._process_tool_call((name, params), "proposal")
    proposal = evaluate.call_args.args[0]
    assert proposal == (name, original)
    assert proposal[1] is not params
    assert params == original


# --- set_model ---
class TestSetModel:
    def test_preserves_approved_local_model_identifier(self, ctrl):
        spec = runtime_launch_spec(LLMConfig.default_local_model_id())

        ctrl.set_model(spec)

        assert ctrl.observed.sig_reinit == [spec]

    def test_rejects_untyped_selection_instead_of_normalizing(self, ctrl):
        with pytest.raises(TypeError, match="launch spec"):
            ctrl.set_model("Gemini")

        assert not ctrl.observed.sig_reinit


def test_initialize_forwards_the_exact_launch_spec(ctrl):
    spec = runtime_launch_spec()

    ctrl.initialize(spec)

    assert ctrl.observed.sig_initialize == [spec]


# --- reset_conversation ---
class TestResetConversation:
    def test_clears_state(self, ctrl):
        ctrl.history = [{"role": "user", "content": "hi"}]
        ctrl._tool_attempt_session.retry_count = 5
        ctrl._turn_orchestrator.correlation = None
        ctrl._turn_orchestrator.set_active_publication(
            PromptToolPublication(
                tool_names=frozenset({"import_eeg_data"}), backend_generation=7
            )
        )
        ctrl.assembler.add_context("previous turn")
        ctrl.reset_conversation()
        assert ctrl.history == []
        assert ctrl._tool_attempt_session.retry_count == 0
        assert (
            ctrl._turn_orchestrator.active_publication == PromptToolPublication.empty()
        )
        assert not ctrl.assembler.context_notes


def test_stop_terminal_finishes_without_execution(ctrl):
    ctrl._turn_orchestrator.active_generation_id = 126
    assert ctrl._turn_orchestrator.request_cancellation() is True

    ctrl._complete_cancelled_turn()

    assert not ctrl.is_processing
    _assert_no_execution(ctrl)


# --- execute_debug_tool ---
def _debug_request(ctrl, name, params=None, *, turn_id):
    ctrl._turn_orchestrator.finish_host_turn()
    return AssistantDebugToolRequest.from_params(
        correlation=AssistantTurnCorrelation(generation=7, turn_id=turn_id),
        tool_name=name,
        params=params or {},
    )


class TestExecuteDebugTool:
    def test_reserved_response_uses_current_publication_and_normal_presentation(
        self,
        ctrl,
    ):
        from XBrainLab.llm.agent.decision_contract import MODEL_RESPONSE_TOOL_NAME

        request = _debug_request(
            ctrl,
            MODEL_RESPONSE_TOOL_NAME,
            {"message": "Choose one preprocessing action first."},
            turn_id=8,
        )
        with patch.object(
            ctrl.assembler,
            "build_system_prompt",
            wraps=ctrl.assembler.build_system_prompt,
        ) as build:
            acknowledgement = ctrl.execute_debug_tool(request)
        assert acknowledgement.phase is AssistantTurnDeliveryPhase.ACCEPTED
        build.assert_called_once_with()
        assert ctrl.assembler.latest_tool_publication.permits("switch_panel")
        _assert_no_execution(ctrl)
        assert not ctrl.observed.confirmation_requested
        assert not ctrl.observed.panel_navigation_requested
        presentation = ctrl.observed.response_presentation_ready[-1]
        assert presentation.kind is AssistantResponseKind.MESSAGE
        assert presentation.text == "Choose one preprocessing action first."
        terminal = ctrl.observed.turn_finished[-1]
        assert terminal.correlation == request.correlation
        assert terminal.outcome == "completed"

    @pytest.mark.parametrize(
        ("tool_name", "expected_target"),
        (
            ("apply_bandpass_filter", AssistantPanelTarget.PREPROCESS),
            ("apply_notch_filter", AssistantPanelTarget.PREPROCESS),
            ("resample_data", AssistantPanelTarget.PREPROCESS),
            ("set_reference", AssistantPanelTarget.PREPROCESS),
            ("normalize_data", AssistantPanelTarget.PREPROCESS),
            ("reset_preprocessing", AssistantPanelTarget.PREPROCESS),
            ("start_training", AssistantPanelTarget.TRAINING),
            ("stop_training", AssistantPanelTarget.TRAINING),
            ("clear_training_history", AssistantPanelTarget.TRAINING),
        ),
    )
    def test_direct_action_navigates_after_admission_before_execution(
        self,
        ctrl,
        tool_name,
        expected_target,
    ):
        events = []
        context = _enabled_tool_context(tool_name, generation=17)
        decision = ToolAttemptDecision(
            ToolAttemptAction.EXECUTE,
            tool_name,
            {},
            context=context,
        )
        ctrl.panel_navigation_requested.connect(
            lambda request: events.append(("navigation", request.target))
        )
        ctrl._tool_execution_coordinator.execute = MagicMock(
            side_effect=lambda *_args, **_kwargs: (
                events.append(("execute", tool_name)) or _tool_outcome("done")
            )
        )

        ctrl._execute_tool_attempt(decision)

        assert events == [
            ("navigation", expected_target),
            ("execute", tool_name),
        ]
        request = ctrl.observed.panel_navigation_requested[-1]
        assert request.correlation is None

    def test_capability_blocked_action_does_not_navigate(self, ctrl):
        context = _enabled_tool_context("apply_bandpass_filter", generation=17)
        result = ToolCommandResult.failure(
            "apply_bandpass_filter",
            "Import EEG data first.",
            error_type="precondition",
        )
        decision = ToolAttemptDecision(
            ToolAttemptAction.CAPABILITY_BLOCKED,
            "apply_bandpass_filter",
            {"low_freq": 4.0, "high_freq": 38.0},
            context=context,
            result=result,
        )

        assert ctrl._present_tool_attempt_boundary(decision) is True

        assert not ctrl.observed.panel_navigation_requested

    def test_method_origin_response_has_no_execution_side_effect(self, ctrl):
        ctrl._append_history("user", "Set the EEG reference.")
        decision = ToolAttemptDecision(
            ToolAttemptAction.RESPOND,
            "set_reference",
            {"method": "average"},
            context=_enabled_tool_context("set_reference", generation=17),
            message="What EEG reference method should I use?",
        )

        assert ctrl._present_tool_attempt_boundary(decision) is True

        [reply] = ctrl.observed.response_presentation_ready
        assert reply.kind is AssistantResponseKind.MESSAGE
        assert reply.text == "What EEG reference method should I use?"
        _assert_no_execution(ctrl)
        _assert_terminal(ctrl, "completed")
        assert not ctrl.observed.panel_navigation_requested

    def test_unprovided_reference_method_never_executes(self, ctrl):
        ctrl._append_history("user", "Set the EEG reference.")
        _publish_tool(ctrl, "set_reference", generation=17)
        _set_context_reader(ctrl, _enabled_tool_context("set_reference", generation=17))
        _finish_generation(ctrl, 127, _response("set_reference", {"method": "average"}))
        _assert_no_execution(ctrl)
        assert "reference method" in ctrl.observed.response_presentation_ready[-1].text

    def test_import_origin_block_has_no_confirmation_or_gui_side_effect(self, ctrl):
        ctrl._append_history("user", "Import an EEG dataset and create epochs.")
        _publish_tool(ctrl, "import_eeg_data", generation=17)
        context = _enabled_tool_context(
            "import_eeg_data", generation=17, confirmation=True
        )
        blocked = replace(
            context,
            availability=replace(
                context.availability, enabled=False, reasons=("Import is unavailable.",)
            ),
        )
        _set_context_reader(ctrl, blocked)
        ctrl._process_tool_call(
            ("import_eeg_data", {}), _response("import_eeg_data", {})
        )
        _assert_no_execution(ctrl)
        assert not ctrl.observed.confirmation_requested
        assert not ctrl.observed.workflow_ui_handoff_requested
        assert not ctrl.observed.panel_navigation_requested
        assert not ctrl.pending_interactions.has_pending
        _assert_terminal(ctrl, "blocked")

    def test_import_requiring_confirmation_waits_before_gui_handoff(self, ctrl):
        _publish_tool(ctrl, "import_eeg_data", generation=17)
        context = _enabled_tool_context(
            "import_eeg_data", generation=17, confirmation=True
        )
        _set_context_reader(ctrl, context)
        ctrl._process_tool_call(
            ("import_eeg_data", {}), _response("import_eeg_data", {})
        )
        pending = _assert_confirmation_prompt(
            ctrl,
            tool_name="import_eeg_data",
            params={},
            description=ctrl.registry["import_eeg_data"].description,
        )
        assert pending.context is context
        _assert_no_execution(ctrl)
        assert not ctrl.observed.workflow_ui_handoff_requested
        assert not ctrl.observed.panel_navigation_requested

    def test_multiple_strict_envelopes_choose_one_without_side_effects(self, ctrl):
        ctrl._append_history("user", "Resample then apply a notch filter.")
        ctrl._turn_orchestrator.active_publication = PromptToolPublication(
            tool_names=frozenset({"resample_data", "apply_notch_filter"}),
            backend_generation=17,
        )
        ctrl.current_response = (
            '{"tool_name":"resample_data",'
            '"parameters":{"rate":128}}\n'
            '{"tool_name":"apply_notch_filter",'
            '"parameters":{"freq":50}}'
        )
        ctrl.is_processing = True
        ctrl._turn_orchestrator.active_generation_id = 17

        # Entering proposal evaluation or dispatch is already a failure.
        def forbidden(*args, **kwargs):
            pytest.fail(
                "Compound reply triggered a proposal, confirmation or generation"
            )

        ctrl._process_tool_call = forbidden
        ctrl._tool_attempt_coordinator.evaluate = forbidden
        ctrl._execute_tool_attempt = forbidden

        ctrl._on_generation_finished(17, [])

        _assert_terminal(ctrl, "completed")
        [reply] = ctrl.observed.response_presentation_ready
        assert "which action to do first" in reply.text
        assert ctrl._tool_attempt_session.execution_count == 0
        assert ctrl._tool_attempt_session.retry_count == 0
        assert not ctrl.observed.sig_generate
        assert not ctrl.observed.application_command_completed
        assert not ctrl.observed.confirmation_requested
        assert not ctrl.observed.workflow_ui_handoff_requested
        assert not ctrl.observed.panel_navigation_requested

    @pytest.mark.parametrize(
        ("name", "generation", "turn_id", "backend_confirmation"),
        [
            ("compute_saliency", 52, 10, False),
            ("start_training", 41, 9, True),
        ],
    )
    def test_debug_confirmation_blocks_execution(
        self, ctrl, name, generation, turn_id, backend_confirmation
    ):
        request = _debug_request(ctrl, name, turn_id=turn_id)
        context = _enabled_tool_context(
            name, generation=generation, confirmation=backend_confirmation
        )
        _set_context_reader(ctrl, context)
        ctrl.registry[name] = BaseTool(
            name,
            ctrl.registry[name].description,
            requires_confirmation=not backend_confirmation,
        )

        acknowledgement = ctrl.execute_debug_tool(request)

        assert acknowledgement.phase is AssistantTurnDeliveryPhase.ACCEPTED
        pending = ctrl.pending_interactions.confirmation
        assert isinstance(pending, PendingConfirmation)
        assert pending.decision.command_name == pending.request.command_name == name
        assert pending.request.publication_generation == generation
        assert ctrl.observed.confirmation_requested == [pending.request]
        _assert_no_execution(ctrl)
        assert not ctrl.observed.turn_finished

    def test_records_and_executes(self, ctrl):
        request = _debug_request(
            ctrl,
            "apply_bandpass_filter",
            {"low_freq": 4.0, "high_freq": 38.0},
            turn_id=9,
        )
        ctrl._tool_execution_coordinator.execute = MagicMock(
            return_value=_tool_outcome("done")
        )
        _set_context_reader(
            ctrl,
            _enabled_tool_context("apply_bandpass_filter"),
        )
        acknowledgement = ctrl.execute_debug_tool(request)
        assert not ctrl.is_processing
        assert len(ctrl.history) == 2
        assert len(ctrl.observed.response_presentation_ready) == 1
        visible_responses = [
            item.text for item in ctrl.observed.response_presentation_ready
        ]
        assert visible_responses == ["done"]
        activities = ctrl.observed.activity_changed
        assert any(
            activity.phase is AssistantTurnActivityPhase.RUNNING_COMMAND
            and activity.command_name == "apply_bandpass_filter"
            for activity in activities
        )
        assert acknowledgement.correlation == request.correlation
        assert acknowledgement.phase is AssistantTurnDeliveryPhase.ACCEPTED

    def test_each_diagnostic_preprocess_turn_publishes_its_terminal(self, ctrl):
        calls = (
            ("apply_bandpass_filter", {"low_freq": 4.0, "high_freq": 38.0}),
            ("apply_notch_filter", {"freq": 60.0}),
            ("resample_data", {"rate": 128}),
            ("set_reference", {"method": "average"}),
            ("normalize_data", {"method": "z-score"}),
        )
        messages = [f"completed-{index}" for index in range(1, len(calls) + 1)]
        ctrl._tool_execution_coordinator.execute = MagicMock(
            side_effect=[_tool_outcome(message) for message in messages]
        )
        ctrl._turn_orchestrator.finish_host_turn()
        for index, (tool_name, params) in enumerate(calls, start=1):
            acknowledgement = ctrl.execute_debug_tool(
                AssistantDebugToolRequest.from_params(
                    correlation=AssistantTurnCorrelation(
                        generation=index,
                        turn_id=index,
                    ),
                    tool_name=tool_name,
                    params=params,
                )
            )
            assert acknowledgement.phase is AssistantTurnDeliveryPhase.ACCEPTED

        visible_responses = [
            item.text for item in ctrl.observed.response_presentation_ready
        ]
        assert visible_responses == messages
        assert ctrl.observed.turn_finished == [
            AssistantTurnTerminal(AssistantTurnCorrelation(index, index), "completed")
            for index in range(1, len(calls) + 1)
        ]

    @pytest.mark.parametrize("confirmation", [False, True])
    def test_blocked_debug_action_does_not_claim_that_it_is_running(
        self, ctrl, confirmation
    ):
        request = _debug_request(ctrl, "start_training", {}, turn_id=9)
        context = ToolAvailabilityContext(
            availability=ToolAvailability(
                tool_name="start_training",
                enabled=False,
                reasons=("Load raw data before training.",),
                command_name="train",
            ),
            state={"pipeline_stage": "empty"},
            generation=42,
        )
        _set_context_reader(ctrl, context)
        ctrl.registry["start_training"] = BaseTool(
            "start_training",
            "Start the configured training run.",
            requires_confirmation=confirmation,
        )

        acknowledgement = ctrl.execute_debug_tool(request)
        _assert_terminal(ctrl, "blocked", correlation=request.correlation)
        assert acknowledgement.phase is AssistantTurnDeliveryPhase.ACCEPTED
        visible_responses = [
            item.text for item in ctrl.observed.response_presentation_ready
        ]
        assert visible_responses == [
            "Training can't start yet.\n\n**Required first:** Import EEG data."
        ]
        _assert_no_execution(ctrl)

    def test_rejects_stale_debug_request_without_executing_it(self, ctrl):
        ctrl._turn_orchestrator.correlation = AssistantTurnCorrelation(11, 12)
        request = AssistantDebugToolRequest.from_params(
            correlation=AssistantTurnCorrelation(generation=13, turn_id=14),
            tool_name="test",
            params={"payload": "stale"},
        )

        acknowledgement = ctrl.execute_debug_tool(request)

        assert acknowledgement.correlation == request.correlation
        assert acknowledgement.phase is AssistantTurnDeliveryPhase.REJECTED
        _assert_no_execution(ctrl)

    def test_typed_debug_request_keeps_confirmation_outside_tool_params(self):
        request = AssistantDebugToolRequest.from_params(
            correlation=AssistantTurnCorrelation(generation=7, turn_id=9),
            tool_name="reset_preprocessing",
            params={},
            confirmed=True,
            authorization_text="The host approved resetting preprocessing.",
        )

        assert request.confirmed is True
        assert request.authorization_text == (
            "The host approved resetting preprocessing."
        )
        assert request.to_params() == {}

    def test_unknown_debug_tool_redacts_status_and_conversation_history(self, ctrl):
        private_path = "/home/alice/private/subject-17"
        private_token = "token=hf_super_secret"  # noqa: S105
        tool_name = f"unknown_{private_path} {private_token}"
        request = _debug_request(ctrl, tool_name, {}, turn_id=10)

        acknowledgement = ctrl.execute_debug_tool(request)

        assert acknowledgement.phase is AssistantTurnDeliveryPhase.ACCEPTED
        public_output = f"{ctrl.history!r}\n{ctrl.observed.status_update!r}"
        assert private_path not in public_output
        assert private_token not in public_output
        assert "hf_super_secret" not in public_output
        assert "unknown_debug_tool" in public_output
        assert "The requested debug tool is unavailable." in public_output

    @pytest.mark.parametrize(
        ("name", "params", "turn"),
        [
            ("reset_preprocessing", {"confirmed": True}, 9),
            ("import_eeg_data", {"candidate_id": "candidate-1", "confirmed": True}, 10),
        ],
    )
    def test_debug_action_cannot_smuggle_decisions_or_confirmation(
        self, ctrl, name, params, turn
    ):
        study = Study()
        service = get_application_service(study)
        _use_execution_study(ctrl, study)
        request = _debug_request(ctrl, name, params, turn_id=turn)
        with patch.object(service, "execute", wraps=service.execute) as execute:
            acknowledgement = ctrl.execute_debug_tool(request)

        assert acknowledgement.phase is AssistantTurnDeliveryPhase.ACCEPTED
        execute.assert_not_called()
        assert not ctrl.observed.workflow_ui_handoff_requested
        assert not ctrl.observed.confirmation_requested
        assert '"error_type": "input"' in ctrl.history[-1]["content"]

    def test_ui_debug_path_admission_fails_closed_without_authorization(
        self,
        ctrl,
        tmp_path,
        caplog,
    ):
        private_path = tmp_path / "private-subject-17"
        private_path.mkdir()
        (private_path / "events.tsv").write_text("fixture", encoding="utf-8")
        _use_execution_study(ctrl, Study())
        request = _debug_request(
            ctrl, "list_files", {"directory": str(private_path)}, turn_id=9
        )

        with caplog.at_level(logging.INFO):
            acknowledgement = ctrl.execute_debug_tool(request)

        assert acknowledgement.phase is AssistantTurnDeliveryPhase.ACCEPTED
        assert "Tool call REJECTED" in ctrl.history[-1]["content"]
        assert str(private_path) not in repr(ctrl.history)
        assert str(private_path) not in "\n".join(
            record.getMessage() for record in caplog.records
        )


# --- HITL: on_user_confirmed ---
def _assert_stale_confirmation(ctrl, request, current_generation):
    with patch.object(
        ctrl, "_handle_tool_attempt_blocked", wraps=ctrl._handle_tool_attempt_blocked
    ) as handle:
        _answer_confirmation(ctrl, request)
    _assert_no_execution(ctrl)
    handle.assert_called_once()
    blocked = handle.call_args.args[1]
    assert isinstance(blocked, ToolCommandResult)
    assert blocked.error_type == "stale_confirmation"
    assert blocked.diagnostics == {
        "confirmed_generation": request.publication_generation,
        "current_generation": current_generation,
    }
    [outcome] = ctrl.observed.interaction_resolved
    assert outcome.status is AgentInteractionStatus.BLOCKED
    assert outcome.request_id == request.request_id
    assert ctrl.pending_interactions.confirmation is None
    _assert_terminal(ctrl, "blocked")


class TestOnUserConfirmed:
    @pytest.mark.parametrize(
        "changed", [False, True], ids=["execute-once", "refresh-receipt"]
    )
    def test_training_receipt_rechecked_before_start(self, ctrl, changed):
        params = {} if changed else {"append": True}
        pending = _pending_training_resource_confirmation(ctrl, params=params.copy())
        context = _assert_training_resource_context(pending.context)
        _set_context_reader(ctrl, context)
        _begin_confirmation(ctrl, pending)
        if changed:
            preflight = _training_resource_preflight(batch_size=64, receipt_suffix="2")
            outcome = ToolExecutionOutcome(False, _training_warning(preflight))
        else:
            outcome = _tool_outcome("Training started.", tool_name="start_training")
        execute = ctrl._tool_execution_coordinator.execute = MagicMock(
            return_value=outcome
        )
        _answer_confirmation(ctrl)
        execute.assert_called_once_with(
            "start_training",
            {
                **params,
                "confirmed": True,
                "resource_preflight_confirmed": True,
                "resource_preflight_token": "training-receipt-1",
            },
            context=context,
            expected_publication_generation=context.generation,
        )
        if not changed:
            _assert_terminal(ctrl, "completed")
            return
        refreshed = ctrl.pending_interactions.confirmation.decision
        assert isinstance(refreshed, ToolAttemptDecision)
        assert refreshed.resource_preflight_receipt is not None
        assert refreshed.resource_preflight_receipt.challenge_id == "training-receipt-2"
        assert not ctrl.observed.workflow_ui_handoff_requested
        assert not ctrl.observed.turn_finished

    def test_rejected_training_resource_receipt_never_executes(self, ctrl):
        pending = _pending_training_resource_confirmation(ctrl)
        _begin_confirmation(ctrl, pending)

        _answer_confirmation(ctrl, approved=False)

        _assert_no_execution(ctrl)
        assert ctrl.pending_interactions.confirmation is None

    def test_training_resource_approval_rejects_changed_publication(self, ctrl):
        pending = _pending_training_resource_confirmation(ctrl)
        context = _assert_training_resource_context(pending.context)
        assert context.generation is not None
        _set_context_reader(ctrl, replace(context, generation=context.generation + 1))
        pair = _begin_confirmation(ctrl, pending)
        _assert_stale_confirmation(ctrl, pair.request, context.generation + 1)

    def test_approved_action_pauses_for_backend_resource_confirmation_then_retries(
        self,
        ctrl,
    ):
        context = _enabled_tool_context("start_training", generation=33)
        _set_context_reader(ctrl, context)
        resource_warning = _training_warning(
            _training_resource_preflight(receipt_suffix="2"),
            command_name="start_training",
            message="Estimated RAM is near the available-memory limit.",
        )
        _begin_confirmation(
            ctrl,
            _pending_decision(
                "start_training",
                context=context,
            ),
        )
        ctrl._tool_execution_coordinator.execute = MagicMock(
            side_effect=[
                ToolExecutionOutcome(False, resource_warning),
                _tool_outcome(
                    "Training started.",
                    tool_name="start_training",
                ),
            ]
        )
        _answer_confirmation(ctrl)

        pending = ctrl.pending_interactions.confirmation.decision
        assert isinstance(pending, ToolAttemptDecision)
        assert pending.confirmation_kind == "resource_preflight"
        assert pending.context is context
        assert pending.params == {}
        assert pending.resource_preflight_receipt is not None
        assert pending.resource_preflight_receipt.challenge_id == "training-receipt-2"
        refreshed_request = ctrl.pending_interactions.confirmation.request
        assert isinstance(refreshed_request, AgentConfirmationRequest)
        assert refreshed_request.command_name == "start_training"
        assert refreshed_request.description == resource_warning.message
        assert ctrl.observed.confirmation_requested == [refreshed_request]
        assert not ctrl.observed.workflow_ui_handoff_requested
        assert not ctrl.observed.turn_finished

        _answer_confirmation(ctrl)

        assert ctrl.pending_interactions.confirmation is None
        assert ctrl._tool_execution_coordinator.execute.call_args_list == [
            call(
                "start_training",
                {"confirmed": True},
                context=context,
                expected_publication_generation=context.generation,
            ),
            call(
                "start_training",
                {
                    "confirmed": True,
                    "resource_preflight_confirmed": True,
                    "resource_preflight_token": "training-receipt-2",
                },
                context=context,
                expected_publication_generation=context.generation,
            ),
        ]
        _assert_terminal(ctrl, "completed")

    def test_resource_warning_without_receipt_fails_closed_before_second_confirmation(
        self,
        ctrl,
    ):
        study = Study()
        service = configured_trial_split(study, training_mode="group")
        _use_execution_study(ctrl, study)
        prompt_context = application_surface.get_application_context(
            study,
            "start_training",
        )
        assert isinstance(prompt_context, ToolAvailabilityContext)
        assert prompt_context.availability.tool_name == "start_training"
        assert prompt_context.availability.command_name == CommandName.TRAIN.value
        assert prompt_context.state is not None
        assert prompt_context.availability.enabled is True
        state = service.get_view_publication().state
        assert state.dataset.split_spec_saved is True
        assert state.dataset.split_materialized is False
        _begin_confirmation(
            ctrl,
            _pending_decision("start_training", context=prompt_context),
        )
        _set_context_reader(ctrl, prompt_context)
        resource_warning = _training_warning(
            message="Estimated VRAM needs confirmation."
        )
        with patch(
            "XBrainLab.llm.agent.tool_execution_coordinator.execute_application_tool_command",
            return_value=resource_warning,
        ) as execute:
            _answer_confirmation(ctrl)

        execute.assert_called_once()
        assert not ctrl.observed.confirmation_requested
        assert ctrl.pending_interactions.confirmation is None
        navigation = ctrl.observed.panel_navigation_requested[-1]
        assert navigation.target is AssistantPanelTarget.TRAINING
        assert navigation.correlation is None
        assert "command-bound receipt" in ctrl.history[-1]["content"]
        assert not ctrl.observed.sig_generate

    @pytest.mark.parametrize(
        ("command", "generation", "response"),
        [
            ("clear_training_history", 33, _tool_outcome("Training history cleared.")),
            ("start_training", 34, _tool_outcome("error", ok=False)),
            (
                "reset_preprocess",
                88,
                _tool_outcome("Preprocessing reset.", tool_name="reset_preprocess"),
            ),
            ("reset_preprocess", 55, _tool_outcome("Preprocessing reset.")),
        ],
    )
    def test_approval_executes_once_and_replay_cannot_continue_the_turn(
        self, ctrl, command, generation, response
    ):
        context = _enabled_tool_context(command, generation=generation)
        reads = _set_context_reader(ctrl, context)
        _begin_confirmation(ctrl, _pending_decision(command, context=context))
        execute = ctrl._tool_execution_coordinator.execute = MagicMock(
            return_value=response
        )
        request = _answer_confirmation(ctrl)
        assert ctrl.pending_interactions.confirmation is None
        execute.assert_called_once_with(
            command,
            {"confirmed": True},
            context=context,
            expected_publication_generation=generation,
        )
        _assert_terminal(ctrl, "completed" if response.success else "failed")

        _answer_confirmation(ctrl, request)
        assert ctrl.observed.interaction_resolved == [
            AgentInteractionOutcome(
                status=AgentInteractionStatus.CONFIRMED,
                command_name=command,
                request_id=request.request_id,
            )
        ]
        execute.assert_called_once()
        assert reads == [command]
        assert len(ctrl.observed.turn_finished) == 1
        assert len(ctrl.observed.processing_finished) == 1
        assert all(
            event["kind"] != "admission" for event in ctrl.observed.decision_observed
        )
        assert not ctrl.observed.sig_generate

    def test_rejected_confirmation_emits_one_structured_terminal_outcome(self, ctrl):
        """Cancellation cannot reuse a stale tool summary or continue the turn."""
        _begin_confirmation(ctrl, _pending_decision("reset_preprocess"))
        ctrl._tool_attempt_session.last_tool_summary = (
            "The assistant completed a background action."
        )

        request = _answer_confirmation(ctrl, approved=False)

        assert ctrl.observed.interaction_resolved == [
            AgentInteractionOutcome(
                status=AgentInteractionStatus.CANCELLED,
                command_name="reset_preprocess",
                request_id=request.request_id,
            )
        ]
        _assert_no_execution(ctrl)
        assert not ctrl.observed.sig_generate
        _assert_terminal(ctrl, "cancelled")
        presentation = ctrl.observed.response_presentation_ready[-1]
        assert isinstance(presentation, AssistantResponsePresentation)
        assert presentation.text == (
            "Reset Preprocess was cancelled. Your current workflow is unchanged."
        )
        assert ctrl.pending_interactions.confirmation is None
        assert any("rejected" in item["content"] for item in ctrl.history)

    def test_pending_epoch_handoff_rejects_new_turn_until_terminal_completion(
        self,
        ctrl,
    ):
        request = _epoch_handoff()
        ctrl.pending_interactions.begin_workflow_handoff(request)
        ctrl.is_processing = True

        _resolve_ui_handoff(
            ctrl,
            WorkflowUiHandoffResolutionStatus.COMMAND_PENDING,
            request=request,
        )

        assert ctrl.pending_interactions.workflow_handoff is request
        assert ctrl.is_processing is True
        # The bounded session remains authoritative even if a stale UI
        # projection incorrectly clears the legacy processing flag.
        ctrl.is_processing = False
        ctrl.handle_user_turn(
            AssistantTurnRequest(
                correlation=AssistantTurnCorrelation(generation=41, turn_id=41),
                text="hello",
            )
        )
        assert not any(item["content"] == "hello" for item in ctrl.history)
        rejected = ctrl.observed.turn_finished[-1]
        assert rejected.turn_id == 41
        assert rejected.outcome == "rejected_busy"

        _resolve_ui_handoff(
            ctrl,
            WorkflowUiHandoffResolutionStatus.COMPLETED,
            request=request,
        )

        assert ctrl.pending_interactions.workflow_handoff is None
        assert ctrl.is_processing is False
        admitted = ctrl.handle_user_turn(
            AssistantTurnRequest(
                correlation=AssistantTurnCorrelation(generation=42, turn_id=42),
                text="hello",
            )
        )
        assert any(item["content"] == "hello" for item in ctrl.history)
        assert admitted.phase is AssistantTurnDeliveryPhase.ACCEPTED
        assert admitted.correlation.turn_id == 42
        assert len(ctrl.observed.sig_generate) == 1

    @pytest.mark.parametrize(
        ("status", "history", "terminal", "summary", "update"),
        [
            (
                WorkflowUiHandoffResolutionStatus.COMPLETED,
                "completed 'create_epoch'",
                "completed",
                "completed",
                "Existing settings completed.",
            ),
            (
                WorkflowUiHandoffResolutionStatus.CANCELLED,
                "cancelled",
                "cancelled",
                None,
                None,
            ),
            (
                WorkflowUiHandoffResolutionStatus.UNAVAILABLE,
                "unavailable",
                "unavailable",
                "no workflow action was executed",
                "Existing settings unavailable.",
            ),
        ],
    )
    def test_existing_settings_outcome(
        self, ctrl, status, history, terminal, summary, update
    ):
        ctrl.pending_interactions.begin_workflow_handoff(_epoch_handoff())
        resolution = _resolve_ui_handoff(ctrl, status)

        assert ctrl.pending_interactions.workflow_handoff is None
        assert any(history in m["content"] for m in ctrl.history)
        if summary:
            assert summary in ctrl._tool_attempt_session.last_tool_summary.lower()
            assert update in ctrl.observed.status_update
        _assert_terminal(ctrl, terminal)
        ctrl.on_workflow_ui_handoff_resolved(resolution)
        _assert_terminal(ctrl, terminal)
        assert ctrl.pending_interactions.workflow_handoff is None

    def test_ui_handoff_clears_pending_before_resolution_and_idle(self, ctrl):
        request = _epoch_handoff()
        ctrl.pending_interactions.begin_workflow_handoff(request)
        observed: list[str] = []

        def record_resolution(_outcome):
            assert ctrl.pending_interactions.workflow_handoff is None
            observed.append("resolution")

        def record_activity(activity):
            if activity.phase is AssistantTurnActivityPhase.IDLE:
                assert ctrl.pending_interactions.workflow_handoff is None
                observed.append("idle")

        ctrl.interaction_resolved.connect(record_resolution)
        ctrl.activity_changed.connect(record_activity)

        _resolve_ui_handoff(
            ctrl,
            WorkflowUiHandoffResolutionStatus.COMPLETED,
            request=request,
        )

        assert observed == ["resolution", "idle"]

    def test_ui_handoff_failure_cannot_consume_training_resource_receipt(self, ctrl):
        pending = _pending_training_resource_confirmation(ctrl)
        _begin_confirmation(ctrl, pending)

        resolution = WorkflowUiHandoffResolution.for_request(
            WorkflowUiHandoffRequest.for_decision("create_epoch"),
            status=WorkflowUiHandoffResolutionStatus.UNAVAILABLE,
        )
        ctrl.on_workflow_ui_handoff_resolved(resolution)

        assert ctrl.pending_interactions.confirmation.decision is pending
        assert not ctrl.observed.turn_finished
        assert not ctrl.observed.processing_finished

    def test_reset_conversation_cannot_clear_pending_workflow_handoff(self, ctrl):
        request = _epoch_handoff()
        ctrl.pending_interactions.begin_workflow_handoff(request)

        ctrl.reset_conversation()

        assert ctrl.pending_interactions.workflow_handoff is request

    def test_stop_cancels_pending_workflow_handoff_without_backend_execution(
        self,
        ctrl,
    ):
        ctrl.pending_interactions.begin_workflow_handoff(_epoch_handoff())
        ctrl.is_processing = True

        ctrl.stop_generation()

        assert ctrl.pending_interactions.workflow_handoff is None
        _assert_no_execution(ctrl)
        _assert_terminal(ctrl, "cancelled")

    def test_stale_handoff_resolution_cannot_consume_current_request(self, ctrl):
        stale = _epoch_handoff()
        current = WorkflowUiHandoffRequest.for_decision(
            "configure_dataset_split",
            decision_fields=("split_strategy",),
        )
        ctrl.pending_interactions.begin_workflow_handoff(current)

        _resolve_ui_handoff(
            ctrl,
            WorkflowUiHandoffResolutionStatus.COMPLETED,
            request=stale,
        )

        assert ctrl.pending_interactions.workflow_handoff is current
        assert not ctrl.observed.turn_finished
        assert not ctrl.observed.processing_finished

    def test_malformed_handoff_callback_fails_current_request_without_sticking(
        self,
        ctrl,
    ):
        request = WorkflowUiHandoffRequest.for_decision("create_epoch")
        ctrl.pending_interactions.begin_workflow_handoff(request)
        ctrl.is_processing = True

        ctrl.on_workflow_ui_handoff_resolved({"status": "completed"})

        assert ctrl.pending_interactions.workflow_handoff is None
        assert ctrl.is_processing is False
        outcome = ctrl.observed.interaction_resolved[-1]
        assert outcome.request_id == request.request_id
        assert outcome.status is AgentInteractionStatus.FAILED

    def test_montage_resolution_with_changed_fields_is_rejected(self, ctrl):
        current = WorkflowUiHandoffRequest.for_decision(
            CommandName.APPLY_MONTAGE,
            decision_fields=("channel_mapping",),
        )
        ctrl.pending_interactions.begin_workflow_handoff(current)
        mismatched = WorkflowUiHandoffResolution(
            request_id=current.request_id,
            command=current.command,
            status=WorkflowUiHandoffResolutionStatus.COMPLETED,
            decision_fields=("other_field",),
        )

        ctrl.on_workflow_ui_handoff_resolved(mismatched)

        assert ctrl.pending_interactions.workflow_handoff is current
        assert not ctrl.observed.turn_finished
        assert not ctrl.observed.processing_finished

    @pytest.mark.parametrize(
        ("resolution_status", "interaction_status"),
        [
            (
                WorkflowUiHandoffResolutionStatus.BLOCKED,
                AgentInteractionStatus.BLOCKED,
            ),
            (
                WorkflowUiHandoffResolutionStatus.UNAVAILABLE,
                AgentInteractionStatus.UNAVAILABLE,
            ),
            (
                WorkflowUiHandoffResolutionStatus.FAILED,
                AgentInteractionStatus.FAILED,
            ),
        ],
    )
    def test_handoff_failure_kinds_remain_distinct(
        self,
        ctrl,
        resolution_status,
        interaction_status,
    ):
        ctrl.pending_interactions.begin_workflow_handoff(_epoch_handoff())

        _resolve_ui_handoff(
            ctrl,
            resolution_status,
            message="Specific product surface outcome.",
        )

        outcome = ctrl.observed.interaction_resolved[-1]
        assert outcome.status is interaction_status
        assert outcome.message == "Specific product surface outcome."
        assert outcome.decision_fields == ("epoch_window",)

    def test_no_pending_is_noop(self, ctrl):
        """A typed resolution cannot execute when no action is pending."""
        ctrl.pending_interactions.clear()
        history_before = list(ctrl.history)
        request = _reset_request(1)

        _answer_confirmation(ctrl, request)

        assert ctrl.history == history_before
        _assert_no_execution(ctrl)

    @pytest.mark.parametrize("untyped", [False, True], ids=["stale", "boolean"])
    def test_invalid_confirmation_keeps_exact_pending_action(self, ctrl, untyped):
        generation = 51 if untyped else 52
        context = _enabled_tool_context("reset_preprocess", generation=generation)
        pending = _pending_decision("reset_preprocess", context=context)
        request = _reset_request(generation)
        _begin_confirmation(ctrl, pending, request)
        stale = AgentConfirmationResolution.for_request(
            _reset_request(generation),
            status=AgentConfirmationResolutionStatus.APPROVED,
        )
        ctrl.on_user_confirmation_resolved(True if untyped else stale)
        assert ctrl.pending_interactions.confirmation.decision is pending
        assert ctrl.pending_interactions.confirmation.request is request
        _assert_no_execution(ctrl)
        assert not ctrl.observed.turn_finished

    def test_confirmation_is_rejected_when_publication_generation_changes(self, ctrl):
        context = _enabled_tool_context("reset_preprocess", generation=53)
        pending = _pending_decision("reset_preprocess", context=context)
        request = _reset_request(53)
        _begin_confirmation(ctrl, pending, request)
        _set_context_reader(
            ctrl,
            _enabled_tool_context("reset_preprocess", generation=54),
        )
        _assert_stale_confirmation(ctrl, request, 54)

    @pytest.mark.parametrize(
        "change",
        [
            "progress",
            "run",
            "trainer",
            "terminal",
            "stopping",
            "unreliable",
            "missing",
            "missing_original",
            "missing_request",
            "malformed",
            "unreliable_liveness",
        ],
    )
    def test_stop_confirmation_is_bound_to_original_running_identity(
        self, ctrl, change
    ):
        state = {
            "state_reliable": True,
            "training_liveness_reliable": True,
            "training": {
                "is_running": True,
                "terminal_outcome": {
                    "state": "running",
                    "run": {"trainer_id": "trainer-a", "run_id": 1},
                },
            },
        }
        original = replace(
            _enabled_tool_context("stop_training", generation=53), state=state
        )
        current_state = json.loads(json.dumps(state))
        if change == "run":
            current_state["training"]["terminal_outcome"]["run"]["run_id"] = 2
        elif change == "trainer":
            current_state["training"]["terminal_outcome"]["run"]["trainer_id"] = (
                "trainer-b"
            )
        elif change == "terminal":
            current_state["training"]["terminal_outcome"]["state"] = "completed"
        elif change == "stopping":
            current_state["training"]["terminal_outcome"]["state"] = "stop_requested"
        elif change == "unreliable":
            current_state["state_reliable"] = False
        elif change == "missing":
            current_state["training"]["terminal_outcome"]["run"] = None
        elif change == "missing_original":
            state["training"]["terminal_outcome"]["run"] = None
        elif change == "malformed":
            current_state["training"]["terminal_outcome"]["run"]["run_id"] = True
        elif change == "unreliable_liveness":
            current_state["training_liveness_reliable"] = False
        current = replace(
            original, generation=54 if change == "progress" else 53, state=current_state
        )
        pending = _pending_decision("stop_training", context=original)
        request = AgentConfirmationRequest.for_action(
            command_name="stop_training",
            params={},
            action_label="Stop training",
            description="Stop training",
            destructive=False,
            publication_generation=53,
            expected_training_run=(
                None
                if change == "missing_request"
                else TrainingRunIdentity("trainer-a", 1)
            ),
        )
        _begin_confirmation(ctrl, pending, request)
        _set_context_reader(ctrl, current)
        if change != "progress":
            _assert_stale_confirmation(ctrl, request, current.generation)
            return

        with patch.object(
            ctrl._tool_execution_coordinator,
            "execute",
            return_value=_tool_outcome("Training stopped.", tool_name="stop_training"),
        ) as execute:
            _answer_confirmation(ctrl, request)
        execute.assert_called_once()
        assert execute.call_args.kwargs["context"] is original
        _assert_terminal(ctrl, "completed")

    def test_reset_conversation_clears_pending(self, ctrl):
        """reset_conversation should also clear any pending confirmation."""
        pending = _pending_decision("reset_preprocess")
        request = _reset_request(1)
        _begin_confirmation(ctrl, pending, request)
        ctrl._turn_orchestrator.correlation = None
        ctrl.reset_conversation()
        assert ctrl.pending_interactions.confirmation is None


# --- HITL: _process_tool_call confirmation gate ---
class TestProcessToolCallsConfirmation:
    @pytest.mark.parametrize(
        ("tool", "params"),
        [
            ("import_eeg_data", {}),
            ("compute_saliency", {}),
            ("switch_panel", {"panel_name": "visualization", "view_mode": "3d_plot"}),
        ],
    )
    @pytest.mark.parametrize(
        "approve", [True, False, None], ids=["approve", "cancel", "never"]
    )
    def test_view_requests_follow_turn_approval(
        self, idle_controller, tool, params, approve
    ):
        ctrl = idle_controller
        mode = (
            ActionConfirmation.NEVER if approve is None else ActionConfirmation.ALWAYS
        )
        _submit_user_turn(ctrl, "Open the requested view.", mode)
        _set_context_reader(ctrl)
        _publish_tool(ctrl, tool)
        ctrl._process_tool_call((tool, params), _response(tool, params))
        requests = (
            ctrl.observed.panel_navigation_requested
            if tool == "switch_panel"
            else ctrl.observed.workflow_ui_handoff_requested
        )
        if approve is not None:
            assert not requests
            _answer_confirmation(ctrl, approved=approve)
            if not approve:
                assert not requests
                _assert_terminal(ctrl, "cancelled")
                return
        else:
            assert not ctrl.observed.confirmation_requested
        [request] = requests
        assert request.auto_accept_resource_warning is (
            mode is ActionConfirmation.NEVER and tool != "import_eeg_data"
        )

    @pytest.mark.parametrize("mode", list(ActionConfirmation))
    def test_invalid_panel_view_is_blocked_before_confirmation(
        self, idle_controller, mode
    ):
        ctrl = idle_controller
        _submit_user_turn(ctrl, "Show the 3D plot.", mode)
        _set_context_reader(ctrl)
        _publish_tool(ctrl, "switch_panel")
        params = {"panel_name": "training", "view_mode": "3d_plot"}
        ctrl._process_tool_call(
            ("switch_panel", params), _response("switch_panel", params)
        )
        assert not ctrl.observed.confirmation_requested
        assert not ctrl.observed.panel_navigation_requested
        assert (
            ctrl.observed.response_presentation_ready[-1].kind
            is AssistantResponseKind.BLOCKED
        )
        _assert_terminal(ctrl, "blocked")

    def test_never_rejects_state_change_before_destructive_command(
        self, idle_controller
    ):
        ctrl = idle_controller
        _submit_user_turn(ctrl, "Reset preprocessing.", ActionConfirmation.NEVER)
        context = _enabled_tool_context("reset_preprocessing", confirmation=True)
        _set_context_reader(ctrl, context, refreshed=replace(context, generation=2))
        _publish_tool(ctrl, "reset_preprocessing")
        ctrl._process_tool_call(
            ("reset_preprocessing", {}), _response("reset_preprocessing", {})
        )
        assert not ctrl.observed.confirmation_requested
        assert not ctrl.observed.application_command_completed
        assert not ctrl.observed.interaction_resolved
        _assert_terminal(ctrl, "blocked")

    def test_backend_resource_warning_without_receipt_stays_blocked(
        self, ctrl, blocked_attempt
    ):
        context = _enabled_tool_context("start_training", generation=39)
        tool = BaseTool("start_training", "Start training")
        result = _training_warning(
            command_name="start_training",
            message="Estimated RAM is near the available-memory limit.",
        )
        ctrl._tool_execution_coordinator.execute = MagicMock(
            return_value=ToolExecutionOutcome(False, result)
        )
        decision = ToolAttemptDecision(
            ToolAttemptAction.EXECUTE,
            "start_training",
            {},
            context=context,
            tool=tool,
        )

        ctrl._execute_tool_attempt(decision)

        assert ctrl.pending_interactions.confirmation is None
        assert not ctrl.observed.workflow_ui_handoff_requested
        assert not ctrl.observed.confirmation_requested
        navigation = ctrl.observed.panel_navigation_requested[-1]
        assert navigation.target is AssistantPanelTarget.TRAINING
        blocked = blocked_attempt.call_args.args[1]
        assert isinstance(blocked, ToolCommandResult)
        _assert_terminal(ctrl, "failed")
        assert blocked.error_type == "contract"
        assert "did not provide a complete command-bound receipt" in blocked.message
        assert (
            blocked.diagnostics["resource_confirmation_contract"] == "missing_receipt"
        )

    @pytest.mark.parametrize(
        ("name", "description", "generation", "requires_confirmation", "policy"),
        [
            (
                "select_channels",
                "Review choice",
                1,
                False,
                {"can_auto_execute": False, "decision_boundary": "user_choice"},
            ),
            ("reset_preprocessing", "Clear data", 40, True, {"destructive": True}),
            (
                "start_training",
                "Start training",
                1,
                False,
                {
                    "command_name": "train",
                    "confirmation_required": True,
                    "requires_confirmation": True,
                    "decision_boundary": "semantic_apply",
                },
            ),
        ],
    )
    def test_confirmation_gate_honors_tool_and_backend_policy(
        self, ctrl, name, description, generation, requires_confirmation, policy
    ):
        availability = ToolAvailability(tool_name=name, enabled=True, **policy)
        context = ToolAvailabilityContext(
            availability, {"pipeline_stage": "empty"}, generation
        )
        reads = _set_context_reader(ctrl, context)
        ctrl.registry[name] = BaseTool(
            name, description, requires_confirmation=requires_confirmation
        )
        _publish_tool(ctrl, name, generation)
        ctrl._process_tool_call((name, {}), _response(name, {}))

        pending = _assert_confirmation_prompt(
            ctrl,
            tool_name=name,
            params={},
            description=description,
            destructive=availability.destructive,
        )
        assert pending.context is context
        assert reads == [name]
        _assert_no_execution(ctrl)

    def test_confirmed_execution_uses_fresh_context_for_same_publication(self, ctrl):
        """Approval re-reads context instead of reusing the pending snapshot."""
        prompt_context = _enabled_tool_context(
            "reset_preprocessing", generation=41, confirmation=True
        )
        current_context = _enabled_tool_context(
            "reset_preprocessing", generation=41, confirmation=True
        )
        reads = _set_context_reader(ctrl, prompt_context, refreshed=current_context)
        ctrl._tool_execution_coordinator.execute = MagicMock(
            return_value=_tool_outcome("Preprocessing reset.")
        )

        _publish_tool(ctrl, "reset_preprocessing", prompt_context.generation)
        ctrl._process_tool_call(("reset_preprocessing", {}), "json")
        pending = ctrl.pending_interactions.confirmation.decision
        assert isinstance(pending, ToolAttemptDecision)
        assert pending.context is prompt_context
        _answer_confirmation(ctrl)

        assert reads == ["reset_preprocessing", "reset_preprocessing"]
        execution_kwargs = ctrl._tool_execution_coordinator.execute.call_args.kwargs
        assert execution_kwargs["context"] is current_context
        assert execution_kwargs["context"] is not prompt_context
        assert execution_kwargs["expected_publication_generation"] == 41

    def test_confirmed_attempt_uses_fresh_context_and_backend_rechecks_state(
        self,
        ctrl,
    ):
        study = Study()
        service = get_application_service(study)
        _use_execution_study(ctrl, study)
        publication_generation = service.get_view_publication().generation
        attempt_context = _enabled_tool_context(
            "start_training",
            generation=publication_generation,
        )
        current_context = _enabled_tool_context(
            "start_training",
            generation=publication_generation,
        )
        reads = _set_context_reader(ctrl, attempt_context, refreshed=current_context)

        with patch(
            "XBrainLab.llm.agent.tool_execution_coordinator."
            "execute_application_tool_command",
            wraps=application_surface.execute_application_tool_command,
        ) as execute_surface:
            _publish_tool(ctrl, "start_training", publication_generation)
            ctrl._process_tool_call(("start_training", {}), "json")
            pending = ctrl.pending_interactions.confirmation.decision
            assert isinstance(pending, ToolAttemptDecision)
            assert pending.context is attempt_context

            # The attempt context claims this command is enabled. The empty real
            # Study must still win at the ApplicationService admission boundary.
            _answer_confirmation(ctrl)

        assert reads == ["start_training", "start_training"]
        execute_surface.assert_called_once()
        assert execute_surface.call_args.kwargs["availability"] is (
            current_context.availability
        )
        assert execute_surface.call_args.kwargs["state"] is current_context.state
        result = ctrl.observed.application_command_completed[-1]
        assert isinstance(result, ToolCommandResult)
        assert result.ok is False
        assert result.error_type == "precondition"
        assert (
            "Save a valid data splitting specification before training."
            in result.message
        )
        assert result.capability is not None
        assert result.capability["enabled"] is False
        assert not ctrl.observed.sig_generate

    def test_capability_block_uses_one_attempt_context(self, ctrl, blocked_attempt):
        state = {"pipeline_stage": "empty"}
        context = ToolAvailabilityContext(
            availability=ToolAvailability(
                tool_name="start_training",
                enabled=False,
                reasons=("Save a valid data splitting specification before training.",),
                command_name="train",
            ),
            state=state,
            generation=43,
        )
        reads = _set_context_reader(ctrl, context)

        _publish_tool(ctrl, "start_training", context.generation)
        ctrl._process_tool_call(("start_training", {}), "json")

        assert reads == ["start_training"]
        _assert_no_execution(ctrl)
        _assert_terminal(ctrl, "blocked")
        result = blocked_attempt.call_args.args[1]
        assert result.state is state
        assert result.diagnostics["publication_generation"] == 43

    def test_no_confirmation_executes_directly(self, ctrl):
        """Tool without requires_confirmation should execute normally."""
        ctrl.history = [
            {
                "role": "user",
                "content": "Apply a 4 to 38 Hz bandpass filter.",
            }
        ]
        context = _enabled_tool_context("apply_bandpass_filter", generation=44)
        reads = _set_context_reader(ctrl, context)
        ctrl._tool_execution_coordinator.execute = MagicMock(
            return_value=_tool_outcome("done")
        )
        _publish_tool(ctrl, "apply_bandpass_filter", context.generation)
        ctrl._process_tool_call(
            ("apply_bandpass_filter", {"low_freq": 4, "high_freq": 38}),
            '{"tool_name": "apply_bandpass_filter"}',
        )

        assert ctrl.pending_interactions.confirmation is None
        ctrl._tool_execution_coordinator.execute.assert_called_once_with(
            "apply_bandpass_filter",
            {"low_freq": 4, "high_freq": 38},
            context=context,
            expected_publication_generation=None,
        )
        assert reads == ["apply_bandpass_filter"]
        _assert_terminal(ctrl, "completed")


# --- ApplicationService capability gate in ToolExecutionCoordinator ---
class TestPipelineGate:
    def test_real_tool_context_reads_one_committed_publication_generation(
        self,
        ctrl,
    ):
        study = Study()
        service = get_application_service(study)
        empty = service.get_view_publication().state
        loaded = with_loaded_recording(empty)
        service.state_snapshot.build = MagicMock(return_value=loaded)
        service.get_state()
        published = service.get_view_publication()
        _use_execution_study(ctrl, study)

        ctrl._tool_attempt_coordinator._context_source = ApplicationToolContextSource(
            study
        )

        loaded_context = ctrl._tool_attempt_coordinator.context_for(
            "apply_bandpass_filter"
        )

        assert service.state_snapshot.build.call_count == 1
        assert published.generation == 2
        assert loaded_context.state["active_dataset"]["has_raw_data"] is True
        assert loaded_context.availability.enabled is True
        assert loaded_context.capabilities is not None
        assert loaded_context.generation == published.generation

    def test_blocked_tool_uses_one_publication_for_capability_and_state(self, ctrl):
        availability = ToolAvailability(
            tool_name="start_training",
            enabled=False,
            reasons=("Load raw data before training.",),
            command_name="train",
        )
        state = {
            "pipeline_stage": "empty",
            "active_dataset": {"has_raw_data": False},
        }
        expected_context = ToolAvailabilityContext(
            availability=availability,
            state=state,
            generation=17,
        )
        reads = _set_context_reader(ctrl, expected_context)

        block = ctrl._tool_attempt_coordinator.context_for("start_training")
        result = ctrl._tool_attempt_coordinator.blocked_result(
            "start_training",
            block,
        )

        assert reads == ["start_training"]
        assert block is expected_context
        assert result.state == state
        assert result.capability == availability.to_dict()
        assert result.diagnostics["publication_generation"] == 17

    def test_unavailable_capability_policy_fails_closed(self, ctrl):
        _set_context_reader(
            ctrl,
            CapabilityPolicyUnavailableError("policy missing"),
        )
        result = ctrl._tool_attempt_coordinator.context_for("apply_bandpass_filter")

        assert isinstance(result, ToolAvailabilityContext)
        assert isinstance(result.availability, ToolAvailability)
        assert result.availability.enabled is False
        assert result.availability.can_auto_execute is False
        assert "unavailable" in result.availability.reason_text.lower()

    def test_runtime_availability_uses_backend_even_when_prompt_and_stage_disagree(
        self, ctrl
    ):
        context = _enabled_tool_context("start_training", generation=34)
        assert context.state is not None and context.state["pipeline_stage"] == "empty"
        _publish_tool(ctrl, "query_state", generation=34)
        reads = _set_context_reader(ctrl, context)

        actual = ctrl._tool_attempt_coordinator.context_for("start_training")

        assert reads == ["start_training"]
        assert actual is context
        assert actual.availability.enabled is True

    @staticmethod
    def _rejected_execution(ctrl, command, params, *, loaded=False):
        _use_execution_study(ctrl, Study())
        if loaded:
            from tests.unit.backend.recording_fixtures import _generate_mne
            from XBrainLab.backend.dataset.recording import Raw

            ctrl.study.data_manager.loaded_data_list = [
                Raw("/test-data/filter.fif", _generate_mne(128, ["C3", "C4"], "eeg"))
            ]
            ctrl.study.data_manager.preprocessed_data_list = []
        context = ctrl._tool_attempt_coordinator.context_for(command)
        assert context.availability.enabled is True
        outcome = ctrl._tool_execution_coordinator.execute(
            command, params, context=context
        )
        assert not outcome.success
        assert outcome.result.ok is False
        return outcome.result

    def test_application_service_rejects_missing_preprocess_inputs(self, ctrl):
        result = self._rejected_execution(
            ctrl, "apply_bandpass_filter", {"low_freq": 4.0, "high_freq": 40.0}
        )
        assert result.command_name == "preprocess"
        assert result.message == "Load raw data before preprocessing."
        assert result.error_type == "precondition"
        assert result.capability is not None
        assert result.capability["command_name"] == "preprocess"

    def test_allowed_mapped_tool_missing_params_does_not_use_legacy_tool(self, ctrl):
        result = self._rejected_execution(
            ctrl, "apply_bandpass_filter", {}, loaded=True
        )
        assert result.command_name == "preprocess"
        assert result.error_type == "input"
        assert "Required inputs" in result.message

    def test_train_blocked_until_backend_ready(self, ctrl):
        result = self._rejected_execution(ctrl, "start_training", {})
        assert result.command_name == "train"
        assert result.error_type == "precondition"
        assert (
            "Save a valid data splitting specification before training"
            in result.message
        )

    def test_unregistered_tool_is_rejected_by_action_contract(
        self,
        ctrl,
    ):
        """An unregistered command never reaches the registry implementation."""

        _use_execution_study(ctrl, Study())
        ctrl.registry["unregistered_tool"] = BaseTool(
            "unregistered_tool", "Unregistered test tool."
        )

        outcome = ctrl._tool_execution_coordinator.execute(
            "unregistered_tool",
            {},
            context=ctrl._tool_attempt_coordinator.context_for("unregistered_tool"),
        )
        result = outcome.result

        assert not outcome.success
        assert result.ok is False
        assert result.command_name is None
        assert result.error_type == "contract"
        assert result.error_code is None
        assert result.recoverable is False
        assert "canonical action registry" in result.message
