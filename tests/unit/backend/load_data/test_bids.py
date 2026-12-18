from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests.interpretation_choices import class_value_decisions
from tests.unit.backend.load_data.interpretation_fixtures import (
    bids_interval_choices,
    eeg_signal,
    write_bids_run,
)
from XBrainLab.backend.application.data_interpretation_apply import (
    DataInterpretationApplyService,
)
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.load_data import bids as data_interpretation_bids
from XBrainLab.backend.load_data import (
    parsed_cache,
)
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
    build_interpretation_candidate,
)
from XBrainLab.backend.load_data.label_carriers import review_label_carriers
from XBrainLab.backend.load_data.review import validate_interpretation_candidate
from XBrainLab.backend.load_data.scan import scan_source_path


def _candidate_for_bids(
    root: Path, *, carrier_targets: dict[Path, Path] | None = None
) -> InterpretationCandidate:
    scan = scan_source_path(
        scan_id="scan-1",
        source_path=str(root),
        source_hint="bids",
    )
    choices: dict[str, object] = {
        "selected_eeg_files": [str(Path(path)) for path in scan.eeg_files],
        "label_carrier_choices": {
            carrier: {
                **bids_interval_choices(Path(carrier)),
                **(
                    {"target_file": str(carrier_targets[Path(carrier)])}
                    if carrier_targets and Path(carrier) in carrier_targets
                    else {}
                ),
            }
            for carrier in scan.label_carriers
        },
    }
    return build_interpretation_candidate(
        candidate_id="candidate-1",
        scan=scan,
        choices=choices,
    )


def test_strict_bids_keeps_full_issue_evidence_but_bounds_blocker_text(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    eeg, events = write_bids_run(
        root, event_rows=[("0", "1", "left", "1")] * 31 + [("1", "1", "right", "2")]
    )
    scan = scan_source_path(scan_id="scan", source_path=str(root), source_hint="bids")
    plans, _, _ = review_label_carriers(
        [str(events)],
        {
            events.name: {
                "label_field": "trial_type",
                "value_decisions": class_value_decisions({"right": "Right"}),
            }
        },
    )
    review = data_interpretation_bids.review_strict_bids_event_runs(
        bids=scan.bids, selected_eeg_files=[str(eeg)], label_carrier_plan=plans
    )
    summary, *issues = review.evidence["runs"][0]["issues"]
    assert summary == {
        "code": "unresolved_event_value_decisions",
        "row": None,
        "message": "selected event values have no complete semantic decision: left",
    }
    assert issues == [
        {
            "code": "value_decision_unresolved",
            "row": row,
            "message": "selected label has no complete semantic decision",
        }
        for row in range(2, 33)
    ]
    [reason] = review.blocked_reasons
    assert "row 12 (selected label has no complete semantic decision)" in reason
    assert "row 13 (selected label has no complete semantic decision)" not in reason
    assert "20 more issues" in reason


def _blocked_placement_review(root: Path, eeg_path: Path, events_path: Path):
    candidate = _candidate_for_bids(root)
    decision = validate_interpretation_candidate(candidate)
    evidence = candidate.bids["event_validation"]
    run = evidence["runs"][0]

    assert decision.decision == "blocked"
    assert evidence["status"] == "blocked"
    assert evidence["file_mapping"] == {str(eeg_path): str(events_path)}
    assert run["placement"]["status"] == "blocked"
    assert run["placement"]["excluded_event_count"] == 0
    assert any(
        item["severity"] == "blocked"
        and item["target_step"] == "Match Labels"
        and eeg_path.name in item["issue"]
        for item in decision.action_items
    )
    return candidate, decision, run


def test_strict_bids_legal_special_values_remain_schema_evidence_but_block_apply(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    eeg_path, events_path = write_bids_run(
        root,
        event_rows=[
            ("-0.01", "0", "negative-onset", "1"),
            ("n/a", "0", "unknown-onset", "2"),
            ("1", "n/a", "unknown-duration", "3"),
            ("2", "0", "point", "4"),
            ("10", "0", "at-recording-end", "5"),
            ("9.9", "0.2", "past-recording-end", "6"),
        ],
    )

    candidate, _decision, run = _blocked_placement_review(root, eeg_path, events_path)
    assert run["bids_schema"] == {
        "status": "valid",
        "issues": [],
        "legal_special_values": {
            "negative_onset_count": 1,
            "unknown_onset_count": 1,
            "unknown_duration_count": 1,
        },
    }
    assert {issue["code"] for issue in run["issues"]} == {
        "interval_exceeds_recording_end",
        "onset_at_or_after_recording_end",
        "onset_before_stored_recording",
        "onset_unknown",
    }
    assert run["placement"]["usable_event_count"] == 2
    assert run["placement"]["unknown_duration_count"] == 1
    assert run["placement"]["excluded_rows"] == []
    assert run["placement"]["unknown_duration_rows"] == [
        {
            "row": 4,
            "raw_duration": "n/a",
            "placement_duration_seconds": 0.0,
        }
    ]
    assert candidate.label_carrier_plan[0]["placement_review"]["status"] == "blocked"

    raw = Raw(str(eeg_path), eeg_signal(1000))
    apply_service = DataInterpretationApplyService(
        [raw],
        data_filepath=lambda item: str(item.get_filepath()),
        record_label_import=lambda **_kwargs: None,
    )

    result = apply_service.apply_label_carriers(candidate)

    assert result["status"] == "failed"
    assert "Label placement is not ready" in result["reason"]


@pytest.mark.parametrize("duplicate", ["trial_type", " Trial_Type ", " Onset "])
@pytest.mark.parametrize("oversized", [False, True])
def test_strict_bids_rejects_ambiguous_event_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duplicate: str, oversized: bool
) -> None:
    root = tmp_path / "bids"
    _eeg, events = write_bids_run(root, event_rows=[])
    events.write_text(
        f"onset\tduration\ttrial_type\t{duplicate}\n"
        "0\t0\tleft\tright\n1\t0\tright\tleft\n",
        encoding="utf-8-sig",
    )
    if oversized:

        def bypass_cache(*_args, **_kwargs):
            raise parsed_cache.ParsedContentTooLargeError("oversized table")

        monkeypatch.setattr(parsed_cache, "parsed_delimited_table", bypass_cache)

    candidate = _candidate_for_bids(root)
    run = candidate.bids["event_validation"]["runs"][0]
    assert validate_interpretation_candidate(candidate).decision == "blocked"
    assert run["placement"]["status"] == "blocked"
    assert [issue["code"] for issue in run["issues"]] == ["ambiguous_event_column"]
    assert duplicate.strip().lower() in run["issues"][0]["message"]


@pytest.mark.parametrize(
    ("onset", "duration", "issue_code"),
    [
        ("not-a-number", "0", "malformed_onset"),
        ("NaN", "0", "malformed_onset"),
        ("1", "not-a-number", "malformed_duration"),
        ("1", "N/A", "malformed_duration"),
    ],
)
def test_strict_bids_blocks_malformed_required_numeric_values(
    tmp_path: Path,
    onset: str,
    duration: str,
    issue_code: str,
) -> None:
    root = tmp_path / issue_code / onset.replace("/", "-")
    write_bids_run(
        root,
        event_rows=[(onset, duration, "bad", "1"), ("1", "0", "usable", "2")],
    )

    candidate = _candidate_for_bids(root)
    run = candidate.bids["event_validation"]["runs"][0]

    assert validate_interpretation_candidate(candidate).decision == "blocked"
    assert run["bids_schema"]["status"] == "invalid"
    assert {issue["code"] for issue in run["bids_schema"]["issues"]} == {issue_code}
    assert any("field value" in reason for reason in candidate.blocked_reasons)


def test_strict_bids_blocks_known_negative_duration(tmp_path: Path) -> None:
    root = tmp_path / "bids"
    write_bids_run(
        root,
        event_rows=[("1", "-0.1", "negative-duration", "1")],
    )

    candidate = _candidate_for_bids(root)
    run = candidate.bids["event_validation"]["runs"][0]

    assert validate_interpretation_candidate(candidate).decision == "blocked"
    assert run["bids_schema"]["status"] == "invalid"
    assert run["bids_schema"]["issues"] == [
        {
            "code": "negative_duration",
            "row": 2,
            "message": "known duration is negative",
        }
    ]


def test_strict_bids_blocks_when_no_selected_label_event_is_placeable(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    eeg_path, events_path = write_bids_run(
        root,
        event_rows=[
            ("-0.01", "0", "negative-onset", "1"),
            ("n/a", "0", "unknown-onset", "2"),
            ("10", "0", "at-recording-end", "3"),
            ("9.9", "0.2", "past-recording-end", "4"),
        ],
    )

    _candidate, decision, run = _blocked_placement_review(root, eeg_path, events_path)
    assert run["bids_schema"]["status"] == "valid"
    assert run["bids_schema"]["issues"] == []
    assert run["placement"]["usable_event_count"] == 0
    assert {issue["code"] for issue in run["issues"]} == {
        "interval_exceeds_recording_end",
        "onset_at_or_after_recording_end",
        "onset_before_stored_recording",
        "onset_unknown",
        "no_usable_selected_label_events",
    }
    assert any(
        "event placement" in reason.lower() and eeg_path.name in reason
        for reason in decision.blocked_reasons
    )


def test_recording_metadata_cleanup_cannot_mask_original_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    wrapper = MagicMock()
    wrapper.is_raw.return_value = False
    raw = wrapper.get_mne.return_value
    raw.close.side_effect = RuntimeError("cleanup failed")
    monkeypatch.setattr(
        data_interpretation_bids, "load_raw_data", lambda _path: wrapper
    )

    result = data_interpretation_bids._recording_metadata(tmp_path / "run_eeg.fif")

    assert result["issue"]["code"] == "recording_metadata_unavailable"
    assert "not a continuous recording" in result["issue"]["message"]
    assert "cleanup failed" not in result["issue"]["message"]
    raw.close.assert_called_once_with()


def test_strict_bids_accepts_zero_duration_and_interval_ending_at_recording_end(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    eeg_path, events_path = write_bids_run(
        root,
        event_rows=[
            ("9.99", "0", "point", "1"),
            ("9.5", "0.5", "exact-end", "2"),
        ],
    )

    candidate = _candidate_for_bids(root)
    evidence = candidate.bids["event_validation"]
    run = evidence["runs"][0]

    assert evidence["status"] == "safe"
    assert evidence["file_mapping"] == {str(eeg_path): str(events_path)}
    assert run["status"] == "safe"
    assert run["recording_duration_seconds"] == 10.0
    assert run["event_count"] == 2
    assert run["zero_duration_event_count"] == 1
    assert run["bids_schema"]["status"] == "valid"
    assert run["placement"] == {
        "status": "ready",
        "usable_event_count": 2,
        "excluded_event_count": 0,
        "excluded_rows": [],
        "unknown_duration_count": 0,
        "unknown_duration_rows": [],
    }
    assert run["issues"] == []
    assert not any(
        "event timing" in reason.lower() for reason in candidate.blocked_reasons
    )


def test_interval_end_precision_cannot_admit_an_extra_sample(tmp_path: Path) -> None:
    root = tmp_path / "bids"
    write_bids_run(
        root,
        sfreq=2_000_000.0,
        n_times=1_000,
        event_rows=[("0.000499", "0.0000015", "outside", "1")],
    )
    candidate = _candidate_for_bids(root)
    assert any("exceeds the stored EEG end" in r for r in candidate.blocked_reasons)


def _write_two_runs(
    root: Path, first: tuple[str, str, str, str], second: tuple[str, str, str, str]
):
    return (
        write_bids_run(root, event_rows=[first]),
        write_bids_run(root, run="2", event_rows=[second]),
    )


def test_strict_bids_rejects_events_carriers_swapped_between_runs(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    (eeg_1, events_1), (eeg_2, events_2) = _write_two_runs(
        root, ("1", "0", "left", "1"), ("2", "0", "right", "2")
    )

    candidate = _candidate_for_bids(
        root,
        carrier_targets={events_1: eeg_2, events_2: eeg_1},
    )
    evidence = candidate.bids["event_validation"]

    assert evidence["status"] == "blocked"
    assert evidence["file_mapping"] == {
        str(eeg_1): str(events_1),
        str(eeg_2): str(events_2),
    }
    assert {issue["code"] for issue in evidence["pairing_issues"]} == {
        "events_file_targets_wrong_run"
    }
    assert {
        Path(issue["affected_eeg_file"]).name for issue in evidence["pairing_issues"]
    } == {
        eeg_1.name,
        eeg_2.name,
    }
    assert any("wrong BIDS run" in reason for reason in candidate.blocked_reasons)


def test_strict_bids_namespaces_same_event_code_by_selected_run(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    (eeg_1, _events_1), (eeg_2, _events_2) = _write_two_runs(
        root, ("1", "0", "left", "1"), ("1", "0", "right", "1")
    )

    candidate = _candidate_for_bids(root)
    evidence = candidate.bids["event_validation"]

    assert evidence["mapping_conflicts"] == []
    assert evidence["mapping_scope"] == "per_carrier_selected_run"
    plans = {
        Path(plan["selected_target_file"]).name: plan["run_class_map"]
        for plan in candidate.label_carrier_plan
    }
    assert plans == {
        eeg_1.name: {"left": "left"},
        eeg_2.name: {"right": "right"},
    }


@pytest.mark.parametrize("configure_targets", [False, True])
@pytest.mark.parametrize("short_run", [None, "1", "2"])
def test_shared_bids_events_preserve_each_run_review_and_any_blocker(
    tmp_path: Path, short_run: str | None, configure_targets: bool
) -> None:
    recordings = []
    for run in ("1", "2"):
        eeg, events = write_bids_run(
            tmp_path / "bids",
            run=run,
            n_times=50 if run == short_run else 1000,
            event_rows=[("1", "0", "left", "1")],
        )
        recordings.append(eeg)
    plan = {
        "path": str(events),
        "selected_label_field": "trial_type",
        "placement_method": "time_field",
        "time_model": "seconds",
        "value_decisions": {
            "left": {
                "decision": "resolved",
                "role": "stimulus",
                "keep_event": True,
                "use_as_class": True,
                "class_name": "Left",
            }
        },
    }
    if configure_targets:
        plan["selected_target_files"] = [path.name for path in recordings]
    reviewed = data_interpretation_bids.review_strict_bids_event_runs(
        bids={
            "is_bids": True,
            "layout": [
                {"file": str(eeg), "events_file": str(events)} for eeg in recordings
            ],
        },
        selected_eeg_files=[str(eeg) for eeg in recordings],
        label_carrier_plan=[plan],
    )

    assert reviewed.evidence["pairing_issues"] == []
    [carrier] = reviewed.label_carrier_plan
    assert carrier["selected_target_files"] == [str(eeg) for eeg in recordings]
    assert "selected_target_file" not in carrier
    assert set(carrier["bids_event_review_by_target"]) == {
        str(eeg) for eeg in recordings
    }
    assert bool(reviewed.blocked_reasons) is (short_run is not None)
    assert (carrier["placement_review"]["status"] == "blocked") is (
        short_run is not None
    )
    runs = reviewed.evidence["runs"]
    assert [run["status"] == "blocked" for run in runs] == [
        short_run == "1",
        short_run == "2",
    ]


def test_strict_bids_keeps_run_specific_events_json_levels_as_suggestions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    (eeg_1, events_1), (eeg_2, events_2) = _write_two_runs(
        root, ("1", "0", "1", "1"), ("1", "0", "1", "1")
    )
    events_1.with_suffix(".json").write_text(
        json.dumps({"trial_type": {"Levels": {"1": "left hand"}}}),
        encoding="utf-8",
    )
    events_2.with_suffix(".json").write_text(
        json.dumps({"trial_type": {"Levels": {"1": "right hand"}}}),
        encoding="utf-8",
    )

    candidate = _candidate_for_bids(root)
    evidence = candidate.bids["event_validation"]
    plans = {
        Path(plan["selected_target_file"]).name: plan
        for plan in candidate.label_carrier_plan
    }

    assert evidence["mapping_conflicts"] == []
    assert plans[eeg_1.name]["run_class_map"] == {"1": "1"}
    assert plans[eeg_2.name]["run_class_map"] == {"1": "1"}
    assert plans[eeg_1.name]["value_decisions"]["1"]["suggested_name"] == ("left hand")
    assert plans[eeg_2.name]["value_decisions"]["1"]["suggested_name"] == ("right hand")


def test_strict_bids_preserves_numeric_category_lexemes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    _eeg, _events = write_bids_run(
        root,
        event_rows=[
            ("1", "0", "0.0", "1"),
            ("2", "0", "1.0", "2"),
        ],
    )

    candidate = _candidate_for_bids(root)

    plan = candidate.label_carrier_plan[0]
    run = candidate.bids["event_validation"]["runs"][0]
    assert set(plan["value_decisions"]) == {"0.0", "1.0"}
    assert plan["run_class_map"] == {"0.0": "0.0", "1.0": "1.0"}
    assert run["placement"]["status"] == "ready"
    assert {row["selected_label"] for row in run["row_evidence"]} == {"0.0", "1.0"}
    assert "unresolved_event_value_decisions" not in {
        issue["code"] for issue in run["issues"]
    }


@pytest.mark.parametrize(
    ("time_model", "origin", "blocked"),
    [
        ("seconds", "", False),
        ("sample_index", "recording_relative", False),
        ("sample_index", "absolute", True),
    ],
)
def test_missing_first_sample_only_blocks_absolute_sample_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    time_model: str,
    origin: str,
    blocked: bool,
) -> None:
    eeg, events = write_bids_run(
        tmp_path / "bids", event_rows=[("1", "0", "left", "1")]
    )
    monkeypatch.setattr(
        data_interpretation_bids,
        "_recording_metadata",
        lambda *_args, **_kwargs: {
            "sample_count": 1000,
            "sampling_frequency_hz": 100.0,
            "recording_duration": Decimal(10),
            "first_sample": None,
            "issue": None,
        },
    )
    review = data_interpretation_bids.review_strict_bids_event_runs(
        bids={
            "is_bids": True,
            "layout": [{"file": str(eeg), "events_file": str(events)}],
        },
        selected_eeg_files=[str(eeg)],
        label_carrier_plan=[
            {
                "path": str(events),
                "selected_label_field": "trial_type",
                "selected_anchor": "onset",
                "time_model": time_model,
                "sample_index_base": "zero_based",
                "sample_index_origin": origin,
                "placement_method": "time_field",
                "value_decisions": {
                    "left": {
                        "decision": "resolved",
                        "keep_event": True,
                        "use_as_class": True,
                        "class_name": "Left",
                        "role": "stimulus",
                    }
                },
            }
        ],
    )
    assert bool(review.blocked_reasons) is blocked
    if blocked:
        assert "first sample" in " ".join(review.blocked_reasons)
