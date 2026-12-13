"""Complete single-turn examples retain schema/source and injection boundaries."""

import json
from collections import Counter

import pytest

from XBrainLab.llm.action_contracts import AGENT_ACTION_CONTRACTS
from XBrainLab.llm.agent.parser import CommandParser, ToolEnvelopeStatus
from XBrainLab.llm.rag.config import RAGConfig
from XBrainLab.llm.rag.example_policy import (
    example_decision_name,
    prompt_example_from_metadata,
    prompt_proposal_from_metadata,
)


def _proposal(action, parameters=None):
    return {"tool_name": action, "parameters": parameters or {}}


def _metadata(proposal, text="User Input"):
    return {"proposal": json.dumps(proposal), "source_text": text}


def test_single_turn_examples_require_complete_current_input_only():
    proposal = _proposal("apply_bandpass_filter", {"low_freq": 7, "high_freq": 30})
    metadata = _metadata(proposal, "Bandpass from 7 to 30 Hz.")
    assert prompt_example_from_metadata(metadata) == {
        "input": metadata["source_text"],
        "expected_proposal": proposal,
    }
    assert prompt_proposal_from_metadata({**metadata, "source_text": "30 Hz"}) is None
    assert (
        prompt_proposal_from_metadata(
            {**metadata, "prior_turn": {"input": "7 Hz", "expected_proposal": proposal}}
        )
        is None
    )


@pytest.mark.parametrize("source", ["1280 Hz", "64 Hz", "", None])
def test_numeric_parameters_cannot_come_from_examples_or_partial_number(source):
    assert (
        prompt_proposal_from_metadata(
            _metadata(_proposal("resample_data", {"rate": 128}), source)
        )
        is None
    )


@pytest.mark.parametrize(
    "action,parameters,text",
    [
        ("import_eeg_data", {}, "Import EEG."),
        ("resample_data", {"rate": 128}, "Resample to 128 Hz."),
        (
            "apply_bandpass_filter",
            {"low_freq": 4, "high_freq": 38},
            "Bandpass 4 to 38 Hz.",
        ),
    ],
)
def test_current_gui_and_complete_direct_actions_are_valid(action, parameters, text):
    proposal = _proposal(action, parameters)
    metadata = _metadata(proposal, text)
    assert prompt_proposal_from_metadata(metadata) == proposal
    assert example_decision_name(metadata) == action


@pytest.mark.parametrize(
    "action",
    [
        "list_files",
        "query_state",
        "scan_source",
        "set_model",
        "evaluate",
        "visualize",
        "saliency",
    ],
)
def test_retired_actions_cannot_be_published(action):
    assert prompt_proposal_from_metadata(_metadata(_proposal(action))) is None


@pytest.mark.parametrize(
    "proposal",
    [
        _proposal("apply_bandpass_filter", {"low_freq": 4}),
        {**_proposal("import_eeg_data"), "extra": 1},
        {"command": "import_eeg_data", "parameters": {}},
        [_proposal("import_eeg_data")],
        _proposal("resample_data", {"rate": True}),
        _proposal("resample_data", {"rate": float("nan")}),
        {
            "decision": "execute",
            "mode": "new_request",
            "action": "import_eeg_data",
            "changes": {},
            "message": None,
        },
        {
            "decision": "execute",
            "request": {"mode": "replace", "action": "import_eeg_data", "changes": {}},
            "message": None,
        },
    ],
)
def test_malformed_partial_and_retired_wire_are_rejected(proposal):
    metadata = _metadata(proposal, "4 Hz")
    assert prompt_proposal_from_metadata(metadata) is None
    assert example_decision_name(metadata) is None


@pytest.mark.parametrize("message", [None, "", " "])
def test_response_requires_nonempty_message(message):
    assert (
        prompt_proposal_from_metadata(
            _metadata(
                {"tool_name": "respond_to_user", "parameters": {"message": message}}
            )
        )
        is None
    )


def test_response_is_not_an_executable_tool_or_partial_parameter_store():
    proposal = _proposal(
        "respond_to_user", {"message": "Please restate the complete request."}
    )
    assert prompt_proposal_from_metadata(_metadata(proposal)) == proposal
    assert example_decision_name(_metadata(proposal)) == "respond_to_user"
    assert "respond_to_user" not in AGENT_ACTION_CONTRACTS.tool_names()
    malformed = _proposal("respond_to_user", {"message": "Upper?", "low_freq": 4})
    assert prompt_proposal_from_metadata(_metadata(malformed)) is None


@pytest.mark.parametrize("garbage", [None, "invalid", []])
@pytest.mark.parametrize("serialized", [False, True])
def test_malformed_lists_are_not_silently_repaired(garbage, serialized):
    raw = [_proposal("import_eeg_data"), garbage]
    assert (
        prompt_proposal_from_metadata(
            {
                "proposal": json.dumps(raw) if serialized else raw,
                "source_text": "Import EEG.",
            }
        )
        is None
    )


@pytest.fixture(scope="module")
def gold_set():
    rows = json.loads(RAGConfig.verified_gold_set())
    indexed = {row["id"]: row for row in rows}
    assert len(indexed) == len(rows)
    return indexed


def _answer(row):
    proposal = prompt_proposal_from_metadata(
        _metadata(row["expected_proposal"], row["input"])
    )
    assert proposal["tool_name"] == "respond_to_user"
    assert set(proposal["parameters"]) == {"message"}
    return proposal["parameters"]["message"]


def test_corpus_covers_all_actions_with_complete_schemas_and_current_sources(gold_set):
    items = gold_set.values()
    assert len(items) == 161
    counts = Counter()
    for item in items:
        assert set(item) == {"id", "input", "category", "expected_proposal"}
        metadata = _metadata(item["expected_proposal"], item["input"])
        assert prompt_proposal_from_metadata(metadata) is not None, item["id"]
        counts[example_decision_name(metadata)] += 1
        parsed = CommandParser.parse_product(json.dumps(item["expected_proposal"]))
        assert parsed.status in (ToolEnvelopeStatus.VALID, ToolEnvelopeStatus.NO_TOOL)
    assert set(counts) == AGENT_ACTION_CONTRACTS.tool_names() | {"respond_to_user"}
    assert all(counts[name] >= 4 for name in AGENT_ACTION_CONTRACTS.tool_names())
    assert counts["respond_to_user"] >= 12
    assert len({item["input"].strip().casefold() for item in items}) == len(items)
    assert not any(item["category"] == "contextual_parameter" for item in items)
    assert all(
        not any("\u3400" <= char <= "\u9fff" for char in item["input"])
        for item in items
    )
    assert (
        sum(
            item["category"]
            in {"response_missing_parameter", "response_partial_parameter"}
            for item in items
        )
        == 7
    )


@pytest.mark.parametrize(
    "example_id,missing_fields",
    [
        ("apply_bandpass_filter_missing_01", ("lower", "upper", "cutoff")),
        ("apply_bandpass_filter_partial_low_01", ("upper", "cutoff")),
        ("apply_bandpass_filter_partial_high_01", ("lower", "cutoff")),
        ("apply_notch_filter_missing_01", ("notch", "frequency")),
        ("resample_data_missing_01", ("sampling rate", "hz")),
        ("set_reference_missing_01", ("reference", "method", "channel")),
        ("normalize_data_missing_01", ("method", "z-score", "min-max")),
    ],
)
def test_missing_parameter_answers_name_every_missing_field(
    gold_set, example_id, missing_fields
):
    row = gold_set[example_id]
    assert row["category"] in {
        "response_missing_parameter",
        "response_partial_parameter",
    }
    answer = _answer(row)
    assert "complete operation" in answer
    message = row["expected_proposal"]["parameters"]["message"].casefold()
    question, separator, restatement = message.partition("?")
    assert separator, example_id
    assert all(field in question for field in missing_fields), example_id
    assert "complete operation" in restatement, example_id


@pytest.mark.parametrize(
    "example_id,operation",
    [
        ("respond_prohibition_05", "notch"),
        ("respond_prohibition_07", "bandpass"),
        ("respond_prohibition_08", "resample"),
        ("respond_prohibition_09", "reference"),
        ("respond_prohibition_10", "normalize"),
    ],
)
def test_each_direct_operation_has_a_prohibition_only_response(
    gold_set, example_id, operation
):
    row = gold_set[example_id]
    assert row["category"] == "response_prohibition"
    assert "do not" in row["input"].casefold()
    assert operation in row["input"].casefold()
    message = _answer(row).casefold()
    assert "will not" in message
    assert operation in message


@pytest.mark.parametrize(
    "topic", ["bandpass", "notch", "resample", "reference", "normalize"]
)
def test_fixed_definition_examples_remain_nonexecuting_explanations(gold_set, topic):
    row = gold_set[f"respond_definition_{topic}_01"]
    assert row["category"] == "response_definition"
    assert _answer(row).strip()


@pytest.mark.parametrize(
    "example_id",
    [
        "apply_bandpass_filter_09",
        "apply_notch_filter_09",
        "resample_data_08",
        "normalize_data_08",
    ],
)
def test_compound_requests_teach_choice_not_partial_execution(gold_set, example_id):
    row = gold_set[example_id]
    message = _answer(row)
    assert "first" in message
    assert "?" in message
    assert row["category"] == "response_compound_request"
