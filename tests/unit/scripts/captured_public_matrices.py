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
    by_id = {case["case_id"]: case for case in cases}
    first = cases[0]
    stages = first["stages"]
    public = by_id["public_physionet_rest_edf"]
    generated = next(c for c in cases if c["evidence_scope"] == "generated_contract")
    facts = public["fixture_facts"]

    def reject_each(record, **changes):
        # Keep each corruption isolated, including bool/int substitutions.
        for field, damaged in changes.items():
            with monkeypatch.context() as patch:
                patch.setitem(record, field, damaged)
                assert validate(payload), (report, field, damaged)

    reject_each(workflow, cases=cases[:-1])
    reject_each(workflow, cases=[*cases, first])
    reject_each(first, stages={k: v for k, v in stages.items() if k != "apply"})
    reject_each(stages["apply"], ok=False)
    reject_each(
        first["observations"],
        validation_decision="blocked",
        blocked_reasons=["fatal"],
        raw_file_count=0,
        applied_interpretation="false",
    )
    reject_each(first["observations"], raw_file_count=True, eeg_file_count=1.0)
    reject_each(generated["observations"], label_carrier_count=True)
    reject_each(public["observations"], source_event_count=True)
    motor = by_id["public_physionet_motor_edf"]
    reject_each(motor["observations"], run_event_mapping_count=True)
    reject_each(workflow["summary"], required_case_count=1, all_required_passed=1)
    reject_each(first, source_entry="a-different-recording.gdf")
    reject_each(generated["fixture_evidence"], status="verified")
    reject_each(public["fixture_evidence"], status="invalid")
    reject_each(
        facts,
        mismatches=["EEG length mismatch"],
        sample_count=facts["sample_count"] + 1,
        case_id="public_physionet_motor_edf",
    )
    reject_each(payload, rows=[])
    strict = payload["strict_validation"]
    if workflow_field == "real_workflows":
        reject_each(payload["summary"], case_count=0)
        reject_each(strict, synthetic_capabilities_match=1)
        reject_each(payload, rows=payload["rows"][:-1])
        reject_each(payload["rows"][0], role="unobserved role")
    else:
        requirements = strict["requirements"]
        reject_each(
            strict, requirements=[{**r, "observed": "none"} for r in requirements]
        )
        reject_each(strict, requirements=requirements[:-1])
        reject_each(requirements[0], ok=False)
        reject_each(requirements[0], ok=1)

    reviewed = by_id["public_sccn_eeglab"]
    observations = reviewed["observations"]
    reject_each(observations["reviewed_choice_signature"], not_label_event_codes=["rt"])
    reject_each(observations, reviewed_choice_expected={}, reviewed_choice_preserved=1)
    reject_each(reviewed, reviewed_choice_preserved=1)
    reject_each(observations, reviewed_evidence_tier="supervised")
    reject_each(
        reviewed,
        observations={
            **observations,
            "reviewed_choice_expected": {},
            "reviewed_choice_signature": {},
        },
    )
    bids = by_id["public_mne_bids_eeg"]
    decisions = bids["observations"]["reviewed_choice_signature"]["value_decisions"]
    reject_each(decisions["start_experiment"], keep_event=0)
