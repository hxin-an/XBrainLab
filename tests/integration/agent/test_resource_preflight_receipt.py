"""Training resource receipts stay bound across the Stable v2 tool boundary."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration.agent.runtime_workflow_support import OfflineWorker
from tests.qt_lifecycle import EmptyRagLifecycle, close_controller_and_wait
from tests.split_data import configured_trial_split
from XBrainLab.backend.application import (
    get_application_service,
)
from XBrainLab.backend.application import (
    training_service as training_service_module,
)
from XBrainLab.backend.application.resource_guard import ResourcePreflightResult
from XBrainLab.backend.application.resource_preflight import (
    RESOURCE_PREFLIGHT_SCHEMA_VERSION,
    ResourceConfirmationChallenge,
    ResourcePreflightView,
)
from XBrainLab.backend.application.training_runtime import StudyTrainingRuntime
from XBrainLab.backend.application.training_service import TrainingCommandService
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingRunIdentity,
    TrainingTerminalOutcome,
)
from XBrainLab.llm.agent.controller import LLMController
from XBrainLab.llm.agent.tool_attempt_coordinator import (
    ApplicationToolContextSource,
    ToolAttemptAction,
    ToolAttemptCoordinator,
    ToolAttemptDecision,
)
from XBrainLab.llm.agent.turn import (
    AssistantGenerationDispatchPhase,
    AssistantTurnCorrelation,
    AssistantTurnRequest,
)
from XBrainLab.llm.core.config import ActionConfirmation
from XBrainLab.llm.tools.application_surface import (
    execute_application_tool_command,
)
from XBrainLab.llm.tools.result_contract import ToolCommandResult


def _required_receipt(
    pending: ToolAttemptDecision,
) -> ResourceConfirmationChallenge:
    receipt = pending.resource_preflight_receipt
    assert receipt is not None
    return receipt


class _TrainingProbe(StudyTrainingRuntime):
    trainer_identity = "agent-receipt-training-probe"

    def __init__(self, study: Study) -> None:
        super().__init__(study)
        self.preflight_revision = 1
        self.start_count = 0
        self._terminal_outcome = TrainingTerminalOutcome(
            state=TrainingOutcomeState.NOT_STARTED,
        )

    def start_training(
        self,
        *,
        append: bool = True,
        interactive: bool = True,
    ) -> int:
        del append, interactive
        self.start_count += 1
        self._terminal_outcome = TrainingTerminalOutcome(
            state=TrainingOutcomeState.RUNNING,
            run=TrainingRunIdentity(
                trainer_id=self.trainer_identity,
                run_id=self.start_count,
            ),
        )
        return self.start_count

    def terminal_outcome(self) -> TrainingTerminalOutcome:
        return self._terminal_outcome


def _warning_study(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Study, _TrainingProbe]:
    study = Study()
    service = configured_trial_split(study, training_mode="individual")
    probe = _TrainingProbe(study)
    service.training_commands = TrainingCommandService(
        training=probe,
        training_runtime=probe,
        dataset_generation=lambda: service.dataset_generation,
        get_state=service.get_state,
    )

    def warning_preflight(
        _datasets: Any,
        _training_option: Any,
        _model_holder: Any,
    ) -> ResourcePreflightResult:
        return ResourcePreflightResult(
            issues=(),
            warnings=("Training may use most available memory.",),
            diagnostics={
                "preflight_revision": probe.preflight_revision,
                "estimated_gpu_batch_working_set_bytes": 4_096,
                "available_vram_bytes": 8_192,
            },
        )

    monkeypatch.setattr(
        training_service_module,
        "check_training_resource_preflight",
        warning_preflight,
    )
    return study, probe


@pytest.mark.parametrize("changed", [True, False])
def test_never_replays_real_training_preflight_once(monkeypatch, qtbot, changed):
    study, probe = _warning_study(monkeypatch)
    controller = LLMController(
        study, worker_factory=OfflineWorker, rag_lifecycle=EmptyRagLifecycle()
    )
    cards, results = [], []
    controller.confirmation_requested.connect(cards.append)

    def on_result(result):
        results.append(result)
        if changed and len(results) == 1:
            probe.preflight_revision += 1

    controller.application_command_completed.connect(on_result)
    try:
        controller.handle_user_turn(
            AssistantTurnRequest(
                correlation=AssistantTurnCorrelation(generation=1, turn_id=1),
                text="Start training.",
                action_confirmation=ActionConfirmation.NEVER,
            )
        )
        turn = controller._turn_orchestrator
        qtbot.waitUntil(
            lambda: turn.dispatch_phase is AssistantGenerationDispatchPhase.STARTED
        )
        controller.current_response = '{"tool_name":"start_training","parameters":{}}'
        generation_id = turn.active_generation_id
        assert generation_id is not None
        controller._on_generation_finished(generation_id, [])
        assert not cards
        assert len(results) == 2
        assert results[0].error_type == "confirmation_required"
        assert not controller.is_processing
        if changed:
            assert results[1].error_type == "confirmation_required"
            assert probe.start_count == 0
        else:
            assert results[1].ok
            preflight = results[1].diagnostics["resource_preflight"]
            assert preflight["confirmation_receipt_reused"] is True
            assert probe.start_count == 1
    finally:
        close_controller_and_wait(controller, qtbot)


def _training_receipt_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Study, ToolAttemptDecision, _TrainingProbe]:
    study, probe = _warning_study(monkeypatch)
    service = get_application_service(study)
    context_source = ApplicationToolContextSource(study)
    context = context_source.get_context("start_training")
    assert context is not None
    assert context.availability.enabled
    first = execute_application_tool_command(
        study,
        "start_training",
        {"confirmed": True},
        availability=context.availability,
        state=context.state,
    )
    assert isinstance(first, ToolCommandResult)
    assert first.error_type == "confirmation_required", first
    state_after_preflight = service.get_state()
    assert state_after_preflight.dataset.split_spec_saved is True
    assert state_after_preflight.dataset.split_materialized is False
    assert study.datasets == []
    preflight = ResourcePreflightView.from_diagnostics(first.diagnostics)
    assert preflight is not None
    assert preflight.schema_version == RESOURCE_PREFLIGHT_SCHEMA_VERSION
    assert preflight.challenge is not None
    assert preflight.challenge.command_name == "start_training"
    assert preflight.challenge.candidate_id is None
    assert preflight.challenge.configuration_fingerprint
    assert preflight.challenge.preflight_fingerprint
    initial = ToolAttemptDecision(
        action=ToolAttemptAction.EXECUTE,
        command_name="start_training",
        params={},
        context=context,
    )
    pending = ToolAttemptCoordinator.resource_confirmation(initial, first)
    assert pending is not None
    assert pending.action is ToolAttemptAction.CONFIRMATION_REQUIRED
    return study, pending, probe


def _execute_training_replay(
    study: Study,
    pending: ToolAttemptDecision,
) -> ToolCommandResult:
    context = pending.context
    assert context is not None
    params = ToolAttemptCoordinator.approved_params(pending)
    result = execute_application_tool_command(
        study,
        "start_training",
        params,
        availability=context.availability,
        state=context.state,
    )
    assert isinstance(result, ToolCommandResult)
    return result


def test_agent_start_training_replays_matching_preflight_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    study, pending, probe = _training_receipt_runtime(monkeypatch)

    result = _execute_training_replay(study, pending)

    assert result.ok
    assert (
        result.diagnostics["resource_preflight"]["confirmation_receipt_reused"] is True
    )
    assert result.diagnostics["training_trainer_identity"] == probe.trainer_identity
    assert probe.start_count == 1

    replayed = _execute_training_replay(study, pending)

    assert replayed.error_type == "confirmation_required"
    assert probe.start_count == 1


@pytest.mark.parametrize("change", ["configuration", "preflight"])
def test_agent_start_training_rejects_stale_receipt_before_execution(
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    study, pending, probe = _training_receipt_runtime(monkeypatch)
    old_receipt = _required_receipt(pending)
    if change == "configuration":
        option = study.training_option
        assert option is not None
        option.epoch = 20
        study.training_manager.apply_configuration(training_option=option)
    else:
        probe.preflight_revision += 1

    result = _execute_training_replay(study, pending)

    assert result.error_type == "confirmation_required"
    assert probe.start_count == 0
    refreshed = ToolAttemptCoordinator.resource_confirmation(pending, result)
    assert refreshed is not None
    assert refreshed.action is ToolAttemptAction.CONFIRMATION_REQUIRED
    new_receipt = _required_receipt(refreshed)
    assert new_receipt.challenge_id != old_receipt.challenge_id
    assert new_receipt.scope_fingerprint != old_receipt.scope_fingerprint
    if change == "configuration":
        assert (
            new_receipt.configuration_fingerprint
            != old_receipt.configuration_fingerprint
        )
        assert new_receipt.preflight_fingerprint == old_receipt.preflight_fingerprint
    else:
        assert (
            new_receipt.configuration_fingerprint
            == old_receipt.configuration_fingerprint
        )
        assert new_receipt.preflight_fingerprint != old_receipt.preflight_fingerprint


def test_agent_training_confirmation_never_bypasses_blocking_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    study, pending, probe = _training_receipt_runtime(monkeypatch)
    monkeypatch.setattr(
        training_service_module,
        "check_training_resource_preflight",
        lambda *_args: ResourcePreflightResult(
            issues=("Training exceeds available GPU memory.",),
            warnings=(),
            diagnostics={"risk_level": "blocking"},
        ),
    )

    result = _execute_training_replay(study, pending)

    assert result.error_type == "precondition"
    assert "exceeds available GPU memory" in result.message
    assert probe.start_count == 0
