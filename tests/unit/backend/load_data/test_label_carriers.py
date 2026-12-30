from pathlib import Path

import numpy as np
import pytest
from scipy.io import loadmat, savemat

from tests.unit.backend.load_data.interpretation_fixtures import (
    write_bids_level_files,
    write_bids_levels,
)
from XBrainLab.backend.load_data import label_observations
from XBrainLab.backend.load_data.event_values import (
    derive_class_views,
)
from XBrainLab.backend.load_data.label_carriers import (
    normalize_label_carrier_choices,
    review_label_carriers,
)
from XBrainLab.backend.load_data.label_loader import load_label_file


def _label_plan(path, **fields):
    """Review one carrier with either basename choices or no override."""
    choices = {path.name: fields} if fields else {}
    plan, _, _ = review_label_carriers([str(path)], choices)
    assert len(plan) == 1
    return plan


def test_label_carrier_plan_uses_user_choices_for_bids_events(tmp_path):
    events = tmp_path / "sub-01_task-mi_events.tsv"
    events.write_text("onset\tduration\ttrial_type\n0\t1\tleft\n", encoding="utf-8")

    plan = _label_plan(
        events,
        label_field="trial_type",
        anchor="onset",
        time_model="seconds",
        granularity="trial",
        role="class cue labels",
        target_file="sub-01_raw.fif",
    )

    row = plan[0]
    assert row["path"] == str(events)
    assert row["format"] == "BIDS events"
    assert row["label_candidates"] == ["trial_type"]
    assert row["anchor_candidates"] == ["onset"]
    assert row["time_field_candidates"] == ["onset"]
    assert row["interval_start_candidates"] == ["onset"]
    assert row["duration_candidates"] == ["duration"]
    assert row["selected_label_field"] == "trial_type"
    assert row["selected_anchor"] == "onset"
    assert row["selected_duration_field"] == "duration"
    assert row["label_row_count"] == 1
    assert row["label_value_counts"] == {"left": 1}
    assert row["selected_anchor_stats"]["numeric_count"] == 1
    assert row["selected_duration_stats"]["numeric_count"] == 1
    assert row["bids_event_columns"] == ["onset", "duration", "trial_type"]
    assert row["placement_method"] == "interval"
    assert row["selected_target_file"] == "sub-01_raw.fif"


def test_label_carrier_plan_accepts_bids_events_with_utf8_bom(tmp_path):
    events = tmp_path / "sub-01_task-rest_events.tsv"
    events.write_text(
        "\ufeffonset\tduration\ttrial_type\tvalue\tsample\n"
        "0.0\t0.0\tstart\t1\t0\n"
        "0.2\t0.0\tstimulus\t2\t1000\n",
        encoding="utf-8",
    )

    plan = _label_plan(
        events,
        label_field="trial_type",
        anchor="onset",
        duration_field="duration",
        time_model="seconds",
        placement_method="interval",
    )

    row = plan[0]
    assert row["bids_event_columns"] == [
        "onset",
        "duration",
        "trial_type",
        "value",
        "sample",
    ]
    assert row["selected_anchor_stats"]["numeric_count"] == 2
    assert row["label_value_counts"] == {"start": 1, "stimulus": 1}
    assert row["time_label_preview"] == [
        {"time": "0.0", "label": "start"},
        {"time": "0.2", "label": "stimulus"},
    ]


def test_label_carrier_plan_flags_bids_events_missing_sidecar_and_duration(tmp_path):
    events = tmp_path / "sub-01_task-mi_events.tsv"
    events.write_text(
        "onset\ttrial_type\tresponse_time\tHED\tchannel\n0\tleft\t0.5\tMotor\tC3\n",
        encoding="utf-8",
    )

    plan = _label_plan(events)

    row = plan[0]
    assert row["format"] == "BIDS events"
    assert row["bids_event_columns"] == [
        "onset",
        "trial_type",
        "response_time",
        "HED",
        "channel",
    ]
    assert any("events.json sidecar is missing" in item for item in row["warnings"])
    assert any("duration column is missing" in item for item in row["warnings"])
    assert row["events_json_sidecar_present"] is False


def test_label_carrier_plan_blocks_bids_events_without_onset(tmp_path):
    events = tmp_path / "sub-01_task-mi_events.tsv"
    events.write_text("trial_type\tvalue\nleft\t1\n", encoding="utf-8")

    plan = _label_plan(events)

    row = plan[0]
    assert any("onset column is missing" in item for item in row["warnings"])
    assert row["placement_method"] == "event_code"


def test_normalize_label_carrier_choices_accepts_path_or_name_keys(tmp_path):
    carrier = tmp_path / "labels.csv"
    choices = normalize_label_carrier_choices(
        {
            str(carrier): {
                "label_field": "label",
                "anchor": "sample",
                "placement_method": "time_field",
                "duration_field": "duration",
            },
            carrier.name: {"role": "artifact markers"},
        }
    )

    assert choices[str(carrier)]["label_field"] == "label"
    assert choices[str(carrier)]["placement_method"] == "time_field"
    assert choices[str(carrier)]["duration_field"] == "duration"
    assert choices[carrier.name]["role"] == "artifact markers"


def test_normalize_label_carrier_choices_accepts_event_code_placement(tmp_path):
    carrier = tmp_path / "labels.csv"
    choices = normalize_label_carrier_choices(
        {
            carrier.name: {
                "label_field": "condition",
                "anchor": "marker_code",
                "placement_method": "event_code",
            }
        }
    )

    assert choices[carrier.name]["placement_method"] == "event_code"


def test_normalize_label_carrier_choices_accepts_event_order_targets(tmp_path):
    carrier = tmp_path / "labels.mat"
    choices = normalize_label_carrier_choices(
        {
            carrier.name: {
                "label_field": "classlabel",
                "target_event_codes": ["769", "770", "", "770"],
                "placement_method": "eeg_event",
            }
        }
    )

    assert choices[carrier.name]["target_event_codes"] == ["769", "770"]


@pytest.mark.parametrize("missing", ["", "n/a"], ids=["blank", "not-applicable"])
def test_missing_labels_do_not_contribute_counts_or_classes(tmp_path, missing):
    labels = tmp_path / "labels.csv"
    labels.write_text(
        f"sample,label\n128,left\n256,right\n384,{missing}\n512,left\n",
        encoding="utf-8",
    )
    plan = _label_plan(
        labels, label_field="label", anchor="sample", role="class labels"
    )
    assert plan[0]["label_row_count"] == 3
    assert plan[0]["label_value_counts"] == {"left": 2, "right": 1}
    assert derive_class_views(plan)[0] == {"left": "left", "right": "right"}


def test_label_carrier_plan_exposes_time_label_preview(tmp_path):
    labels = tmp_path / "events.tsv"
    labels.write_text(
        "onset\ttrial_type\n0\tleft\n2.5\tright\n5\tleft\n",
        encoding="utf-8",
    )

    plan = _label_plan(labels, label_field="trial_type", anchor="onset")

    assert plan[0]["time_label_preview"] == [
        {"time": "0", "label": "left"},
        {"time": "2.5", "label": "right"},
        {"time": "5", "label": "left"},
    ]


def test_label_carrier_plan_exposes_event_code_candidates_and_stats(tmp_path):
    labels = tmp_path / "labels.tsv"
    labels.write_text(
        "event_code\tcondition\n11\tleft\n12\tright\n11\tleft\n",
        encoding="utf-8",
    )

    plan = _label_plan(
        labels,
        label_field="condition",
        anchor="event_code",
        placement_method="event_code",
    )

    assert plan[0]["event_code_candidates"] == ["event_code"]
    assert plan[0]["selected_anchor_stats"]["value_counts"] == {
        "11": 2,
        "12": 1,
    }
    assert plan[0]["selected_anchor_stats"]["numeric_count"] == 3


def test_label_carrier_plan_defaults_marker_table_to_event_code_placement(tmp_path):
    labels = tmp_path / "markers.csv"
    labels.write_text(
        "event_code,label\n31,target\n32,nontarget\n31,target\n",
        encoding="utf-8",
    )

    plan = _label_plan(labels)

    row = plan[0]
    assert row["selected_label_field"] == "label"
    assert row["event_code_candidates"] == ["event_code"]
    assert row["selected_anchor"] == "event_code"
    assert row["placement_method"] == "event_code"
    assert row["selected_anchor_stats"]["value_counts"] == {
        "31": 2,
        "32": 1,
    }


def test_label_carrier_plan_does_not_treat_trial_column_as_eeg_event(tmp_path):
    labels = tmp_path / "labels.tsv"
    labels.write_text("trial\tclass\n1\tleft\n2\tright\n", encoding="utf-8")

    plan = _label_plan(labels)

    row = plan[0]
    assert row["selected_label_field"] == "class"
    assert row["anchor_candidates"] == ["trial"]
    assert row["placement_method"] == "eeg_event"
    assert row["selected_anchor"] == "trial order"
    assert row["selected_target_event_codes"] == []


def test_label_carrier_preserves_column_order_and_distinct_anchor_roles(tmp_path):
    labels = tmp_path / "labels.csv"
    labels.write_text(
        "Notes,SAMPLE_INDEX,Trigger,Label,Onset,Trial,Duration,Code\n"
        "run1,10,31,left,0,1,1,11\nrun2,20,32,right,1,2,1,12\n",
        encoding="utf-8",
    )

    [row] = _label_plan(labels)

    assert row["label_candidates"] == [
        "Label",
        "Code",
        "Notes",
        "SAMPLE_INDEX",
        "Trigger",
    ]
    assert row["anchor_candidates"] == ["Onset", "Trial"]
    assert row["time_field_candidates"] == ["SAMPLE_INDEX", "Onset", "Trial"]
    assert row["event_code_candidates"] == ["Trigger", "Code"]
    assert row["duration_candidates"] == ["Duration"]
    assert row["bids_event_columns"] == []


def test_mat_interval_preview_reads_once_per_review(tmp_path, monkeypatch):
    reads = 0

    def counted_loadmat(*args, **kwargs):
        nonlocal reads
        reads += 1
        return loadmat(*args, **kwargs)

    monkeypatch.setattr(label_observations, "loadmat", counted_loadmat)
    labels = tmp_path / "segments.mat"
    savemat(
        labels,
        {
            "classlabel": np.array([1, 2, 1]),
            "onset": np.array([0.0, 2.0, 4.0]),
            "event": np.array([11, 12, 11]),
            "sample_latency": np.array([0, 200, 400]),
            "duration": np.array([1.0, 1.5, 1.0]),
        },
    )

    plan = _label_plan(labels)

    row = plan[0]
    assert row["anchor_candidates"] == ["event", "onset", "sample_latency"]
    assert row["time_field_candidates"] == ["onset", "sample_latency"]
    assert row["event_code_candidates"] == ["event"]
    assert row["duration_candidates"] == ["duration"]
    assert row["selected_duration_field"] == "duration"
    assert row["placement_method"] == "interval"
    assert row["selected_duration_stats"]["numeric_count"] == 3
    assert row["selected_anchor_stats"]["max"] == 4
    assert row["label_value_counts"] == {"1": 2, "2": 1}
    assert row["event_code_label_counts"] == {
        "0": {"1": 1},
        "2": {"2": 1},
        "4": {"1": 1},
    }
    assert row["time_label_preview"] == [
        {"time": "0", "label": "1"},
        {"time": "2", "label": "2"},
        {"time": "4", "label": "1"},
    ]
    assert reads == 1

    labels.write_bytes(b"corrupt MAT")
    [invalid] = _label_plan(
        labels, label_field="classlabel", anchor="onset", duration_field="duration"
    )
    assert invalid["label_candidates"] == []
    assert invalid["label_row_count"] == 0
    assert invalid["selected_duration_stats"]["numeric_count"] == 0
    assert invalid["event_code_label_counts"] == {}
    assert invalid["time_label_preview"] == []
    assert reads == 2


def test_bids_events_json_levels_are_suggestions_not_classes(tmp_path):
    events = write_bids_levels(tmp_path)

    plan = _label_plan(events, label_field="trial_type", anchor="onset")

    assert derive_class_views(plan)[0] == {}
    assert plan[0]["events_json_sidecar_present"] is True
    assert plan[0]["value_decisions"]["left"]["suggested_name"] == "Left hand"
    assert plan[0]["value_decisions"]["right"]["suggested_name"] == "Right hand"


def test_bids_selected_field_levels_are_distinct_from_sidecar_presence(tmp_path):
    events = tmp_path / "sub-01_task-mi_events.tsv"
    events.write_text(
        "onset\tduration\ttrial_type\n0\t0\tleft\n1\t0\tright\n",
        encoding="utf-8",
    )
    events.with_suffix(".json").write_text(
        '{"trial_type":{"Description":"Movement class"}}',
        encoding="utf-8",
    )

    plan = _label_plan(events, label_field="trial_type")

    assert plan[0]["events_json_sidecar_present"] is True
    assert plan[0]["selected_label_field_levels_available"] is False
    assert any(
        "does not define Levels for trial_type" in warning
        for warning in plan[0]["warnings"]
    )


def test_inherited_bids_levels_are_suggestions_not_classes(tmp_path):
    bids_root = tmp_path / "bids"
    bids_root.mkdir()
    (bids_root / "dataset_description.json").write_text(
        '{"Name":"label-carrier-test","BIDSVersion":"1.11.1"}',
        encoding="utf-8",
    )
    eeg_dir = bids_root / "sub-01" / "eeg"
    eeg_dir.mkdir(parents=True)
    events = eeg_dir / "sub-01_task-mi_run-1_events.tsv"
    inherited_sidecar = bids_root / "task-mi_events.json"
    write_bids_level_files(events, inherited_sidecar)

    plan = _label_plan(events, label_field="trial_type", anchor="onset")

    assert derive_class_views(plan)[0] == {}
    assert plan[0]["value_decisions"]["left"]["suggested_name"] == "Left hand"
    assert plan[0]["value_decisions"]["right"]["suggested_name"] == "Right hand"


def test_infer_class_map_from_mat_label_carrier_plan(tmp_path):
    labels = tmp_path / "A01T.mat"
    savemat(
        labels,
        {
            "classlabel": np.array([1.0, 2.0, np.nan, 2.0]),
            "cue_onset": np.array([100, 250, 400, 550]),
        },
    )

    plan = _label_plan(labels, label_field="classlabel", anchor="CUE_ONSET")

    assert plan[0]["time_label_preview"] == [
        {"time": "100", "label": "1"},
        {"time": "250", "label": "2"},
        {"time": "550", "label": "2"},
    ]
    assert derive_class_views(plan)[0] == {
        "1": "1",
        "2": "2",
    }


def _sample_label_preview(path: Path, field: str):
    loaded = load_label_file(str(path), label_field=field, anchor="sample")
    [plan] = _label_plan(path, label_field=field, anchor="sample")
    return loaded, plan


@pytest.mark.parametrize(
    "classes",
    [
        [[100, 0, 1], [250, 0, 2], [400, 0, 1]],
        [[1, 2, 1]],
        [[1], [2], [1]],
    ],
    ids=["events", "row", "column"],
)
def test_mat_label_preview_matches_loaded_events(tmp_path, classes):
    path = tmp_path / "labels.mat"
    savemat(
        path, {"classlabel": classes, "sample": [10, 20, 30], "event": [71, 72, 71]}
    )
    loaded, plan = _sample_label_preview(path, "classlabel")
    assert loaded.tolist() == [[10, 0, 1], [20, 0, 2], [30, 0, 1]]

    assert plan["label_row_count"] == 3
    assert plan["label_value_counts"] == {"1": 2, "2": 1}
    assert derive_class_views([plan])[0] == {"1": "1", "2": "2"}
    assert plan["time_label_preview"] == [
        {"time": str(sample), "label": str(label)} for sample, _, label in loaded
    ]

    [plan] = _label_plan(
        path, label_field="classlabel", anchor="event", placement_method="event_code"
    )
    assert plan["event_code_label_counts"] == {"71": {"1": 2}, "72": {"2": 1}}


def test_mat_preview_preserves_flattened_anchors_and_higher_dimensions(tmp_path):
    path = tmp_path / "labels.mat"
    savemat(
        path,
        {"y": np.arange(1, 7).reshape(2, 1, 3), "sample": [[1, 2, 3], [4, 5, 6]]},
    )
    loaded, plan = _sample_label_preview(path, "y")
    assert plan["selected_anchor_stats"]["row_count"] == plan["label_row_count"] == 6
    assert plan["event_code_label_counts"] == {
        str(sample): {str(label): 1} for sample, _, label in loaded
    }


def test_mat_preview_still_unwraps_singleton_cells(tmp_path):
    path = tmp_path / "labels.mat"
    cell = np.empty((1, 1), dtype=object)
    cell[0, 0] = [1, 2, 1]
    savemat(path, {"classlabel": cell})
    [plan] = _label_plan(path)
    assert plan["label_value_counts"] == {"1": 2, "2": 1}
