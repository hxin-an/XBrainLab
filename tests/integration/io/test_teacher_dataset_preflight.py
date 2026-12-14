"""Local-only larger dataset gate used before a teacher walkthrough."""

from __future__ import annotations

import csv
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Literal

import mne
import pytest

from scripts.validation.fetch_public_eeg_fixtures import (
    fixture_file_is_valid,
    fixture_groups_for_profile,
    fixture_profile_size_bytes,
    resolve_public_fixture_dir,
    validate_fixture_set,
)
from scripts.validation.report_data_interpretation_format_matrix import (
    run_report_import,
)
from tests.integration.io.p300 import p300_choices
from XBrainLab.backend.application import (
    ApplicationService,
    CreateEpochCommand,
    PreviewInterpretationCommand,
    ScanSourceCommand,
)
from XBrainLab.backend.dataset.recording import Raw

pytestmark = pytest.mark.optional_public_fixture

PUBLIC_DIR = resolve_public_fixture_dir()
TEACHER_ENTRYPOINTS = (
    PUBLIC_DIR
    / "openneuro-ds003061-p300"
    / "sub-001"
    / "eeg"
    / "sub-001_task-P300_run-1_eeg.set",
    PUBLIC_DIR / "chbmit-chb01" / "chb01_03.edf",
    PUBLIC_DIR / "sleep-edfx-st7011" / "ST7011J0-PSG.edf",
)


def _profile_is_fully_valid(profile: str, fixture_dir: Path) -> bool:
    """Return whether every pinned file for one named profile is available."""
    return all(
        fixture_file_is_valid(
            fixture_dir / str(fixture_file["filename"]),
            str(fixture_file["sha256"]),
            int(fixture_file["size_bytes"]),
        )
        for group in fixture_groups_for_profile(profile)
        for fixture_file in group["files"]
    )


def _teacher_fixture_missing_state(
    fixture_dir: Path,
) -> Literal["partial-teacher", "valid-required-ci", "absent"]:
    """Classify missing teacher entrypoints from the pinned profile definitions."""
    required_group_names = {
        str(group["name"]) for group in fixture_groups_for_profile("required-ci")
    }
    teacher_only_files = (
        fixture_file
        for group in fixture_groups_for_profile("teacher-preflight")
        if str(group["name"]) not in required_group_names
        for fixture_file in group["files"]
    )
    if any(
        (fixture_dir / str(fixture_file["filename"])).exists()
        for fixture_file in teacher_only_files
    ):
        return "partial-teacher"
    if _profile_is_fully_valid("required-ci", fixture_dir):
        return "valid-required-ci"
    return "absent"


@pytest.fixture(scope="module")
def verified_profile() -> None:
    missing = [str(path) for path in TEACHER_ENTRYPOINTS if not path.exists()]
    if missing:
        missing_state = _teacher_fixture_missing_state(PUBLIC_DIR)
        if missing_state == "partial-teacher":
            pytest.fail(
                "Teacher preflight fixture cache is partially installed. "
                "Re-run the pinned teacher-preflight download/verification. "
                "Missing: " + ", ".join(missing)
            )
        if missing_state == "valid-required-ci":
            pytest.skip(
                "Only the independently valid required-ci fixture profile is "
                "installed; teacher-preflight fixtures are local-only. Missing: "
                + ", ".join(missing)
            )
        pytest.skip(
            "Teacher preflight fixtures are local-only; download them with "
            "`scripts/validation/fetch_public_eeg_fixtures.py --profile "
            "teacher-preflight`. Missing: " + ", ".join(missing)
        )
    groups = fixture_groups_for_profile("teacher-preflight")
    assert {"openneuro-ds003061-p300", "chbmit-chb01", "sleep-edfx-st7011"} <= {
        group["name"] for group in groups
    }
    assert len(groups) == 10
    assert fixture_profile_size_bytes(groups) == 277_106_963
    validate_fixture_set(PUBLIC_DIR, groups)


@contextmanager
def _service() -> Iterator[ApplicationService]:
    with ExitStack() as stack:
        service = ApplicationService()

        @stack.callback
        def verify_closed() -> None:
            assert service.is_closed

        stack.callback(service.close)
        try:
            yield service
        finally:
            for data in service.study.loaded_data_list:
                stack.callback(data.get_mne().close)


def _assert_p300_events(data: Raw, events_path: Path, count: int) -> None:
    raw = data.get_mne()
    assert isinstance(raw, mne.io.BaseRaw)
    expected = []
    with events_path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            label = row["value"].strip().removesuffix("_with_reponse")
            if label in {"noise", "oddball", "standard"}:
                index = raw.time_as_index([float(row["onset"])], use_rounding=True)[0]
                expected.append((int(index + raw.first_samp), label))
    events, event_id = data.get_event_list()
    assert sorted(event_id) == ["noise", "oddball", "standard"]
    assert len(events) == count
    labels = {code: name for name, code in event_id.items()}
    assert sorted((int(sample), labels[code]) for sample, _, code in events) == sorted(
        expected
    )


@pytest.mark.usefixtures("verified_profile")
def test_openneuro_p300_preserves_each_sample_and_class_through_import() -> None:
    root = PUBLIC_DIR / "openneuro-ds003061-p300"
    folder = root / "sub-001" / "eeg"
    recordings = sorted(folder.glob("*_eeg.set"))
    events = sorted(folder.glob("*_events.tsv"))
    assert len(recordings) == len(events) == 3
    choices = p300_choices(("001",), [str(path.resolve()) for path in events])
    choices["selected_eeg_files"] = [str(path.resolve()) for path in recordings]
    classes = ["noise", "oddball", "standard"]
    counts = [747, 750, 748]
    with _service() as service:
        scan, _, decision, applied = run_report_import(
            service,
            {},
            ScanSourceCommand(
                source_path=str(root),
                source_hint="bids",
                selected_bids_subjects=["001"],
            ),
            lambda: PreviewInterpretationCommand(choices=choices),
        )
        assert service.wait_for_background_tasks(timeout=30.0)
        source = scan.diagnostics["scan_result"]
        assert len(source["eeg_files"]) == len(source["label_carriers"]) == 3
        assert decision["decision"] == "safe"
        assert applied.state.raw.count == 3
        assert applied.state.interpretation.bids["is_bids"]
        labels = applied.diagnostics["label_apply"]
        assert labels["status"] == "applied"
        assert [row["usable_event_count"] for row in labels["bids_placement"]] == counts
        handoff = applied.state.interpretation.epoch_handoff
        assert handoff["ready"] and handoff["supervised_ready"]
        assert sorted(handoff["default_epoch_events"]) == classes
        for run, (data, count) in enumerate(
            zip(service.study.loaded_data_list, counts, strict=True), 1
        ):
            stem = f"sub-001_task-P300_run-{run}"
            assert Path(data.get_filepath()).name == f"{stem}_eeg.set"
            _assert_p300_events(data, folder / f"{stem}_events.tsv", count)
        epoch = service.execute(
            CreateEpochCommand(t_min=-0.2, t_max=0.5, event_ids=classes)
        )
        assert epoch.ok, epoch.message
        assert epoch.state.epoch.epoch_count == 2_243
        assert sorted(epoch.state.epoch.event_ids) == classes
        assert epoch.diagnostics["epoch_boundary_check"]["excluded_event_count"] == 2


@pytest.mark.usefixtures("verified_profile")
@pytest.mark.parametrize(
    ("recording", "sidecar", "format_name", "status", "dimensions"),
    [
        (
            TEACHER_ENTRYPOINTS[1],
            "chb01_03.edf.seizures",
            "Seizure annotation sidecar",
            "unsupported",
            (23, 921_600, 256.0),
        ),
        (
            TEACHER_ENTRYPOINTS[2],
            "ST7011JP-Hypnogram.edf",
            "EDF+ annotations",
            "limited",
            (5, 3_590_000, 100.0),
        ),
    ],
    ids=["chbmit", "sleep-edfx"],
)
def test_edf_sidecars_are_not_supervised_labels(
    recording: Path,
    sidecar: str,
    format_name: str,
    status: str,
    dimensions: tuple[int, int, float],
) -> None:
    companion = recording.with_name(sidecar)
    with _service() as scanner:
        scan = scanner.execute(
            ScanSourceCommand(source_path=str(recording.parent), source_hint="folder")
        )
        assert scan.ok, scan.message
        source = scan.diagnostics["scan_result"]
        assert source["eeg_files"] == [str(recording.resolve())]
        assert source["label_carriers"] == []
        capability = next(
            item
            for item in source["format_capabilities"]
            if item.get("path") == str(companion.resolve())
        )
        assert capability["format"] == format_name
        assert capability["role"] == "sidecar"
        assert capability["status"] == status
    with _service() as service:
        _, _, _, applied = run_report_import(
            service,
            {},
            ScanSourceCommand(source_path=str(recording), source_hint="file"),
            PreviewInterpretationCommand,
        )
        assert applied.state.raw.count == 1
        raw = service.study.loaded_data_list[0].get_mne()
        assert (len(raw.ch_names), raw.n_times, raw.info["sfreq"]) == dimensions
        assert not applied.state.interpretation.epoch_handoff["supervised_ready"]


@pytest.mark.usefixtures("verified_profile")
def test_sleep_edfx_hypnogram_has_reviewed_intervals() -> None:
    annotations = mne.read_annotations(
        PUBLIC_DIR / "sleep-edfx-st7011" / "ST7011JP-Hypnogram.edf"
    )
    assert len(annotations) == 231
    assert all(value > 0 for value in annotations.duration)
    assert set(annotations.description) == {
        f"Sleep stage {stage}" for stage in "1234RW"
    }


def test_missing_teacher_entrypoints_allow_a_valid_required_ci_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    required_files = {
        tmp_path / str(fixture_file["filename"])
        for group in fixture_groups_for_profile("required-ci")
        for fixture_file in group["files"]
    }
    monkeypatch.setattr(
        "tests.integration.io.test_teacher_dataset_preflight.fixture_file_is_valid",
        lambda path, _sha256, _size_bytes: path in required_files,
    )

    assert _teacher_fixture_missing_state(tmp_path) == "valid-required-ci"


def test_missing_teacher_entrypoints_reject_partial_teacher_profile(
    tmp_path: Path,
) -> None:
    required_group_names = {
        str(group["name"]) for group in fixture_groups_for_profile("required-ci")
    }
    teacher_only_file = next(
        fixture_file
        for group in fixture_groups_for_profile("teacher-preflight")
        if str(group["name"]) not in required_group_names
        for fixture_file in group["files"]
    )
    path = tmp_path / str(teacher_only_file["filename"])
    path.parent.mkdir(parents=True)
    path.touch()

    assert _teacher_fixture_missing_state(tmp_path) == "partial-teacher"
