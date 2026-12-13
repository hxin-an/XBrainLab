"""Real signals and BIDS runs for backend import tests."""

import json
from pathlib import Path

import mne
import numpy as np

from tests.unit.backend.resource_fixtures import stub_system_ram
from XBrainLab.backend.application.resource_guard import check_import_resource_preflight
from XBrainLab.backend.load_data.resource_reader import AdmittedResourceReader


def eeg_signal(n_times: int, *, sfreq: float = 100.0) -> mne.io.RawArray:
    info = mne.create_info(["Cz"], sfreq=sfreq, ch_types="eeg")
    return mne.io.RawArray(np.zeros((1, n_times)), info, verbose="ERROR")


def write_bids_run(
    root: Path,
    *,
    run: str | int = "1",
    session: str | None = None,
    dataset_name: str = "strict-bids-test",
    event_rows: list[tuple[str, str, str, str]],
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
    events_path.write_text(
        "onset\tduration\ttrial_type\tvalue\n"
        + "".join("\t".join(row) + "\n" for row in event_rows),
        encoding="utf-8",
    )
    return eeg_path.resolve(), events_path.resolve()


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


def brainvision_integrity_fixture(
    tmp_path: Path,
    *,
    dependency_suffix: str,
) -> tuple[Path, Path]:
    fixture_root = (
        Path(__file__).resolve().parents[4]
        / "tests"
        / "fixtures"
        / "data"
        / "multiformat"
    )
    stem = "A01T-mini-real"
    for suffix in (".vhdr", ".eeg", ".vmrk"):
        source = fixture_root / f"{stem}{suffix}"
        (tmp_path / source.name).write_bytes(source.read_bytes())
    return tmp_path / f"{stem}.vhdr", tmp_path / f"{stem}{dependency_suffix}"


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
