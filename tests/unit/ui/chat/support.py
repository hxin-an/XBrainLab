"""Helpers for driving Assistant turns through the real UI state machine."""

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QMainWindow, QPushButton

from XBrainLab.llm.agent.confirmation import AgentConfirmationRequest
from XBrainLab.llm.agent.turn import AssistantTurnCorrelation
from XBrainLab.ui.chat.turn_state import AssistantUiTurnStateMachine


def admit_turn(
    state: AssistantUiTurnStateMachine, *, turn_id: int = 1
) -> AssistantTurnCorrelation:
    submission = state.begin_submission()
    correlation = AssistantTurnCorrelation(
        generation=submission.generation, turn_id=turn_id
    )
    assert state.complete_admission(submission, correlation) is True
    return correlation


class AssistantWindow(QMainWindow):
    """Use the same checkable control as the main window without starting other panels."""

    def __init__(self):
        super().__init__()
        self.ai_btn = QPushButton("AI Assistant", self)
        self.ai_btn.setCheckable(True)


class ControllerSignals(QObject):
    """Qt signals shared by retirement tests and threaded controller doubles."""

    response_presentation_ready = pyqtSignal(object)
    processing_finished = pyqtSignal()
    turn_finished = pyqtSignal(object)
    status_update = pyqtSignal(str)
    error_occurred = pyqtSignal(str)
    panel_navigation_requested = pyqtSignal(object)
    confirmation_requested = pyqtSignal(object)
    workflow_ui_handoff_requested = pyqtSignal(object)
    application_command_completed = pyqtSignal(object)
    application_command_started = pyqtSignal()
    runtime_state_changed = pyqtSignal(object)
    activity_changed = pyqtSignal(object)

    def close(self):
        return None


def saliency_request(label, description, params, *, generation=7):
    return AgentConfirmationRequest.for_action(
        command_name="compute_saliency",
        params=params,
        action_label=label,
        description=description,
        destructive=False,
        publication_generation=generation,
    )
