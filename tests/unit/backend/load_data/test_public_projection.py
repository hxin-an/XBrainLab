"""Bounded public projections for Data Interpretation review payloads."""

from __future__ import annotations

import json
from dataclasses import asdict

from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
)
from XBrainLab.backend.load_data.metadata import metadata_for_file
from XBrainLab.backend.load_data.public_projection import (
    PUBLIC_EVIDENCE_PREVIEW_LIMIT,
    project_bids_review,
    project_interpretation_candidate,
    project_label_carrier_plan,
)
from XBrainLab.backend.load_data.recipe import (
    ImportRecipe,
    load_import_recipe,
)


def _rows(count: int) -> list[dict[str, object]]:
    return [{"row": index, "value": f"value-{index}"} for index in range(count)]


def test_candidate_public_projection_preserves_serialized_output(tmp_path) -> None:
    rows = _rows(30)
    candidate = InterpretationCandidate(
        candidate_id="candidate",
        scan_id="scan",
        source_path=str(tmp_path),
        source_kind="bids",
        metadata=[
            metadata_for_file(tmp_path / "sub-01_task-rest_eeg.vhdr", tmp_path, "bids")
        ],
        bids={"event_validation": {"runs": [{"row_evidence": rows, "issues": rows}]}},
        choices={"nested": {"tuple": ("onset", ["Target"])}},
        label_carrier_plan=[
            {
                "selected_anchor_stats": {"min": 0, "value_counts": {"0": 1}},
                "event_code_label_counts": {"0": {"Target": 1}},
                "label_field_recommendation_details": {
                    "evidence": {"sampled_row_counts": list(range(30))}
                },
            }
        ],
    )
    expected = project_interpretation_candidate(asdict(candidate))

    actual = candidate.to_public_dict()

    assert actual == expected
    assert json.dumps(actual) == json.dumps(expected)
    assert actual["metadata"][0]["subject"]["value"] == "01"
    assert actual["choices"]["nested"]["tuple"] == ["onset", ["Target"]]
    actual["choices"]["nested"]["tuple"][1].append("changed")
    actual["metadata"][0]["subject"]["recipe_trace"].append("changed")
    actual["bids"]["event_validation"]["runs"][0]["issues"][0]["value"] = "changed"
    assert candidate.choices["nested"]["tuple"][1] == ["Target"]
    assert "changed" not in candidate.metadata[0].subject.recipe_trace
    assert rows[0]["value"] == "value-0"
    assert (
        candidate.to_dict()["bids"]["event_validation"]["runs"][0]["row_evidence"]
        == rows
    )


def test_candidate_public_projection_detaches_retained_mutable_leaf() -> None:
    payload = bytearray(b"retained")
    candidate = InterpretationCandidate(
        candidate_id="candidate",
        scan_id="scan",
        source_path="/data",
        source_kind="folder",
        choices={"payload": payload},
    )

    actual = candidate.to_public_dict()

    assert actual == project_interpretation_candidate(asdict(candidate))
    actual["choices"]["payload"][0] = 0
    assert payload == bytearray(b"retained")


def test_candidate_public_projection_never_copies_discarded_event_rows() -> None:
    class UnvisitedRows(list):
        def __iter__(self):
            raise AssertionError("Public projection traversed discarded event rows")

        def __deepcopy__(self, memo):
            raise AssertionError("Public projection copied discarded event rows")

    class UnvisitedCounts(dict):
        def items(self):
            raise AssertionError("Public projection traversed discarded counts")

        def __deepcopy__(self, memo):
            raise AssertionError("Public projection copied discarded counts")

    candidate = InterpretationCandidate(
        candidate_id="candidate",
        scan_id="scan",
        source_path="/data",
        source_kind="bids",
        bids={
            "event_validation": {
                "runs": [
                    {
                        "row_evidence": UnvisitedRows(_rows(1000)),
                        "unknown_duration_rows": UnvisitedRows(_rows(3)),
                        "excluded_rows": UnvisitedRows(_rows(2)),
                    }
                ]
            }
        },
        label_carrier_plan=[
            {
                "event_code_label_counts": UnvisitedCounts({"1": {"Target": 1000}}),
                "selected_anchor_stats": {
                    "numeric_count": 1000,
                    "value_counts": UnvisitedCounts({"1": 1000}),
                },
            }
        ],
    )

    actual = candidate.to_public_dict()

    [run] = actual["bids"]["event_validation"]["runs"]
    assert run == {
        "row_evidence_count": 1000,
        "unknown_duration_row_count": 3,
        "excluded_row_count": 2,
    }
    assert actual["label_carrier_plan"] == [
        {"selected_anchor_stats": {"numeric_count": 1000}}
    ]


def test_label_carrier_projection_bounds_row_level_evidence() -> None:
    count = PUBLIC_EVIDENCE_PREVIEW_LIMIT + 20
    [projected] = project_label_carrier_plan(
        [
            {
                "path": "/data/events.tsv",
                "selected_label_field": "value",
                "selected_anchor_stats": {
                    "row_count": count,
                    "numeric_count": count,
                    "min": 0.0,
                    "max": float(count - 1),
                    "value_counts": {str(index): 1 for index in range(count)},
                },
                "event_code_label_counts": {
                    str(index): {"class": 1} for index in range(count)
                },
                "placement_reviews": {
                    "event_code": {
                        "method": "event_code",
                        "missing_codes": [str(index) for index in range(count)],
                        "code_mappings": _rows(count),
                    }
                },
                "bids_event_review": {
                    "row_evidence": _rows(count),
                    "placement": {
                        "unknown_duration_rows": _rows(count),
                        "excluded_rows": _rows(count),
                    },
                },
            }
        ]
    )

    assert "value_counts" not in projected["selected_anchor_stats"]
    assert "event_code_label_counts" not in projected
    assert "row_evidence" not in projected["bids_event_review"]
    assert projected["bids_event_review"]["row_evidence_count"] == count
    placement = projected["bids_event_review"]["placement"]
    assert "unknown_duration_rows" not in placement
    assert placement["unknown_duration_row_count"] == count
    assert "excluded_rows" not in placement
    assert placement["excluded_row_count"] == count
    event_code = projected["placement_reviews"]["event_code"]
    assert event_code["missing_code_count"] == count
    assert len(event_code["missing_codes"]) == PUBLIC_EVIDENCE_PREVIEW_LIMIT
    assert event_code["code_mapping_count"] == count
    assert len(event_code["code_mappings"]) == PUBLIC_EVIDENCE_PREVIEW_LIMIT


def test_bids_projection_keeps_aggregate_counts_without_full_rows() -> None:
    count = PUBLIC_EVIDENCE_PREVIEW_LIMIT + 5
    projected = project_bids_review(
        {
            "is_bids": True,
            "event_validation": {
                "runs": [
                    {
                        "file": "/data/sub-01_eeg.set",
                        "row_evidence": _rows(count),
                        "placement": {
                            "usable_event_count": count,
                            "unknown_duration_rows": _rows(count),
                            "excluded_rows": _rows(2),
                        },
                    }
                ]
            },
        }
    )

    [run] = projected["event_validation"]["runs"]
    assert run["file"] == "/data/sub-01_eeg.set"
    assert "row_evidence" not in run
    assert run["row_evidence_count"] == count
    assert run["placement"]["usable_event_count"] == count
    assert run["placement"]["unknown_duration_row_count"] == count
    assert run["placement"]["excluded_row_count"] == 2


def test_bids_projection_bounds_row_level_issues_without_losing_issue_count() -> None:
    count = PUBLIC_EVIDENCE_PREVIEW_LIMIT + 20
    issues = [
        {
            "code": "value_decision_unresolved",
            "row": index,
            "message": "selected label has no complete semantic decision",
        }
        for index in range(count)
    ]

    projected = project_bids_review(
        {
            "event_validation": {
                "runs": [
                    {
                        "event_count": count,
                        "issues": issues,
                    }
                ]
            }
        }
    )

    [run] = projected["event_validation"]["runs"]
    assert run["issue_count"] == count
    assert run["issues"] == issues[:PUBLIC_EVIDENCE_PREVIEW_LIMIT]
    assert project_bids_review(projected) == projected


def test_public_recipe_projects_bids_event_rows_without_touching_identity() -> None:
    count = PUBLIC_EVIDENCE_PREVIEW_LIMIT + 5
    recipe = ImportRecipe(
        recipe_id="bids-recipe",
        interpretation_id="interpretation-1",
        source_path="/data",
        source_kind="bids",
        bids={
            "is_bids": True,
            "event_validation": {"runs": [{"row_evidence": _rows(count)}]},
        },
        content_identity={"/data/events.tsv": {"sha256": "source-owned"}},
    )

    public = recipe.to_public_dict()

    [run] = public["bids"]["event_validation"]["runs"]
    assert "row_evidence" not in run
    assert run["row_evidence_count"] == count
    assert public["content_identity"] == recipe.content_identity


def test_candidate_projection_publishes_bids_recommendation_details_once() -> None:
    run_count = 80
    sampled_counts = list(range(run_count))
    recommendation = {
        "field": "value",
        "source": "bids_multi_run_evidence",
        "reason_code": "value_has_described_classes",
        "facts": {"selected_run_count": run_count},
    }
    rows = [
        {
            "path": f"/data/sub-01_task-P300_run-{run:02d}_events.tsv",
            "label_field_recommendation": dict(recommendation),
        }
        for run in range(run_count)
    ]
    rows[0]["label_field_recommendation_details"] = {
        "reason_code": "value_has_described_classes",
        "facts": {"selected_run_count": run_count},
        "evidence": {
            "sampled_row_counts": sampled_counts,
            "sampled_row_counts_total": run_count,
        },
    }

    projected = project_interpretation_candidate(
        {
            "source_kind": "bids",
            "bids": {"is_bids": True},
            "label_carrier_plan": rows,
        }
    )
    serialized = json.dumps(projected, sort_keys=True)

    details = projected["bids"]["label_field_recommendation_details"]
    evidence = details["evidence"]
    assert evidence["sampled_row_counts_sample_limit"] == 12
    assert evidence["sampled_row_counts_total"] == run_count
    assert evidence["sampled_row_counts_truncated"] == run_count - 12
    assert len(evidence["sampled_row_counts"]) == 12
    assert all(
        "label_field_recommendation_details" not in row
        for row in projected["label_carrier_plan"]
    )
    assert serialized.count('"label_field_recommendation_details"') == 1
    assert len(serialized.encode("utf-8")) < 60_000


def test_label_carrier_projection_is_idempotent_for_empty_bounded_evidence() -> None:
    original = [
        {
            "placement_reviews": {
                "event_code": {
                    "missing_codes": [],
                    "conflict_codes": [],
                    "duplicate_codes": [],
                    "code_mappings": [],
                    "unlabeled_eeg_events": [],
                }
            }
        }
    ]

    projected = project_label_carrier_plan(original)

    assert project_label_carrier_plan(projected) == projected
    assert projected[0]["placement_reviews"]["event_code"] == {
        "missing_code_count": 0,
        "missing_codes": [],
        "conflict_code_count": 0,
        "conflict_codes": [],
        "duplicate_code_count": 0,
        "duplicate_codes": [],
        "code_mapping_count": 0,
        "code_mappings": [],
        "unlabeled_eeg_event_count": 0,
        "unlabeled_eeg_events": [],
    }


def test_recipe_persistence_keeps_bounded_evidence_while_replay_choices_remain(
    tmp_path,
) -> None:
    evidence = [{"code": str(index)} for index in range(20)]
    row_evidence = [{"row": index} for index in range(20)]
    recipe = ImportRecipe(
        recipe_id="recipe-full-evidence",
        interpretation_id="interpretation-1",
        source_path="/data",
        source_kind="folder",
        label_carrier_plan=[
            {
                "path": "/data/events.tsv",
                "selected_label_field": "trial_type",
                "selected_anchor": "onset",
                "placement_reviews": {
                    "event_code": {
                        "code_mappings": evidence,
                        "row_evidence": row_evidence,
                    }
                },
            }
        ],
    )
    target = tmp_path / "recipe.json"

    recipe.write_json(str(target))
    loaded = load_import_recipe(str(target))
    public = recipe.to_public_dict()

    assert loaded.recipe_id == recipe.recipe_id
    persisted_review = loaded.label_carrier_plan[0]["placement_reviews"]["event_code"]
    assert persisted_review["code_mapping_count"] == len(evidence)
    assert persisted_review["code_mappings"] == evidence[:PUBLIC_EVIDENCE_PREVIEW_LIMIT]
    assert persisted_review["row_evidence_count"] == len(row_evidence)
    assert "row_evidence" not in persisted_review
    public_review = public["label_carrier_plan"][0]["placement_reviews"]["event_code"]
    assert public_review["code_mapping_count"] == 20
    assert public_review["code_mappings"] == evidence[:PUBLIC_EVIDENCE_PREVIEW_LIMIT]
    assert public_review["row_evidence_count"] == 20
    assert "row_evidence" not in public_review
    assert public["label_carrier_plan"][0]["selected_anchor"] == "onset"


def test_public_review_preserves_label_named_like_private_evidence():
    label = "event_code_label_counts"
    decisions = {label: {"use_as_class": True, "class_name": "Left"}}
    row = {
        "path": "events.tsv",
        "value_decisions": decisions,
        "label_value_counts": {label: 2},
        "event_code_label_counts": {"1": {label: 2}},
    }
    candidate = InterpretationCandidate(
        candidate_id="candidate",
        scan_id="scan",
        source_path="/data",
        source_kind="folder",
        class_map={label: "Left"},
        label_carrier_plan=[row],
        choices={
            "label_carrier_choices": {"events.tsv": {"value_decisions": decisions}}
        },
    )
    public = candidate.to_public_dict()
    assert public["choices"] == candidate.choices
    assert public["class_map"] == candidate.class_map
    assert public["label_carrier_plan"] == project_label_carrier_plan([row])
    [carrier] = public["label_carrier_plan"]
    assert carrier["value_decisions"] == decisions
    assert carrier["label_value_counts"] == {label: 2}
    assert "event_code_label_counts" not in carrier
