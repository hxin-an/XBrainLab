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

ASSISTANT_CONVERSATION_SCREENSHOTS = {
    "assistant_normal_message": "assistant_normal",
    "assistant_processing_state": "assistant_processing",
    "assistant_idle_after_stop": "assistant_idle",
    "assistant_missing_input_clarification": "assistant_clarification",
    "assistant_blocked_command": "assistant_blocked",
    "assistant_successful_tool_result": "assistant_success",
    "assistant_sanitized_error": "assistant_error",
    "assistant_confirmation_cancelled": "assistant_cancelled",
    "assistant_confirmation_confirmed": "assistant_confirmed",
    "assistant_existing_ui_handoff": "assistant_handoff",
    "assistant_narrow_panel": "assistant_narrow",
}

ASSISTANT_PHASE_SCREENSHOTS = {
    "assistant_runtime_idle": "assistant_idle_setup",
    "assistant_runtime_loading": "assistant_loading",
    "assistant_runtime_failed": "assistant_failed",
    "assistant_runtime_recovery_loading": "assistant_recovery_loading",
    "assistant_runtime_ready": "assistant_ready",
    "assistant_empty_state": "assistant_empty",
    **ASSISTANT_CONVERSATION_SCREENSHOTS,
}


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


GENERATOR = "scripts/validation/capture_human_like_product_walkthrough.py"
SCREENSHOT_NAMES: dict[str, str] = {
    "main_initial": "01-main-initial.png",
    "dataset_page": "02-dataset-page.png",
    "source_selection": "03-source-selection.png",
    "wizard_preview": "04-interpretation-preview.png",
    "wizard_metadata": "05-interpretation-metadata.png",
    "wizard_confirm": "05-interpretation-match-labels.png",
    "wizard_review": "05-interpretation-review-import.png",
    "applied": "06-interpretation-applied.png",
    "recipe_reloaded": "07-recipe-reloaded.png",
    "recipe_reapplied": "07-recipe-reapplied.png",
    "preprocess_loaded": "08a-preprocessing-loaded.png",
    "preprocess": "08-preprocessing.png",
    "preprocess_locked": "08b-preprocessing-locked.png",
    "dataset_ready": "09-dataset-ready.png",
    "training_readiness": "10-training-readiness.png",
    "analysis_readiness": "11-analysis-readiness.png",
    "visualization_readiness": "11b-visualization-readiness.png",
    **ASSISTANT_SCREENSHOT_NAMES,
    "reset_boundary": "18-reset-boundary.png",
    "error_recovery": "19-error-recovery.png",
}

DATA_IMPORT_PHASE_SCREENSHOTS = {
    "data_source_selection": "source_selection",
    "data_interpretation_scan_result": "wizard_preview",
    "data_interpretation_preview": "wizard_metadata",
    "data_interpretation_confirm_metadata_labels": "wizard_confirm",
    "data_interpretation_review_and_import": "wizard_review",
}

PHASE_SCREENSHOTS = {
    "app_startup": "main_initial",
    "main_window_initial_state": "dataset_page",
    **DATA_IMPORT_PHASE_SCREENSHOTS,
    "data_interpretation_apply": "applied",
    "data_interpretation_reload_recipe": "recipe_reloaded",
    "data_interpretation_reapply_recipe": "recipe_reapplied",
    "preprocessing_loaded": "preprocess_loaded",
    "preprocessing": "preprocess",
    "preprocessing_locked": "preprocess_locked",
    "epoch_creation": "dataset_ready",
    "training_readiness": "training_readiness",
    "evaluation_visualization_saliency_readiness": "analysis_readiness",
    "visualization_readiness": "visualization_readiness",
    **ASSISTANT_PHASE_SCREENSHOTS,
    "reset_new_session_boundary": "reset_boundary",
    "error_recovery": "error_recovery",
}
REQUIRED_PHASES = tuple(PHASE_SCREENSHOTS)


ARTIFACT_CLAIMS = (
    "Automated Qt evidence covers the declared product workflow phases and visible state contracts.",
    "Every retained screenshot is content-hashed and bound to one source identity.",
)
ARTIFACT_LIMITATIONS = (
    "This automated replay is not human Windows desktop acceptance.",
    "It does not establish native Windows DPI, multi-monitor, long-session, local-model, or scientific-quality claims.",
)

SKIPPED_PROBE = {"executed": False, "status": "not_applicable"}


NARROW_VIEWPORT = (760, 520)
