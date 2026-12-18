"""Internal events, carrier ordering and class decision evidence."""

from pathlib import Path

import pytest

from tests.unit.backend.load_data.candidate_fixtures import (
    _candidate,
    _recordings,
    _scan,
)
from tests.unit.backend.load_data.interpretation_fixtures import (
    eeg_signal,
)
from tests.unit.backend.recording_fixtures import stub_internal_event_counts
from XBrainLab.backend.application.epoch_handoff import build_epoch_handoff
from XBrainLab.backend.load_data import (
    internal_events as data_interpretation_internal_events,
)
from XBrainLab.backend.load_data.applied import AppliedInterpretation
from XBrainLab.backend.load_data.candidate import (
    build_interpretation_candidate,
)
from XBrainLab.backend.load_data.review import (
    validate_interpretation_candidate,
)
from XBrainLab.backend.load_data.scan import ScanResult


def _gdf_scan(label_path: Path) -> ScanResult:
    return _scan(
        eeg_files=["/data/A01T.gdf"],
        label_carriers=[str(label_path)],
        bids={"is_bids": False, "events_files": []},
    )


def test_build_interpretation_candidate_uses_inside_eeg_labels_instead_of_carrier(
    tmp_path,
    monkeypatch,
):
    events = tmp_path / "A01T.mat"
    events.write_text("not parsed when embedded events are selected", encoding="utf-8")
    stub_internal_event_counts(
        monkeypatch, {"768": 36, "769": 18, "770": 18, "1023": 6}
    )

    candidate = _candidate(
        _scan(
            eeg_files=["/data/A01T.gdf"],
            label_carriers=[str(events)],
            label_carrier_sources={str(events): "auto"},
            bids={"is_bids": False, "events_files": []},
        ),
        choices={
            "label_carrier": "embedded_events",
            "label_carrier_choices": {
                str(events): {
                    "label_field": "classlabel",
                    "anchor": "trial order",
                    "time_model": "trial_order",
                }
            },
            "required_label_carriers": [str(tmp_path / "missing.mat")],
        },
    )

    assert candidate.label_carriers == []
    assert candidate.label_carrier_plan == []
    assert candidate.class_map == {}
    assert candidate.event_roles["internal_events"] == "event role candidates"
    assert [
        row["event_code"]
        for row in candidate.internal_event_preview["candidate_label_events"]
    ] == ["769", "770"]
    assert candidate.internal_event_preview["candidate_label_events"][0][
        "evidence"
    ].startswith("Repeated count")
    assert candidate.internal_event_selection["label_event_counts"] == {
        "769": 18,
        "770": 18,
    }
    assert [
        row["event_code"] for row in candidate.internal_event_preview["not_used_events"]
    ] == ["768", "1023"]
    assert all(
        "label carrier alignment" not in item for item in candidate.confirmation_items
    )
    assert candidate.blocked_reasons == []
    assert "choices:label_carrier" in candidate.recipe_trace
    assert "choices:label_carriers" not in candidate.recipe_trace


def test_explicit_empty_internal_label_selection_does_not_restore_suggestions(
    monkeypatch,
):
    stub_internal_event_counts(monkeypatch, {"rt": 10, "square": 10})

    candidate = build_interpretation_candidate(
        candidate_id="candidate-empty-labels",
        scan=_scan(
            eeg_files=["/data/tutorial.set"],
            label_carriers=[],
            label_carrier_sources={},
            bids={"is_bids": False, "events_files": []},
        ),
        choices={
            "label_carrier": "embedded_events",
            "internal_event_selection": {
                "label_event_codes": [],
                "not_label_event_codes": ["rt", "square"],
                "class_map": {},
            },
        },
    )

    assert candidate.internal_event_selection["label_event_codes"] == []
    assert candidate.internal_event_selection["not_label_event_codes"] == [
        "rt",
        "square",
    ]
    assert "class_map" not in candidate.internal_event_selection
    assert candidate.class_map == {}


def _annotated_fif(tmp_path, names):
    import mne

    path = tmp_path / "named_raw.fif"
    raw = eeg_signal(100)
    raw.set_annotations(
        mne.Annotations(
            [(i + 1) / 10 for i in range(len(names))], [0] * len(names), names
        )
    )
    raw.save(path)
    return path


def test_recorded_event_names_are_not_preview_diagnostic_fields(tmp_path):
    names = ["warnings", "scan_warnings", "read_error", "warnings"]
    path = _annotated_fif(tmp_path, names)
    candidate = build_interpretation_candidate(
        candidate_id="named",
        scan=ScanResult(scan_id="scan", source_path=str(path), eeg_files=[str(path)]),
        choices={
            "label_carrier": "embedded_events",
            "internal_event_selection": {"label_event_codes": names},
        },
    )
    assert candidate.internal_event_selection["label_event_counts"] == {
        "warnings": 2,
        "scan_warnings": 1,
        "read_error": 1,
    }


@pytest.mark.parametrize(
    ("selected", "excluded", "roles", "decision"),
    [
        pytest.param(
            ["769"],
            ["768", "1023"],
            {"769": "class label", "768": "not a label", "1023": "not a label"},
            "safe",
            id="complete",
        ),
        pytest.param(None, None, None, "needs_confirmation", id="suggested"),
        pytest.param(["769"], ["768"], None, "needs_confirmation", id="partial"),
        pytest.param(
            ["769"],
            ["768", "1023"],
            dict.fromkeys(["768", "769", "1023"], "not a label"),
            "needs_confirmation",
            id="role-conflict",
        ),
        pytest.param(
            ["769"],
            ["768", "769", "1023"],
            {"769": "class label", "768": "not a label", "1023": "not a label"},
            "needs_confirmation",
            id="overlap",
        ),
        pytest.param(
            ["769", "stale-removed"],
            ["768", "1023"],
            {
                "769": "class label",
                "768": "not a label",
                "1023": "not a label",
                "stale-removed": "class label",
            },
            "needs_confirmation",
            id="stale",
        ),
    ],
)
def test_internal_event_confirmation_requires_complete_consistent_decisions(
    monkeypatch,
    selected,
    excluded,
    roles,
    decision,
):
    stub_internal_event_counts(monkeypatch, {"768": 36, "769": 18, "1023": 6})
    choices: dict[str, object] = {"label_carrier": "embedded_events"}
    if selected is not None:
        names = {"769": "Left hand", "stale-removed": "Stale class"}
        classes = {code: names[code] for code in selected}
        choices.update(
            class_map=classes,
            internal_event_selection={
                "label_event_codes": selected,
                "not_label_event_codes": excluded,
                "class_map": classes,
            },
        )
    if roles is not None:
        choices["event_roles"] = roles

    candidate = build_interpretation_candidate(
        candidate_id="internal",
        scan=_recordings("/data/A01T.gdf", metadata=[]),
        choices=choices,
    )

    assert candidate.confirmation_items == (
        []
        if decision == "safe"
        else [
            "Confirm which events are trial anchors, class cues, responses, artifacts, or boundaries."
        ]
    )
    validation = validate_interpretation_candidate(
        candidate, recheck_content_identity=False
    )
    assert validation.decision == decision


def test_extension_only_internal_event_context_needs_confirmation(monkeypatch):
    stub_internal_event_counts(monkeypatch, {})
    candidate = build_interpretation_candidate(
        candidate_id="candidate-empty-edf-events",
        scan=ScanResult(
            scan_id="scan",
            source_path="/data",
            source_kind="folder",
            eeg_files=["/data/no-events.edf"],
        ),
        choices={"label_carrier": "embedded_events"},
    )
    assert candidate.event_roles["internal_events"] == "event role candidates"
    assert candidate.confirmation_items == [
        "Confirm which events are trial anchors, class cues, responses, artifacts, or boundaries."
    ]
    validation = validate_interpretation_candidate(
        candidate, recheck_content_identity=False
    )
    assert validation.decision == "needs_confirmation"


def test_build_interpretation_candidate_uses_per_file_internal_event_evidence(
    monkeypatch,
):
    files = ["/data/A01T.gdf", "/data/A02T.gdf", "/data/A03T.gdf"]
    observed = set()

    def read_events(path):
        observed.add(Path(path).name)
        counts = {"768": 72, "769": 36, "770": 36, "1023": 2, "32766": 1}
        if Path(path).name != "A03T.gdf":
            counts = {
                "768": 108,
                "769": 36,
                "770": 36,
                "772": 36,
                "1023": 2,
                "32766": 1,
            }
        return {
            "events": {
                code: {"count": count, "description": code}
                for code, count in counts.items()
            }
        }

    monkeypatch.setattr(
        data_interpretation_internal_events,
        "_read_internal_events_for_file",
        read_events,
    )
    candidate = _candidate(
        _recordings(*files),
        choices={
            "selected_eeg_files": files.copy(),
            "label_carrier": "embedded_events",
        },
    )

    assert observed == {Path(path).name for path in files}
    preview = candidate.internal_event_preview
    rows_by_code = {row["event_code"]: row for row in preview["candidate_label_events"]}
    other_by_code = {row["event_code"]: row for row in preview["not_used_events"]}

    assert preview["source"] == "mne_internal_events"
    assert preview["file_count"] == 3
    assert list(rows_by_code) == ["769", "770", "772"]
    assert rows_by_code["769"]["event_count"] == 108
    assert rows_by_code["769"]["coverage"] == "3/3 files"
    assert "same count/file" in rows_by_code["769"]["evidence"]
    assert rows_by_code["772"]["coverage"] == "2/3 files"
    assert rows_by_code["772"]["missing_files"] == ["A03T.gdf"]
    assert "missing A03T.gdf" in rows_by_code["772"]["evidence"]
    assert other_by_code["768"]["use_as"] == "Trial timing"
    assert other_by_code["1023"]["use_as"] == "Exclude bad trials"
    assert other_by_code["1023"]["reason"] == "Rejected / artifact trial"
    assert other_by_code["32766"]["use_as"] == "Ignore"
    assert other_by_code["32766"]["reason"] == "System / boundary marker"
    assert candidate.class_map == {}
    assert candidate.class_map_source == ""


def _event_order_candidate(
    tmp_path, monkeypatch, counts, *, labels=(1, 2, 1, 2), **selection
):
    from scipy.io import savemat

    label_path = tmp_path / "A01T.mat"
    savemat(label_path, {"classlabel": list(labels)})
    descriptions = {
        "1023": "artifact",
        "768": "768" if "anchor" in selection else "trial start",
    }

    stub_internal_event_counts(monkeypatch, counts, descriptions=descriptions)
    choice = {"label_field": "classlabel", "placement_method": "eeg_event", **selection}
    return _candidate(
        _gdf_scan(label_path),
        choices={"label_carrier_choices": {str(label_path): choice}},
    )


def test_build_interpretation_candidate_reviews_external_event_order_placement(
    tmp_path,
    monkeypatch,
):
    candidate = _event_order_candidate(
        tmp_path, monkeypatch, {"768": 4, "1023": 1}, anchor="768"
    )
    review = candidate.label_carrier_plan[0]["placement_review"]

    assert review["method"] == "eeg_event"
    assert review["status"] == "ready"
    assert review["label_rows"] == 4
    assert review["selected_eeg_events"] == 4
    assert review["matched"] == 4
    assert review["excluded_eeg_events"] == 1


def test_build_interpretation_candidate_reviews_multiple_event_order_targets(
    tmp_path,
    monkeypatch,
):
    candidate = _event_order_candidate(
        tmp_path,
        monkeypatch,
        {"768": 4, "769": 2, "770": 2, "1023": 1},
        target_event_codes=["769", "770"],
    )

    plan = candidate.label_carrier_plan[0]
    review = plan["placement_review"]

    assert plan["selected_target_event_codes"] == ["769", "770"]
    assert plan["selected_anchor"] == "769"
    assert review["method"] == "eeg_event"
    assert review["status"] == "ready"
    assert review["target_events"] == ["769", "770"]
    assert review["selected_eeg_events"] == 4
    assert review["matched"] == 4
    assert review["excluded_eeg_events"] == 1


def test_build_interpretation_candidate_explains_event_order_count_mismatch(
    tmp_path,
    monkeypatch,
):
    candidate = _event_order_candidate(
        tmp_path,
        monkeypatch,
        {"768": 5, "769": 2, "770": 2},
        target_event_codes=["768"],
    )

    review = candidate.label_carrier_plan[0]["placement_review"]

    assert review["status"] == "needs_review"
    assert review["label_rows"] == 4
    assert review["selected_eeg_events"] == 5
    assert review["unlabeled_eeg_events"] == 1
    assert review["unmatched_label_rows"] == 0
    assert (
        review["summary"]
        == "1 selected EEG event has no label (4 label rows, 5 selected events)."
    )
    assert (
        review["next_action"]
        == "Uncheck extra target events or choose a label field with more rows."
    )


def test_build_interpretation_candidate_blocks_missing_event_order_target(
    tmp_path,
    monkeypatch,
):
    candidate = _event_order_candidate(
        tmp_path, monkeypatch, {"768": 2}, labels=(1, 2), target_event_codes=["769"]
    )

    review = candidate.label_carrier_plan[0]["placement_review"]
    assert review["status"] == "blocked"
    assert any(
        "Target EEG event(s) were not found" in item
        for item in candidate.blocked_reasons
    )


def _review_event_code_table(tmp_path, *, rows, codes):
    labels = tmp_path / "labels.tsv"
    labels.write_text("event_code\tcondition\n" + rows, encoding="utf-8")
    eeg = _annotated_fif(tmp_path, codes)
    candidate = _candidate(
        _scan(
            eeg_files=[str(eeg)],
            label_carriers=[str(labels)],
            bids={"is_bids": False, "events_files": []},
        ),
        choices={
            "label_carrier_choices": {
                str(labels): {
                    "label_field": "condition",
                    "anchor": "event_code",
                    "placement_method": "event_code",
                }
            }
        },
    )

    return candidate.label_carrier_plan[0]["placement_review"]


def test_build_interpretation_candidate_reviews_event_code_placement(
    tmp_path,
):
    review = _review_event_code_table(
        tmp_path,
        rows="11\tleft\n12\tright\n",
        codes=["11", "11", "12"],
    )

    assert review["method"] == "event_code"
    assert review["status"] == "ready"
    assert review["matched_codes"] == ["11", "12"]
    assert review["missing_codes"] == []
    assert review["code_mappings"] == [
        {
            "event_code": "11",
            "label_values": ["left"],
            "label_rows": 1,
            "eeg_event_count": 2,
            "status": "ready",
            "conflict": False,
            "duplicate_rows": False,
            "review": "Ready.",
        },
        {
            "event_code": "12",
            "label_values": ["right"],
            "label_rows": 1,
            "eeg_event_count": 1,
            "status": "ready",
            "conflict": False,
            "duplicate_rows": False,
            "review": "Ready.",
        },
    ]
    assert review["summary"] == "All 2 label event codes match EEG events."


def test_build_interpretation_candidate_flags_repeated_event_code_rows(
    tmp_path,
):
    review = _review_event_code_table(
        tmp_path,
        rows="11\tleft\n12\tright\n11\tleft\n",
        codes=["11", "11", "12"],
    )

    assert review["status"] == "needs_review"
    assert review["duplicate_codes"] == ["11"]
    assert review["code_mappings"][0]["duplicate_rows"] is True
    assert review["code_mappings"][0]["review"] == (
        "Repeated rows; event-code placement expects one row per code."
    )


def test_build_interpretation_candidate_flags_conflicting_event_code_labels(
    tmp_path,
):
    review = _review_event_code_table(
        tmp_path,
        rows="11\tleft\n11\tright\n",
        codes=["11", "11"],
    )

    assert review["status"] == "needs_review"
    assert review["conflict_codes"] == ["11"]
    assert review["duplicate_codes"] == []
    assert review["code_mappings"][0]["label_values"] == ["left", "right"]
    assert review["code_mappings"][0]["review"] == (
        "Same code maps to multiple label values."
    )


def test_build_interpretation_candidate_defaults_marker_table_to_event_code_placement(
    tmp_path,
    monkeypatch,
):
    labels = tmp_path / "markers.csv"
    labels.write_text(
        "event_code,label\n31,target\n32,nontarget\n31,target\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        data_interpretation_internal_events,
        "_read_internal_events_for_file",
        lambda _path: {
            "events": {
                "31": {"count": 2, "description": "target marker"},
                "32": {"count": 1, "description": "nontarget marker"},
            }
        },
    )

    candidate = _candidate(
        _scan(
            source_kind="folder",
            eeg_files=["/data/sub-01.gdf"],
            label_carriers=[str(labels)],
            label_carrier_sources={str(labels): "user_added"},
            bids={"is_bids": False, "events_files": []},
        ),
    )

    plan = candidate.label_carrier_plan[0]
    review = plan["placement_review"]

    assert plan["selected_label_field"] == "label"
    assert plan["placement_method"] == "event_code"
    assert plan["selected_anchor"] == "event_code"
    assert review["method"] == "event_code"
    assert review["status"] == "needs_review"
    assert review["duplicate_codes"] == ["31"]
    assert review["matched_codes"] == ["31", "32"]


def test_build_interpretation_candidate_uses_format_neutral_event_pattern(
    monkeypatch,
):
    stub_internal_event_counts(monkeypatch, {"1": 40, "11": 20, "12": 20})

    candidate = _candidate(
        _recordings("/data/session.edf"),
        choices={"label_carrier": "embedded_events"},
    )

    preview = candidate.internal_event_preview
    candidate_codes = [row["event_code"] for row in preview["candidate_label_events"]]
    other_by_code = {row["event_code"]: row for row in preview["not_used_events"]}

    assert candidate_codes == ["11", "12"]
    assert preview["candidate_label_events"][0]["evidence"].startswith("Repeated count")
    assert other_by_code["1"]["use_as"] == "Trial timing"


def test_build_interpretation_candidate_preserves_run_dependent_event_mapping(
    monkeypatch,
):
    stub_internal_event_counts(monkeypatch, {"T1": 15, "T2": 15})

    candidate = _candidate(
        _recordings("/data/S001R04.edf"),
        choices={
            "label_carrier": "embedded_events",
            "run_event_mappings": {
                "S001R04.edf": {"T1": "left fist", "T2": "right fist"},
            },
        },
    )

    assert candidate.run_event_mappings == {
        "S001R04.edf": {"T1": "left fist", "T2": "right fist"},
    }
    assert not any(
        "Confirm run-dependent T1/T2 event mapping" in item
        for item in candidate.confirmation_items
    )


def test_build_interpretation_candidate_keeps_response_and_comment_events_out_of_labels(
    monkeypatch,
):
    stub_internal_event_counts(
        monkeypatch,
        {"Stimulus/S 1": 20, "Response/R 1": 20, "Comment": 1, "New Segment/": 1},
    )

    candidate = _candidate(
        _recordings("/data/sub-01.vhdr"),
        choices={"label_carrier": "embedded_events"},
    )

    not_used = {
        row["event_code"]: row
        for row in candidate.internal_event_preview["not_used_events"]
    }
    assert not_used["Response/R 1"]["use_as"] == "Response"
    assert not_used["Comment"]["use_as"] == "Ignore"
    assert not_used["New Segment/"]["use_as"] == "Ignore"


def test_brainvision_internal_event_spacing_survives_review_and_usable_class_count(
    monkeypatch,
):
    marker_counts = {
        "Stimulus/S  1": 240,
        "Stimulus/S  2": 60,
    }
    stub_internal_event_counts(monkeypatch, marker_counts)
    class_map = {
        "Stimulus/S  1": "NonTarget",
        "Stimulus/S  2": "Target",
    }

    candidate = _candidate(
        _recordings("/data/sub-01_task-ERP_eeg.vhdr", source_kind="file"),
        choices={
            "label_carrier": "embedded_events",
            "class_map": class_map,
            "internal_event_selection": {
                "label_event_codes": list(marker_counts),
            },
            "run_event_mappings": {
                "sub-01_task-ERP_eeg.vhdr": class_map,
            },
        },
    )

    observed_counts = {
        row["event_code"]: row["event_count"]
        for bucket in ("candidate_label_events", "not_used_events")
        for row in candidate.internal_event_preview[bucket]
    }
    assert observed_counts == marker_counts
    assert candidate.internal_event_selection["label_event_counts"] == marker_counts

    applied = AppliedInterpretation(
        interpretation_id="interpretation-1",
        candidate_id=candidate.candidate_id,
        source_path=candidate.source_path,
        source_kind=candidate.source_kind,
        loaded_files=list(candidate.selected_eeg_files),
        event_roles=dict(candidate.event_roles),
        class_map=dict(candidate.class_map),
        internal_event_selection=dict(candidate.internal_event_selection),
        run_event_mappings={
            key: dict(mapping) for key, mapping in candidate.run_event_mappings.items()
        },
    )

    handoff = build_epoch_handoff(None, applied)

    assert handoff["default_epoch_events"] == list(marker_counts)
    assert handoff["event_label_aliases"] == class_map
    assert handoff["usable_class_labels"] == ["NonTarget", "Target"]
    assert handoff["supervised_ready"] is True


def test_run_mappings_match_windows_paths_without_crossing_recordings():
    first = r"D:\a\same.edf"
    second = r"D:\b\same.edf"
    third = r"D:\c\same.edf"
    fourth = r"D:\d\same.edf"
    labels = data_interpretation_internal_events.resolve_run_event_mappings(
        [first, second, third, fourth],
        {
            first: {"T1": "exact"},
            "D:/A/same.edf": {"T1": "conflicting spelling"},
            "D:/B/SAME.EDF": {"T1": "normalized"},
            "D:/X/SAME.EDF": {"T1": "other directory"},
            "same.edf": {"T1": "ambiguous"},
            "D:/LABELS/C.TSV": {"T1": "paired"},
            "D:/D/SAME.EDF": {"T1": "conflict one"},
            "d:/d/same.edf": {"T1": "conflict two"},
        },
        carrier_targets={second: r"D:\labels\c.tsv", third: r"D:\labels\c.tsv"},
        label_carriers=[r"D:\labels\c.tsv"],
    )
    assert labels == {
        first: {"T1": "exact"},
        second: {"T1": "normalized"},
        third: {"T1": "paired"},
        fourth: {},
    }
