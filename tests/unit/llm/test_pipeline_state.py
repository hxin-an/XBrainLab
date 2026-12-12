"""Tests for the stage-specific Assistant tool configuration."""

from __future__ import annotations

from XBrainLab.backend.application.pipeline_stage import derive_pipeline_stage
from XBrainLab.llm.pipeline_state import (
    STAGE_CONFIG,
    PipelineStage,
)

EXPECTED_STAGE_LABELS = {
    PipelineStage.EMPTY: "Empty (No Data)",
    PipelineStage.DATA_LOADED: "Data Loaded",
    PipelineStage.PREPROCESSED: "Preprocessed",
    PipelineStage.EPOCH_READY: "EEG epochs ready",
    PipelineStage.DATASET_READY: "Dataset Ready",
    PipelineStage.TRAINING: "Training In Progress",
    PipelineStage.TRAINED: "Trained",
}

EXPECTED_TARGET_TOOLS = {
    PipelineStage.EMPTY: {"import_eeg_data", "switch_panel"},
    PipelineStage.DATA_LOADED: {
        "select_channels",
        "set_montage",
        "apply_bandpass_filter",
        "apply_notch_filter",
        "resample_data",
        "set_reference",
        "normalize_data",
        "create_epochs",
        "switch_panel",
    },
    PipelineStage.PREPROCESSED: {
        "set_montage",
        "apply_bandpass_filter",
        "apply_notch_filter",
        "resample_data",
        "set_reference",
        "normalize_data",
        "create_epochs",
        "reset_preprocessing",
        "switch_panel",
    },
    PipelineStage.EPOCH_READY: {
        "configure_dataset_split",
        "select_model",
        "configure_training",
        "start_training",
        "reset_preprocessing",
        "switch_panel",
    },
    PipelineStage.DATASET_READY: {
        "configure_dataset_split",
        "select_model",
        "configure_training",
        "start_training",
        "reset_preprocessing",
        "switch_panel",
    },
    PipelineStage.TRAINING: {"stop_training", "switch_panel"},
    PipelineStage.TRAINED: {
        "configure_dataset_split",
        "select_model",
        "configure_training",
        "start_training",
        "reset_preprocessing",
        "clear_training_history",
        "compute_saliency",
        "switch_panel",
    },
}


def test_active_retraining_hides_compute_saliency_even_with_finished_history() -> None:
    stage = derive_pipeline_stage(is_training=True, finished_run_count=1)

    assert stage is PipelineStage.TRAINING
    assert "compute_saliency" not in STAGE_CONFIG[stage]["tools"]


def test_stage_config_matches_the_approved_target_ledger() -> None:
    assert set(STAGE_CONFIG) == set(PipelineStage) == set(EXPECTED_TARGET_TOOLS)
    for stage, expected in EXPECTED_TARGET_TOOLS.items():
        tools = STAGE_CONFIG[stage]["tools"]
        assert isinstance(tools, list)
        assert set(tools) == expected, stage
        assert len(tools) == len(expected), stage

    assert STAGE_CONFIG[PipelineStage.EMPTY]["tools"] == [
        "import_eeg_data",
        "switch_panel",
    ]
    assert STAGE_CONFIG[PipelineStage.TRAINING]["tools"] == [
        "stop_training",
        "switch_panel",
    ]


def test_every_stage_label_matches_display_contract() -> None:
    assert {stage: stage.label for stage in PipelineStage} == EXPECTED_STAGE_LABELS
