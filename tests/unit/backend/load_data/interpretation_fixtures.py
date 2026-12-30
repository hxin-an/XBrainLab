"""Real signals and BIDS runs for backend import tests."""

import csv
import json
import os
from pathlib import Path
from types import SimpleNamespace

import mne
import numpy as np
import pytest

from tests.interpretation_choices import class_value_decisions
from tests.unit.backend.resource_fixtures import stub_system_ram
from XBrainLab.backend.application.resource_guard import check_import_resource_preflight
from XBrainLab.backend.load_data.metadata import MetadataFieldResolution
from XBrainLab.backend.load_data.resource_reader import AdmittedResourceReader
from XBrainLab.backend.load_data.scan import (
    discover_source_preflight_scope,
    scan_source_path,
)


def timestamp_row(onset, duration, label, role, *, use_as_class=False, **metadata):
    return {
        "onset": onset,
        "duration": duration,
        "label": label,
        "role": role,
        "use_as_class": use_as_class,
        **metadata,
    }


def eeg_signal(n_times: int, *, sfreq: float = 100.0) -> mne.io.RawArray:
    info = mne.create_info(["Cz"], sfreq=sfreq, ch_types="eeg")
    return mne.io.RawArray(np.zeros((1, n_times)), info, verbose="ERROR")


def eeg_with_triggers(n_times: int, pulses: dict[int, int]) -> mne.io.RawArray:
    """Create a 100 Hz EEG recording with an independent hardware trigger stream."""
    raw = eeg_signal(n_times)
    info = mne.create_info(["STI 014"], sfreq=100.0, ch_types="stim")
    stim = np.zeros((1, n_times))
    for sample, code in pulses.items():
        stim[0, sample : sample + 5] = code
    raw.add_channels([mne.io.RawArray(stim, info, verbose=False)])
    return raw


AUDITORY_TRIALS = {"stimulus": "Auditory stimulus", "response": "Behavioral response"}
AUDITORY_VALUES = {
    "standard": "Standard tone",
    "oddball": "Oddball tone",
    "response": "Button response",
}
AUDITORY_ROWS = [
    ("stimulus", "standard"),
    ("stimulus", "oddball"),
    ("response", "response"),
]
MOVEMENT_ROWS = [("left_hand", "769"), ("right_hand", "770")]


def trial_rows(pairs):
    return [
        (str(index), "0", trial, value) for index, (trial, value) in enumerate(pairs)
    ]


def write_levels(path, trials=AUDITORY_TRIALS, values=AUDITORY_VALUES):
    sidecar = {"trial_type": {"Levels": trials}, "value": {"Levels": values}}
    path.with_suffix(".json").write_text(json.dumps(sidecar), encoding="utf-8")


def write_trigger_description(path):
    sidecar = {
        "trial_type": {
            "Levels": {"left_hand": "Left hand", "right_hand": "Right hand"}
        },
        "value": {"Description": "Hardware trigger code"},
    }
    path.with_suffix(".json").write_text(json.dumps(sidecar), encoding="utf-8")


def write_bids_run(
    root: Path,
    *,
    run: str | int = "1",
    session: str | None = None,
    dataset_name: str = "strict-bids-test",
    event_rows: list[tuple[str, str, str, str]] | list[tuple[str, str, str]],
    sfreq: float = 100.0,
    n_times: int = 1000,
) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    description = root / "dataset_description.json"
    if not description.exists():
        description.write_text(
            json.dumps({"Name": dataset_name, "BIDSVersion": "1.11.1"}),
            encoding="utf-8",
        )
    subject_dir = root / "sub-01"
    eeg_dir = (subject_dir / f"ses-{session}" if session else subject_dir) / "eeg"
    eeg_dir.mkdir(parents=True, exist_ok=True)
    session_entity = f"_ses-{session}" if session else ""
    stem = f"sub-01{session_entity}_task-mi_run-{run}"
    eeg_path = eeg_dir / f"{stem}_eeg.fif"
    events_path = eeg_dir / f"{stem}_events.tsv"
    eeg_signal(n_times, sfreq=sfreq).save(eeg_path, overwrite=True, verbose="ERROR")
    write_event_rows(events_path, event_rows)
    return eeg_path.resolve(), events_path.resolve()


def write_event_rows(events_path, event_rows):
    events_path.write_text(
        (
            "onset\tduration\ttrial_type\n"
            if event_rows and len(event_rows[0]) == 3
            else "onset\tduration\ttrial_type\tvalue\n"
        )
        + "".join("\t".join(row) + "\n" for row in event_rows),
        encoding="utf-8",
    )


def bids_interval_choices(path: Path) -> dict[str, object]:
    """Select classes from trial_type for a generated BIDS interval table."""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = csv.DictReader(handle, delimiter="\t")
        values = {
            str(row.get("trial_type") or "").strip()
            for row in rows
            if str(row.get("trial_type") or "").strip().casefold()
            not in {"", "n/a", "na", "nan", "null"}
        }
    return {
        "label_field": "trial_type",
        "anchor": "onset",
        "duration_field": "duration",
        "time_model": "seconds",
        "placement_method": "interval",
        "value_decisions": class_value_decisions({value: value for value in values}),
    }


def reviewed_decision(
    role: str,
    use_as_class: bool,
    class_name: str = "",
    *,
    keep_event: bool = True,
    count: int = 1,
    provenance: str = "label_carrier_choice",
) -> dict[str, object]:
    value: dict[str, object] = {
        "role": role,
        "keep_event": keep_event,
        "use_as_class": use_as_class,
        "suggested_name": class_name or role,
        "decision": "resolved",
        "decision_source": "user_choice",
        "provenance": provenance,
        "count": count,
    }
    if use_as_class:
        value["class_name"] = class_name
    return value


def admitted_reader(paths: list[str], monkeypatch=None) -> AdmittedResourceReader:
    """Run real file preflight, optionally isolating host RAM for identity tests."""
    if monkeypatch is not None:
        stub_system_ram(monkeypatch)
    return AdmittedResourceReader.from_resource_preflight(
        paths, check_import_resource_preflight(paths)
    )


def scan_fixture(
    *,
    source_path,
    scan_id="scan-1",
    source_hint="auto",
    label_sources=None,
    materialize_metadata=True,
):
    """Exercise the same discovery and admitted reads as application scans."""
    scope = discover_source_preflight_scope(
        source_path=source_path, source_hint=source_hint, label_sources=label_sources
    )
    return scan_source_path(
        scan_id=scan_id,
        preflight_scope=scope,
        resource_reader=admitted_reader(scope.paths),
        materialize_metadata=materialize_metadata,
    )


def copy_brainvision_recording(tmp_path: Path) -> tuple[Path, Path, Path]:
    fixture_root = (
        Path(__file__).resolve().parents[4]
        / "tests"
        / "fixtures"
        / "data"
        / "multiformat"
    )
    stem = "A01T-mini-real"
    header = tmp_path / f"{stem}.vhdr"
    signal = header.with_suffix(".eeg")
    marker = header.with_suffix(".vmrk")
    for target in (header, signal, marker):
        target.write_bytes((fixture_root / target.name).read_bytes())
    return header, signal, marker


def brainvision_integrity_fixture(
    tmp_path: Path,
    *,
    dependency_suffix: str,
) -> tuple[Path, Path]:
    header, _, _ = copy_brainvision_recording(tmp_path)
    return header, header.with_suffix(dependency_suffix)


def write_brainvision_fixture(
    tmp_path: Path,
) -> tuple[Path, Path, Path]:
    header = tmp_path / "subject.vhdr"
    signal = tmp_path / "signal.eeg"
    marker = tmp_path / "events.vmrk"
    signal.write_bytes(b"\0" * (2 * 1_000 * 4))
    marker.write_text(
        "Brain Vision Data Exchange Marker File, Version 1.0\n"
        "[Common Infos]\nDataFile=signal.eeg\n[Marker Infos]\n",
        encoding="utf-8",
    )
    header.write_text(
        "Brain Vision Data Exchange Header File Version 1.0\n"
        "[Common Infos]\nDataFile=signal.eeg\nMarkerFile=events.vmrk\n"
        "DataFormat=BINARY\nDataOrientation=MULTIPLEXED\n"
        "NumberOfChannels=2\nSamplingInterval=1000\n"
        "[Binary Infos]\nBinaryFormat=IEEE_FLOAT_32\n"
        "[Channel Infos]\nCh1=C3,,1,µV\nCh2=C4,,1,µV\n",
        encoding="utf-8",
    )
    return header, signal, marker


def write_opaque_compressed_set(tmp_path: Path) -> Path:
    from scipy.io import savemat

    set_path = tmp_path / "opaque-compressed.set"
    savemat(
        set_path,
        {
            "EEG": {
                "opaque": np.zeros(3_000_000, dtype=np.uint8),
                "data": np.zeros((2, 100), dtype=np.float32),
                "nbchan": 2.0,
                "pnts": 100.0,
                "trials": 1.0,
            }
        },
        do_compression=True,
    )
    return set_path


def write_external_set_header(path: Path, fdt: Path, *, points: int, compressed: bool):
    from scipy.io import savemat

    savemat(
        path,
        {
            "EEG": {
                "data": fdt.name,
                "nbchan": 2.0,
                "pnts": float(points),
                "trials": 1.0,
            }
        },
        do_compression=compressed,
    )


def write_bids_levels(tmp_path: Path) -> Path:
    events = tmp_path / "sub-01_task-mi_events.tsv"
    write_bids_level_files(events, events.with_suffix(".json"))
    return events


def write_bids_level_files(events: Path, sidecar: Path) -> None:
    events.write_text(
        "onset\tduration\ttrial_type\n0.0\t1.0\tleft\n1.0\t1.0\tright\n",
        encoding="utf-8",
    )
    sidecar.write_text(
        '{"trial_type":{"Levels":{"left":"Left hand","right":"Right hand"}}}',
        encoding="utf-8",
    )


def metadata_field(name: str, value: str | None = None) -> MetadataFieldResolution:
    return MetadataFieldResolution(
        field=name,
        value=value,
        source="test",
        decision="safe" if value else "needs_confirmation",
        reason="test",
    )


def simulate_distinct_handle_metadata(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    *,
    path_bytes: int,
    handle_bytes: int,
) -> SimpleNamespace:
    """Expose independent, stable observations and return the descriptor metadata."""
    mode = path.stat().st_mode
    real_stat = Path.stat

    def metadata(device: int, inode: int, timestamp: int, size: int) -> SimpleNamespace:
        return SimpleNamespace(
            st_mode=mode,
            st_size=size,
            st_dev=device,
            st_ino=inode,
            st_mtime_ns=timestamp,
            st_ctime_ns=timestamp + 1,
        )

    path_stat = metadata(1, 2, 3, path_bytes)
    handle_stat = metadata(4, 5, 6, handle_bytes)

    def stat(candidate: Path, *, follow_symlinks: bool = True) -> object:
        if candidate == path:
            return path_stat
        return real_stat(candidate, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(os, "fstat", lambda _descriptor: handle_stat)
    return handle_stat


def csv_timestamp_plan(labels: Path, eeg: Path, *, decisions, run_class_map):
    return {
        "path": str(labels),
        "name": labels.name,
        "format": "CSV",
        "selected_target_file": str(eeg),
        "selected_label_field": "label",
        "selected_anchor": "onset",
        "selected_duration_field": "",
        "time_model": "seconds",
        "placement_method": "time_field",
        "granularity": "event",
        "placement_review": {"status": "ready"},
        "value_decisions": decisions,
        "run_class_map": run_class_map,
    }
