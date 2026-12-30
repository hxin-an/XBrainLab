from __future__ import annotations

import json
import os
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import Mock

import pytest

from XBrainLab.backend.application import bids_montage_preparation
from XBrainLab.backend.application.bids_montage_preparation import (
    BidsMontageRecordingRequest,
    admit_bids_montage_resources,
    prepare_bids_montage,
)
from XBrainLab.backend.application.montage_preparation_lifecycle import (
    ManualMontageOverride,
    MontagePreparationLifecycle,
)
from XBrainLab.backend.load_data.bids_dataset_index import build_bids_dataset_index
from XBrainLab.backend.load_data.scan_walk import _ScanBudget


def _write_bids_dataset(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "dataset_description.json").write_text(
        json.dumps({"Name": "montage-test", "BIDSVersion": "1.11.1"}),
        encoding="utf-8",
    )


def _write_recording(root: Path, subject: str) -> Path:
    eeg_dir = root / f"sub-{subject}" / "eeg"
    eeg_dir.mkdir(parents=True, exist_ok=True)
    recording = eeg_dir / f"sub-{subject}_task-rest_run-1_eeg.fif"
    recording.write_bytes(b"recording identity only")
    return recording


@pytest.fixture
def recording(tmp_path: Path) -> Path:
    root = tmp_path / "bids"
    _write_bids_dataset(root)
    return _write_recording(root, "01")


def _write_geometry(
    directory: Path,
    stem: str,
    *,
    rows: tuple[tuple[str, str, str, str], ...],
    units: str = "m",
    coordinate_system: str = "CapTrak",
) -> tuple[Path, Path]:
    electrodes = directory / f"{stem}electrodes.tsv"
    coordsystem = directory / f"{stem}coordsystem.json"
    electrodes.write_text(
        "name\tx\ty\tz\n" + "".join("\t".join(row) + "\n" for row in rows),
        encoding="utf-8",
    )
    coordsystem.write_text(
        json.dumps(
            {
                "EEGCoordinateSystem": coordinate_system,
                "EEGCoordinateUnits": units,
                "EEGCoordinateSystemDescription": "test coordinates",
            }
        ),
        encoding="utf-8",
    )
    return electrodes, coordsystem


def _prepare_recordings(recordings, *, generation):
    return prepare_bids_montage(
        recordings,
        generation=generation,
        resource_receipt=admit_bids_montage_resources(recordings),
    )


def _prepare(
    recording: Path,
    channel_names: tuple[str, ...] = ("Cz",),
    *,
    channel_types: tuple[str, ...] = (),
    generation: int = 1,
):
    return _prepare_recordings(
        (
            BidsMontageRecordingRequest(
                recording_path=str(recording),
                channel_names=channel_names,
                channel_types=channel_types,
            ),
        ),
        generation=generation,
    )


def _write_cz(directory: Path, stem: str, *, x: str = "0.1"):
    return _write_geometry(directory, stem, rows=(("Cz", x, "0", "0"),))


@pytest.mark.parametrize(
    ("units", "coordinate", "expected_meters"),
    [("m", "0.1", 0.1), ("cm", "10", 0.1), ("mm", "100", 0.1)],
)
def test_inherited_geometry_is_normalized_with_immutable_provenance(
    recording: Path,
    units: str,
    coordinate: str,
    expected_meters: float,
) -> None:
    root = recording.parents[2]
    electrodes, coordsystem = _write_geometry(
        root,
        "task-rest_",
        rows=(("Cz", coordinate, "0", "0"),),
        units=units,
    )

    snapshot = _prepare(recording)

    assert snapshot.state == "ready"
    assert snapshot.generation == 1
    assert snapshot.reason is None
    assert snapshot.aggregate.compatible is True
    assert snapshot.aggregate.channel_names == ("Cz",)
    assert snapshot.aggregate.positions_m == ((expected_meters, 0.0, 0.0),)
    prepared = snapshot.recordings[0]
    assert prepared.recording_path == str(recording.resolve())
    assert prepared.channel_names == ("Cz",)
    assert prepared.positions_m == ((expected_meters, 0.0, 0.0),)
    assert prepared.coordinate_system == "CapTrak"
    assert prepared.coordinate_frame == "head"
    assert prepared.coordinate_units == "m"
    assert prepared.source_coordinate_units == units
    assert tuple(item.path for item in prepared.provenance) == (
        str(electrodes.resolve()),
        str(coordsystem.resolve()),
    )
    assert all(item.inheritance_level == "dataset" for item in prepared.provenance)
    with pytest.raises(FrozenInstanceError):
        snapshot.state = "failed"  # type: ignore[misc]


def test_more_specific_run_resources_override_inherited_resources(
    recording: Path,
) -> None:
    root = recording.parents[2]
    _write_cz(root, "task-rest_")
    local_electrodes, local_coordsystem = _write_cz(
        recording.parent, "sub-01_task-rest_run-1_", x="0.2"
    )

    snapshot = _prepare(recording)

    assert snapshot.recordings[0].positions_m == ((0.2, 0.0, 0.0),)
    assert tuple(item.path for item in snapshot.recordings[0].provenance) == (
        str(local_electrodes.resolve()),
        str(local_coordsystem.resolve()),
    )


def test_montage_inheritance_consumes_current_index_without_rewalking_root(
    recording: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = recording.parents[2]
    inherited = _write_cz(root, "task-rest_")
    index = build_bids_dataset_index(root)

    def _forbid_rewalk(_path: Path):
        pytest.fail("montage inheritance re-walked an already indexed BIDS root")

    monkeypatch.setattr(Path, "iterdir", _forbid_rewalk)

    request = BidsMontageRecordingRequest(str(recording), ("Cz",))
    expected = tuple(str(path.resolve()) for path in inherited)
    indexed = admit_bids_montage_resources((request,), bids_index=index)
    automatic = admit_bids_montage_resources((request,))
    expected_mapping = ((str(recording.resolve()), expected),)
    assert indexed.recording_resources == expected_mapping
    assert automatic.recording_resources == expected_mapping


@pytest.mark.parametrize("consumer", ["explicit", "automatic", "admitted"])
def test_new_recording_geometry_is_detected_even_when_directory_times_collide(
    recording: Path,
    monkeypatch: pytest.MonkeyPatch,
    consumer: str,
) -> None:
    root = recording.parents[2]
    _write_cz(root, "task-rest_")
    index = build_bids_dataset_index(root)
    request = BidsMontageRecordingRequest(str(recording), ("Cz",))
    receipt = admit_bids_montage_resources((request,), bids_index=index)
    directory = recording.parent
    original_status = directory.stat()
    original_stat = Path.stat

    # Some filesystems report the same directory identity across both writes.
    # Keep the actual files and directory enumeration intact.
    def same_directory_status(path, *, follow_symlinks=True):
        if path == directory:
            return original_status
        return original_stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", same_directory_status)
    _write_cz(recording.parent, "sub-01_task-rest_run-1_", x="0.2")

    if consumer == "explicit":
        with pytest.raises(
            bids_montage_preparation._MontageResourceError, match="index changed"
        ):
            admit_bids_montage_resources((request,), bids_index=index)
    elif consumer == "automatic":
        assert _prepare(recording).aggregate.positions_m == ((0.2, 0.0, 0.0),)
    else:
        snapshot = prepare_bids_montage(
            (request,), generation=2, resource_receipt=receipt
        )
        assert snapshot.state == "failed"
        assert "changed" in (snapshot.reason or "").lower()


def test_first_automatic_montage_rejects_index_changed_during_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_bids_dataset(tmp_path)
    recording = _write_recording(tmp_path, "01")
    _write_cz(tmp_path, "task-rest_")
    revalidate = _ScanBudget.revalidate_traversed_directories
    changed_directories = []

    def add_override_after_discovery(budget):
        _write_cz(recording.parent, "sub-01_task-rest_run-1_", x="0.2")
        # Consecutive writes can share a timestamp on Windows.
        directory = recording.parent
        stat = directory.stat()
        os.utime(directory, (stat.st_atime, stat.st_mtime - 10))
        changed = revalidate(budget)
        changed_directories.extend(Path(path) for path in changed)
        return changed

    with monkeypatch.context() as scoped:
        scoped.setattr(
            _ScanBudget,
            "revalidate_traversed_directories",
            add_override_after_discovery,
        )
        with pytest.raises(
            bids_montage_preparation._MontageResourceError, match="index"
        ):
            _prepare(recording)
    assert recording.parent in changed_directories
    assert _prepare(recording).aggregate.positions_m == ((0.2, 0.0, 0.0),)


def test_montage_counts_all_files_only_in_inheritance_directories(
    recording: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        bids_montage_preparation, "_MAX_INHERITANCE_DIRECTORY_ENTRIES", 3
    )
    sibling = _write_recording(recording.parents[2], "02")
    for path in (recording, sibling):
        _write_cz(path.parent, "task-rest_")
    (sibling.parent / "notes.txt").touch()
    assert _prepare(recording).state == "ready"

    (recording.parent / "notes.txt").touch()
    with pytest.raises(bids_montage_preparation._MontageResourceError) as rejected:
        _prepare(recording)
    assert f"too many entries: {recording.parent}." in str(rejected.value)


def test_montage_rejects_still_current_but_incomplete_index(tmp_path: Path) -> None:
    _write_bids_dataset(tmp_path)
    recording = _write_recording(tmp_path, "01")
    _write_cz(tmp_path, "task-rest_")
    (tmp_path / "deep" / "a" / "b" / "c").mkdir(parents=True)
    index = build_bids_dataset_index(tmp_path, _scan_budget=_ScanBudget(max_depth=3))
    assert not index.completeness.traversal_complete
    assert index.contains_recording(recording)

    request = BidsMontageRecordingRequest(str(recording), ("Cz",))
    with pytest.raises(
        bids_montage_preparation._MontageResourceError, match="incomplete"
    ):
        admit_bids_montage_resources((request,), bids_index=index)
    with pytest.raises(
        bids_montage_preparation._MontageResourceError, match="incomplete"
    ):
        _prepare(recording)


def test_montage_registry_chooses_nested_exact_bids_root(tmp_path: Path) -> None:
    parent = tmp_path / "parent-bids"
    _write_bids_dataset(parent)
    _write_recording(parent, "parent")
    nested = parent / "sourcedata" / "nested-bids"
    _write_bids_dataset(nested)
    recording = _write_recording(nested, "01")
    inherited = _write_cz(nested, "task-rest_")
    parent_index = build_bids_dataset_index(parent)

    request = BidsMontageRecordingRequest(str(recording), ("Cz",))
    receipt = admit_bids_montage_resources((request,))

    assert not any(
        item.file == str(recording.resolve()) for item in parent_index.recordings
    )
    expected = tuple(str(path.resolve()) for path in inherited)
    assert receipt.recording_resources == ((str(recording.resolve()), expected),)


def test_admitted_receipt_rejects_same_size_sidecar_change_before_parser_entry(
    recording: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    electrodes, _coordsystem = _write_cz(recording.parent, "sub-01_task-rest_run-1_")
    request = BidsMontageRecordingRequest(str(recording), ("Cz",))
    receipt = admit_bids_montage_resources((request,))
    original_bytes = electrodes.read_bytes()
    electrodes.write_bytes(original_bytes.replace(b"0.1", b"0.2"))
    parser = Mock(wraps=bids_montage_preparation._parse_electrodes)
    monkeypatch.setattr(bids_montage_preparation, "_parse_electrodes", parser)

    snapshot = prepare_bids_montage(
        (request,),
        generation=3,
        resource_receipt=receipt,
    )

    assert snapshot.state == "failed"
    assert "changed after resource admission" in (snapshot.reason or "").lower()
    parser.assert_not_called()


def test_receipt_does_not_fall_back_to_another_recordings_admitted_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    _write_bids_dataset(root)
    first = _write_recording(root, "01")
    second = _write_recording(root, "02")
    _write_cz(root, "task-rest_")
    local_electrodes, local_coordsystem = _write_cz(
        first.parent, "sub-01_task-rest_run-1_", x="0.2"
    )
    requests = (
        BidsMontageRecordingRequest(str(first), ("Cz",)),
        BidsMontageRecordingRequest(str(second), ("Cz",)),
    )
    receipt = admit_bids_montage_resources(requests)
    local_electrodes.unlink()
    local_coordsystem.unlink()
    # Exercise receipt/path mismatch, not platform-dependent propagation of
    # directory timestamps through the retained index registry after unlink.
    build_bids_dataset_index(root)
    parser = Mock(wraps=bids_montage_preparation._parse_electrodes)
    monkeypatch.setattr(bids_montage_preparation, "_parse_electrodes", parser)

    snapshot = prepare_bids_montage(
        requests,
        generation=4,
        resource_receipt=receipt,
    )

    assert snapshot.state == "failed"
    assert snapshot.recordings[0].state == "failed"
    assert "changed after admission" in (snapshot.recordings[0].reason or "").lower()
    assert snapshot.recordings[1].state == "ready"
    parser.assert_called_once()


def test_recording_without_space_prefers_unspaced_inherited_geometry(
    recording: Path,
) -> None:
    unspaced, _ = _write_cz(recording.parent, "sub-01_task-rest_")
    _write_cz(recording.parent, "sub-01_task-rest_space-CapTrak_", x="0.2")

    snapshot = _prepare(recording)

    assert snapshot.state == "ready"
    assert snapshot.recordings[0].positions_m == ((0.1, 0.0, 0.0),)
    assert snapshot.recordings[0].provenance[0].path == str(unspaced.resolve())


@pytest.mark.parametrize("missing", [False, True], ids=["na", "absent"])
def test_unpositioned_channels_preserve_valid_geometry(recording, missing):
    rows = [("Cz", "0", "1", "0")]
    if not missing:
        rows.append(("EOG", "n/a", "n/a", "n/a"))
    _write_geometry(recording.parent, "sub-01_task-rest_run-1_", rows=tuple(rows))
    snapshot = _prepare(recording, ("Cz", "EOG"))
    assert snapshot.state == "ready"
    assert snapshot.aggregate.compatible is True
    assert snapshot.aggregate.channel_names == ("Cz",)
    assert snapshot.recordings[0].channel_names == ("Cz",)
    assert snapshot.recordings[0].unpositioned_channel_names == ("EOG",)
    assert snapshot.recordings[0].missing_channel_names == (("EOG",) if missing else ())


@pytest.mark.parametrize(
    ("rows", "reason_fragment"),
    [
        ((("Cz", "0", "0", "0"), ("Cz", "1", "0", "0")), "unique"),
        ((("Cz", "nan", "0", "0"),), "finite"),
        ((("Cz", "0", "n/a", "0"),), "all coordinates"),
    ],
)
def test_malformed_electrode_rows_fail_without_partial_publication(
    recording: Path,
    rows: tuple[tuple[str, str, str, str], ...],
    reason_fragment: str,
) -> None:
    _write_geometry(
        recording.parent,
        "sub-01_task-rest_run-1_",
        rows=rows,
    )

    snapshot = _prepare(recording)

    assert snapshot.state == "failed"
    assert snapshot.recordings[0].state == "failed"
    assert reason_fragment in (snapshot.reason or "").lower()
    assert len(snapshot.recordings[0].provenance) == 2
    assert snapshot.aggregate.compatible is False
    assert snapshot.aggregate.positions_m == ()


@pytest.mark.parametrize(
    ("frame", "reason"), [("Other", "not safe"), ("CTF", "transform")]
)
def test_unsafe_coordinates_never_claim_head_geometry(recording, frame, reason):
    _write_geometry(
        recording.parent,
        "sub-01_task-rest_run-1_",
        rows=(("Cz", "0", "0", "1"),),
        coordinate_system=frame,
    )
    snapshot = _prepare(recording)
    assert snapshot.state == "unavailable"
    assert snapshot.recordings[0].state == "unavailable"
    assert snapshot.recordings[0].coordinate_frame is None
    assert reason in (snapshot.reason or "").lower()
    assert snapshot.import_blocking is False


def test_only_eeg_channels_are_targets_and_extra_electrodes_are_diagnostic(
    recording: Path,
) -> None:
    _write_geometry(
        recording.parent,
        "sub-01_task-rest_run-1_",
        rows=(
            ("Cz", "0", "1", "0"),
            ("REF", "0", "0", "1"),
            ("GND", "0", "0", "-1"),
        ),
    )

    snapshot = _prepare(
        recording,
        ("Cz", "EOG1", "Trigger"),
        channel_types=("eeg", "eog", "stim"),
    )

    assert snapshot.state == "ready"
    prepared = snapshot.recordings[0]
    assert prepared.channel_names == ("Cz",)
    assert prepared.missing_channel_names == ()
    assert prepared.unpositioned_channel_names == ()
    assert prepared.unexpected_channel_names == ("REF", "GND")


def test_two_dimensional_eeg_coordinates_support_topomap_but_not_3d(
    recording: Path,
) -> None:
    _write_geometry(
        recording.parent,
        "sub-01_task-rest_run-1_",
        rows=(
            ("F3", "-1", "1", "n/a"),
            ("F4", "1", "1", "n/a"),
            ("Pz", "0", "-1", "n/a"),
        ),
    )

    snapshot = _prepare(recording, ("F3", "F4", "Pz"))

    assert snapshot.state == "ready"
    assert snapshot.aggregate.coordinate_dimension == 2
    assert snapshot.aggregate.supports_topographic is True
    assert snapshot.aggregate.supports_three_dimensional is False
    assert snapshot.aggregate.positions_m == (
        (-1.0, 1.0, 0.0),
        (1.0, 1.0, 0.0),
        (0.0, -1.0, 0.0),
    )


def test_channel_mapping_mismatch_is_unavailable_not_silently_normalized(
    recording: Path,
) -> None:
    _write_geometry(
        recording.parent,
        "sub-01_task-rest_run-1_",
        rows=(("CZ", "0", "0", "1"),),
    )

    snapshot = _prepare(recording, ("Cz",))

    assert snapshot.state == "unavailable"
    assert snapshot.recordings[0].missing_channel_names == ("Cz",)
    assert snapshot.recordings[0].unexpected_channel_names == ("CZ",)
    assert "channel mapping" in (snapshot.reason or "").lower()


@pytest.mark.parametrize("second_x", ["0.1", "0.2"])
def test_aggregate_geometry_is_exposed_only_when_all_recordings_match(
    tmp_path: Path,
    second_x: str,
) -> None:
    root = tmp_path / "bids"
    _write_bids_dataset(root)
    first = _write_recording(root, "01")
    second = _write_recording(root, "02")
    _write_cz(first.parent, "sub-01_task-rest_run-1_")
    _write_cz(second.parent, "sub-02_task-rest_run-1_", x=second_x)

    snapshot = _prepare_recordings(
        (
            BidsMontageRecordingRequest(str(first), ("Cz",)),
            BidsMontageRecordingRequest(str(second), ("Cz",)),
        ),
        generation=7,
    )

    expected_compatible = second_x == "0.1"
    assert snapshot.aggregate.compatible is expected_compatible
    if expected_compatible:
        assert snapshot.state == "ready"
        assert snapshot.aggregate.positions_m == ((0.1, 0.0, 0.0),)
    else:
        assert snapshot.state == "unavailable"
        assert snapshot.aggregate.positions_m == ()
        assert "differ" in (snapshot.aggregate.reason or "").lower()
        assert snapshot.recordings[0].positions_m == ((0.1, 0.0, 0.0),)
        assert snapshot.recordings[1].positions_m == ((0.2, 0.0, 0.0),)


def test_missing_bids_resources_are_non_blocking_unavailable(recording: Path) -> None:
    snapshot = _prepare(recording)

    assert snapshot.state == "unavailable"
    assert snapshot.import_blocking is False
    assert "not found" in (snapshot.reason or "").lower()


def test_lifecycle_rejects_stale_results_after_import_reset_and_manual_override(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    _write_bids_dataset(root)
    first_recording = _write_recording(root, "01")
    second_recording = _write_recording(root, "02")
    for recording, subject in ((first_recording, "01"), (second_recording, "02")):
        _write_cz(recording.parent, f"sub-{subject}_task-rest_run-1_")

    lifecycle = MontagePreparationLifecycle()
    first = lifecycle.begin(
        (BidsMontageRecordingRequest(str(first_recording), ("Cz",)),)
    )
    assert lifecycle.snapshot().state == "pending"
    first_result = _prepare_recordings(
        first.recordings,
        generation=first.generation,
    )

    second = lifecycle.begin(
        (BidsMontageRecordingRequest(str(second_recording), ("Cz",)),)
    )
    stale_import = lifecycle.publish(first, first_result)
    assert stale_import.accepted is False
    assert stale_import.reason == "stale_generation"
    assert lifecycle.snapshot().generation == second.generation
    assert lifecycle.snapshot().state == "pending"

    second_result = _prepare_recordings(
        second.recordings,
        generation=second.generation,
    )
    lifecycle.reset()
    stale_reset = lifecycle.publish(second, second_result)
    assert stale_reset.accepted is False
    assert lifecycle.snapshot().state == "not_applicable"

    third = lifecycle.begin(
        (BidsMontageRecordingRequest(str(first_recording), ("Cz",)),)
    )
    third_result = _prepare_recordings(
        third.recordings,
        generation=third.generation,
    )
    lifecycle.select_manual(
        ManualMontageOverride(
            name="standard_1020",
            channel_names=("Cz",),
            positions_m=((0.0, 0.0, 0.1),),
            coordinate_frame="head",
        )
    )
    stale_manual = lifecycle.publish(third, third_result)
    assert stale_manual.accepted is False
    effective = lifecycle.effective_montage()
    assert effective is not None
    assert effective.source == "manual"
    assert effective.name == "standard_1020"
    assert effective.positions_m == ((0.0, 0.0, 0.1),)


def test_manual_override_takes_precedence_then_restores_bids_without_reparsing(
    recording,
):
    channels = ("C3", "Cz", "C4")
    positions = ((-0.1, 0.0, 0.0), (0.0, 0.1, 0.0), (0.1, 0.0, 0.0))
    electrodes, _ = _write_geometry(
        recording.parent,
        "sub-01_task-rest_run-1_",
        rows=(
            ("C3", "-0.1", "0", "0"),
            ("Cz", "0", "0.1", "0"),
            ("C4", "0.1", "0", "0"),
        ),
    )
    lifecycle = MontagePreparationLifecycle()
    work = lifecycle.begin((BidsMontageRecordingRequest(str(recording), channels),))
    prepared = _prepare_recordings(work.recordings, generation=work.generation)
    assert lifecycle.publish(work, prepared).accepted is True
    assert lifecycle.effective_montage().source == "bids"  # type: ignore[union-attr]

    lifecycle.select_manual(
        ManualMontageOverride(
            name="manual",
            channel_names=channels,
            positions_m=positions,
            coordinate_frame="head",
        )
    )
    effective = lifecycle.effective_montage()
    assert effective is not None
    assert effective.source == "manual"
    assert effective.positions_m == positions
    lifecycle.select_manual(
        ManualMontageOverride(
            name="manual-again",
            channel_names=channels,
            positions_m=(
                (-0.1, 0.0, 0.0),
                (0.0, -0.1, 0.0),
                (0.1, 0.0, 0.0),
            ),
            coordinate_frame="head",
        )
    )

    assert lifecycle.can_restore_bids() is True
    electrodes.unlink()  # Restore must use the reviewed snapshot.
    restored = lifecycle.restore_bids(channels)
    effective = lifecycle.effective_montage()

    assert restored.state == "ready"
    assert effective is not None
    assert effective.source == "bids"
    assert effective.positions_m == positions

    stale = lifecycle.publish(work, prepared)
    assert stale.accepted is False
    assert stale.reason == "stale_generation"
    assert lifecycle.effective_montage() == effective


def _select_manual_cz(lifecycle: MontagePreparationLifecycle) -> None:
    lifecycle.select_manual(
        ManualMontageOverride(
            name="manual",
            channel_names=("Cz",),
            positions_m=((0.0, 0.1, 0.0),),
            coordinate_frame="head",
        )
    )


def test_restore_availability_is_cleared_by_new_begin_and_reset(
    recording: Path,
) -> None:
    _write_cz(recording.parent, "sub-01_task-rest_run-1_")
    lifecycle = MontagePreparationLifecycle()
    work = lifecycle.begin((BidsMontageRecordingRequest(str(recording), ("Cz",)),))
    assert lifecycle.publish(
        work, _prepare_recordings(work.recordings, generation=work.generation)
    ).accepted
    _select_manual_cz(lifecycle)
    assert lifecycle.can_restore_bids() is True

    lifecycle.begin((BidsMontageRecordingRequest(str(recording), ("Cz",)),))
    assert lifecycle.can_restore_bids() is False
    lifecycle.reset()
    assert lifecycle.can_restore_bids() is False


def test_restore_without_retained_bids_snapshot_preserves_manual_geometry() -> None:
    lifecycle = MontagePreparationLifecycle()
    _select_manual_cz(lifecycle)
    before = lifecycle.effective_montage()

    with pytest.raises(ValueError, match="No retained BIDS"):
        lifecycle.restore_bids(("Cz",))

    assert lifecycle.effective_montage() == before
