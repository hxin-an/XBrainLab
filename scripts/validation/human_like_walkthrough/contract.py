"""Stable assistant artifact contract and deterministic replay inputs."""

from __future__ import annotations

from typing import Any

from XBrainLab.product_language import ASSISTANT_CANCELLED_MESSAGE

ASSISTANT_EVIDENCE_CONTRACT_VERSION = 18
ASSISTANT_STANDARD_DOCK_WIDTH = 420
MIN_CHAT_COMPOSER_CLEARANCE_PX = 4
ASSISTANT_NARROW_DOCK_WIDTH = 320

ASSISTANT_NORMAL_REQUEST = "Hello."
ASSISTANT_PROCESSING_REQUEST = "Check the workflow."
ASSISTANT_CLARIFICATION_REQUEST = "Help me with my EEG data."
ASSISTANT_BLOCKED_REQUEST = "Import another dataset now."
ASSISTANT_SUCCESS_REQUEST = "What is ready now?"
ASSISTANT_ERROR_REQUEST = "Show a runtime error."
ASSISTANT_RECOVERY_REQUEST = "Preview the selected data again."
ASSISTANT_CANCEL_CONFIRMATION_REQUEST = "Cancel the proposed preprocessing reset."
ASSISTANT_CONFIRM_CONFIRMATION_REQUEST = "Confirm the proposed preprocessing reset."
ASSISTANT_EXISTING_UI_REQUEST = "Continue evaluation in the existing app view."
ASSISTANT_STOPPED_MESSAGE = ASSISTANT_CANCELLED_MESSAGE
ASSISTANT_WORKFLOW_CLARIFICATION_MESSAGE = (
    "Tell me which step you want to do next: import data, preview labels and "
    "metadata, preprocess, create EEG epochs, build a dataset, train, evaluate, or "
    "inspect saliency."
)
ASSISTANT_CONFIRMED_TERMINAL_MESSAGE = "Preprocessing reset to loaded raw data."
ASSISTANT_RAW_TRACEBACK = (
    "Traceback (most recent call last): File /tmp/walkthrough_agent.py, line 7, "
    "in run RuntimeError: deterministic runtime failure"
)

ASSISTANT_SCREENSHOT_NAMES: dict[str, str] = {
    "assistant_idle_setup": "11z-assistant-setup-required.png",
    "assistant_empty": "12-assistant-empty.png",
    "assistant_loading": "12a-assistant-loading.png",
    "assistant_failed": "12b-assistant-failed.png",
    "assistant_settings": "12b1-assistant-settings.png",
    "assistant_recovery_loading": "12b2-assistant-recovery-loading.png",
    "assistant_ready": "12c-assistant-ready.png",
    "assistant_normal": "13-assistant-normal.png",
    "assistant_processing": "13a-assistant-processing.png",
    "assistant_idle": "13b-assistant-idle.png",
    "assistant_clarification": "14-assistant-clarification.png",
    "assistant_blocked": "15-assistant-blocked.png",
    "assistant_success": "16-assistant-success.png",
    "assistant_error": "16a-assistant-error.png",
    "assistant_cancelled": "16b-assistant-cancelled.png",
    "assistant_confirmation_card": "16b1-assistant-confirmation-card.png",
    "assistant_confirmed": "16c-assistant-confirmed.png",
    "assistant_handoff": "16d-assistant-existing-ui-handoff.png",
    "assistant_narrow": "17-assistant-narrow.png",
    "assistant_idle_setup_full_window": (
        "11z1-assistant-setup-required-full-window.png"
    ),
    "assistant_loading_full_window": "12a1-assistant-loading-full-window.png",
    "assistant_failed_full_window": "12b1-assistant-failed-full-window.png",
    "assistant_ready_full_window": "12c1-assistant-ready-full-window.png",
    "assistant_blocked_full_window": "15a-assistant-blocked-full-window.png",
    "assistant_narrow_full_window": "17a-assistant-narrow-full-window.png",
}

ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS: dict[str, str] = {
    "assistant_runtime_idle": "assistant_idle_setup_full_window",
    "assistant_runtime_loading": "assistant_loading_full_window",
    "assistant_runtime_failed": "assistant_failed_full_window",
    "assistant_runtime_ready": "assistant_ready_full_window",
    "assistant_blocked_command": "assistant_blocked_full_window",
    "assistant_narrow_panel": "assistant_narrow_full_window",
    "assistant_existing_ui_handoff": "assistant_handoff",
}

ASSISTANT_CONVERSATION_PHASES = (
    "assistant_normal_message",
    "assistant_processing_state",
    "assistant_idle_after_stop",
    "assistant_missing_input_clarification",
    "assistant_blocked_command",
    "assistant_successful_tool_result",
    "assistant_sanitized_error",
    "assistant_confirmation_cancelled",
    "assistant_confirmation_confirmed",
    "assistant_existing_ui_handoff",
    "assistant_narrow_panel",
)

ASSISTANT_REQUIRED_PHASES = (
    "assistant_runtime_idle",
    "assistant_runtime_loading",
    "assistant_runtime_failed",
    "assistant_runtime_recovery_loading",
    "assistant_runtime_ready",
    "assistant_empty_state",
    *ASSISTANT_CONVERSATION_PHASES,
)

ASSISTANT_REQUIRED_SCREENSHOTS = tuple(
    dict.fromkeys(
        (
            "assistant_idle_setup",
            "assistant_loading",
            "assistant_failed",
            "assistant_settings",
            "assistant_recovery_loading",
            "assistant_ready",
            "assistant_empty",
            "assistant_processing",
            "assistant_idle",
            "assistant_error",
            "assistant_cancelled",
            "assistant_confirmation_card",
            "assistant_confirmed",
            "assistant_handoff",
            "assistant_narrow",
            *ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS.values(),
        )
    )
)


def build_artifact_contract() -> dict[str, Any]:
    """Return the contract that makes stale walkthrough JSON detectable."""
    return {
        "version": ASSISTANT_EVIDENCE_CONTRACT_VERSION,
        "assistant_driver": "agent_manager_qt_signals",
        "assistant_capture_target": "full_dock",
        "assistant_state_capture_target": "full_dock_and_full_main_window",
        "minimum_window_capture": {"width": 760, "height": 520},
        "assistant_full_window_phases": list(
            ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS
        ),
        "assistant_full_window_screenshots": dict(
            ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS
        ),
        "assistant_handoff_capture_target": "full_main_window",
    }
