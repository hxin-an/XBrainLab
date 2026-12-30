"""Independent Assistant contract expectations and representative inputs."""

from dataclasses import replace

from XBrainLab.llm.agent.turn import AssistantGenerationRequest

EXPECTED_CONTROLLER_TOOL_NAMES = (
    "import_eeg_data",
    "select_channels",
    "set_montage",
    "create_epochs",
    "configure_dataset_split",
    "select_model",
    "configure_training",
    "compute_saliency",
    "apply_bandpass_filter",
    "apply_notch_filter",
    "resample_data",
    "set_reference",
    "normalize_data",
    "start_training",
    "stop_training",
    "reset_preprocessing",
    "clear_training_history",
    "switch_panel",
)


PRIVATE_DIRECTORY_CASES = (
    (
        "/home/alice/Clinical Records/Mary Example",
        ("Clinical Records", "Mary Example"),
    ),
    (
        r"C:\Users\Alice\Patient Records\Mary Example",
        ("Patient Records", "Mary Example"),
    ),
    (
        r"\\clinical-nas\EEG Archive\Mary Example",
        ("EEG Archive", "Mary Example"),
    ),
)


def tool_proposal(tool_name: object = "apply_bandpass_filter", parameters=None):
    return {
        "tool_name": tool_name,
        "parameters": parameters if parameters is not None else {},
    }


def with_loaded_recording(empty):
    return replace(
        empty,
        pipeline_stage="data_loaded",
        raw=replace(empty.raw, loaded=True, count=1, files=["subject.gdf"]),
        active_dataset=replace(empty.active_dataset, has_raw_data=True),
    )


def generation_request(
    text: str = "hi", *, generation_id: int = 1
) -> AssistantGenerationRequest:
    request = AssistantGenerationRequest.from_messages(
        [{"role": "user", "content": text}]
    )
    return request.correlated(generation_id)


def turn_request(text: str, *, generation: int = 1, turn_id: int = 1):
    from XBrainLab.llm.agent.turn import AssistantTurnCorrelation, AssistantTurnRequest

    return AssistantTurnRequest(
        correlation=AssistantTurnCorrelation(generation=generation, turn_id=turn_id),
        text=text,
    )
