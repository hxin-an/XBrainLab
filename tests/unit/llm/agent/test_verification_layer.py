import json
import logging
from typing import Any, cast

import pytest

from XBrainLab.llm.agent.parser import CommandParser, ToolEnvelopeStatus
from XBrainLab.llm.agent.verifier import (
    ToolSchemaValidator,
    VerificationLayer,
    VerificationResult,
    verify_direct_parameter_origins,
)


def _error_message(result: VerificationResult) -> str:
    assert result.error_message is not None
    return result.error_message


_CURRENT_TOOL_PARAMETERS = {
    "import_eeg_data": {},
    "select_channels": {},
    "set_montage": {},
    "create_epochs": {},
    "configure_dataset_split": {},
    "select_model": {},
    "configure_training": {},
    "compute_saliency": {},
    "apply_bandpass_filter": {"low_freq": 4, "high_freq": 38},
    "apply_notch_filter": {"freq": 50},
    "resample_data": {"rate": 128},
    "set_reference": {"method": "average"},
    "normalize_data": {"method": "z-score"},
    "start_training": {},
    "stop_training": {},
    "reset_preprocessing": {},
    "clear_training_history": {},
    "switch_panel": {"panel_name": "evaluation"},
}
_PARAMETERIZED_TOOLS = tuple(
    name for name, params in _CURRENT_TOOL_PARAMETERS.items() if params
)


def _verify_product_envelope(tool_name: str, params: dict) -> VerificationResult:
    from XBrainLab.llm.tools import tool_catalog

    schemas = {tool.name: tool.parameters for tool in tool_catalog().values()}
    assert set(schemas) == set(_CURRENT_TOOL_PARAMETERS)
    response = json.dumps({"tool_name": tool_name, "parameters": params})
    envelope = CommandParser.parse_product(response)
    assert envelope.status is ToolEnvelopeStatus.VALID
    assert envelope.command is not None
    return VerificationLayer(tool_schemas=schemas).verify_tool_call(
        envelope.command,
    )


@pytest.mark.parametrize("tool_name", _CURRENT_TOOL_PARAMETERS)
def test_current_tool_envelopes_pass_real_parser_and_schema(tool_name: str) -> None:
    result = _verify_product_envelope(tool_name, _CURRENT_TOOL_PARAMETERS[tool_name])
    assert result.is_valid, result.error_message


@pytest.mark.parametrize("cutoffs", [(1, 40), (50, 10)])
def test_retired_standard_preprocess_is_rejected_by_registered_schema(cutoffs) -> None:
    result = _verify_product_envelope(
        "apply_standard_preprocess", {"l_freq": cutoffs[0], "h_freq": cutoffs[1]}
    )

    assert not result.is_valid
    assert _error_message(result) == "Tool is not registered: apply_standard_preprocess"


@pytest.mark.parametrize("tool_name", _PARAMETERIZED_TOOLS)
def test_current_parameterized_tools_reject_missing_parameters(tool_name: str) -> None:
    result = _verify_product_envelope(tool_name, {})
    assert not result.is_valid
    assert "Missing required" in _error_message(result)


@pytest.mark.parametrize("tool_name", _PARAMETERIZED_TOOLS)
def test_current_parameterized_tools_reject_wrong_value_types(tool_name: str) -> None:
    params = {name: [] for name in _CURRENT_TOOL_PARAMETERS[tool_name]}
    result = _verify_product_envelope(tool_name, params)
    assert not result.is_valid
    assert "must be" in _error_message(result)


@pytest.mark.parametrize("tool_name", _CURRENT_TOOL_PARAMETERS)
def test_current_tools_reject_undeclared_parameters(tool_name: str) -> None:
    params = {**_CURRENT_TOOL_PARAMETERS[tool_name], "invented": True}
    result = _verify_product_envelope(tool_name, params)
    assert not result.is_valid
    assert "Unknown parameter" in _error_message(result)


@pytest.mark.parametrize(
    "wrapper", ["Prose before\n```json\n{}\n```", "I think {}", "[{}]", "{} {{}}"]
)
def test_schema_valid_tool_inside_non_product_envelope_is_rejected(
    wrapper: str,
) -> None:
    response = json.dumps({"tool_name": "configure_training", "parameters": {}})
    envelope = CommandParser.parse_product(wrapper.format(response))
    assert envelope.status in {
        ToolEnvelopeStatus.FORMAT_ERROR,
        ToolEnvelopeStatus.MULTIPLE_OBJECTS,
    }
    assert envelope.command is None


def test_missing_direct_preprocess_parameters_are_typed_schema_failures() -> None:
    from XBrainLab.llm.tools import tool_catalog

    validator = ToolSchemaValidator(
        {
            "apply_bandpass_filter": next(
                t.parameters
                for t in tool_catalog().values()
                if t.name == "apply_bandpass_filter"
            )
        },
    )

    result = validator.validate("apply_bandpass_filter", {"low_freq": 4.0})

    assert result.is_valid is False
    assert "high_freq" in _error_message(result)


def test_zero_parameter_gui_handoff_rejects_model_choices() -> None:
    from XBrainLab.llm.tools import tool_catalog

    tool = tool_catalog()["select_model"]
    validator = ToolSchemaValidator({tool.name: tool.parameters})

    result = validator.validate("select_model", {"model_name": "EEGNet"})

    assert result.is_valid is False
    assert "Unknown parameter" in _error_message(result)


def test_normalize_method_is_limited_by_the_target_schema() -> None:
    from XBrainLab.llm.tools import tool_catalog

    validator = ToolSchemaValidator(
        {
            "normalize_data": next(
                t.parameters
                for t in tool_catalog().values()
                if t.name == "normalize_data"
            )
        },
    )

    result = validator.validate("normalize_data", {"method": "robust"})

    assert result.is_valid is False
    assert "method must be one of" in _error_message(result)


@pytest.mark.parametrize(
    ("tool_name", "params", "latest_user_text"),
    [
        (
            "apply_bandpass_filter",
            {"low_freq": 4.0, "high_freq": 38},
            "Apply a 4\u201338 Hz bandpass filter.",
        ),
        (
            "apply_bandpass_filter",
            {"low_freq": 4, "high_freq": 38.0},
            "請帶通 4 到 38 Hz。",
        ),
        (
            "apply_notch_filter",
            {"freq": 60},
            "Use a 60 Hz notch filter.",
        ),
        (
            "resample_data",
            {"rate": 128},
            "Resample the EEG data to 128 Hz.",
        ),
        (
            "set_reference",
            {"method": "average"},
            "Set an average reference.",
        ),
        (
            "set_reference",
            {"method": "Cz"},
            "請重新參考到 Cz。",
        ),
        (
            "set_reference",
            {"method": "Cz"},
            "Set Cz as the EEG reference.",
        ),
        (
            "normalize_data",
            {"method": "z-score"},
            "Normalize the EEG epochs using z score.",
        ),
        (
            "normalize_data",
            {"method": "min-max"},
            "請用 min max 正規化。",
        ),
    ],
)
def test_direct_parameter_origins_accept_explicit_latest_user_values(
    tool_name: str,
    params: dict[str, Any],
    latest_user_text: str,
) -> None:
    result = verify_direct_parameter_origins(
        tool_name,
        params,
        latest_user_text,
    )

    assert result == VerificationResult(True)


@pytest.mark.parametrize(
    ("tool_name", "params", "latest_user_text", "expected_question"),
    [
        (
            "apply_bandpass_filter",
            {"low_freq": 4, "high_freq": 38},
            "Apply a bandpass filter.",
            "What low and high cutoff frequencies should I use for the "
            "bandpass filter?",
        ),
        (
            "apply_bandpass_filter",
            {"low_freq": 4, "high_freq": 38},
            "The recording is 16 seconds long.",
            "What low and high cutoff frequencies should I use for the "
            "bandpass filter?",
        ),
        (
            "apply_notch_filter",
            {"freq": 60},
            "The recording has 64 channels.",
            "What notch frequency should I use?",
        ),
        (
            "resample_data",
            {"rate": 128},
            "The current rate is 256 Hz.",
            "What resampling rate should I use?",
        ),
        (
            "set_reference",
            {"method": "average"},
            "Use the median amplitude.",
            "What EEG reference method should I use?",
        ),
        (
            "normalize_data",
            {"method": "z-score"},
            "Use min-max values.",
            "Which normalization method should I use: z-score or min-max?",
        ),
    ],
)
def test_direct_parameter_origins_reject_invented_or_unrelated_values(
    tool_name: str,
    params: dict[str, Any],
    latest_user_text: str,
    expected_question: str,
) -> None:
    result = verify_direct_parameter_origins(
        tool_name,
        params,
        latest_user_text,
    )

    assert result == VerificationResult(False, expected_question)


def test_direct_parameter_origins_ignore_non_direct_tools() -> None:
    result = verify_direct_parameter_origins(
        "switch_panel",
        {"panel_name": "dataset"},
        "Open the Dataset panel.",
    )

    assert result == VerificationResult(True)


def test_direct_parameter_verifiers_reject_word_number_frequency() -> None:
    params = {"freq": 50}
    text = "Apply a notch filter at fifty hertz."

    assert (
        verify_direct_parameter_origins("apply_notch_filter", params, text).is_valid
        is False
    )


def test_bandpass_provenance_uses_decimal_membership_not_english_labels() -> None:
    result = verify_direct_parameter_origins(
        "apply_bandpass_filter",
        {"low_freq": 10, "high_freq": 40},
        "bandpass high filter is 40 hz low is 10 hz",
    )

    assert result == VerificationResult(True)


@pytest.mark.parametrize(
    ("low", "high", "reason"),
    [
        (40, 10, "must be <"),
        (10, 10, "must be <"),
        (-1, 40, "positive"),
        (1, 10**400, "finite"),
    ],
)
def test_model_bandpass_limits_are_checked_after_parsing(low, high, reason):
    result = _verify_product_envelope(
        "apply_bandpass_filter", {"low_freq": low, "high_freq": high}
    )
    assert not result.is_valid
    assert reason in _error_message(result)


@pytest.mark.parametrize(
    ("params", "expected_question", "text"),
    [
        (
            {"low_freq": 5, "high_freq": 38},
            "What low cutoff frequency should I use for the bandpass filter?",
            "low 4 Hz, high 38 Hz",
        ),
        (
            {"low_freq": 4, "high_freq": 40},
            "What high cutoff frequency should I use for the bandpass filter?",
            "low 4 Hz, high 38 Hz",
        ),
    ],
)
def test_bandpass_origin_question_names_only_the_unverified_cutoff(
    params: dict[str, Any],
    expected_question: str,
    text: str,
) -> None:
    result = verify_direct_parameter_origins(
        "apply_bandpass_filter",
        params,
        text,
    )

    assert result == VerificationResult(False, expected_question)


@pytest.mark.parametrize("call", [("wrong_length",), ("invalid_params", 1), (7, {})])
def test_malformed_tool_call_is_rejected(call):
    assert (
        not VerificationLayer(tool_schemas={})
        .verify_tool_call(cast(Any, call))
        .is_valid
    )


class TestToolSchemaValidator:
    def test_missing_required_param_rejected(self):
        v = ToolSchemaValidator(
            {
                "scan_source": {
                    "type": "object",
                    "properties": {"source_path": {"type": "string"}},
                    "required": ["source_path"],
                }
            }
        )
        r = v.validate("scan_source", {})
        assert not r.is_valid
        assert "Missing required" in _error_message(r)

    def test_type_mismatch_rejected(self):
        v = ToolSchemaValidator(
            {
                "epoch_data": {
                    "type": "object",
                    "properties": {"event_id": {"type": "array"}},
                }
            }
        )
        r = v.validate("epoch_data", {"event_id": 769})
        assert not r.is_valid
        assert "event_id must be array" in _error_message(r)

    def test_enum_mismatch_rejected(self):
        v = ToolSchemaValidator(
            {
                "configure_dataset_split": {
                    "type": "object",
                    "properties": {
                        "split_strategy": {
                            "type": "string",
                            "enum": ["trial", "session", "subject"],
                        }
                    },
                }
            }
        )
        r = v.validate("configure_dataset_split", {"split_strategy": "individual"})
        assert not r.is_valid
        assert "split_strategy must be one of" in _error_message(r)

    @pytest.mark.parametrize(
        ("schema", "value"),
        [
            ({"type": ["integer", "number", "string"], "minimum": 1}, 0),
            ({"type": ["number", "string"], "exclusiveMinimum": 0}, 0),
            ({"type": ["number", "string"], "maximum": 1}, 2),
            ({"type": ["number", "string"], "exclusiveMaximum": 1}, 1),
        ],
    )
    def test_numeric_bounds_are_enforced(
        self,
        schema: dict[str, object],
        value: object,
    ) -> None:
        validator = ToolSchemaValidator(
            {
                "configure": {
                    "type": "object",
                    "properties": {"value": schema},
                }
            }
        )

        result = validator.validate("configure", {"value": value})

        assert not result.is_valid
        assert "value" in _error_message(result)

    def test_enum_accepts_case_variants(self):
        v = ToolSchemaValidator(
            {
                "set_model": {
                    "type": "object",
                    "properties": {
                        "model_name": {
                            "type": "string",
                            "enum": ["EEGNet", "ShallowConvNet", "SCCNet"],
                        }
                    },
                }
            }
        )
        r = v.validate("set_model", {"model_name": "eegnet"})
        assert r.is_valid

    def test_unknown_tool_rejected(self):
        v = ToolSchemaValidator({"scan_source": {"type": "object"}})
        r = v.validate("create_epoch", {})
        assert not r.is_valid
        assert "not registered" in _error_message(r)

    def test_unknown_root_parameter_rejected_by_default(self):
        v = ToolSchemaValidator(
            {
                "scan_source": {
                    "type": "object",
                    "properties": {"source_path": {"type": "string"}},
                    "required": ["source_path"],
                }
            }
        )
        r = v.validate(
            "scan_source",
            {"source_path": "/data/A01T.gdf", "unexpected": True},
        )
        assert not r.is_valid
        assert "Unknown parameter" in _error_message(r)

    def test_nested_object_schema_rejects_unknown_preview_choice(self):
        v = ToolSchemaValidator(
            {
                "preview_interpretation": {
                    "type": "object",
                    "properties": {
                        "choices": {
                            "type": "object",
                            "properties": {"subject": {"type": "string"}},
                            "additionalProperties": False,
                        }
                    },
                }
            }
        )
        r = v.validate(
            "preview_interpretation",
            {"choices": {"subject": "S01", "debug_trace": "x"}},
        )
        assert not r.is_valid
        assert "choices" in _error_message(r)


def test_verification_boundary_redacts_public_error_and_validator_log(
    caplog,
    capture_product_logs,
) -> None:
    verifier = VerificationLayer(tool_schemas={})

    with capture_product_logs(
        logging.WARNING,
        logger_name="XBrainLab.llm.agent.verifier",
    ):
        result = verifier.verify_tool_call(
            (
                "Could not open /home/alice/private/subject-17/events.tsv; API key: private-api-value",
                {},
            )
        )

    assert result.is_valid is False
    public_error = _error_message(result)
    log_output = "\n".join(record.getMessage() for record in caplog.records)
    for output in (public_error, log_output):
        assert "/home/alice/private/subject-17/events.tsv" not in output
        assert "private-api-value" not in output
        assert "[REDACTED_PATH]" in output
        assert "[REDACTED_SECRET]" in output
