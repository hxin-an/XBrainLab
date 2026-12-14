"""Current admission keeps all 20 historical single-turn queries unchanged."""

import json
from pathlib import Path

import pytest

from XBrainLab.llm.agent.assembler import ContextAssembler
from XBrainLab.llm.rag.config import RAGConfig


@pytest.mark.parametrize(
    "extra_context",
    [{"pending_request": object()}, {"history": []}],
    ids=["pending_request", "history"],
)
def test_single_turn_query_cannot_accept_past_draft_values(extra_context):
    assert ContextAssembler.retrieval_query("30 Hz.") == "30 Hz."
    with pytest.raises(TypeError, match=next(iter(extra_context))):
        ContextAssembler.retrieval_query("30 Hz.", **extra_context)


def test_current_labels_reference_only_current_corpus_and_real_query():
    corpus_ids = {
        row["id"] for row in json.loads(RAGConfig.get_gold_set_path().read_text())
    }
    fixture = json.loads(
        Path(__file__).with_name("retrieval_admission_cases_v5.json").read_bytes()
    )
    assert fixture["version"] == 5
    assert fixture["corpus_sha256"] == RAGConfig.GOLD_SET_SHA256
    for topic, number in (
        ("bandpass", 7),
        ("resample", 8),
        ("reference", 9),
        ("normalize", 10),
    ):
        assert f"respond_prohibition_{number:02}" in fixture["acceptable_sets"][topic]
    assert all(set(ids) <= corpus_ids for ids in fixture["acceptable_sets"].values())
    for split in ("calibration", "review"):
        assert len(fixture[split]) == 10
        assert sum(case["family"] == "unrelated" for case in fixture[split]) == 2
        for case in fixture[split]:
            assert len(case["user_turns"]) == 1
            assert (
                ContextAssembler.retrieval_query(case["user_turns"][0])
                == case["user_turns"][0]
            )
