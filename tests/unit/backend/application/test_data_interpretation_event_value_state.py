"""Epoch handoff tests for event catalog and supervised class targets."""

from __future__ import annotations

import pytest

from tests.unit.backend.load_data.interpretation_fixtures import reviewed_decision
from XBrainLab.backend.application.epoch_handoff import build_epoch_handoff
from XBrainLab.backend.load_data.applied import AppliedInterpretation


def _event_plan(values, *, run=None, **fields):
    plan = {
        "path": "/data/events.tsv",
        "selected_label_field": "trial_type",
        "value_decisions": values,
        **fields,
    }
    if run is not None:
        plan["path"] = f"/data/run-{run}_events.tsv"
        plan["selected_target_file"] = f"/data/run-{run}_eeg.fif"
    return plan


def _handoff(*plans):
    applied = AppliedInterpretation(
        interpretation_id="interpretation-1",
        candidate_id="candidate-1",
        source_path="/data",
        source_kind="bids",
        loaded_files=[
            plan.get("selected_target_file", "/data/run-1_eeg.fif") for plan in plans
        ],
        label_carriers=[plan["path"] for plan in plans],
        label_carrier_plan=list(plans),
        label_imports=[
            {
                "mode": "timestamp",
                "selected_event_names": [],
                "success_count": len(plans),
            }
        ],
    )
    return build_epoch_handoff(None, applied)


def test_epoch_handoff_uses_only_class_targets_for_defaults() -> None:
    values = {
        "left": reviewed_decision("stimulus", True, "Left hand", count=2),
        "right": reviewed_decision("stimulus", True, "Right hand", count=2),
        "button": reviewed_decision("response", False),
        "bad": reviewed_decision("artifact", False, keep_event=False),
        "boundary": reviewed_decision("boundary", False),
    }
    handoff = _handoff(_event_plan(values, run=1, placement_method="time_field"))
    assert handoff["supervised_ready"] is True
    assert handoff["default_epoch_events"] == ["Left hand", "Right hand"]
    assert len(handoff["event_catalog"]) == 5
    assert [row["raw_value"] for row in handoff["class_targets"]] == [
        "left",
        "right",
    ]
    assert handoff["class_map"] == {
        "left": "Left hand",
        "right": "Right hand",
    }
    boundary = next(
        row for row in handoff["event_catalog"] if row["raw_value"] == "boundary"
    )
    assert boundary["role"] == "boundary"
    assert boundary["use_as_class"] is False


def test_epoch_handoff_preserves_per_run_same_raw_value_semantics() -> None:
    plans = [
        _event_plan(
            {"T1": reviewed_decision("stimulus", True, name)},
            run=index,
            run_class_map={"T1": name},
        )
        for index, name in enumerate(("left", "right"), start=1)
    ]
    handoff = _handoff(*plans)
    assert handoff["class_map"] == {}
    assert handoff["run_class_maps"] == {
        "/data/run-1_eeg.fif": {"T1": "left"},
        "/data/run-2_eeg.fif": {"T1": "right"},
    }
    assert handoff["default_epoch_events"] == ["left", "right"]
    assert {row["class_name"] for row in handoff["class_targets"]} == {
        "left",
        "right",
    }


@pytest.mark.parametrize(
    "values,code,reason",
    [
        pytest.param(
            {"button": reviewed_decision("response", False)},
            "missing_reviewed_target",
            "class target",
            id="no-class",
        ),
        pytest.param(
            {
                "new": {
                    "role": "unknown",
                    "keep_event": None,
                    "use_as_class": None,
                    "suggested_name": "new",
                    "decision": "unresolved",
                    "decision_source": "unresolved",
                    "provenance": "observed",
                    "count": 1,
                }
            },
            "unresolved_external_values",
            "unresolved",
            id="unresolved",
        ),
    ],
)
def test_zero_class_or_unresolved_values_are_not_supervised_ready(values, code, reason):
    handoff = _handoff(_event_plan(values))
    assert handoff["supervised_ready"] is False
    assert handoff["default_epoch_events"] == []
    assert handoff["supervised_blocker_codes"] == [code]
    assert any(reason in blocker for blocker in handoff["supervised_blockers"])


def test_one_usable_class_is_not_supervised_ready() -> None:
    values = {
        "left": reviewed_decision("stimulus", True, "Left hand", count=3),
        "right": reviewed_decision("stimulus", True, "Right hand", count=0),
    }
    handoff = _handoff(_event_plan(values, selected_target_file="/data/run-1_eeg.fif"))
    assert handoff["supervised_ready"] is False
    assert handoff["supervised_blocker_codes"] == ["insufficient_usable_classes"]
    assert any(
        "at least 2" in blocker and "usable trials" in blocker
        for blocker in handoff["supervised_blockers"]
    )
