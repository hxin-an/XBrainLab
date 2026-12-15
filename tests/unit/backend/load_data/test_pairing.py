from XBrainLab.backend.load_data.pairing import (
    resolve_label_file_pairing,
)


def test_pairing_accepts_single_generic_carrier_for_single_eeg() -> None:
    result = resolve_label_file_pairing(
        [{"path": "/labels/events.tsv"}],
        ["/data/sub-01_task-mi_raw.fif"],
    )

    assert result.complete is True
    assert result.file_mapping == {"/data/sub-01_task-mi_raw.fif": "/labels/events.tsv"}


def test_pairing_matches_run_specific_bids_events_by_stem() -> None:
    result = resolve_label_file_pairing(
        [
            {"path": "/bids/sub-01_task-mi_run-1_events.tsv"},
            {"path": "/bids/sub-01_task-mi_run-2_events.tsv"},
        ],
        [
            "/bids/sub-01_task-mi_run-1_eeg.vhdr",
            "/bids/sub-01_task-mi_run-2_eeg.vhdr",
        ],
    )

    assert result.complete is True
    assert result.matched_count == 2


def test_pairing_reports_unmatched_eeg_after_partial_manual_mapping() -> None:
    result = resolve_label_file_pairing(
        [
            {
                "path": "/labels/events.tsv",
                "selected_target_file": "run-2_raw.fif",
            }
        ],
        ["/data/run-1_raw.fif", "/data/run-2_raw.fif"],
    )

    assert result.complete is False
    assert result.unmatched_eeg_files == ("/data/run-1_raw.fif",)
    assert "1/2 selected EEG files are paired" in result.blocking_reason()


def test_pairing_rejects_two_carriers_targeting_the_same_eeg() -> None:
    result = resolve_label_file_pairing(
        [
            {"path": "/labels/a.tsv", "selected_target_file": "run-1_raw.fif"},
            {"path": "/labels/b.tsv", "selected_target_file": "run-1_raw.fif"},
        ],
        ["/data/run-1_raw.fif"],
    )

    assert result.complete is False
    assert result.errors == (
        "Multiple reviewed label carriers target the same EEG file.",
    )


def test_stem_match_requires_an_unambiguous_eeg_recording() -> None:
    targets = ["/one/run.fif", "/two/run.fif"]
    label = "/labels/run.tsv"
    for order in (targets, targets[::-1]):
        result = resolve_label_file_pairing([{"path": label}], order)
        assert not result.file_mapping
        assert result.unmatched_eeg_files == tuple(order)
        assert result.unused_label_carriers == (label,)


def test_shared_carrier_with_short_and_full_target_aliases() -> None:
    recordings = ["/data/run1.fif", "/data/run2.fif"]
    result = resolve_label_file_pairing(
        [
            {
                "path": "/data/events.tsv",
                "selected_target_file": "run2.fif",
                "selected_target_files": recordings,
            }
        ],
        recordings,
    )
    assert result.complete
    assert result.file_mapping == dict.fromkeys(recordings, "/data/events.tsv")


def test_explicit_excluded_recording_cannot_bind_to_a_same_named_selected_file() -> (
    None
):
    result = resolve_label_file_pairing(
        [{"path": "/labels/events.tsv", "selected_target_file": "/excluded/run.fif"}],
        ["/included/run.fif"],
    )
    assert not result.file_mapping
    assert result.errors
    assert result.unmatched_eeg_files == ("/included/run.fif",)
