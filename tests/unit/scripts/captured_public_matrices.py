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
    report, validate, workflow_field
):
    source = Path(report).read_bytes()
    assert validate(json.loads(source)) is None
    for damage in (
        "missing-case",
        "duplicate-case",
        "missing-stage",
        "failed-stage",
        "zero-recordings",
        "wrong-denominator",
        "wrong-source",
        "empty-inventory",
        "forged-observation",
        "unverified-fixture",
        "contradictory-facts",
        "forged-sample-count",
        "borrowed-facts",
        "unverified-generated",
        "missing-detail",
        "bad-detail",
    ):
        payload = json.loads(source)
        workflow = payload[workflow_field]
        cases = workflow["cases"]
        if damage == "missing-case":
            cases.pop()
        elif damage == "duplicate-case":
            cases.append(cases[0])
        elif damage == "missing-stage":
            del cases[0]["stages"]["apply"]
        elif damage == "failed-stage":
            cases[0]["stages"]["apply"]["ok"] = False
        elif damage == "zero-recordings":
            cases[0]["observations"]["raw_file_count"] = 0
        elif damage == "wrong-denominator":
            workflow["summary"]["required_case_count"] = 1
        elif damage == "wrong-source":
            cases[0]["source_entry"] = "a-different-recording.gdf"
        elif damage == "unverified-generated":
            generated = next(
                c for c in cases if c["evidence_scope"] == "generated_contract"
            )
            generated["fixture_evidence"]["status"] = "verified"
        elif damage in {
            "unverified-fixture",
            "contradictory-facts",
            "forged-sample-count",
            "borrowed-facts",
        }:
            public = next(
                c for c in cases if c["case_id"] == "public_physionet_rest_edf"
            )
            if damage == "unverified-fixture":
                public["fixture_evidence"]["status"] = "invalid"
            elif damage == "contradictory-facts":
                public["fixture_facts"]["mismatches"] = ["EEG length mismatch"]
            elif damage == "forged-sample-count":
                public["fixture_facts"]["sample_count"] += 1
            else:
                public["fixture_facts"]["case_id"] = "public_physionet_motor_edf"
        elif damage == "empty-inventory":
            payload["rows"].clear()
        elif damage == "forged-observation":
            if workflow_field == "real_workflows":
                payload["summary"]["case_count"] = 0
            else:
                for row in payload["strict_validation"]["requirements"]:
                    row["observed"] = "none"
        elif workflow_field == "real_workflows":
            if damage == "missing-detail":
                payload["rows"].pop()
            else:
                payload["rows"][0]["role"] = "unobserved role"
        else:
            requirements = payload["strict_validation"]["requirements"]
            if damage == "missing-detail":
                requirements.pop()
            else:
                requirements[0]["ok"] = False
        assert validate(payload), (report, damage)
