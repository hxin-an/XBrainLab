from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest

from tests.interpretation_choices import class_value_decisions
from tests.unit.backend.load_data.interpretation_fixtures import (
    bids_interval_choices,
    eeg_signal,
    write_bids_run,
)
from tests.unit.backend.path_assertions import assert_filesystem_path_lists_equal
from tests.unit.backend.resource_fixtures import stub_system_ram
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
    resource_guard,
)
from XBrainLab.backend.application.data_interpretation_apply import (
    DataInterpretationApplyService,
)
from XBrainLab.backend.application.epoch_context import EPOCH_HINT_KEY
from XBrainLab.backend.application.epoch_handoff import (
    label_epoch_hint,
)
from XBrainLab.backend.application.label_resource_admission import admit_label_resources
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.load_data import bids as data_interpretation_bids
from XBrainLab.backend.load_data import (
    parsed_cache,
)
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
)
from XBrainLab.backend.load_data.label_resource_reader import LabelResourceSpec


def _preview_intervals(
    service: ApplicationService, events: Path, *, eeg: Path | None = None
):
    choices: dict[str, object] = {
        "label_carrier_choices": {str(events): bids_interval_choices(events)}
    }
    if eeg is not None:
        choices["selected_eeg_files"] = [str(eeg)]
    return service.execute(PreviewInterpretationCommand(choices=choices))


@pytest.mark.parametrize("use_streaming_fallback", [False, True])
def test_bids_label_field_recommendation_ignores_unselected_run_carriers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_streaming_fallback: bool,
) -> None:
    if use_streaming_fallback:

        def oversized_table(*args, **kwargs):
            raise parsed_cache.ParsedContentTooLargeError(
                "exercise bounded streaming recommendation"
            )

        monkeypatch.setattr(
            parsed_cache,
            "parsed_delimited_table",
            oversized_table,
        )
    root = tmp_path / "bids"
    selected_eeg, selected_events = write_bids_run(
        root,
        event_rows=[
            ("0", "0", "stimulus", "standard"),
            ("1", "0", "stimulus", "oddball"),
            ("2", "0", "response", "response"),
        ],
    )
    selected_events.with_suffix(".json").write_text(
        json.dumps(
            {
                "trial_type": {
                    "Levels": {
                        "stimulus": "Auditory stimulus",
                        "response": "Behavioral response",
                    }
                },
                "value": {
                    "Levels": {
                        "standard": "Standard tone",
                        "oddball": "Oddball tone",
                        "response": "Button response",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    unselected_eeg, unselected_events = write_bids_run(
        root,
        run="2",
        event_rows=[
            ("0", "0", "left_hand", "769"),
            ("1", "0", "right_hand", "770"),
        ],
    )
    unselected_events.with_suffix(".json").write_text(
        json.dumps(
            {
                "trial_type": {
                    "Levels": {
                        "left_hand": "Left hand",
                        "right_hand": "Right hand",
                    }
                },
                "value": {"Description": "Hardware trigger code"},
            }
        ),
        encoding="utf-8",
    )

    def recommendations(*recordings: Path):
        with closing(ApplicationService()) as service:
            assert service.execute(ScanSourceCommand(str(root), source_hint="bids")).ok
            preview = service.execute(
                PreviewInterpretationCommand(
                    choices={"selected_eeg_files": [str(path) for path in recordings]}
                )
            )
            assert preview.ok
            return preview.diagnostics["preview"]["label_carrier_preview"]

    selected_carriers = recommendations(selected_eeg)
    assert [row["path"] for row in selected_carriers] == [str(selected_events)]
    assert [row["selected_target_file"] for row in selected_carriers] == [
        str(selected_eeg)
    ]
    assert selected_carriers[0]["selected_label_field"] == "value"
    recommendation = selected_carriers[0]["label_field_recommendation"]
    assert recommendation["field"] == "value"
    assert recommendation["facts"]["selected_run_count"] == 1

    combined_carriers = recommendations(selected_eeg, unselected_eeg)
    assert {row["path"] for row in combined_carriers} == {
        str(selected_events),
        str(unselected_events),
    }
    assert {row["selected_label_field"] for row in combined_carriers} == {"trial_type"}
    assert (
        combined_carriers[0]["label_field_recommendation"]["facts"][
            "selected_run_count"
        ]
        == 2
    )


def test_bids_preview_blocks_before_events_tsv_materialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    _eeg_path, events_path = write_bids_run(
        root,
        event_rows=[("0", "1", "left", "1")],
    )
    service = ApplicationService()
    stub_system_ram(monkeypatch, available=64, total=128)

    def _must_not_read_events(_path: Path):
        pytest.fail("events.tsv was materialized before the blocking RAM preflight")

    monkeypatch.setattr(
        data_interpretation_bids, "_read_events_rows", _must_not_read_events
    )

    result = service.execute(
        ReviewInterpretationCommand(
            source_path=str(root),
            source_hint="bids",
        ),
    )

    assert result.failed is True
    assert result.diagnostics["resource_preflight"]["risk_level"] == "blocking"
    assert result.diagnostics["resource_preflight"]["label_carrier_count"] == 1
    assert (
        result.diagnostics["resource_preflight"]["label_carrier_file_bytes"]
        == events_path.stat().st_size
    )


def _blocked_bids_intervals(root: Path, rows: list[tuple[str, str, str, str]]):
    eeg_path, events_path = write_bids_run(root, event_rows=rows)
    with closing(ApplicationService()) as service:
        assert service.execute(ScanSourceCommand(str(root), source_hint="bids")).ok
        preview = _preview_intervals(service, events_path, eeg=eeg_path)
        validation = service.execute(ValidateInterpretationCommand())
        applied = service.execute(ApplyInterpretationCommand(confirmed=True))
        assert preview.ok is True
        assert validation.ok is True
        decision = validation.diagnostics["validation_decision"]
        assert decision["decision"] == "blocked"
        assert applied.ok is False
        assert applied.state.raw.count == 0
        return (
            preview.diagnostics["preview"]["bids"]["event_validation"]["runs"][0],
            decision,
            applied.message,
        )


@pytest.mark.parametrize(
    ("invalid_row", "issue_code"),
    [
        (("-0.01", "0", "outside", "2"), "onset_before_stored_recording"),
        (("10", "0", "outside", "2"), "onset_at_or_after_recording_end"),
        (("9.9", "0.2", "outside", "2"), "interval_exceeds_recording_end"),
        (("n/a", "0", "outside", "2"), "onset_unknown"),
    ],
)
def test_strict_bids_blocks_partial_timestamp_placement_before_apply(
    tmp_path: Path,
    invalid_row: tuple[str, str, str, str],
    issue_code: str,
) -> None:
    run, _, _ = _blocked_bids_intervals(
        tmp_path / "bids", [("1", "0", "left", "1"), invalid_row]
    )
    assert run["placement"]["status"] == "blocked"
    assert issue_code in {issue["code"] for issue in run["issues"]}


def test_strict_bids_excludes_missing_selected_labels_without_blocking_import(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    eeg_path, events_path = write_bids_run(
        root,
        event_rows=[
            ("1", "0", "stimulus", "standard"),
            ("2", "0", "n/a", "ignore"),
        ],
    )
    service = ApplicationService()
    assert service.execute(
        ScanSourceCommand(source_path=str(root), source_hint="bids")
    ).ok
    preview = service.execute(
        PreviewInterpretationCommand(
            choices={
                "selected_eeg_files": [str(eeg_path)],
                "label_carrier_choices": {
                    str(events_path): {
                        "label_field": "trial_type",
                        "anchor": "onset",
                        "duration_field": "duration",
                        "time_model": "seconds",
                        "placement_method": "time_field",
                        "value_decisions": class_value_decisions(
                            {"stimulus": "stimulus"}
                        ),
                    }
                },
            }
        )
    )
    validation = service.execute(ValidateInterpretationCommand())
    applied = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert preview.ok is True
    run = preview.diagnostics["preview"]["bids"]["event_validation"]["runs"][0]
    assert run["placement"]["status"] == "ready_with_exclusions"
    assert run["placement"]["usable_event_count"] == 1
    assert run["placement"]["excluded_event_count"] == 1
    assert run["placement"]["excluded_row_count"] == 1
    assert "excluded_rows" not in run["placement"]
    decision = validation.diagnostics["validation_decision"]
    assert decision["decision"] == "safe"
    assert decision["blocked_reasons"] == []
    assert applied.ok is True
    assert applied.state.raw.count == 1
    assert applied.diagnostics["label_apply"]["bids_placement"][0][
        "excluded_reasons"
    ] == {"selected_label_missing": 1}


def test_application_rejects_non_placeable_bids_rows_before_loading_raw(
    tmp_path: Path,
) -> None:
    run, _, _ = _blocked_bids_intervals(
        tmp_path / "bids",
        [
            ("-0.1", "0", "negative-onset", "1"),
            ("n/a", "0", "unknown-onset", "2"),
            ("1", "n/a", "unknown-duration", "3"),
            ("2", "0", "point", "4"),
        ],
    )

    assert run["placement"]["usable_event_count"] == 2
    assert run["placement"]["unknown_duration_count"] == 1


@pytest.mark.parametrize(
    ("changed_rows", "changed_field"),
    [
        ([("2", "0", "left", "1")], "onset"),
        ([("1", "1", "left", "1")], "duration"),
        ([("1", "0", "foot", "1")], "label"),
        ([("1", "0", "left", "2")], "event code"),
    ],
)
def test_apply_fails_closed_when_reviewed_bids_event_content_changes(
    tmp_path: Path,
    changed_rows: list[tuple[str, str, str, str]],
    changed_field: str,
) -> None:
    root = tmp_path / "bids"
    eeg_path, events_path = write_bids_run(
        root,
        event_rows=[("1", "0", "left", "1")],
    )
    reviewed_size = events_path.stat().st_size
    service = ApplicationService()

    scan = service.execute(ScanSourceCommand(source_path=str(root), source_hint="bids"))
    preview = _preview_intervals(service, events_path, eeg=eeg_path)
    validation = service.execute(ValidateInterpretationCommand())

    events_path.write_text(
        "onset\tduration\ttrial_type\tvalue\n"
        + "".join("\t".join(row) + "\n" for row in changed_rows),
        encoding="utf-8",
    )
    assert events_path.stat().st_size == reviewed_size, (
        f"{changed_field} mutation must preserve file size so the regression proves "
        "content identity, not stat metadata, protects Apply"
    )

    applied = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert scan.ok is True
    assert preview.ok is True
    assert validation.ok is True
    assert applied.failed is True
    assert applied.error_type.value == "precondition"
    assert "changed after preview" in applied.message.lower()
    assert "review" in applied.message.lower()
    assert applied.diagnostics["code"] == (
        "interpretation_content_changed_after_review"
    )
    assert_filesystem_path_lists_equal(
        applied.diagnostics["changed_paths"],
        [events_path],
    )
    assert applied.diagnostics["next_action"] == "preview_and_review_again"
    assert applied.state.raw.count == 0


def test_validate_fails_closed_when_reviewed_bids_events_sidecar_changes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    eeg_path, events_path = write_bids_run(
        root,
        event_rows=[("1", "0", "left", "1")],
    )
    sidecar_path = events_path.with_suffix(".json")
    sidecar_path.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "Hand"}}}),
        encoding="utf-8",
    )
    reviewed_size = sidecar_path.stat().st_size
    service = ApplicationService()

    service.execute(ScanSourceCommand(source_path=str(root), source_hint="bids"))
    preview = _preview_intervals(service, events_path, eeg=eeg_path)
    identity = preview.diagnostics["preview"]["content_identity"]
    assert {row["role"] for row in identity["files"]} == {
        "selected_eeg",
        "label_carrier",
        "bids_events_json",
    }

    sidecar_path.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "Foot"}}}),
        encoding="utf-8",
    )
    assert sidecar_path.stat().st_size == reviewed_size

    validation = service.execute(ValidateInterpretationCommand())

    decision = validation.diagnostics["validation_decision"]
    assert validation.ok is True
    assert decision["decision"] == "blocked"
    assert any(
        "changed after preview" in item.lower() for item in decision["blocked_reasons"]
    )
    assert any(
        item["target_step"] == "Load Labels" and item["severity"] == "blocked"
        for item in decision["action_items"]
    )
    assert validation.state.raw.count == 0


def test_strict_bids_zero_usable_rows_block_application_before_loading_raw(
    tmp_path: Path,
) -> None:
    _, decision, message = _blocked_bids_intervals(
        tmp_path / "bids", [("-0.01", "0", "negative-onset", "1")]
    )
    assert decision["action_items"][0]["severity"] == "blocked"
    assert "sub-01_task-mi_run-1_eeg.fif" in decision["action_items"][0]["issue"]
    assert "no usable selected-label BIDS events" in message


@pytest.mark.parametrize(
    "sfreq,n_times,onset,duration,expected_sample",
    [
        (512, 186 * 512, "181.58203125", "4.417969", 92970),
        (512, 186 * 512, "181.58203125", "4.417972", None),
        (512, 186 * 512, "181.58203125", "4.419922", None),
        (3, 1, "0", "0.3333343333333333333333333333", None),
        (7, 1, "0", "0.1428581428571428571428571429", None),
        (3, 1, "0", "0.3333333333333333", 0),
        (7, 1, "0", "0.14285714285714285", 0),
    ],
)
def test_interval_precision_edge_agrees_between_preview_and_apply(
    tmp_path: Path,
    sfreq: float,
    n_times: int,
    onset: str,
    duration: str,
    expected_sample: int | None,
):
    allowed = expected_sample is not None
    root = tmp_path / "bids"
    eeg, events = write_bids_run(
        root,
        sfreq=sfreq,
        n_times=n_times,
        event_rows=[(onset, duration, "right_hand", "2")],
    )
    original = events.read_bytes()
    with closing(ApplicationService()) as service:
        assert service.execute(ScanSourceCommand(str(root), source_hint="bids")).ok
        preview = _preview_intervals(service, events)
        assert preview.ok
        validated = service.execute(ValidateInterpretationCommand())
        assert validated.ok
        assert bool(validated.state.interpretation.blocked_reasons) is not allowed
        applied = service.execute(ApplyInterpretationCommand(confirmed=True))
        assert applied.ok is allowed, applied.message
        assert applied.state.raw.count == int(allowed)
        if allowed:
            loaded = service.study.loaded_data_list[0]
            assert loaded.get_filepath() == str(eeg)
            event_rows, event_id = loaded.get_event_list()
            assert event_id == {"right_hand": 1}
            assert event_rows.tolist() == [[expected_sample, 0, 1]]
            assert loaded.get_mne().n_times == n_times
        else:
            assert "exceeds the stored EEG end" in " ".join(
                applied.state.interpretation.blocked_reasons
            )
        assert events.read_bytes() == original


def test_strict_bids_preview_uses_admitted_header_bounds_without_loading_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    eeg_path, events_path = write_bids_run(
        root,
        event_rows=[
            ("9.99", "0", "point", "1"),
            ("9.5", "0.5", "exact-end", "2"),
        ],
    )
    service = ApplicationService()
    scan_result = service.execute(
        ScanSourceCommand(source_path=str(root), source_hint="bids")
    )
    monkeypatch.setattr(
        data_interpretation_bids,
        "load_raw_data",
        lambda _path: pytest.fail("BIDS preview reloaded admitted EEG signal data"),
    )

    preview_result = _preview_intervals(service, events_path, eeg=eeg_path)

    assert scan_result.ok is True
    assert preview_result.ok is True
    run = preview_result.diagnostics["preview"]["bids"]["event_validation"]["runs"][0]
    assert run["status"] == "safe"
    assert run["sample_count"] == 1000
    assert run["sampling_frequency_hz"] == 100.0
    assert run["recording_duration_seconds"] == 10.0


def test_timestamp_label_apply_uses_per_run_mapping_instead_of_global_mapping(
    tmp_path: Path,
) -> None:
    events_1 = tmp_path / "sub-01_task-mi_run-1_events.tsv"
    events_2 = tmp_path / "sub-01_task-mi_run-2_events.tsv"
    for path in (events_1, events_2):
        path.write_text(
            "onset\tduration\ttrial_type\n1\t0\tT1\n",
            encoding="utf-8",
        )
    eeg_1 = tmp_path / "sub-01_task-mi_run-1_eeg.fif"
    eeg_2 = tmp_path / "sub-01_task-mi_run-2_eeg.fif"
    raw_1 = Raw(str(eeg_1), eeg_signal(300))
    raw_2 = Raw(str(eeg_2), eeg_signal(300))
    service = DataInterpretationApplyService(
        [raw_1, raw_2],
        data_filepath=lambda raw: str(raw.get_filepath()),
        record_label_import=lambda **_kwargs: None,
    )
    candidate = InterpretationCandidate(
        candidate_id="candidate-1",
        scan_id="scan-1",
        source_path=str(tmp_path),
        source_kind="bids",
        selected_eeg_files=[str(eeg_1), str(eeg_2)],
        label_carriers=[str(events_1), str(events_2)],
        label_carrier_plan=[
            {
                "path": str(events),
                "name": events.name,
                "format": "BIDS events",
                "selected_label_field": "trial_type",
                "selected_anchor": "onset",
                "selected_duration_field": "duration",
                "time_model": "seconds",
                "placement_method": "interval",
                "granularity": "trial",
                "selected_target_file": str(eeg),
                "placement_review": {"status": "ready"},
            }
            for events, eeg in ((events_1, eeg_1), (events_2, eeg_2))
        ],
        class_map={"T1": "global-wrong"},
        run_event_mappings={
            eeg_1.name: {"T1": "left hand"},
            eeg_2.name: {"T1": "right hand"},
        },
    )

    label_resources = admit_label_resources(
        [
            LabelResourceSpec(
                path=str(path),
                label_field="trial_type",
                anchor="onset",
                duration_field="duration",
            )
            for path in (events_1, events_2)
        ],
        resource_guard.check_import_resource_preflight([str(events_1), str(events_2)]),
    )

    result = service.apply_label_carriers(candidate, label_resources)

    assert result["status"] == "applied"
    assert raw_1.get_event_list()[1] == {"left hand": 1}
    assert raw_2.get_event_list()[1] == {"right hand": 1}
    hint_1 = raw_1.get_runtime_detail("data_interpretation_epoch_hint")
    hint_2 = raw_2.get_runtime_detail("data_interpretation_epoch_hint")
    assert isinstance(hint_1, dict) and isinstance(hint_2, dict)
    assert hint_1["class_map"] == {"T1": "left hand"}
    assert hint_2["class_map"] == {"T1": "right hand"}
    assert hint_1["source"] == "BIDS events.tsv"
    assert hint_2["source"] == "BIDS events.tsv"


def test_bids_shaped_external_table_keeps_external_epoch_source() -> None:
    candidate = InterpretationCandidate(
        candidate_id="candidate-1",
        scan_id="scan-1",
        source_path="/data/recording.fif",
        source_kind="file",
    )

    source = label_epoch_hint(
        labels=[],
        mode="timestamp",
        class_map={},
        plan={"format": "BIDS events"},
        candidate=candidate,
    )

    assert source["source"] == "Loaded label file"


def test_internal_event_hints_use_each_run_mapping(tmp_path: Path) -> None:
    eeg_1 = tmp_path / "S001R04.edf"
    eeg_2 = tmp_path / "S001R08.edf"
    raw_1 = Raw(str(eeg_1), eeg_signal(200))
    raw_2 = Raw(str(eeg_2), eeg_signal(200))
    service = DataInterpretationApplyService(
        [raw_1, raw_2],
        data_filepath=lambda raw: str(raw.get_filepath()),
        record_label_import=lambda **_kwargs: None,
    )
    candidate = InterpretationCandidate(
        candidate_id="candidate-1",
        scan_id="scan-1",
        source_path=str(tmp_path),
        source_kind="folder",
        selected_eeg_files=[str(eeg_1), str(eeg_2)],
        choices={"label_carrier": "embedded_events"},
        event_roles={"internal_events": "event role candidates"},
        class_map={},
        internal_event_selection={"label_event_codes": ["T1", "T2"]},
        run_event_mappings={
            eeg_1.name: {"T1": "left fist", "T2": "right fist"},
            eeg_2.name: {"T1": "both fists", "T2": "both feet"},
        },
    )

    records = service.record_internal_epoch_hints(candidate)

    assert len(records) == 2
    hint_1 = raw_1.get_runtime_detail(EPOCH_HINT_KEY)
    hint_2 = raw_2.get_runtime_detail(EPOCH_HINT_KEY)
    assert isinstance(hint_1, dict) and isinstance(hint_2, dict)
    assert hint_1["class_map"] == {
        "T1": "left fist",
        "T2": "right fist",
    }
    assert hint_2["class_map"] == {
        "T1": "both fists",
        "T2": "both feet",
    }
