import json
from pathlib import Path

import pytest

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.resource_guard import check_import_resource_preflight
from XBrainLab.backend.load_data import bids_label_fields
from XBrainLab.backend.load_data.bids_label_fields import _bids_label_field_profile
from XBrainLab.backend.load_data.bids_resources import (
    BidsEventsJsonReader,
)
from XBrainLab.backend.load_data.label_carriers import (
    review_label_carriers,
)
from XBrainLab.backend.load_data.resource_reader import AdmittedResourceReader

_AUDITORY_TRIALS = {"stimulus": "Auditory stimulus", "response": "Behavioral response"}
_AUDITORY_VALUES = {
    "standard": "Standard tone",
    "oddball": "Oddball tone",
    "response": "Button response",
}
_P300_ROWS = [
    ("stimulus", "standard"),
    ("stimulus", "oddball"),
    ("response", "response"),
]


def _described_events(path, rows, *, trials=_AUDITORY_TRIALS, values=_AUDITORY_VALUES):
    path.write_text(
        "onset\tduration\ttrial_type\tvalue\n"
        + "".join(
            f"{index}\t0\t{trial}\t{value}\n"
            for index, (trial, value) in enumerate(rows)
        ),
        encoding="utf-8",
    )
    _write_levels(path, trials, values)
    return path


def _write_levels(path, trials, values):
    sidecar = {"trial_type": {"Levels": trials}, "value": {"Levels": values}}
    path.with_suffix(".json").write_text(json.dumps(sidecar), encoding="utf-8")


def _recommended_plan(paths, choices=None):
    plan, _, _ = review_label_carriers(
        list(map(str, paths)),
        choices or {},
        recommend_bids_label_field=True,
    )
    return plan


def _oddball_events(path, count):
    codes = {
        f"stimulus_{i:02d}": f"Stimulus identifier {i}" for i in range(1, count + 1)
    }
    return _described_events(
        path,
        [
            ("target" if i % 2 == 0 else "nontarget", code)
            for i, code in enumerate(codes)
        ],
        trials={"target": "Target trial", "nontarget": "Non-target trial"},
        values=codes,
    )


def _p300_path(tmp_path, run):
    return tmp_path / f"sub-01_task-P300_run-{run}_events.tsv"


def test_bids_multi_run_recommendation_prefers_described_value_refinement(tmp_path):
    plan = _recommended_plan(
        [
            _described_events(
                _p300_path(tmp_path, run), [*_P300_ROWS, ("stimulus", "standard")]
            )
            for run in (1, 2)
        ]
    )

    assert {row["selected_label_field"] for row in plan} == {"value"}
    recommendation = plan[0]["label_field_recommendation"]
    assert recommendation["field"] == "value"
    assert recommendation["source"] == "bids_multi_run_evidence"
    assert recommendation["reason_code"] == "value_has_described_classes"
    assert recommendation["facts"]["selected_run_count"] == 2
    assert "reason" not in recommendation
    assert "evidence" not in recommendation
    [details] = [
        row["label_field_recommendation_details"]
        for row in plan
        if "label_field_recommendation_details" in row
    ]
    assert details["evidence"]["value_refines_trial_type"] is True
    assert details["evidence"]["sidecar_level_run_coverage"]["value"] == 1.0


@pytest.mark.parametrize(
    "rows,trials,values",
    [
        pytest.param(
            [("stimulus", ""), ("response", "")],
            _AUDITORY_TRIALS,
            {"1": "Target", "2": "Non-target"},
            id="empty-values",
        ),
        pytest.param(
            [("stimulus", "3"), ("stimulus", "4")],
            {"stimulus": "Stimulus"},
            {"1": "Left hand", "2": "Right hand"},
            id="wrong-levels",
        ),
    ],
)
def test_bids_recommendation_requires_described_values_observed_in_rows(
    tmp_path, rows, trials, values
):
    events = _described_events(
        tmp_path / "sub-01_task-P300_events.tsv", rows, trials=trials, values=values
    )
    plan = _recommended_plan([events])

    assert plan[0]["selected_label_field"] != "value"
    recommendation = plan[0].get("label_field_recommendation", {})
    assert recommendation.get("field") != "value"


def test_bids_recommendation_accepts_numeric_codes_with_semantic_descriptions(
    tmp_path,
):
    events = _described_events(
        tmp_path / "sub-01_task-P300_events.tsv",
        [("stimulus", "1"), ("stimulus", "2")] * 2,
        trials={"stimulus": "Stimulus"},
        values={"1": "Left hand", "2": "Right hand"},
    )
    plan = _recommended_plan([events])

    assert plan[0]["selected_label_field"] == "value"
    assert plan[0]["label_field_recommendation"]["reason_code"] == (
        "value_has_described_classes"
    )


def test_bids_recommendation_keeps_complete_trial_type_over_sparse_value(tmp_path):
    events = _described_events(
        tmp_path / "sub-01_task-condition_events.tsv",
        [("stimulus", "1"), ("stimulus", "2")] + [("stimulus", "")] * 8,
        trials={"stimulus": "Stimulus"},
        values={"1": "Condition A", "2": "Condition B"},
    )
    plan = _recommended_plan([events])

    assert plan[0]["selected_label_field"] == "trial_type"
    recommendation = plan[0]["label_field_recommendation"]
    assert recommendation["field"] == "trial_type"
    assert recommendation["reason_code"] == "trial_type_has_more_complete_rows"
    assert recommendation["facts"]["nonempty_row_coverage"] == {
        "trial_type": 1.0,
        "value": 0.2,
    }
    assert recommendation["facts"]["minimum_refinement_row_coverage"] == 1.0


def test_bids_multi_run_recommendation_keeps_meaningful_trial_type(tmp_path):
    events_files = []
    for run in (1, 2):
        events = tmp_path / f"sub-01_task-mi_run-{run}_events.tsv"
        events.write_text(
            "onset\tduration\ttrial_type\tvalue\n"
            "0\t0\tleft_hand\t769\n"
            "1\t0\tright_hand\t770\n"
            "2\t0\tleft_hand\t769\n"
            "3\t0\tright_hand\t770\n",
            encoding="utf-8",
        )
        events.with_suffix(".json").write_text(
            "{"
            '"trial_type":{"Levels":{"left_hand":"Left hand",'
            '"right_hand":"Right hand"}},'
            '"value":{"Description":"Hardware trigger code"}'
            "}",
            encoding="utf-8",
        )
        events_files.append(str(events))

    plan = _recommended_plan(events_files)

    assert {row["selected_label_field"] for row in plan} == {"trial_type"}
    recommendation = plan[0]["label_field_recommendation"]
    assert recommendation["field"] == "trial_type"
    assert recommendation["reason_code"] == "trial_type_over_numeric_value"
    assert recommendation["facts"]["selected_run_count"] == 2
    [details] = [
        row["label_field_recommendation_details"]
        for row in plan
        if "label_field_recommendation_details" in row
    ]
    assert details["evidence"]["numeric_only"]["value"] is True


def test_bids_explicit_label_field_precedes_multi_run_recommendation(tmp_path):
    events_files = [
        _described_events(
            _p300_path(tmp_path, run),
            _P300_ROWS,
            trials={"stimulus": "Stimulus", "response": "Response"},
            values={
                "standard": "Standard",
                "oddball": "Oddball",
                "response": "Response",
            },
        )
        for run in (1, 2)
    ]
    plan = _recommended_plan(
        events_files,
        {events.name: {"label_field": "trial_type"} for events in events_files},
    )

    assert {row["selected_label_field"] for row in plan} == {"trial_type"}
    recommendation = plan[0]["label_field_recommendation"]
    assert recommendation["field"] == "trial_type"
    assert recommendation["source"] == "explicit_selection"
    assert recommendation["reason_code"] == "explicit_selection"


def test_bids_partial_explicit_label_field_does_not_leak_to_other_runs(tmp_path):
    events_files = [
        _described_events(_p300_path(tmp_path, run), _P300_ROWS) for run in (1, 2)
    ]
    plan = _recommended_plan(
        events_files, {events_files[0].name: {"label_field": "trial_type"}}
    )

    assert [row["selected_label_field"] for row in plan] == ["trial_type", "value"]
    assert plan[0]["label_field_recommendation"]["source"] == "explicit_selection"
    assert plan[1]["label_field_recommendation"]["source"] == (
        "bids_multi_run_evidence"
    )


def test_bids_explicit_heterogeneous_run_is_excluded_from_automatic_evidence(
    tmp_path,
):
    explicit_events = _oddball_events(
        tmp_path / "sub-01_task-oddball_run-1_events.tsv", 2
    )
    automatic_events = _described_events(_p300_path(tmp_path, 2), _P300_ROWS)
    plan = _recommended_plan(
        [explicit_events, automatic_events],
        {explicit_events.name: {"label_field": "trial_type"}},
    )

    assert [row["selected_label_field"] for row in plan] == ["trial_type", "value"]
    assert plan[0]["label_field_recommendation"]["source"] == "explicit_selection"
    automatic_recommendation = plan[1]["label_field_recommendation"]
    assert automatic_recommendation["field"] == "value"
    assert automatic_recommendation["facts"]["selected_run_count"] == 1


def test_bids_recommendation_keeps_target_nontarget_trial_type_over_stimulus_ids(
    tmp_path,
):
    events = _oddball_events(tmp_path / "sub-01_task-oddball_events.tsv", 3)
    plan = _recommended_plan([events])

    assert plan[0]["selected_label_field"] == "trial_type"
    recommendation = plan[0]["label_field_recommendation"]
    assert recommendation["field"] == "trial_type"
    assert recommendation["reason_code"] == "trial_type_has_task_labels"


def test_bids_recommendation_requires_review_when_row_sample_is_truncated(tmp_path):
    plans = []
    for order in ("late_refinement", "early_refinement"):
        case_dir = tmp_path / order
        case_dir.mkdir()
        events = case_dir / "sub-01_task-P300_events.tsv"
        repeated = [f"{index}\t0\tstimulus\tstandard" for index in range(2048)]
        refinements = [
            "2048\t0\tstimulus\toddball",
            "2049\t0\tresponse\tresponse",
        ]
        body = (
            [*repeated, *refinements]
            if order == "late_refinement"
            else [*refinements, *repeated]
        )
        events.write_text(
            "onset\tduration\ttrial_type\tvalue\n" + "\n".join(body) + "\n",
            encoding="utf-8",
        )
        _write_levels(events, _AUDITORY_TRIALS, _AUDITORY_VALUES)
        plan = _recommended_plan([events])
        plans.append(plan[0])

    assert [row["selected_label_field"] for row in plans] == [
        "trial_type",
        "trial_type",
    ]
    assert all("label_field_recommendation" not in row for row in plans)


def test_bids_label_field_profile_bounds_rows_per_selected_run(tmp_path):
    events = tmp_path / "sub-01_task-P300_run-1_events.tsv"
    rows = ["onset\tduration\ttrial_type\tvalue"]
    rows.extend(
        f"{index}\t0\tstimulus\t{'standard' if index % 2 else 'oddball'}"
        for index in range(2048)
    )
    rows.append("2048\t0\tlate_event\tlate_value")
    events.write_text("\n".join(rows) + "\n", encoding="utf-8")

    profile = _bids_label_field_profile(
        events,
        sidecar_reader=BidsEventsJsonReader.from_paths([]),
    )

    assert profile["sampled_row_count"] == 2048
    assert profile["row_truncated"] is True


def test_bids_label_field_profile_bounds_bytes_for_wide_rows(tmp_path):
    events = tmp_path / "sub-01_task-P300_events.tsv"
    events.write_bytes(
        b"onset\tduration\ttrial_type\tvalue\n"
        + b"0\t0\tstimulus\t"
        + (b"x" * 4096)
        + b"\n"
    )

    profile = _bids_label_field_profile(
        events,
        sidecar_reader=BidsEventsJsonReader.from_paths([]),
        row_limit=2048,
        byte_limit=256,
    )

    assert profile["sampled_byte_count"] <= 256
    assert profile["byte_truncated"] is True
    assert profile["sampled_row_count"] == 0
    assert "late_event" not in profile["counts"]["trial_type"]
    assert "late_value" not in profile["counts"]["value"]


def _movement_runs(tmp_path, count):
    events_files = []
    for run in range(1, count + 1):
        events = tmp_path / f"sub-01_task-mi_run-{run}_events.tsv"
        events.write_text(
            "onset\tduration\ttrial_type\n0\t0\tleft\n1\t0\tright\n",
            encoding="utf-8",
        )
        events_files.append(str(events))
    return events_files


def test_bids_multi_run_recommendation_is_computed_once_per_preview(
    tmp_path,
    monkeypatch,
):
    events_files = _movement_runs(tmp_path, 3)

    observed = []
    profile = bids_label_fields._bids_label_field_profile

    def count_profile(path, **kwargs):
        observed.append(str(path))
        return profile(path, **kwargs)

    monkeypatch.setattr(bids_label_fields, "_bids_label_field_profile", count_profile)
    plan = _recommended_plan(events_files)

    assert observed == events_files
    assert {row["selected_label_field"] for row in plan} == {"trial_type"}


def test_bids_recommendation_tsv_reads_enter_admitted_resource_guard(tmp_path):
    events_files = _movement_runs(tmp_path, 2)

    reader = AdmittedResourceReader.from_resource_preflight(
        events_files, check_import_resource_preflight(events_files)
    )
    # The second recording must be checked before either contributes a recommendation.
    Path(events_files[1]).write_text("unreviewed data", encoding="utf-8")
    with pytest.raises(PreconditionError) as rejected:
        review_label_carriers(
            events_files, {}, resource_reader=reader, recommend_bids_label_field=True
        )

    diagnostics = rejected.value.diagnostics
    assert diagnostics["code"] == "interpretation_resource_changed_after_admission"
    assert diagnostics["purpose"] == "BIDS label-field recommendation preview"
    assert diagnostics["parse_started"] is False


def test_bids_recommendation_declines_truncated_total_sample(tmp_path):
    events_files = []
    for run in range(5):
        events = tmp_path / f"sub-01_task-mi_run-{run}_events.tsv"
        rows = ["onset\tduration\ttrial_type\tvalue"]
        rows.extend(
            f"{index}\t0\tstimulus\t{'standard' if index % 2 else 'oddball'}"
            for index in range(2100)
        )
        events.write_text("\n".join(rows) + "\n", encoding="utf-8")
        events_files.append(str(events))

    plan = _recommended_plan(events_files)
    assert len(plan) == len(events_files)
    assert all(not row.get("label_field_recommendation") for row in plan)


def test_bids_recommendation_publication_is_linear_and_run_samples_are_bounded(
    tmp_path,
):
    run_count = 40
    plan = _recommended_plan(
        [
            _described_events(
                _p300_path(tmp_path, f"{run:02d}"),
                _P300_ROWS[:2],
                trials={"stimulus": "Auditory stimulus"},
                values={"standard": "Standard tone", "oddball": "Oddball tone"},
            )
            for run in range(run_count)
        ]
    )
    serialized = json.dumps(plan, sort_keys=True)

    recommendations = [row["label_field_recommendation"] for row in plan]
    assert {item["reason_code"] for item in recommendations} == {
        "value_has_described_classes"
    }
    assert all(
        "evidence" not in item and "reason" not in item for item in recommendations
    )
    details_rows = [row for row in plan if "label_field_recommendation_details" in row]
    assert len(details_rows) == 1
    evidence = details_rows[0]["label_field_recommendation_details"]["evidence"]
    assert evidence["sampled_row_counts_sample_limit"] == 12
    assert evidence["sampled_row_counts_total"] == run_count
    assert evidence["sampled_row_counts_truncated"] == run_count - 12
    assert len(evidence["sampled_row_counts"]) == 12
    assert serialized.count('"label_field_recommendation_details"') == 1
    assert len(serialized.encode("utf-8")) < 200_000
