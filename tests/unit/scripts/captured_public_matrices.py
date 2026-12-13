"""Run after the public dataset CI producer, against its actual two JSON files."""

import json
from pathlib import Path

import pytest

from scripts.dev.verify_required_ci_artifacts import (
    _dataset_matrix_failure,
    _format_matrix_failure,
)


@pytest.mark.parametrize(
    ("report", "validate", "workflow_field"),
    [
        (
            "data-interpretation-format-matrix.json",
            _format_matrix_failure,
            "real_workflows",
        ),
        (
            "dataset-validation-matrix.json",
            _dataset_matrix_failure,
            "data_interpretation_workflows",
        ),
    ],
)
def test_matrix_reader_rejects_damage_to_the_published_report(
    report, validate, workflow_field, monkeypatch
):
    payload = json.loads(Path(report).read_bytes())
    assert validate(payload) is None
    workflow = payload[workflow_field]
    cases = workflow["cases"]
    first = cases[0]
    stages = first["stages"]
    public = next(c for c in cases if c["case_id"] == "public_physionet_rest_edf")
    generated = next(c for c in cases if c["evidence_scope"] == "generated_contract")
    facts = public["fixture_facts"]

    def reject(record, field, damaged):
        with monkeypatch.context() as patch:
            patch.setitem(record, field, damaged)
            assert validate(payload), (report, field, damaged)

    reject(workflow, "cases", cases[:-1])
    reject(workflow, "cases", [*cases, first])
    reject(first, "stages", {k: v for k, v in stages.items() if k != "apply"})
    reject(stages["apply"], "ok", False)
    reject(first["observations"], "validation_decision", "blocked")
    reject(first["observations"], "blocked_reasons", ["fatal"])
    reject(first["observations"], "raw_file_count", 0)
    reject(first["observations"], "applied_interpretation", "false")
    reject(first["observations"], "raw_file_count", True)
    reject(first["observations"], "eeg_file_count", 1.0)
    reject(generated["observations"], "label_carrier_count", True)
    reject(public["observations"], "source_event_count", True)
    motor = next(c for c in cases if c["case_id"] == "public_physionet_motor_edf")
    reject(motor["observations"], "run_event_mapping_count", True)
    reject(workflow["summary"], "required_case_count", 1)
    reject(workflow["summary"], "all_required_passed", 1)
    reject(first, "source_entry", "a-different-recording.gdf")
    reject(generated["fixture_evidence"], "status", "verified")
    reject(public["fixture_evidence"], "status", "invalid")
    reject(facts, "mismatches", ["EEG length mismatch"])
    reject(facts, "sample_count", facts["sample_count"] + 1)
    reject(facts, "case_id", "public_physionet_motor_edf")
    reject(payload, "rows", [])
    if workflow_field == "real_workflows":
        reject(payload["summary"], "case_count", 0)
        reject(payload["strict_validation"], "synthetic_capabilities_match", 1)
        reject(payload, "rows", payload["rows"][:-1])
        reject(payload["rows"][0], "role", "unobserved role")
    else:
        strict = payload["strict_validation"]
        requirements = strict["requirements"]
        reject(
            strict, "requirements", [{**r, "observed": "none"} for r in requirements]
        )
        reject(strict, "requirements", requirements[:-1])
        reject(requirements[0], "ok", False)
        reject(requirements[0], "ok", 1)

    reviewed = next(c for c in cases if c["case_id"] == "public_sccn_eeglab")
    observations = reviewed["observations"]
    reject(observations["reviewed_choice_signature"], "not_label_event_codes", ["rt"])
    reject(observations, "reviewed_choice_expected", {})
    reject(observations, "reviewed_choice_preserved", 1)
    reject(reviewed, "reviewed_choice_preserved", 1)
    reject(observations, "reviewed_evidence_tier", "supervised")
    reject(
        reviewed,
        "observations",
        {
            **observations,
            "reviewed_choice_expected": {},
            "reviewed_choice_signature": {},
        },
    )
    bids = next(c for c in cases if c["case_id"] == "public_mne_bids_eeg")
    decisions = bids["observations"]["reviewed_choice_signature"]["value_decisions"]
    reject(decisions["start_experiment"], "keep_event", 0)
