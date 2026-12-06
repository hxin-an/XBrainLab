"""Input and confirmation contracts at the registered Assistant surface."""

import pytest

from XBrainLab.llm.tools import tool_catalog


@pytest.mark.parametrize(
    ("name", "required"),
    [
        ("apply_bandpass_filter", ["low_freq", "high_freq"]),
        ("apply_notch_filter", ["freq"]),
        ("resample_data", ["rate"]),
        ("set_reference", ["method"]),
        ("normalize_data", ["method"]),
        ("start_training", []),
        ("stop_training", []),
    ],
)
def test_command_schema_and_confirmation(name, required):
    tool = tool_catalog()[name]
    schema = tool.parameters
    assert schema["type"] == "object"
    assert schema.get("required", []) == required
    assert list(schema["properties"]) == required
    assert tool.requires_confirmation == (name == "start_training")


def test_reading_a_schema_cannot_change_another_prompt_or_verifier():
    tool = tool_catalog()["normalize_data"]
    tool.parameters["properties"]["method"]["enum"].clear()
    assert tool.parameters["properties"]["method"]["enum"] == ["z-score", "min-max"]


def test_switch_panel_target_and_visualization_view_schema_are_closed() -> None:
    schema = tool_catalog()["switch_panel"].parameters

    assert schema["required"] == ["panel_name"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["panel_name"]["enum"] == [
        "dataset",
        "preprocess",
        "training",
        "visualization",
        "evaluation",
    ]
    assert schema["properties"]["view_mode"]["enum"] == [
        "saliency_map",
        "spectrogram",
        "topographic_map",
        "3d_plot",
    ]
