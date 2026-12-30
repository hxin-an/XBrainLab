from dataclasses import replace

import pytest

from XBrainLab.backend.load_data.review import ValidationDecision
from XBrainLab.ui.dialogs.dataset.review_import_presenter import (
    SubmissionFacts,
    SubmissionProjection,
    adapt_serialized_validation_decision,
    eeg_data_summary,
    internal_label_placement_summary,
    label_source_summary,
    project_submission,
    recipe_note,
)
from XBrainLab.ui.dialogs.dataset.review_presenter import (
    compact_review_rows,
)

_PLACEMENT_BLOCKER = {
    "target_step": "Match Labels",
    "issue": "Label placement is unresolved.",
    "impact": "The import cannot be applied.",
    "next_action": "Resolve the label placement.",
    "severity": "blocked",
}


def _review(decision, **payload):
    return SubmissionFacts(
        validation=adapt_serialized_validation_decision(
            {"decision": decision, **payload}
        ),
        resource_blocked=False,
        has_unresolved_required_decisions=False,
        has_complete_remap_choices=False,
        event_values_ready_for_recheck=False,
        interpretation_choices_ready_for_recheck=False,
    )


def test_typed_validation_decision_projects_authoritative_action_targets():
    decision = ValidationDecision(
        candidate_id="candidate-1",
        decision="needs_confirmation",
        action_items=[
            {
                "target_step": "Review Metadata",
                "issue": "Confirm subject metadata.",
                "impact": "The recording may be grouped under the wrong subject.",
                "next_action": "Review the subject value.",
                "severity": "needs_confirmation",
            }
        ],
    )

    contract = adapt_serialized_validation_decision(decision.to_dict())

    assert contract.is_valid is True
    assert contract.decision == "needs_confirmation"
    assert contract.contract_errors == ()
    assert contract.action_items[0].issue == "Confirm subject metadata."
    assert [item.target_step for item in contract.action_items] == ["Review Metadata"]
    assert contract.blocking_action_targets == frozenset()


@pytest.mark.parametrize("decision", ["needs_confirmation", "blocked"])
def test_actionable_decision_without_typed_action_items_fails_closed(decision: str):
    facts = replace(_review(decision), interpretation_choices_ready_for_recheck=True)

    assert facts.validation.is_valid is False
    assert facts.validation.contract_errors
    assert project_submission(facts) == SubmissionProjection(
        can_submit_for_backend_review=False,
        recheck_kind=None,
    )


def test_needs_confirmation_decision_with_blocked_action_fails_closed():
    contract = adapt_serialized_validation_decision(
        {
            "decision": "needs_confirmation",
            "action_items": [
                {
                    "target_step": "Load Labels",
                    "issue": "Label source is missing.",
                    "impact": "The import cannot be applied.",
                    "next_action": "Load labels.",
                    "severity": "blocked",
                },
                {
                    "target_step": "Match Labels",
                    "issue": "Confirm label placement.",
                    "impact": "The placement needs review.",
                    "next_action": "Review label placement.",
                    "severity": "needs_confirmation",
                },
            ],
        }
    )

    assert contract.is_valid is False
    assert "needs_confirmation decision contains a blocked action item" in (
        contract.contract_errors
    )


_SAFE = _review("safe", action_items=[])
_BLOCKED = _review("blocked", action_items=[_PLACEMENT_BLOCKER])
_REMAP = replace(_BLOCKED, has_complete_remap_choices=True)
_EVENTS = replace(_BLOCKED, event_values_ready_for_recheck=True)
_EDITS = replace(_BLOCKED, interpretation_choices_ready_for_recheck=True)
_DENIED = SubmissionProjection(can_submit_for_backend_review=False, recheck_kind=None)


@pytest.mark.parametrize(
    ("review", "expected"),
    [
        pytest.param(_SAFE, SubmissionProjection(True, None), id="safe"),
        pytest.param(_BLOCKED, _DENIED, id="no-remap"),
        pytest.param(_REMAP, SubmissionProjection(True, "remap"), id="replacements"),
        pytest.param(_EVENTS, SubmissionProjection(True, "event_values"), id="events"),
        pytest.param(
            _EDITS, SubmissionProjection(True, "interpretation_choices"), id="edits"
        ),
    ],
)
def test_project_submission_owns_submission_and_confirmation_truth(review, expected):
    assert project_submission(review) == expected
    unresolved = replace(review, has_unresolved_required_decisions=True)
    # Only replacement files may be rechecked before required choices are resolved.
    assert project_submission(unresolved) == (
        expected if expected.recheck_kind == "remap" else _DENIED
    )


@pytest.mark.parametrize("review", [_SAFE, _BLOCKED, _REMAP, _EVENTS, _EDITS])
def test_project_submission_never_submits_a_resource_blocker(review):
    assert project_submission(replace(review, resource_blocked=True)) == _DENIED


def test_eeg_data_summary_keeps_scope_and_preview_separate():
    assert (
        eeg_data_summary(
            selected_names=["A01T.gdf", "A02T.gdf"],
            file_count=2,
            preview_text="A01T.gdf, A02T.gdf",
        )
        == "2 EEG files · A01T.gdf, A02T.gdf"
    )


def test_optional_metadata_review_row_is_suppressed():
    optional = (
        "Review Metadata",
        "Task metadata is missing",
        "Optional task metadata is unavailable.",
        "Review metadata if needed.",
    )
    required = ("Review Metadata", "Subject missing", "a.gdf", "Edit metadata")
    label = ("Match Labels", "Class missing", "a.gdf", "Check labels")
    assert compact_review_rows([optional]) == []
    assert compact_review_rows([optional, label, required, required]) == [
        label,
        (
            "Review Metadata",
            "Review metadata",
            "Required fields need review: subject.\n1 files affected: a.gdf",
            "Review the metadata table.",
        ),
    ]


def test_label_source_summary_distinguishes_internal_and_loaded_sources():
    assert (
        label_source_summary(
            source_mode="internal_events",
            internal_candidate_count=4,
            active_carrier_count=0,
            has_bids_events=False,
            has_extra_sources=False,
        )
        == "Labels inside EEG files · 4 events"
    )
    assert (
        label_source_summary(
            source_mode="label_files",
            internal_candidate_count=0,
            active_carrier_count=2,
            has_bids_events=False,
            has_extra_sources=True,
        )
        == "Loaded label files · 2 files · includes added label source"
    )


def test_internal_label_placement_summary_and_recipe_note():
    assert (
        internal_label_placement_summary(selected_class_count=4, event_role_count=0)
        == "4 EEG events selected as class labels"
    )
    assert recipe_note() == ("Reuse import settings")
