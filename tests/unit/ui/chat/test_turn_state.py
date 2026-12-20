"""Adversarial contract tests for the assistant UI turn state machine."""

from __future__ import annotations

import pytest

from tests.unit.ui.chat.support import admit_turn
from XBrainLab.llm.agent.assistant_activity import (
    AssistantTurnActivity,
    AssistantTurnActivityPhase,
)
from XBrainLab.llm.agent.turn import AssistantTurnCorrelation, AssistantTurnTerminal
from XBrainLab.ui.chat.turn_state import (
    AssistantUiTurnPhase,
    AssistantUiTurnStateMachine,
)


def _correlation(generation: int, turn_id: int) -> AssistantTurnCorrelation:
    return AssistantTurnCorrelation(generation=generation, turn_id=turn_id)


def _activity(correlation, phase=AssistantTurnActivityPhase.THINKING):
    return AssistantTurnActivity(
        phase, turn_id=correlation.turn_id, generation=correlation.generation
    )


def test_rejected_provisional_submission_preserves_exact_stopping_lease() -> None:
    state = AssistantUiTurnStateMachine()
    stopped = admit_turn(state, turn_id=17)
    assert state.latch_stop(stopped)

    provisional = state.begin_submission()
    assert state.phase is AssistantUiTurnPhase.STOPPING
    assert not state.record_activity(
        _activity(_correlation(provisional.generation, 18))
    )
    assert state.reject_admission(provisional)

    assert state.phase is AssistantUiTurnPhase.STOPPING
    assert state.lease == stopped


def test_only_successful_admission_may_supersede_a_stopping_generation() -> None:
    state = AssistantUiTurnStateMachine()
    stopped = admit_turn(state, turn_id=20)
    assert state.latch_stop(stopped)

    admitted = admit_turn(state, turn_id=21)

    assert state.phase is AssistantUiTurnPhase.ACTIVE
    assert state.lease == admitted
    assert not state.record_activity(
        _activity(stopped, AssistantTurnActivityPhase.RUNNING_COMMAND)
    )


def test_missing_correlation_is_never_a_wildcard_and_double_stop_is_idempotent() -> (
    None
):
    state = AssistantUiTurnStateMachine()
    active = admit_turn(state, turn_id=30)

    assert not state.record_activity(
        AssistantTurnActivity(AssistantTurnActivityPhase.THINKING)
    )
    assert state.latch_stop(active)
    assert not state.latch_stop(active)
    assert state.phase is AssistantUiTurnPhase.STOPPING
    assert state.lease == active


def test_stopping_accepts_only_the_correlated_terminal_cancellation_response() -> None:
    state = AssistantUiTurnStateMachine()
    active = admit_turn(state, turn_id=31)

    assert state.accepts_response(active)
    assert state.latch_stop(active)
    assert not state.accepts_response(active)
    assert state.accepts_response(active, terminal_cancellation=True)
    assert not state.accepts_response(
        _correlation(active.generation, active.turn_id + 1),
        terminal_cancellation=True,
    )


def test_reused_runtime_turn_id_is_scoped_by_ui_generation_not_poisoned_globally() -> (
    None
):
    state = AssistantUiTurnStateMachine()
    first = admit_turn(state, turn_id=44)
    assert state.accept_terminal(
        AssistantTurnTerminal(correlation=first, outcome="completed")
    )

    reused = admit_turn(state, turn_id=44)

    current = _activity(reused)
    assert state.record_activity(current)
    assert not state.record_activity(_activity(first))
    assert state.last_activity is current


def test_shutdown_requires_a_typed_terminal_before_the_state_becomes_idle() -> None:
    state = AssistantUiTurnStateMachine()
    active = admit_turn(state, turn_id=55)
    assert state.latch_stop(active)

    terminal = state.shutdown_terminal()

    assert terminal is not None
    assert terminal == AssistantTurnTerminal(
        correlation=active,
        outcome="shutdown_cancelled",
    )
    assert state.phase is AssistantUiTurnPhase.STOPPING
    assert state.accept_terminal(terminal)
    assert state.phase is AssistantUiTurnPhase.IDLE


@pytest.mark.parametrize("outcome", ["completion", "rejection"])
def test_superseded_admission_cannot_clear_the_newer_reservation(outcome):
    state = AssistantUiTurnStateMachine()
    older = state.begin_submission()
    newer = state.begin_submission()

    if outcome == "completion":
        assert (
            state.complete_admission(older, _correlation(older.generation, 61)) is False
        )
    else:
        assert not state.reject_admission(older)
    assert state.submission == newer
    assert state.complete_admission(newer, _correlation(newer.generation, 62)) is True


def test_turn_presentation_state_survives_terminal_acceptance_until_rendering_finishes() -> (
    None
):
    state = AssistantUiTurnStateMachine()
    correlation = admit_turn(state, turn_id=63)
    activity = _activity(correlation)
    assert state.record_activity(activity)
    state.set_prune_notice_pending(True)

    assert state.accept_terminal(AssistantTurnTerminal(correlation=correlation))
    assert state.last_activity is activity
    assert state.pending_prune_notice is True

    state.clear_prune_notice()
    state.clear_activity()
    assert state.last_activity is None
    assert state.pending_prune_notice is False
