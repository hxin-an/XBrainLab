"""Candidate selection and reviewed labels."""

from pathlib import Path

import pytest

from tests.unit.backend.load_data.candidate_fixtures import (
    _bids_runs,
    _candidate,
    _class_value_decision,
    _events_scan,
    _mi_run,
    _recordings,
    _scan,
)
from tests.unit.backend.load_data.interpretation_fixtures import (
    write_bids_levels,
)
from XBrainLab.backend.load_data import (
    internal_events as data_interpretation_internal_events,
)
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
    build_interpretation_candidate,
)
from XBrainLab.backend.load_data.review import (
    build_interpretation_preview,
    validate_interpretation_candidate,
)


def test_build_interpretation_candidate_applies_user_choices_and_recipe_trace(
    tmp_path,
):
    events = tmp_path / "sub-01_task-mi_events.tsv"
    events.write_text("onset\ttrial_type\n0\tleft\n", encoding="utf-8")
    candidate = _candidate(
        _events_scan(events, label_carrier_sources={str(events): "auto"}),
        choices={
            "metadata_overrides": {
                "sub-01_task-mi_raw.fif": {"subject": "S01"},
            },
            "event_roles": {"trial_type": "class cue"},
            "label_carrier_choices": {
                str(events): {
                    "label_field": "trial_type",
                    "value_decisions": {
                        "left": _class_value_decision("0"),
                    },
                },
            },
        },
    )

    assert isinstance(candidate, InterpretationCandidate)
    assert candidate.metadata[0].subject.value == "S01"
    assert candidate.metadata[0].subject.source == "user_override"
    assert candidate.event_roles["trial_type"] == "class cue"
    assert candidate.class_map == {"left": "0"}
    assert candidate.class_map_source == "value_decisions"
    assert not any(
        "subject metadata" in item.casefold() for item in candidate.confirmation_items
    )
    assert "choices:metadata_overrides" in candidate.recipe_trace
    assert "choices:class_map" not in candidate.recipe_trace
    assert "choices:event_roles" in candidate.recipe_trace
    assert "choices:label_carriers" in candidate.recipe_trace


def test_build_interpretation_candidate_recomputes_bids_scope_for_selected_files(
    tmp_path,
):
    layout = []
    for run, side in (("1", "left"), ("2", "right")):
        stem = f"sub-01_task-mi_run-{run}"
        events = tmp_path / f"{stem}_events.tsv"
        events.write_text(
            f"onset\tduration\ttrial_type\n0\t0\t{side}\n", encoding="utf-8"
        )
        layout.append(
            _mi_run(
                tmp_path / f"{stem}_raw.fif",
                events,
                run=run,
                channels=f"/data/{stem}_channels.tsv",
            )
        )
    selected_file = str(tmp_path / "sub-01_task-mi_run-1_raw.fif")
    selected_events = str(tmp_path / "sub-01_task-mi_run-1_events.tsv")
    original_scope = {
        "eeg_files": [row["file"] for row in layout],
        "events_files": [row["events_file"] for row in layout],
    }
    candidate = _candidate(
        _bids_runs(layout, selected_scope=original_scope),
        choices={
            "selected_eeg_files": [selected_file],
            "label_carrier_choices": {
                selected_events: {"label_field": "trial_type", "anchor": "onset"}
            },
        },
    )

    assert candidate.selected_eeg_files == [selected_file]
    assert candidate.bids["selected_scope"]["eeg_files"] == [selected_file]
    assert candidate.bids["selected_scope"]["events_files"] == [selected_events]
    assert candidate.bids["selected_scope"]["runs"] == ["1"]
    assert candidate.label_carriers == [selected_events]
    assert [row["path"] for row in candidate.label_carrier_plan] == [selected_events]


@pytest.mark.parametrize("skip_labels", [False, True])
def test_bids_candidate_requires_events_unless_labels_explicitly_skipped(skip_labels):
    selected_file = "/data/sub-01_task-mi_run-1_raw.fif"

    candidate = _candidate(
        _bids_runs([_mi_run(selected_file, run="1")], warnings=[]),
        choices={"selected_eeg_files": [selected_file], "skip_labels": skip_labels},
    )

    assert candidate.label_carriers == []
    assert candidate.bids["selected_scope"]["events_files"] == []
    missing_events_reason = (
        "BIDS events.tsv was not found for the selected EEG file(s). "
        "Choose a BIDS run with events.tsv, or return to Import Data for non-BIDS labels."
    )
    assert (missing_events_reason in candidate.blocked_reasons) is not skip_labels
    if skip_labels:
        assert candidate.class_map == {}
        assert candidate.label_carrier_plan == []


def test_candidate_blocks_partial_manual_label_pairing(tmp_path):
    eeg_1 = tmp_path / "sub-01_task-mi_run-1_raw.fif"
    eeg_2 = tmp_path / "sub-01_task-mi_run-2_raw.fif"
    labels = tmp_path / "events.tsv"
    labels.write_text("onset\ttrial_type\n0.5\tleft\n", encoding="utf-8")
    candidate = _candidate(
        _recordings(eeg_1, eeg_2, labels=[labels]),
        choices={
            "label_carrier_choices": {
                str(labels): {
                    "target_file": eeg_2.name,
                    "label_field": "trial_type",
                    "anchor": "onset",
                }
            }
        },
    )

    assert any(
        "Label carrier pairing is incomplete" in reason
        and "sub-01_task-mi_run-1_raw.fif" in reason
        for reason in candidate.blocked_reasons
    )
    preview = build_interpretation_preview(
        preview_id="preview-1",
        candidate=candidate,
    )
    decision = validate_interpretation_candidate(candidate)
    assert decision.decision == "blocked"
    assert any(
        item["target_step"] == "Match Labels"
        and "pairing is incomplete" in item["issue"]
        for item in preview.action_items
    )


@pytest.mark.parametrize(
    "second_run", ["missing-recording", "missing-events", "paired"]
)
def test_bids_candidate_requires_events_only_for_scanned_runs(tmp_path, second_run):
    recordings = [str(tmp_path / f"sub-01_task-mi_run-{run}_raw.fif") for run in (1, 2)]
    layout = []
    for run, recording in enumerate(recordings, start=1):
        if run == 2 and second_run == "missing-recording":
            continue
        path = tmp_path / f"sub-01_task-mi_run-{run}_events.tsv"
        if run == 1 or second_run == "paired":
            path.write_text("onset\ttrial_type\n0.5\tleft\n", encoding="utf-8")
        layout.append(
            {"file": recording, "events_file": str(path) if path.exists() else ""}
        )
    choices = (
        {"selected_eeg_files": recordings} if second_run == "missing-recording" else {}
    )
    candidate = _candidate(_bids_runs(layout), choices=choices)
    errors = [
        reason
        for reason in candidate.blocked_reasons
        if "Label carrier pairing is incomplete" in reason
    ]
    if second_run == "missing-events":
        assert any(Path(recordings[1]).name in reason for reason in errors)
    else:
        assert not errors
    if second_run == "missing-recording":
        assert any(
            Path(recordings[1]).name in reason
            and "not found in the current scan" in reason
            for reason in candidate.blocked_reasons
        )


def test_build_interpretation_candidate_blocks_unresolved_bids_label_values(tmp_path):
    events = tmp_path / "sub-01_task-mi_events.tsv"
    events.write_text(
        "onset\tduration\ttrial_type\n"
        "0.0\t1.0\tleft\n"
        "1.0\t1.0\tright\n"
        "2.0\t1.0\tleft\n",
        encoding="utf-8",
    )

    candidate = _candidate(
        _events_scan(events),
    )

    assert candidate.label_carrier_plan[0]["selected_label_field"] == "trial_type"
    assert candidate.class_map == {}
    assert candidate.class_map_source == ""
    assert candidate.label_carrier_plan[0]["unresolved_values"] == [
        "left",
        "right",
    ]
    assert any("left, right" in reason for reason in candidate.blocked_reasons)
    assert "choices:class_map" not in candidate.recipe_trace


def test_build_interpretation_candidate_excludes_removed_label_carrier(tmp_path):
    removed = tmp_path / "A01T.mat"
    kept = tmp_path / "A02T.mat"
    removed.write_text("removed", encoding="utf-8")
    kept.write_text("kept", encoding="utf-8")

    candidate = _candidate(
        _scan(
            label_carriers=[str(removed), str(kept)],
            label_carrier_sources={
                str(removed): "auto",
                str(kept): "auto",
            },
            bids={"is_bids": False, "events_files": []},
        ),
        choices={"excluded_label_carriers": [str(removed)]},
    )

    assert candidate.label_carriers == [str(kept)]
    assert [item["path"] for item in candidate.label_carrier_plan] == [str(kept)]
    assert "choices:excluded_label_carriers" in candidate.recipe_trace


def test_excluded_label_carrier_full_path_does_not_remove_duplicate_basename(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first" / "events.tsv"
    second = tmp_path / "second" / "events.tsv"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_text("label\nleft\n", encoding="utf-8")
    second.write_text("label\nright\n", encoding="utf-8")
    scan = _scan(
        label_carriers=[str(first), str(second)],
        label_carrier_sources={str(first): "auto", str(second): "auto"},
        bids={"is_bids": False, "events_files": []},
    )

    exact = build_interpretation_candidate(
        candidate_id="candidate-exact",
        scan=scan,
        choices={"excluded_label_carriers": [str(first)]},
    )
    ambiguous_legacy = build_interpretation_candidate(
        candidate_id="candidate-legacy",
        scan=scan,
        choices={"excluded_label_carriers": [first.name]},
    )

    assert exact.label_carriers == [str(second)]
    assert ambiguous_legacy.label_carriers == [str(first), str(second)]


def test_build_interpretation_candidate_uses_bids_levels_as_suggestions_only(tmp_path):
    events = write_bids_levels(tmp_path)

    candidate = _candidate(
        _events_scan(events),
    )

    assert candidate.class_map == {}
    decisions = candidate.label_carrier_plan[0]["value_decisions"]
    assert decisions["left"]["suggested_name"] == "Left hand"
    assert decisions["right"]["suggested_name"] == "Right hand"
    assert decisions["left"]["decision"] == "unresolved"
    assert "choices:class_map" not in candidate.recipe_trace


def test_build_interpretation_candidate_surfaces_bids_events_review_items(tmp_path):
    events = tmp_path / "sub-01_task-mi_events.tsv"
    events.write_text(
        "onset\ttrial_type\tresponse_time\tHED\tchannel\n"
        "0.0\tleft\t0.4\tMotor imagery\tC3\n"
        "1.0\tright\t0.5\tMotor imagery\tC4\n",
        encoding="utf-8",
    )

    candidate = _candidate(
        _events_scan(events),
    )

    plan = candidate.label_carrier_plan[0]
    assert plan["bids_event_columns"] == [
        "onset",
        "trial_type",
        "response_time",
        "HED",
        "channel",
    ]
    assert any("events.json sidecar is missing" in item for item in candidate.warnings)
    assert any("duration column is missing" in item for item in candidate.warnings)


def test_build_interpretation_candidate_previews_mat_label_class_values(tmp_path):
    from scipy.io import savemat

    label_path = tmp_path / "A01T.mat"
    savemat(
        label_path,
        {
            "classlabel": [1, 2, 1, 2],
            "cue_onset": [100, 250, 400, 550],
        },
    )

    candidate = _candidate(
        _scan(
            label_carriers=[str(label_path)],
            bids={"is_bids": False, "events_files": []},
        ),
        choices={
            "label_carrier_choices": {
                str(label_path): {
                    "label_field": "classlabel",
                    "anchor": "cue_onset",
                    "time_model": "sample_index",
                    "sample_index_base": "zero_based",
                    "sample_index_origin": "recording_relative",
                    "granularity": "trial",
                    "role": "class labels",
                }
            },
        },
    )

    assert candidate.label_carrier_plan[0]["format"] == "MAT"
    assert candidate.label_carrier_plan[0]["selected_label_field"] == "classlabel"
    assert candidate.class_map == {"1": "1", "2": "2"}
    assert candidate.class_map_source == "value_decisions"
    assert not any(
        "Confirm label carrier alignment" in item
        for item in candidate.confirmation_items
    )
    assert "choices:class_map" not in candidate.recipe_trace


def test_external_mat_decisions_do_not_require_internal_event_roles(
    tmp_path,
    monkeypatch,
):
    from scipy.io import savemat

    label_path = tmp_path / "A01T.mat"
    savemat(label_path, {"classlabel": [1, 2, 1, 2]})
    monkeypatch.setattr(
        data_interpretation_internal_events,
        "_read_internal_events_for_file",
        lambda _path: {
            "events": {
                "768": {"count": 4, "description": "trial start"},
                "769": {"count": 2, "description": "left"},
                "770": {"count": 2, "description": "right"},
            }
        },
    )
    scan = _recordings("/data/A01T.gdf", labels=[label_path], metadata=[])

    def review_classes(candidate_id, second_class):
        carrier = {
            "label_field": "classlabel",
            "anchor": "768",
            "placement_method": "eeg_event",
            "value_decisions": {
                "1": _class_value_decision("left hand"),
                "2": _class_value_decision(second_class),
            },
        }
        return build_interpretation_candidate(
            candidate_id=candidate_id,
            scan=scan,
            choices={"label_carrier_choices": {str(label_path): carrier}},
        )

    complete = review_classes("candidate-complete-external-mat", "right hand")
    partial = review_classes("candidate-partial-external-mat", "")

    generic_internal_confirmation = (
        "Confirm which events are trial anchors, class cues, responses, artifacts, "
        "or boundaries."
    )
    assert generic_internal_confirmation not in complete.confirmation_items
    assert complete.confirmation_items == []
    assert complete.blocked_reasons == []
    assert (
        validate_interpretation_candidate(
            complete,
            recheck_content_identity=False,
        ).decision
        == "safe"
    )
    assert partial.blocked_reasons == [
        "Observed event values require complete role/keep/class decisions for "
        "A01T.mat: 2."
    ]
    assert (
        validate_interpretation_candidate(
            partial,
            recheck_content_identity=False,
        ).decision
        == "blocked"
    )


def _interval_candidate(tmp_path, second_onset, candidate_id):
    events = tmp_path / "sub-01_task-mi_events.tsv"
    events.write_text(
        f"onset\tduration\ttrial_type\n0.0\t1.0\tleft\n{second_onset}\t1.0\tright\n",
        encoding="utf-8",
    )

    return build_interpretation_candidate(
        candidate_id=candidate_id,
        scan=_events_scan(events),
        choices={
            "label_carrier_choices": {
                str(events): {
                    "label_field": "trial_type",
                    "anchor": "onset",
                    "duration_field": "duration",
                    "placement_method": "interval",
                }
            }
        },
    )


def test_build_interpretation_candidate_reviews_bids_interval_placement(tmp_path):
    candidate = _interval_candidate(tmp_path, "2.0", "candidate-1")

    review = candidate.label_carrier_plan[0]["placement_review"]

    assert review["method"] == "interval"
    assert review["status"] == "ready"
    assert review["label_rows"] == 2
    assert review["numeric_rows"] == 2
    assert review["duration_numeric_rows"] == 2
    assert review["summary"] == "2 interval rows using onset and duration."


def test_bids_interval_preview_keeps_partial_nonnumeric_onset_under_review(tmp_path):
    candidate = _interval_candidate(
        tmp_path, "not-a-number", "candidate-partial-interval-onset"
    )

    preview = build_interpretation_preview(
        preview_id="preview-partial-interval-onset",
        candidate=candidate,
    )
    review = preview.label_carrier_preview[0]["placement_review"]

    assert review["method"] == "interval"
    assert review["status"] == "needs_review"
    assert review["numeric_rows"] == 1
    assert review["duration_numeric_rows"] == 2
    assert any("Confirm label placement" in item for item in preview.confirmation_items)


def test_build_interpretation_candidate_blocks_empty_selection():
    candidate = _candidate(
        _scan(
            eeg_files=[],
            label_carriers=[],
            label_carrier_sources={},
            bids={"is_bids": True, "events_files": []},
        ),
        choices={"selected_eeg_files": []},
    )

    assert candidate.selected_eeg_files == []
    assert "No EEG files were selected for interpretation." in candidate.blocked_reasons


def test_build_interpretation_candidate_blocks_selected_files_missing_from_scan():
    candidate = _candidate(
        _scan(
            eeg_files=["/data/sub-01_task-mi_raw.fif"],
            label_carriers=[],
            label_carrier_sources={},
            bids={"is_bids": True, "events_files": []},
        ),
        choices={
            "recipe_id": "recipe-1",
            "selected_eeg_files": [
                "/data/sub-01_task-mi_raw.fif",
                "/data/missing_raw.fif",
            ],
        },
    )

    assert any(
        "missing_raw.fif" in reason and "not found in the current scan" in reason
        for reason in candidate.blocked_reasons
    )


def test_build_interpretation_candidate_preserves_user_added_label_sources(tmp_path):
    auto_events = tmp_path / "sub-01_task-mi_events.tsv"
    external_dir = tmp_path / "external"
    external_dir.mkdir()
    external_labels = external_dir / "sub-01_task-mi_labels.tsv"
    auto_events.write_text("onset\ttrial_type\n0\tleft\n", encoding="utf-8")
    external_labels.write_text("onset\tlabel\n0\tleft\n", encoding="utf-8")
    candidate = _candidate(
        _scan(
            label_carriers=[
                str(auto_events),
                str(external_labels),
            ],
            label_sources=[str(external_dir)],
            label_carrier_sources={
                str(auto_events): "auto",
                str(external_labels): str(external_dir),
            },
            bids={
                "is_bids": True,
                "events_files": [str(auto_events), str(external_labels)],
            },
        ),
    )

    plans = {item["path"]: item for item in candidate.label_carrier_plan}

    assert candidate.label_sources == [str(external_dir)]
    assert plans[str(auto_events)]["source_kind"] == ("auto_discovered")
    assert plans[str(external_labels)]["source_kind"] == "user_added"
    assert plans[str(external_labels)]["source_location"] == str(external_dir)
