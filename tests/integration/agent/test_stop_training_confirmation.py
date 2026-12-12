"""Real CPU training keeps a stop confirmation bound to its original run."""

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QSignalSpy

from tests.integration.agent.runtime_workflow_support import start_cpu_training
from tests.integration.assistant_runtime.test_lifecycle import (
    WATCHDOG_MS,
    _release_initial_load,
    _runtime_harness,
    _send_request,
)
from XBrainLab.backend.application import TrainCommand, get_application_service
from XBrainLab.backend.training.state import TrainingOutcomeState


@pytest.fixture
def training_session(qtbot, monkeypatch, tmp_path):
    with _runtime_harness(
        qtbot, monkeypatch, use_real_workflow_router=True, use_real_main_window=True
    ) as harness:
        _release_initial_load(qtbot, harness)
        service = get_application_service(harness.study)
        operations = [start_cpu_training(harness.study, tmp_path, epochs=10_000)]
        try:
            original = service.training_runtime.terminal_outcome().run
            assert original is not None
            harness.engine.generation_output = (
                '{"tool_name":"stop_training","parameters":{}}'
            )
            yield harness, service, operations, original
        finally:
            harness.engine.generation_release.set()
            for operation_id in operations:
                if not service.get_owned_operation(operation_id).phase.terminal:
                    service.cancel_owned_operation(operation_id)
            qtbot.waitUntil(
                lambda: all(
                    service.get_owned_operation(item).phase.terminal
                    for item in operations
                )
                and service.training.wait_until_restart_safe(timeout=0),
                timeout=WATCHDOG_MS,
            )


def _advance_training(qtbot, training_session, transition):
    """Move the live run across the chosen boundary while Stop is pending."""
    _, service, operations, original = training_session
    generation = service.get_view_publication().generation
    qtbot.waitUntil(
        lambda: service.get_view_publication().generation > generation,
        timeout=WATCHDOG_MS,
    )
    current = service.training_runtime.terminal_outcome()
    assert current.run == original
    assert current.state is TrainingOutcomeState.RUNNING
    if transition == "progress":
        return original

    assert service.cancel_owned_operation(operations[0])
    qtbot.waitUntil(
        lambda: service.get_owned_operation(operations[0]).phase.terminal
        and service.training.wait_until_restart_safe(timeout=0),
        timeout=WATCHDOG_MS,
    )
    assert (
        service.training_runtime.terminal_outcome().state
        is TrainingOutcomeState.CANCELLED
    )
    if transition == "terminal":
        return original

    command = TrainCommand(confirmed=True, interactive=True)
    replacement = service.begin_owned_operation(command)
    operations.append(replacement.operation_id)
    assert service.execute(command, operation_id=replacement.operation_id).ok
    new_run = service.training_runtime.terminal_outcome()
    assert new_run.run != original
    assert new_run.state is TrainingOutcomeState.RUNNING
    return new_run.run


def _observe_stop(harness):
    return (
        QSignalSpy(harness.runtime.turn_finished),
        QSignalSpy(harness.controller.application_command_completed),
        QSignalSpy(harness.runtime.dispatcher.input_requested),
    )


def _assert_stop_outcome(qtbot, training_session, transition, expected_run, signals):
    harness, service, operations, _ = training_session
    terminals, commands, submissions = signals
    qtbot.waitUntil(lambda: len(terminals) == 1, timeout=WATCHDOG_MS)
    assert terminals[0][0].outcome == (
        "completed" if transition == "progress" else "blocked"
    )
    assert len(submissions) == 1
    assert terminals[0][0].correlation == submissions[0][0].correlation
    qtbot.waitUntil(
        lambda: service.get_owned_operation(operations[0]).phase.terminal,
        timeout=WATCHDOG_MS,
    )
    current = service.training_runtime.terminal_outcome()
    assert current.run == expected_run
    assert current.state is (
        TrainingOutcomeState.RUNNING
        if transition == "replaced_run"
        else TrainingOutcomeState.CANCELLED
    )
    assert len(commands) == int(transition == "progress")
    if commands:
        assert commands[0][0].tool_name == "stop_training"
        assert commands[0][0].ok is True
    assert harness.engine.generation_calls == 1


@pytest.mark.parametrize("transition", ["progress", "terminal", "replaced_run"])
def test_stop_confirmation_follows_original_live_run(
    qtbot, training_session, transition
):
    harness, _, _, original = training_session
    signals = _observe_stop(harness)
    harness.engine.generation_release.set()
    _send_request(harness, "Stop the current training run")
    card = harness.panel.confirmation_card_widget
    qtbot.waitUntil(lambda: card.isVisibleTo(harness.panel), timeout=WATCHDOG_MS)
    confirmation = harness.controller.pending_interactions.confirmation
    assert confirmation is not None
    request = confirmation.request
    assert request.expected_training_run == original

    expected_run = _advance_training(qtbot, training_session, transition)
    assert harness.manager._confirmation_context_changed(request) is (
        transition != "progress"
    )
    qtbot.mouseClick(card.primary_button, Qt.MouseButton.LeftButton)
    _assert_stop_outcome(qtbot, training_session, transition, expected_run, signals)


@pytest.mark.parametrize("transition", ["progress", "terminal", "replaced_run"])
def test_stop_generation_follows_original_live_run(qtbot, training_session, transition):
    """Progress during model generation cannot invalidate Stop for the same run."""
    harness, _, _, original = training_session
    signals = _observe_stop(harness)
    terminals, _, _ = signals
    _send_request(harness, "Stop the current training run")
    qtbot.waitUntil(harness.engine.generation_started.is_set, timeout=WATCHDOG_MS)

    expected_run = _advance_training(qtbot, training_session, transition)
    harness.engine.generation_release.set()
    card = harness.panel.confirmation_card_widget
    qtbot.waitUntil(
        lambda: card.isVisibleTo(harness.panel) or bool(terminals),
        timeout=WATCHDOG_MS,
    )
    assert card.isVisibleTo(harness.panel) is (transition == "progress")
    if transition == "progress":
        confirmation = harness.controller.pending_interactions.confirmation
        assert confirmation is not None
        assert confirmation.request.expected_training_run == original
        qtbot.mouseClick(card.primary_button, Qt.MouseButton.LeftButton)
    _assert_stop_outcome(qtbot, training_session, transition, expected_run, signals)
