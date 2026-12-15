"""Approved Assistant tool definitions in prompt publication order."""

from __future__ import annotations

from typing import Any

from XBrainLab.llm.action_contracts import AGENT_ACTION_CONTRACTS

from .base import BaseTool

_TARGET_GUI_HANDOFF_DESCRIPTIONS = {
    "import_eeg_data": "Open Import EEG Data for the user to review and apply.",
    "select_channels": "Open Channel Selection for the user to choose EEG channels.",
    "set_montage": "Open Montage Settings for the user to resolve channel positions.",
    "create_epochs": "Open EEG Epoch Settings for the user to create epochs.",
    "configure_dataset_split": "Open Dataset Splitting for the user to configure it.",
    "select_model": "Open Model Selection for the user to choose a model.",
    "configure_training": "Open Training Settings for the user to configure training.",
    "compute_saliency": (
        "Compute saliency for the currently selected completed run after confirmation."
    ),
}

_TARGET_LIFECYCLE_DESCRIPTIONS = {
    "reset_preprocessing": (
        "Reset preprocessing and downstream derived state after confirmation."
    ),
    "clear_training_history": (
        "Clear training plans and run history after confirmation."
    ),
}


def _preprocess_tool(
    name: str, description: str, properties: dict[str, Any]
) -> BaseTool:
    return BaseTool(
        name,
        description,
        {"type": "object", "properties": properties, "required": list(properties)},
    )


def tool_catalog() -> dict[str, BaseTool]:
    """Build the approved tool set with independent schemas."""
    tools = [
        *(
            BaseTool(
                name, description, requires_confirmation=name == "compute_saliency"
            )
            for name, description in _TARGET_GUI_HANDOFF_DESCRIPTIONS.items()
        ),
        _preprocess_tool(
            "apply_bandpass_filter",
            "Apply only a single bandpass filter to the data.",
            {"low_freq": {"type": "number"}, "high_freq": {"type": "number"}},
        ),
        _preprocess_tool(
            "apply_notch_filter",
            "Apply notch filter to remove power line noise.",
            {"freq": {"type": "number"}},
        ),
        _preprocess_tool(
            "resample_data",
            "Resample data to a new sampling rate.",
            {"rate": {"type": "integer"}},
        ),
        _preprocess_tool(
            "set_reference",
            "Set EEG reference (e.g., average or specific channels).",
            {"method": {"type": "string"}},
        ),
        _preprocess_tool(
            "normalize_data",
            "Normalize data using Z-Score or Min-Max scaling.",
            {"method": {"type": "string", "enum": ["z-score", "min-max"]}},
        ),
        BaseTool(
            "start_training", "Start the training process.", requires_confirmation=True
        ),
        BaseTool(
            "stop_training", "Stop the active training run without starting a new run."
        ),
        *(
            BaseTool(name, description)
            for name, description in _TARGET_LIFECYCLE_DESCRIPTIONS.items()
        ),
        BaseTool(
            "switch_panel",
            "Switch the main window view to a specific panel (e.g., to show results or "
            "training status).",
            {
                "type": "object",
                "properties": {
                    "panel_name": {
                        "type": "string",
                        "enum": [
                            "dataset",
                            "preprocess",
                            "training",
                            "visualization",
                            "evaluation",
                        ],
                        "description": "The name of the panel to switch to.",
                    },
                    "view_mode": {
                        "type": "string",
                        "enum": [
                            "saliency_map",
                            "spectrogram",
                            "topographic_map",
                            "3d_plot",
                        ],
                        "description": (
                            "Optional sub-view to display. "
                            "For 'visualization': ['saliency_map', 'spectrogram', "
                            "'topographic_map', '3d_plot']."
                        ),
                    },
                },
                "required": ["panel_name"],
                "additionalProperties": False,
            },
        ),
    ]
    AGENT_ACTION_CONTRACTS.validate_registered_tool_names([tool.name for tool in tools])
    return {tool.name: tool for tool in tools}
