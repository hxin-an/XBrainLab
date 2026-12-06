"""Stable assistant artifact contract and deterministic replay inputs."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from XBrainLab.product_language import ASSISTANT_CANCELLED_MESSAGE

ROOT = Path(__file__).resolve().parents[3]

ASSISTANT_EVIDENCE_CONTRACT_VERSION = 16
ASSISTANT_STANDARD_DOCK_WIDTH = 420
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

ASSISTANT_REQUIRED_PHASES = (
    "assistant_runtime_idle",
    "assistant_runtime_loading",
    "assistant_runtime_failed",
    "assistant_runtime_recovery_loading",
    "assistant_runtime_ready",
    "assistant_empty_state",
    "assistant_repeated_open_close",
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

_ASSISTANT_HELPER_PATHS = (
    Path(__file__).resolve(),
    Path(__file__).with_name("driver.py"),
    Path(__file__).with_name("evidence.py"),
    Path(__file__).with_name("capture.py"),
    Path(__file__).with_name("data_interpretation.py"),
    Path(__file__).with_name("validation.py"),
    Path(__file__).with_name("readiness.py"),
)

_ASSISTANT_FINGERPRINT_BASE_PATHS = (
    ROOT / "scripts/validation/capture_human_like_product_walkthrough.py",
    ROOT / "scripts/validation/active_checkout.py",
    *_ASSISTANT_HELPER_PATHS,
    ROOT / "pyproject.toml",
    ROOT / "poetry.lock",
    ROOT / "XBrainLab/chat_contract.py",
    ROOT / "XBrainLab/ui/chat/controller.py",
    ROOT / "XBrainLab/backend/application/service.py",
    ROOT / "XBrainLab/backend/application/view_publication.py",
    ROOT / "XBrainLab/backend/application/application_publication_lifecycle.py",
    ROOT / "XBrainLab/ui/chat/panel.py",
    ROOT / "XBrainLab/ui/chat/transcript_view.py",
    ROOT / "XBrainLab/ui/chat/composer.py",
    ROOT / "XBrainLab/ui/chat/action_card.py",
    ROOT / "XBrainLab/ui/chat/assistant_dock.py",
    ROOT / "XBrainLab/ui/chat/message_bubble.py",
    ROOT / "XBrainLab/ui/chat/presentation.py",
    ROOT / "XBrainLab/ui/chat/segmented_control.py",
    ROOT / "XBrainLab/ui/chat/status_presenter.py",
    ROOT / "XBrainLab/ui/chat/styles.py",
    ROOT / "XBrainLab/ui/chat/suggestion_card.py",
    ROOT / "XBrainLab/ui/chat/turn_state.py",
    ROOT / "XBrainLab/ui/main_window.py",
    ROOT / "XBrainLab/ui/product_language.py",
    ROOT / "XBrainLab/ui/styles/stylesheets.py",
    ROOT / "XBrainLab/ui/styles/import_wizard.py",
    ROOT / "XBrainLab/ui/styles/__init__.py",
    ROOT / "XBrainLab/product_language.py",
    ROOT / "XBrainLab/ui/components/agent_manager.py",
    ROOT / "XBrainLab/ui/components/agent_presentation_service.py",
    ROOT / "XBrainLab/ui/components/assistant_application_publication_coordinator.py",
    ROOT / "XBrainLab/ui/components/assistant_command_dispatcher.py",
    ROOT / "XBrainLab/ui/components/assistant_runtime_coordinator.py",
    ROOT / "XBrainLab/ui/components/assistant_runtime_lifecycle.py",
    ROOT / "XBrainLab/ui/components/assistant_status_projection.py",
    ROOT / "XBrainLab/ui/components/workflow_surface_router.py",
    ROOT / "XBrainLab/ui/components/workflow_ui_handoff_host.py",
    ROOT / "XBrainLab/ui/core/observer_bridge.py",
    ROOT / "XBrainLab/ui/dialogs/model_settings_dialog.py",
    ROOT / "XBrainLab/ui/dialogs/dataset/data_interpretation_preview_dialog.py",
    ROOT / "XBrainLab/ui/dialogs/training/model_selection_dialog.py",
    ROOT / "XBrainLab/ui/dialogs/visualization/saliency_setting_dialog.py",
    ROOT / "XBrainLab/ui/panels/training/components.py",
    ROOT / "XBrainLab/ui/panels/training/history_table.py",
    ROOT / "XBrainLab/ui/panels/evaluation/confusion_matrix.py",
    ROOT / "XBrainLab/ui/panels/evaluation/metrics_bar_chart.py",
    ROOT / "XBrainLab/ui/panels/evaluation/metrics_table.py",
    ROOT / "XBrainLab/ui/panels/evaluation/panel.py",
    ROOT / "XBrainLab/ui/panels/visualization/control_sidebar.py",
    ROOT / "XBrainLab/ui/panels/visualization/panel.py",
    ROOT / "XBrainLab/ui/panels/visualization/saliency_views/base_saliency_view.py",
    ROOT / "XBrainLab/ui/panels/visualization/saliency_views/plot_3d_view.py",
    ROOT / "XBrainLab/backend/visualization/base.py",
    ROOT / "XBrainLab/backend/visualization/saliency_3d_engine.py",
    ROOT / "XBrainLab/backend/visualization/saliency_map.py",
    ROOT / "XBrainLab/backend/visualization/saliency_spectrogram_map.py",
    ROOT / "XBrainLab/backend/visualization/saliency_topomap.py",
    ROOT / "XBrainLab/llm/agent/controller.py",
    ROOT / "XBrainLab/llm/agent/assistant_activity.py",
    ROOT / "XBrainLab/llm/agent/confirmation.py",
    ROOT / "XBrainLab/llm/agent/execution_policy.py",
    ROOT / "XBrainLab/llm/agent/response_presentation.py",
    ROOT / "XBrainLab/llm/agent/turn.py",
    ROOT / "XBrainLab/llm/agent/runtime_state.py",
    ROOT / "XBrainLab/llm/agent/tool_feedback.py",
    ROOT / "XBrainLab/llm/agent/ui_handoff.py",
    ROOT / "XBrainLab/llm/core/model_download_lifecycle.py",
)


def assistant_fingerprint_paths(root: Path = ROOT) -> tuple[Path, ...]:
    """Return deterministic capture inputs, including publication publishers."""
    remapped = (
        root / path.relative_to(ROOT) for path in _ASSISTANT_FINGERPRINT_BASE_PATHS
    )
    publication_sources = sorted(
        {
            *root.glob("XBrainLab/backend/application/**/*publication*.py"),
            *root.glob("XBrainLab/backend/application/**/*publisher*.py"),
        },
        key=lambda path: path.as_posix(),
    )
    return tuple(dict.fromkeys((*remapped, *publication_sources)))


ASSISTANT_FINGERPRINT_PATHS = assistant_fingerprint_paths()


def walkthrough_source_fingerprint() -> str:
    """Hash the capture contract and assistant sources used by the artifact."""
    digest = hashlib.sha256()
    for path in ASSISTANT_FINGERPRINT_PATHS:
        relative = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path.name
        relative_text = relative.as_posix() if isinstance(relative, Path) else relative
        digest.update(str(relative_text).encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def build_artifact_contract() -> dict[str, Any]:
    """Return the contract that makes stale walkthrough JSON detectable."""
    return {
        "version": ASSISTANT_EVIDENCE_CONTRACT_VERSION,
        "source_fingerprint": walkthrough_source_fingerprint(),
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
