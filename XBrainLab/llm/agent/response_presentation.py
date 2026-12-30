"""Typed, user-facing assistant responses and panel navigation requests."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from XBrainLab.backend.application.commands import CommandName
from XBrainLab.backend.utils.public_diagnostics import (
    DiagnosticTextLayout,
    public_diagnostic_text,
)
from XBrainLab.chat_contract import (
    LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE,
    MAX_CHAT_MESSAGE_CONTENT_LENGTH,
    WORKSTATION_INPUT_TOO_LONG_MESSAGE,
    WORKSTATION_UNAVAILABLE_MESSAGE,
    bounded_chat_string,
)
from XBrainLab.llm.tools.result_contract import ToolCommandResult, UiRequest
from XBrainLab.product_language import tool_action_label

from .interaction import AgentInteractionOutcome, AgentInteractionStatus
from .turn import AssistantTurnCorrelation

_BLOCKED_TOOL_ERROR_TYPES = frozenset(
    {
        "confirmation_required",
        "input",
        "precondition",
        "stale_confirmation",
        "stale_publication",
        "tool_not_published",
    }
)


class AssistantResponseKind(str, Enum):
    """User-visible meaning of one assistant response."""

    MESSAGE = "message"
    TOOL_RESULT = "tool_result"
    CLARIFICATION = "clarification"
    BLOCKED = "blocked"
    ERROR = "error"
    CANCELLED = "cancelled"


class AssistantPanelTarget(str, Enum):
    """Existing main-window surfaces an assistant response may open."""

    DATASET = "dataset"
    PREPROCESS = "preprocess"
    TRAINING = "training"
    EVALUATION = "evaluation"
    VISUALIZATION = "visualization"


def tool_result_response_kind(
    success: bool,
    result: ToolCommandResult | UiRequest,
) -> AssistantResponseKind:
    """Distinguish a completed command from a still-pending UI request."""
    if not success:
        if (
            isinstance(result, ToolCommandResult)
            and result.error_type in _BLOCKED_TOOL_ERROR_TYPES
        ):
            return AssistantResponseKind.BLOCKED
        return AssistantResponseKind.ERROR
    if isinstance(result, ToolCommandResult):
        return AssistantResponseKind.TOOL_RESULT
    return AssistantResponseKind.MESSAGE


def terminal_outcome_for_result(
    success: bool,
    result: ToolCommandResult | UiRequest,
) -> str:
    """Map one trusted tool result to the diagnostic terminal contract."""
    if success:
        return "completed"
    if tool_result_response_kind(False, result) is AssistantResponseKind.BLOCKED:
        return "blocked"
    return "failed"


def terminal_outcome_for_interaction(outcome: AgentInteractionOutcome) -> str:
    """Project typed UI outcomes onto the diagnostic terminal vocabulary."""
    if outcome.status in {
        AgentInteractionStatus.CONFIRMED,
        AgentInteractionStatus.COMPLETED_IN_UI,
    }:
        return "completed"
    return outcome.status.value


_PANEL_VIEW_MODES: dict[str, frozenset[str]] = {
    AssistantPanelTarget.VISUALIZATION: frozenset(
        {
            "saliency_map",
            "spectrogram",
            "topographic_map",
            "3d_plot",
        }
    ),
}


def panel_supports_view(panel_name: object, view_mode: object) -> bool:
    """Use the same panel/view pairs at proposal and GUI dispatch time."""
    if not isinstance(panel_name, str) or not isinstance(view_mode, str):
        return False
    return view_mode.strip().lower() in _PANEL_VIEW_MODES.get(
        panel_name.strip().lower(), frozenset()
    )


@dataclass(frozen=True, slots=True)
class AssistantPanelNavigationRequest:
    """One validated request to open an existing product panel or sub-view."""

    target: AssistantPanelTarget
    view_mode: str | None = None
    correlation: AssistantTurnCorrelation | None = None
    auto_accept_resource_warning: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.target, AssistantPanelTarget):
            raise TypeError("Assistant panel target must be typed.")
        if self.correlation is not None and not isinstance(
            self.correlation,
            AssistantTurnCorrelation,
        ):
            raise TypeError("Assistant panel correlation must be typed.")
        if self.view_mode is None:
            return
        if not isinstance(self.view_mode, str):
            raise TypeError("Assistant panel view mode must be a string.")
        normalized = self.view_mode.strip().lower()
        if not panel_supports_view(self.target, normalized):
            raise ValueError(
                f"View mode {normalized or '(empty)'} is not available for "
                f"{self.target.value}."
            )
        object.__setattr__(self, "view_mode", normalized)


def _command_identifier(command_identity: str | CommandName) -> str:
    if isinstance(command_identity, CommandName):
        return command_identity.value
    if type(command_identity) is not str:
        return ""
    return command_identity.strip().lower()


def user_facing_generation_error(raw_error: object) -> str:
    """Return actionable generation failure copy without exposing internals."""
    if type(raw_error) is str and raw_error in (
        WORKSTATION_UNAVAILABLE_MESSAGE,
        WORKSTATION_INPUT_TOO_LONG_MESSAGE,
    ):
        return raw_error
    if type(raw_error) is str and raw_error == LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE:
        return (
            "The current request is too long for the local model input limit. "
            "Shorten the request and try again. If it still does not fit, "
            "choose New chat to discard the pending request, then restate "
            "the action and its values."
        )
    normalized = " ".join(str(raw_error or "").split()).lower()
    if any(marker in normalized for marker in ("out of memory", "cuda oom")):
        return (
            "The local assistant ran out of GPU memory. Close other GPU "
            "applications or choose a smaller model, then retry."
        )
    if any(
        marker in normalized
        for marker in (
            "model load",
            "failed to load",
            "runtime unavailable",
            "cuda unavailable",
            "cuda initialization",
        )
    ):
        return (
            "The local assistant could not start or continue. Open assistant "
            "settings to check the selected model and runtime, then retry."
        )
    return (
        "The assistant could not complete the request. Try again. Technical "
        "details were written to the application log."
    )


def interaction_outcome_message(outcome: AgentInteractionOutcome) -> str:
    """Translate one typed interaction result into stable product copy."""
    if not isinstance(outcome, AgentInteractionOutcome):
        raise TypeError("Interaction outcome copy requires a typed outcome.")
    command_identifier = _command_identifier(outcome.command_name)
    label = tool_action_label(command_identifier)
    if outcome.status is AgentInteractionStatus.CONFIRMED:
        return f"Approved: {label}. XBrainLab is starting the action."
    if outcome.status is AgentInteractionStatus.CANCELLED:
        cancelled_copy = {
            "clear_training_history": (
                "Training history removal cancelled. Your current history is unchanged."
            ),
            "reset_preprocessing": (
                "Preprocessing reset cancelled. Your current workflow is unchanged."
            ),
        }
        return cancelled_copy.get(
            command_identifier,
            f"{label} was cancelled. Your current workflow is unchanged.",
        )
    detail = public_diagnostic_text(
        outcome.message or "",
        layout=DiagnosticTextLayout.SINGLE_LINE,
    )
    if outcome.status is AgentInteractionStatus.COMPLETED_IN_UI:
        if command_identifier == "select_model" and detail:
            return detail
        return f"{label} was completed in XBrainLab."
    if outcome.status is AgentInteractionStatus.BLOCKED:
        return detail or (
            f"{label} is blocked by the current workflow state. "
            "Complete the required earlier step first."
        )
    if outcome.status is AgentInteractionStatus.UNAVAILABLE:
        return detail or f"{label} is not available from the assistant yet."
    if detail:
        return f"{label} could not be opened. {detail}"
    return f"{label} could not be opened. No action was run."


def interaction_outcome_kind(
    outcome: AgentInteractionOutcome,
) -> AssistantResponseKind:
    """Return the transcript meaning for one typed interaction result."""
    if not isinstance(outcome, AgentInteractionOutcome):
        raise TypeError("Interaction outcome kind requires a typed outcome.")
    if outcome.status is AgentInteractionStatus.FAILED:
        return AssistantResponseKind.ERROR
    if outcome.status is AgentInteractionStatus.CANCELLED:
        return AssistantResponseKind.CANCELLED
    if outcome.status is AgentInteractionStatus.COMPLETED_IN_UI:
        return AssistantResponseKind.TOOL_RESULT
    if outcome.status in {
        AgentInteractionStatus.BLOCKED,
        AgentInteractionStatus.UNAVAILABLE,
    }:
        return AssistantResponseKind.BLOCKED
    return AssistantResponseKind.MESSAGE


@dataclass(frozen=True, slots=True)
class AssistantResponsePresentation:
    """Typed response copy rendered in the product transcript."""

    text: str
    correlation: AssistantTurnCorrelation
    kind: AssistantResponseKind = AssistantResponseKind.MESSAGE

    def __post_init__(self) -> None:
        if not isinstance(self.correlation, AssistantTurnCorrelation):
            raise TypeError("Assistant responses require typed turn correlation.")
        if not isinstance(self.kind, AssistantResponseKind):
            raise TypeError("Assistant response kind must be typed.")
        object.__setattr__(
            self,
            "text",
            bounded_chat_string(
                public_diagnostic_text(self.text),
                field_name="Assistant response text",
                maximum_length=MAX_CHAT_MESSAGE_CONTENT_LENGTH,
            ),
        )
        if not self.text.strip():
            raise ValueError("Assistant response text cannot be empty.")
