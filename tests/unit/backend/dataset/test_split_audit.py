from __future__ import annotations

import json
import re
from dataclasses import replace

import numpy as np
import pytest

import XBrainLab.backend.dataset.epochs as epochs_module
from tests.unit.backend.recording_fixtures import (
    recording_epochs,
    unverified_epochs_array,
)
from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.splitting.audit import audit_dataset_splits
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import TrainingType


def _issue(result, kind):
    return next(issue for issue in result.issues if issue.details.get("kind") == kind)


def _legacy_dataset(
    *, train: list[int], validation: list[int], test: list[int]
) -> Dataset:
    """Retain atomic trial groups after losing source-coordinate provenance."""
    recording = recording_epochs("legacy.fif", [100, 150, 300, 400, 500, 600])
    epochs = Epochs([recording])
    epochs.subject = np.array([0, 0, 1, 1, 2, 2])
    epochs.session = np.array([0, 0, 0, 1, 0, 1])
    epochs.epoch_window_provenance = ()
    return _split_epoch_data(epochs, train=train, validation=validation, test=test)


def _recording_epochs(filepath: str, event_samples: list[int]) -> Raw:
    return recording_epochs(filepath, event_samples, sample_count=1_000)


def _split_epoch_data(
    epoch_data: Epochs,
    *,
    train: list[int],
    validation: list[int],
    test: list[int],
) -> Dataset:
    config = DataSplittingConfig(TrainingType.FULL, False, [], [])
    dataset = Dataset(epoch_data, config)
    dataset.set_name("recording-windows")
    dataset.train_mask[train] = True
    dataset.val_mask[validation] = True
    dataset.test_mask[test] = True
    dataset.remaining_mask[:] = False
    return dataset


def _recording_window_dataset(
    event_samples: list[int],
    *,
    filepath: str = "recordings/source-a.fif",
    train: list[int] | None = None,
    validation: list[int] | None = None,
    test: list[int] | None = None,
) -> Dataset:
    epoch_data = Epochs(
        [_recording_epochs(filepath, event_samples)],
    )
    return _split_epoch_data(
        epoch_data,
        train=train or [0],
        validation=validation or [1],
        test=test or [2],
    )


def test_audit_dataset_splits_detects_overlap():
    dataset = _legacy_dataset(train=[0, 1], validation=[1], test=[2])

    result = audit_dataset_splits([dataset])

    assert result.ok is False
    assert any("data leakage" in issue.message for issue in result.issues)
    assert result.issues[0].indices == [1]


def test_audit_dataset_splits_rejects_one_class_supervised_data() -> None:
    recording = recording_epochs(
        "one-class.fif", [100, 200, 300, 400, 500, 600], labels=[1] * 6
    )
    dataset = _split_epoch_data(
        Epochs([recording]), train=[0, 1], validation=[2, 3], test=[4, 5]
    )

    result = audit_dataset_splits([dataset])

    issue = _issue(result, "insufficient_usable_classes")
    assert result.ok is False
    assert issue.severity == "error"
    assert issue.details["usable_class_labels"] == [0]
    assert "at least 2" in issue.message
    assert "usable trials" in issue.message


def test_trial_wise_audit_rejects_cross_split_overlapping_epoch_windows():
    dataset = _recording_window_dataset([100, 150, 400])

    result = audit_dataset_splits([dataset], protocol="trial-wise")

    assert result.ok is False
    issue = next(
        issue for issue in result.issues if "epoch windows overlap" in issue.message
    )
    assert issue.indices == [0, 1]


def test_overlap_diagnostics_follow_source_time_even_for_reordered_epochs():
    dataset = _recording_window_dataset(
        [100, 150, 400, 450, 700], train=[0, 1], validation=[2, 3], test=[4]
    )
    epoch = dataset.get_epoch_data()
    windows = epoch.get_epoch_window_provenance()
    epoch.epoch_window_provenance = tuple(windows[i] for i in (2, 0, 3, 1, 4))

    issue = _issue(audit_dataset_splits([dataset]), "epoch_window_overlap")

    assert issue.indices == [1, 3]
    assert issue.details["overlaps"][0]["overlap_window"] == [150, 200]


def test_overlap_diagnostics_do_not_publish_source_paths(tmp_path):
    source_path = tmp_path / "participant-007-private-source.fif"
    dataset = _recording_window_dataset(
        [100, 150, 400],
        filepath=str(source_path),
    )

    payload = audit_dataset_splits([dataset], protocol="trial-wise").to_dict()
    serialized = json.dumps(payload, sort_keys=True)

    assert str(source_path) not in serialized
    assert source_path.name not in serialized
    issue = next(
        issue
        for issue in payload["issues"]
        if issue["details"].get("kind") == "epoch_window_overlap"
    )
    source_id = issue["details"]["overlaps"][0]["source_recording_id"]
    assert re.fullmatch(r"path-sha256:[0-9a-f]{64}", source_id)


def test_audit_rejects_legacy_nonopaque_source_paths(tmp_path):
    source_path = tmp_path / "participant-legacy-private-source.fif"
    dataset = _recording_window_dataset([100, 250, 400])
    epoch_data = dataset.get_epoch_data()
    epoch_data.epoch_window_provenance = tuple(
        replace(item, source_recording_id=str(source_path))
        for item in epoch_data.get_epoch_window_provenance()
    )

    payload = audit_dataset_splits([dataset], protocol="trial-wise").to_dict()
    serialized = json.dumps(payload, sort_keys=True)

    assert str(source_path) not in serialized
    assert source_path.name not in serialized
    assert payload["ok"] is False
    warning = next(
        issue
        for issue in payload["issues"]
        if issue["details"].get("kind") == "missing_epoch_window_provenance"
    )
    assert warning["details"]["missing_count"] == 3


@pytest.mark.parametrize(
    ("left_split", "right_split", "train", "validation", "test"),
    [
        ("train", "test", [0], [2], [1]),
        ("validation", "test", [2], [0], [1]),
    ],
)
def test_trial_wise_audit_checks_every_cross_split_epoch_window_pair(
    left_split,
    right_split,
    train,
    validation,
    test,
):
    dataset = _recording_window_dataset(
        [100, 150, 400],
        train=train,
        validation=validation,
        test=test,
    )

    result = audit_dataset_splits([dataset], protocol="trial-wise")

    issue = _issue(result, "epoch_window_overlap")
    assert result.ok is False
    assert issue.indices == [0, 1]
    assert issue.details["left_split"] == left_split
    assert issue.details["right_split"] == right_split


@pytest.mark.parametrize(
    ("samples", "validation", "test"),
    [
        ([100, 250, 400, 550, 700, 850], [2, 3], [4, 5]),
        ([100, 200, 400, 500, 700, 800], [2, 3], [4, 5]),
        ([100, 150, 400, 600], [2], [3]),
        ([100, 200, 300, 400], [2], [3]),
    ],
    ids=[
        "disjoint",
        "adjacent-within-split",
        "overlap-within-train",
        "adjacent-across-splits",
    ],
)
def test_trial_wise_audit_allows_windows_without_cross_split_overlap(
    samples, validation, test
):
    dataset = _recording_window_dataset(
        samples, train=[0, 1], validation=validation, test=test
    )
    result = audit_dataset_splits([dataset], protocol="trial-wise")
    assert result.ok is True
    assert not any(
        issue.details.get("kind") == "epoch_window_overlap" for issue in result.issues
    )


def test_trial_wise_audit_does_not_match_sample_ranges_across_recordings():
    epoch_data = Epochs(
        [
            _recording_epochs("recordings/source-a.fif", [100, 300, 500, 700]),
            _recording_epochs("recordings/source-b.fif", [100, 300]),
        ],
    )
    dataset = _split_epoch_data(
        epoch_data,
        train=[0, 1],
        validation=[4, 5],
        test=[2, 3],
    )

    result = audit_dataset_splits([dataset], protocol="trial-wise")

    assert result.ok is True


def test_trial_wise_audit_matches_copied_paths_by_reviewed_content_identity():
    original = _recording_epochs(
        "recordings/source-a.fif",
        [100, 400],
    )
    copied = _recording_epochs(
        "copied/source-a-copy.fif",
        [100, 400],
    )
    reviewed_identity = {
        "algorithm": "sha256",
        "sha256": "c" * 64,
        "file_bytes": 4_096,
    }
    original.set_source_content_identity(reviewed_identity)
    copied.set_source_content_identity(reviewed_identity)
    epochs_module.mark_xbrainlab_raw_event_source_epochs(original)
    epochs_module.mark_xbrainlab_raw_event_source_epochs(copied)
    dataset = _split_epoch_data(
        Epochs([original, copied]),
        train=[0],
        validation=[2],
        test=[1, 3],
    )

    result = audit_dataset_splits([dataset], protocol="trial-wise")

    issue = next(
        item
        for item in result.issues
        if item.details.get("kind") == "epoch_window_overlap"
    )
    assert result.ok is False
    assert issue.indices == [0, 2]
    assert issue.details["overlaps"][0]["source_recording_id"] == (
        f"content-sha256:{'c' * 64}"
    )


def test_trial_wise_audit_blocks_when_epoch_window_provenance_is_missing():
    dataset = _legacy_dataset(train=[0, 1], validation=[2, 3], test=[4, 5])

    result = audit_dataset_splits([dataset], protocol="trial-wise")

    issue = _issue(result, "missing_epoch_window_provenance")
    assert result.ok is False
    assert issue.severity == "error"
    assert issue.indices == [0, 1, 2, 3, 4, 5]
    assert issue.details["missing_count"] == 6
    assert issue.details["protocol"] == "trial-wise"


def test_trial_wise_audit_blocks_unverified_epoch_array_coordinates():
    mne_epochs = unverified_epochs_array(
        [100, 150, 400, 450, 700, 750], {"class-1": 1, "class-2": 2}
    )
    dataset = _split_epoch_data(
        Epochs([Raw("recordings/legacy-array.fif", mne_epochs)]),
        train=[0, 1],
        validation=[2, 3],
        test=[4, 5],
    )

    result = audit_dataset_splits([dataset], protocol="trial-wise")

    issue = _issue(result, "missing_epoch_window_provenance")
    assert result.ok is False
    assert issue.severity == "error"
    assert issue.details["missing_count"] == 0
    assert issue.details["unverified_count"] == 6
    assert issue.details["unavailable_count"] == 6


def test_subject_wise_audit_keeps_unknown_coordinates_non_blocking() -> None:
    dataset = _legacy_dataset(train=[0, 1], validation=[2, 3], test=[4, 5])

    result = audit_dataset_splits([dataset], protocol="subject-wise")

    issue = _issue(result, "missing_epoch_window_provenance")
    assert result.ok is True
    assert issue.severity == "warning"
    assert issue.details["protocol"] == "subject-wise"


def test_audit_dataset_splits_blocks_missing_class_coverage():
    dataset = _legacy_dataset(train=[0], validation=[1, 3], test=[2, 4])

    result = audit_dataset_splits([dataset])

    assert result.ok is False
    messages = [issue.message for issue in result.issues]
    assert "train split is missing class label(s) 1." in messages


@pytest.mark.parametrize(
    ("group", "validation", "test"), [("subject", [1], [2]), ("session", [], [1])]
)
def test_audit_dataset_splits_detects_group_leakage(group, validation, test):
    dataset = _legacy_dataset(train=[0], validation=validation, test=test)
    result = audit_dataset_splits([dataset], protocol=f"{group}-wise")
    assert result.ok is False
    assert any(f"{group} groups overlap" in issue.message for issue in result.issues)


def test_session_audit_distinguishes_same_named_sessions_of_different_subjects():
    dataset = _legacy_dataset(train=[0], validation=[], test=[2])

    result = audit_dataset_splits([dataset], protocol="session-wise")

    assert not any("session groups overlap" in issue.message for issue in result.issues)


def test_audit_applies_mixed_protocols_to_their_respective_partition_pairs():
    """Only the validation-trial versus train pair leaks in this fixture."""
    dataset = _legacy_dataset(train=[0], validation=[1], test=[3])

    result = audit_dataset_splits(
        [dataset],
        protocols={"test": "session-wise", "validation": "trial-wise"},
    )

    assert result.ok is False
    assert any(
        "trial groups overlap between train and validation" in issue.message
        for issue in result.issues
    )
    assert not any("session groups overlap" in issue.message for issue in result.issues)


def test_mixed_session_test_and_trial_validation_blocks_unverified_coordinates():
    """Trial validation needs temporal provenance even when test is session-wise."""
    dataset = _legacy_dataset(train=[0, 1], validation=[2, 3], test=[4, 5])

    result = audit_dataset_splits(
        [dataset],
        protocol="session-wise",
        protocols={"test": "session-wise", "validation": "trial-wise"},
    )

    issue = _issue(result, "missing_epoch_window_provenance")
    assert result.ok is False
    assert issue.severity == "error"
    assert issue.details["protocol"] == "trial-wise"


@pytest.mark.parametrize(
    "unverified,reported,expected",
    [
        ([4, 5], 6, [("warning", [4, 5], 2, 0, 2)]),
        ([1], 3, [("error", [1, 3], 4, 1, 1), ("warning", [4, 5], 2, 2, 0)]),
    ],
)
def test_mixed_trial_validation_audits_the_two_provenance_scopes_separately(
    unverified, reported, expected
):
    dataset = _recording_window_dataset(
        [100, 250, 400, 550, 700, 850],
        train=[0, 1],
        validation=[2, 3],
        test=[4, 5],
    )
    epochs = dataset.get_epoch_data()
    epochs.epoch_window_provenance = tuple(
        replace(item, source_coordinates_verified=False)
        if index in unverified
        else item
        for index, item in enumerate(epochs.get_epoch_window_provenance()[:reported])
    )

    result = audit_dataset_splits(
        [dataset],
        protocol="session-wise",
        protocols={"test": "session-wise", "validation": "trial-wise"},
    )
    issues = [
        issue
        for issue in result.issues
        if issue.details.get("kind") == "missing_epoch_window_provenance"
    ]
    for issue, (severity, indices, scope, missing, unverified_count) in zip(
        issues, expected, strict=True
    ):
        assert issue.severity == severity
        assert issue.indices == indices
        assert issue.details["epoch_count"] == scope
        assert issue.details["available_count"] == scope - len(indices)
        assert issue.details["total_epoch_count"] == 6
        assert issue.details["reported_count"] == reported
        assert issue.details["missing_count"] == missing
        assert issue.details["unverified_count"] == unverified_count


def test_epoch_window_audit_ignores_unavailable_epochs_outside_dataset_scope():
    """Individual datasets must not inherit provenance warnings from other rows."""
    dataset = _recording_window_dataset(
        [100, 250, 400, 550, 700, 850],
        train=[0],
        validation=[1],
        test=[2],
    )
    epoch_data = dataset.get_epoch_data()
    epoch_data.epoch_window_provenance = tuple(
        item if index < 3 else replace(item, source_coordinates_verified=False)
        for index, item in enumerate(epoch_data.get_epoch_window_provenance())
    )

    result = audit_dataset_splits([dataset], protocol="session-wise")

    assert not any(
        issue.details.get("kind") == "missing_epoch_window_provenance"
        for issue in result.issues
    )


def test_pair_scoped_trial_protocol_rejects_atomic_group_leakage():
    dataset = _legacy_dataset(train=[0], validation=[], test=[1])

    result = audit_dataset_splits(
        [dataset],
        protocols={"test": "trial-wise", "validation": "trial-wise"},
    )

    assert result.ok is False
    assert any(
        "trial groups overlap between train and test" in issue.message
        for issue in result.issues
    )
