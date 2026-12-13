"""Lifecycle tests for one verified target assistant tool execution."""

from collections.abc import Callable
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from tests.unit.backend.application.application_test_support import (
    _SlowCancellationPlan,
)
from XBrainLab.backend.application import StopTrainingCommand, get_application_service
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import TrainingOutcomeState
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.llm.agent.metrics import AgentMetricsTracker
from XBrainLab.llm.agent.tool_execution_coordinator import ToolExecutionCoordinator
from XBrainLab.llm.agent.tool_feedback import format_tool_output
from XBrainLab.llm.tools import tool_catalog
from XBrainLab.llm.tools.application_surface import (
    APPLICATION_COMMAND_TOOLS,
    TOOL_TO_COMMAND,
    ToolAvailability,
    ToolAvailabilityContext,
)
from XBrainLab.llm.tools.base import BaseTool
from XBrainLab.llm.tools.result_contract import ToolCommandResult


class _StudyProxy:
    def __init__(self) -> None:
        self.study = Study()


class _HeadlessContext:
    def __init__(self) -> None:
        self.application_service = object()


def _enabled_context(tool_name: str) -> ToolAvailabilityContext:
    return ToolAvailabilityContext(
        availability=ToolAvailability(
            tool_name=tool_name,
            enabled=True,
            command_name=(
                TOOL_TO_COMMAND[tool_name].value
                if tool_name in TOOL_TO_COMMAND
                else None
            ),
        ),
        state={"pipeline_stage": "empty"},
        generation=7,
    )


def test_unknown_tool_name_is_redacted_from_status_metrics_and_payload() -> None:
    private_tool_name = "/srv/private/patient-Jane/session.edf"
    registry = {}
    metrics = AgentMetricsTracker()
    current_turn = metrics.start_turn()
    statuses: list[str] = []
    coordinator = ToolExecutionCoordinator(
        object(),
        registry,
        metrics,
        emit_status=statuses.append,
        emit_application_command_started=lambda: None,
        emit_application_command_completed=lambda _result: None,
    )

    outcome = coordinator.execute(
        private_tool_name,
        {},
        context=_enabled_context("switch_panel"),
    )

    assert outcome.success is False
    assert isinstance(outcome.result, ToolCommandResult)
    public_outputs = (
        statuses[0],
        format_tool_output(outcome.result.tool_name, outcome.success, outcome.result),
        repr(current_turn),
    )
    for public_output in public_outputs:
        assert private_tool_name not in public_output
        assert "patient-Jane" not in public_output
    assert "[REDACTED_PATH]" in public_outputs[0]


@pytest.mark.parametrize(
    "study_factory",
    [lambda: MagicMock(spec=Study), _StudyProxy, _HeadlessContext],
    ids=["fake", "proxy", "headless"],
)
def test_all_mapped_target_names_fail_closed_without_runtime(
    study_factory: Callable[[], object],
) -> None:
    for tool_name in APPLICATION_COMMAND_TOOLS:
        command_name = TOOL_TO_COMMAND[tool_name]
        starts: list[bool] = []
        completions: list[ToolCommandResult] = []
        coordinator = ToolExecutionCoordinator(
            study_factory(),
            tool_catalog(),
            AgentMetricsTracker(),
            emit_status=lambda _message: None,
            emit_application_command_started=lambda starts=starts: starts.append(True),
            emit_application_command_completed=completions.append,
        )

        outcome = coordinator.execute(
            tool_name,
            {},
            context=_enabled_context(tool_name),
        )

        assert outcome.success is False, tool_name
        assert isinstance(outcome.result, ToolCommandResult), tool_name
        assert outcome.result.command_name == command_name.value, tool_name
        assert outcome.result.error_code == "application_tool_runtime_required", (
            tool_name
        )
        assert starts == [True]
        assert completions == [outcome.result]


@pytest.mark.parametrize(
    "tool_name",
    ("compatibility__state_probe", "unclassified_mutation"),
)
def test_unclassified_tool_cannot_fall_through_to_direct_execution(
    tool_name: str,
) -> None:
    assert tool_name not in TOOL_TO_COMMAND
    registry = {tool_name: BaseTool(tool_name, "Unregistered test tool.")}
    starts: list[bool] = []
    completions: list[ToolCommandResult] = []
    coordinator = ToolExecutionCoordinator(
        object(),
        registry,
        AgentMetricsTracker(),
        emit_status=lambda _message: None,
        emit_application_command_started=lambda: starts.append(True),
        emit_application_command_completed=completions.append,
    )

    outcome = coordinator.execute(
        tool_name,
        {},
        context=_enabled_context(tool_name),
    )

    assert outcome.success is False
    assert isinstance(outcome.result, ToolCommandResult)
    assert outcome.result.error_type == "contract"
    assert outcome.result.recoverable is False
    assert "not classified" in outcome.result.message
    assert starts == []
    assert completions == []


def test_execution_exception_completes_one_command_and_recovers_current_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    study = Study()
    service = get_application_service(study)
    publication = service.get_view_publication()
    events: list[object] = []
    metrics = AgentMetricsTracker()
    turn = metrics.start_turn()
    coordinator = ToolExecutionCoordinator(
        study,
        tool_catalog(),
        metrics,
        emit_status=lambda _message: None,
        emit_application_command_started=lambda: events.append("started"),
        emit_application_command_completed=events.append,
    )

    def fail_execution(*_args, **_kwargs):
        raise RuntimeError("Injected command transport failure")

    monkeypatch.setattr(
        "XBrainLab.llm.agent.tool_execution_coordinator."
        "execute_application_tool_command",
        fail_execution,
    )
    outcome = coordinator.execute(
        "reset_preprocessing",
        {"confirmed": True},
        context=_enabled_context("reset_preprocessing"),
        expected_publication_generation=publication.generation,
    )

    assert not outcome.success
    assert isinstance(outcome.result, ToolCommandResult)
    assert events == ["started", outcome.result]
    assert outcome.result.state == publication.state.to_dict()
    assert outcome.result.diagnostics["refresh_required"] is False
    assert turn.tool_count == 1
    assert turn.tool_success_count == 0


def test_stop_execution_carries_reviewed_run_and_rejects_replacement():
    study = Study()
    service = get_application_service(study)
    old = Trainer([])
    old.run(interact=False)
    reviewed = old.get_terminal_outcome().run
    plan = _SlowCancellationPlan()
    current = Trainer([plan])
    study.training_manager.trainer = current
    current.run(interact=True)
    assert plan.started.wait(timeout=2)
    context = replace(
        _enabled_context("stop_training"),
        state={
            "state_reliable": True,
            "training_liveness_reliable": True,
            "training": {
                "is_running": True,
                "terminal_outcome": {"state": "running", "run": reviewed.to_dict()},
            },
        },
    )
    completed = []
    coordinator = ToolExecutionCoordinator(
        study,
        tool_catalog(),
        AgentMetricsTracker(),
        emit_status=lambda _message: None,
        emit_application_command_started=lambda: None,
        emit_application_command_completed=completed.append,
    )
    try:
        outcome = coordinator.execute(
            "stop_training",
            {},
            context=context,
            expected_publication_generation=context.generation,
        )
        assert not outcome.success
        assert outcome.result.error_type == "precondition"
        assert outcome.result.diagnostics["stale_confirmation"] is True
        assert outcome.result.diagnostics["expected_training_run"] == reviewed.to_dict()
        assert completed == [outcome.result]
        assert current.get_terminal_outcome().state is TrainingOutcomeState.RUNNING
        assert not current.interrupt
    finally:
        current.stop()
        plan.release.set()
        assert current.wait_for_completion(timeout=3)
        service.close()


def test_bound_stop_result_never_attributes_replacement_outcome_to_reviewed_run(
    monkeypatch,
):
    study = Study()
    service = get_application_service(study)
    first, second = _SlowCancellationPlan(), _SlowCancellationPlan()
    old, replacement = Trainer([first]), Trainer([second])
    release_old, release_new = first.release, second.release
    study.training_manager.trainer = old
    old.run(interact=True)
    reviewed = old.get_terminal_outcome().run
    read_outcome = service.training_runtime.terminal_outcome

    def replace_before_result_observation():
        assert old.interrupt
        release_old.set()
        assert old.wait_for_completion(timeout=2)
        with study.training_manager._training_pipeline_lock:
            study.training_manager.trainer = replacement
            replacement.run(interact=True)
        return read_outcome()

    monkeypatch.setattr(
        service.training_runtime, "terminal_outcome", replace_before_result_observation
    )
    try:
        result = service.execute(StopTrainingCommand(expected_run=reviewed))
        assert result.ok
        assert result.diagnostics["training_run"] == reviewed.to_dict()
        assert result.diagnostics["terminal_outcome"] == "unknown"
        assert replacement.get_terminal_outcome().state is TrainingOutcomeState.RUNNING
        assert not replacement.interrupt
    finally:
        monkeypatch.setattr(service.training_runtime, "terminal_outcome", read_outcome)
        old.stop()
        replacement.stop()
        release_old.set()
        release_new.set()
        assert old.wait_for_completion(timeout=3)
        assert replacement.wait_for_completion(timeout=3)
        service.close()


def test_unbound_publication_blocks_before_starting_command():
    events = []
    coordinator = ToolExecutionCoordinator(
        Study(),
        tool_catalog(),
        AgentMetricsTracker(),
        emit_status=events.append,
        emit_application_command_started=lambda: events.append("started"),
        emit_application_command_completed=events.append,
    )
    context = replace(_enabled_context("reset_preprocessing"), generation=None)
    outcome = coordinator.execute(
        "reset_preprocessing", {"confirmed": True}, context=context
    )
    assert not outcome.success
    assert isinstance(outcome.result, ToolCommandResult)
    assert outcome.result.error_type == "runtime"
    assert "generation is unavailable" in outcome.result.message
    assert len(events) == 1
    assert "I could not complete" in events[0]
