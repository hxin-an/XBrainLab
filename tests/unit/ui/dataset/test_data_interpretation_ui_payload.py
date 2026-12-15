"""Data interpretation draft edits preserve the reviewed import choices."""

from XBrainLab.ui.panels.dataset.data_interpretation_ui_payload import (
    merge_interpretation_choices,
)


def test_label_configuration_merge_replaces_mutually_exclusive_source_state():
    base = {
        "skip_labels": True,
        "label_carrier": "embedded_events",
        "class_map": {"1": "external-left"},
        "event_roles": {"1": "class label"},
        "internal_event_selection": {"selected_codes": ["1"]},
        "run_event_mappings": {"A01T.gdf": {"1": "left"}},
        "excluded_label_carriers": ["/labels/A01T.mat"],
        "label_carrier_choices": {"/labels/A01T.mat": {"label_field": "classlabel"}},
        "label_carrier_remap": {"/old/A01T.mat": "/labels/A01T.mat"},
        "required_label_carriers": ["/old/A01T.mat"],
        "metadata_overrides": {"A01T.gdf": {"subject": "01"}},
    }

    merged = merge_interpretation_choices(
        base,
        {"label_carrier_choices": {"/labels/A01T.mat": {"label_field": "classlabel"}}},
    )

    assert merged["metadata_overrides"] == base["metadata_overrides"]
    assert merged["required_label_carriers"] == ["/old/A01T.mat"]
    assert merged["label_carrier_choices"] == {
        "/labels/A01T.mat": {"label_field": "classlabel"}
    }
    for stale_key in (
        "skip_labels",
        "label_carrier",
        "class_map",
        "event_roles",
        "internal_event_selection",
        "run_event_mappings",
        "excluded_label_carriers",
        "label_carrier_remap",
    ):
        assert stale_key not in merged


def test_label_configuration_merge_preserves_reviewed_external_choices_when_unchanged():
    reviewed_choices = {
        "/bids/sub-01_task-p300_events.tsv": {
            "label_field": "value",
            "anchor": "onset",
            "placement_method": "time_field",
            "value_decisions": {
                "standard": {
                    "role": "stimulus",
                    "keep_event": True,
                    "use_as_class": True,
                    "class_name": "standard",
                }
            },
        }
    }
    merged = merge_interpretation_choices(
        {
            "selected_eeg_files": ["/bids/sub-01_task-p300_eeg.set"],
            "label_carrier_choices": reviewed_choices,
        },
        {"metadata_overrides": {"sub-01_task-p300_eeg.set": {"task": "p300"}}},
    )

    assert merged["label_carrier_choices"] == reviewed_choices
    assert merged["metadata_overrides"] == {
        "sub-01_task-p300_eeg.set": {"task": "p300"}
    }


def test_label_configuration_merge_preserves_untouched_explicit_run_choices():
    first = "/bids/sub-01_task-p300_run-1_events.tsv"
    second = "/bids/sub-01_task-p300_run-2_events.tsv"
    merged = merge_interpretation_choices(
        {
            "label_carrier": "loaded_label_files",
            "label_carrier_choices": {
                first: {"label_field": "trial_type", "anchor": "onset"},
                second: {"label_field": "value", "anchor": "onset"},
            },
        },
        {
            "label_carrier_choices": {
                first: {
                    "label_field": "trial_type",
                    "anchor": "onset",
                    "value_decisions": {
                        "target": {
                            "role": "stimulus",
                            "keep_event": True,
                            "use_as_class": True,
                            "class_name": "Target",
                        }
                    },
                }
            }
        },
    )

    assert merged["label_carrier_choices"][second] == {
        "label_field": "value",
        "anchor": "onset",
    }
    assert "value_decisions" in merged["label_carrier_choices"][first]


def test_label_configuration_merge_deep_merges_sparse_carrier_decision_edit():
    carrier = "/bids/sub-01_task-condition_events.tsv"
    untouched_decision = {
        "role": "stimulus",
        "keep_event": True,
        "use_as_class": True,
        "class_name": "Standard",
    }
    edited_decision = {
        "role": "ignored",
        "keep_event": True,
        "use_as_class": False,
    }
    merged = merge_interpretation_choices(
        {
            "label_carrier": "loaded_label_files",
            "label_carrier_choices": {
                carrier: {
                    "label_field": "value",
                    "target_file": "/bids/sub-01_task-condition_eeg.set",
                    "placement_method": "time_field",
                    "anchor": "onset",
                    "value_decisions": {
                        "standard": untouched_decision,
                        "target": {
                            "role": "stimulus",
                            "keep_event": True,
                            "use_as_class": True,
                            "class_name": "Target",
                        },
                    },
                }
            },
        },
        {
            "label_carrier_choices": {
                carrier: {"value_decisions": {"target": edited_decision}}
            }
        },
    )

    carrier_choice = merged["label_carrier_choices"][carrier]
    assert carrier_choice["label_field"] == "value"
    assert carrier_choice["target_file"] == "/bids/sub-01_task-condition_eeg.set"
    assert carrier_choice["placement_method"] == "time_field"
    assert carrier_choice["anchor"] == "onset"
    assert carrier_choice["value_decisions"]["standard"] == untouched_decision
    assert carrier_choice["value_decisions"]["target"] == edited_decision


def test_label_configuration_merge_clears_external_state_for_embedded_events():
    merged = merge_interpretation_choices(
        {
            "label_carrier_choices": {
                "/labels/A01T.mat": {"label_field": "classlabel"}
            },
            "label_carrier_remap": {"/old/A01T.mat": "/labels/A01T.mat"},
            "required_label_carriers": ["/old/A01T.mat"],
            "excluded_label_carriers": ["/labels/rejected.mat"],
        },
        {
            "label_carrier": "embedded_events",
            "class_map": {"769": "left hand"},
        },
    )

    assert merged == {
        "label_carrier": "embedded_events",
        "class_map": {"769": "left hand"},
    }
