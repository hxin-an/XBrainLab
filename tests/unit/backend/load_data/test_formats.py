from pathlib import Path

import pytest

from XBrainLab.backend.load_data.formats import (
    LABEL_CARRIER_EXTENSIONS,
    SUPPORTED_EEG_EXTENSIONS,
    format_capabilities,
)
from XBrainLab.backend.load_data.label_carriers import review_label_carriers
from XBrainLab.backend.load_data.metadata import bids_summary


@pytest.mark.parametrize(
    ("filename", "report", "carrier", "time_model", "granularity"),
    [
        ("events.tsv", "BIDS events", "BIDS events", "seconds", "event"),
        ("run_events.tsv", "BIDS events", "BIDS events", "seconds", "event"),
        ("run_EVENTS.TSV", "BIDS events", "TSV", "sample_index", "trial"),
        ("myevents.tsv", "CSV / TSV labels", "TSV", "sample_index", "trial"),
    ],
)
def test_events_detection_does_not_imply_bids_timing(
    tmp_path, filename, report, carrier, time_model, granularity
):
    path = tmp_path / filename
    path.write_text("onset\tsample\ttrial_type\n0.5\t50\tleft\n", encoding="utf-8")
    assert format_capabilities([path])[0]["format"] == report
    summary = bids_summary(tmp_path, "folder", [], [str(path)])
    assert summary["events_files"] == ([str(path)] if carrier == "BIDS events" else [])
    plan, _, _ = review_label_carriers([str(path)], {})
    row = plan[0]
    assert (row["format"], row["time_model"], row["granularity"]) == (
        carrier,
        time_model,
        granularity,
    )


@pytest.mark.parametrize(
    ("filename", "expected_format"),
    [
        ("recording.cnt", "Neuroscan CNT"),
        ("recording.CNT", "Neuroscan CNT"),
        ("recording.bdf", "BDF"),
        ("recording.BDF", "BDF"),
        ("recording.edf", "EDF"),
    ],
)
def test_recording_report_names_match_supported_reader_family(
    tmp_path: Path, filename: str, expected_format: str
) -> None:
    report = format_capabilities([tmp_path / filename])[0]
    assert report["format"] == expected_format
    assert report["role"] == "eeg"
    assert report["status"] == "needs_review"
    if expected_format == "Neuroscan CNT":
        assert "ANT" in report["message"]
        assert "not" in report["message"]


def test_xdf_report_does_not_offer_recipe_as_a_reader_bypass(tmp_path: Path) -> None:
    report = format_capabilities([tmp_path / "stream.xdf"])[0]
    assert report["status"] == "blocked"
    assert "Convert" in report["message"]
    assert "recipe" not in report["message"].lower()


def test_format_capabilities_report_review_and_block_boundaries(tmp_path: Path):
    gdf = tmp_path / "subject.gdf"
    events = tmp_path / "events.tsv"
    channels = tmp_path / "sub-01_task-mi_channels.tsv"
    xdf = tmp_path / "stream.xdf"
    gdf.write_text("", encoding="utf-8")
    events.write_text("onset\ttrial_type\n", encoding="utf-8")
    channels.write_text("name\tstatus\nC3\tgood\n", encoding="utf-8")
    xdf.write_text("", encoding="utf-8")

    by_name = {
        item["name"]: item for item in format_capabilities([xdf, gdf, events, channels])
    }

    assert by_name["subject.gdf"]["status"] == "needs_review"
    assert "external label alignment" in by_name["subject.gdf"]["message"]
    assert by_name["events.tsv"]["format"] == "BIDS events"
    assert by_name["events.tsv"]["role"] == "external_labels"
    assert by_name["sub-01_task-mi_channels.tsv"]["format"] == "BIDS metadata"
    assert by_name["sub-01_task-mi_channels.tsv"]["role"] == "metadata"
    assert by_name["sub-01_task-mi_channels.tsv"]["status"] == "context"
    assert by_name["stream.xdf"]["status"] == "blocked"


def test_format_capabilities_report_unsupported_sidecars(tmp_path: Path):
    pickle_file = tmp_path / "labels.pkl"
    log_file = tmp_path / "proprietary.log"
    unknown_file = tmp_path / "session.sidecar"
    pickle_file.write_bytes(b"pickle")
    log_file.write_text("proprietary export", encoding="utf-8")
    unknown_file.write_text("unknown", encoding="utf-8")

    by_name = {
        item["name"]: item
        for item in format_capabilities([pickle_file, log_file, unknown_file])
    }

    assert by_name["labels.pkl"]["status"] == "blocked"
    assert by_name["proprietary.log"]["status"] == "limited"
    assert by_name["session.sidecar"]["status"] == "limited"


def test_format_capabilities_reports_each_classified_file(tmp_path: Path) -> None:
    first = tmp_path / "first.set"
    second = tmp_path / "second_events.tsv"
    first.write_bytes(b"")
    second.write_text("onset\ttrial_type\n", encoding="utf-8")
    completed: list[int] = []

    capabilities = format_capabilities(
        [second, first],
        on_file_classified=lambda: completed.append(len(completed) + 1),
    )

    assert len(capabilities) == 2
    assert completed == [1, 2]


def test_format_constants_remain_shared_import_boundaries():
    assert ".gdf" in SUPPORTED_EEG_EXTENSIONS
    assert ".mat" in LABEL_CARRIER_EXTENSIONS
