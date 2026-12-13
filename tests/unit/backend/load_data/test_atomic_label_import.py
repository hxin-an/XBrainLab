"""Label admission, attachment and rollback against MNE recordings."""

from unittest.mock import patch

import mne
import numpy as np
import pytest

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.exceptions import AtomicLabelApplyError
from XBrainLab.backend.load_data.label_import import LabelImportService


def _recording(name, *, event_ids=None):
    info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
    raw = Raw(
        f"/data/{name}.fif",
        mne.io.RawArray(np.zeros((1, 300)), info, verbose=False),
    )
    raw.get_mne().set_annotations(mne.Annotations([0.25], [0.1], ["acquisition"]))
    raw.set_event(
        np.array([[25, 0, 7], [60, 0, 8], [95, 0, 7]]),
        event_ids or {"trial": 7, "cue": 8},
    )
    return raw


def _assert_unchanged(*targets):
    for target in targets:
        assert target.is_labels_imported() is False
        annotations = target.get_mne().annotations
        assert annotations.description.tolist() == ["acquisition"]
        np.testing.assert_allclose(annotations.onset, [0.25])
        np.testing.assert_allclose(annotations.duration, [0.1])
        events, event_id = target.get_event_list()
        np.testing.assert_array_equal(events, [[25, 0, 7], [60, 0, 8], [95, 0, 7]])
        assert event_id == {"trial": 7, "cue": 8}


@pytest.fixture
def service():
    return LabelImportService()


class TestApplyLabelsToSingleFile:
    def test_sequence_mode_blocks_ambiguous_balanced_groups_without_target(
        self, service
    ):
        data = _recording("balanced")
        codes = [1] * 5 + [2] * 5 + [3, 4, 5, 6, 7] * 2
        events = np.array([[index, 0, code] for index, code in enumerate(codes)])
        names = {
            "trial/start-a": 1,
            "trial/start-b": 2,
            "cue/a": 3,
            "cue/b": 4,
            "cue/c": 5,
            "cue/d": 6,
            "cue/e": 7,
        }
        data.set_event(events.copy(), names.copy())
        with (
            patch("XBrainLab.backend.load_data.label_import.EventLoader") as loader,
            pytest.raises(ValueError, match="explicit target EEG event"),
        ):
            service.apply_labels_to_single_file(data, [1, 2] * 5, {1: "A", 2: "B"})

        loader.assert_not_called()
        assert data.is_labels_imported() is False
        actual, event_id = data.get_event_list()
        np.testing.assert_array_equal(actual, events)
        assert event_id == names

    @pytest.mark.parametrize(
        ("names", "target"),
        [
            ({"trial": 7, "cue": 8}, "trial"),
            ({"Stimulus/S 768": 7, "Stimulus/S 769": 8}, "768"),
        ],
    )
    def test_sequence_mode_with_filter(self, service, names, target):
        data = _recording("filtered", event_ids=names)
        service.apply_labels_to_single_file(data, [2, 1], {1: "A", 2: "B"}, {target})

        assert data.is_labels_imported() is True
        events, event_id = data.get_event_list()
        np.testing.assert_array_equal(events, [[25, 0, 2], [95, 0, 1]])
        assert event_id == {"A": 1, "B": 2}

    @pytest.mark.parametrize(
        ("names", "targets", "reason"),
        [
            (
                {"trial": 7, "cue": 8},
                {"trial", "MissingEvent"},
                "not found.*MissingEvent",
            ),
            ({"Stimulus/S 769": 7, "769": 8}, {"769"}, "ambiguous.*769"),
        ],
    )
    def test_sequence_mode_rejects_unresolved_target_scope(
        self, service, names, targets, reason
    ):
        data = _recording("invalid", event_ids=names.copy())
        with (
            patch("XBrainLab.backend.load_data.label_import.EventLoader") as loader,
            pytest.raises(ValueError, match=reason),
        ):
            service.apply_labels_to_single_file(data, [1, 2], {1: "A", 2: "B"}, targets)

        loader.assert_not_called()
        assert data.is_labels_imported() is False
        events, event_id = data.get_event_list()
        np.testing.assert_array_equal(events, [[25, 0, 7], [60, 0, 8], [95, 0, 7]])
        assert event_id == names

    @pytest.mark.parametrize("container", [list, tuple, np.asarray])
    def test_timestamp_mode(self, service, container):
        data = _recording("timestamp")
        labels = [
            {"onset": 1.0, "label": "R", "duration": 0.5},
            {"onset": 2.0, "label": "L", "duration": 0.25},
        ]
        service.apply_labels_to_single_file(
            data, container(labels), {"L": "Left", "R": "Right"}
        )

        assert data.is_labels_imported() is True
        annotations = data.get_mne().annotations
        assert annotations.description.tolist() == ["acquisition", "Right", "Left"]
        np.testing.assert_allclose(annotations.onset, [0.25, 1.0, 2.0])
        np.testing.assert_allclose(annotations.duration, [0.1, 0.5, 0.25])
        events, event_id = data.get_event_list()
        np.testing.assert_array_equal(events, [[100, 0, 2], [200, 0, 1]])
        assert event_id == {"Left": 1, "Right": 2}

    def test_sequence_mode_not_raw(self, service):
        epochs = mne.EpochsArray(
            np.zeros((2, 1, 20)),
            mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg"),
            events=np.array([[25, 0, 7], [60, 0, 8]]),
            event_id={"trial": 7, "cue": 8},
            verbose=False,
        )
        data = Raw("/data/epochs-epo.fif", epochs)
        service.apply_labels_to_single_file(data, [2, 1], {1: "A", 2: "B"}, {"trial"})

        assert data.is_labels_imported() is True
        np.testing.assert_array_equal(epochs.events, [[25, 0, 2], [60, 0, 1]])
        assert epochs.event_id == {"A": 1, "B": 2}


class TestApplyLabelsBatchChecked:
    def test_invalid_timestamp_batch_keeps_all_files_intact(self, service):
        first, second = _recording("first"), _recording("second")
        valid = {"onset": 1.0, "duration": 0.0, "label": "left"}
        outside = {**valid, "onset": 3.0}
        with pytest.raises(AtomicLabelApplyError) as raised:
            service.apply_timestamp_labels_atomically(
                [
                    (first, [valid], {"left": "Left"}),
                    (second, [valid, outside], {"left": "Left"}),
                ]
            )
        assert raised.value.phase == "preparation"
        assert "outside" in str(raised.value.cause)
        _assert_unchanged(first, second)

    def test_mixed_batch_fails_before_staging(self, service):
        first, second = _recording("first"), _recording("second")
        with (
            patch.object(service, "apply_labels_to_single_file") as prepare,
            pytest.raises(AtomicLabelApplyError) as raised,
        ):
            service.apply_labels_batch_checked(
                [
                    (first, [1, 2], {1: "A", 2: "B"}, {"trial"}),
                    (
                        second,
                        [{"onset": 1.0, "duration": 0.0, "label": "left"}],
                        {"left": "Left"},
                        None,
                    ),
                ]
            )
        prepare.assert_not_called()
        assert raised.value.phase == "preparation"
        assert "mix timestamp and sequence" in str(raised.value.cause)
        _assert_unchanged(first, second)

    def test_relabel_epochs_replaces_both_mne_and_attached_events(self, service):
        info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
        epochs = mne.EpochsArray(np.zeros((2, 1, 20)), info, verbose=False)
        target = Raw("epochs.fif", epochs)
        for labels in ([1, 2], [2, 1]):
            service.apply_labels_batch_checked(
                [(target, labels, {1: "A", 2: "B"}, None)]
            )
            for events, event_id in (
                target.get_event_list(),
                target.get_raw_event_list(),
            ):
                np.testing.assert_array_equal(events[:, -1], labels)
                assert event_id == {"A": 1, "B": 2}

    def test_failed_relabel_restores_epoch_events_in_both_views(
        self, service, monkeypatch
    ):
        info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
        targets = [
            Raw(f"{i}.fif", mne.EpochsArray(np.zeros((2, 1, 20)), info, verbose=False))
            for i in range(2)
        ]
        mapping = {1: "A", 2: "B"}
        service.apply_labels_batch_checked(
            [(raw, [1, 2], mapping, None) for raw in targets]
        )
        replace = service._replace_raw_label_state

        def fail_on_second_update(target, source):
            if target is targets[1] and source.get_event_list()[0][0, -1] == 2:
                raise RuntimeError("Second commit failed")
            replace(target, source)

        monkeypatch.setattr(service, "_replace_raw_label_state", fail_on_second_update)
        with pytest.raises(AtomicLabelApplyError):
            service.apply_labels_batch_checked(
                [(raw, [2, 1], mapping, None) for raw in targets]
            )
        for raw in targets:
            for events, event_id in (raw.get_event_list(), raw.get_raw_event_list()):
                np.testing.assert_array_equal(events[:, -1], [1, 2])
                assert event_id == {"A": 1, "B": 2}

    def test_repeated_target_stages_separately_and_transfers_only_last_result(
        self, service, monkeypatch
    ):
        target = _recording("duplicate")
        original = target.get_mne()
        copies = []
        copy_mne = type(original).copy

        def track_copy(data):
            copies.append(copy_mne(data))
            return copies[-1]

        monkeypatch.setattr(type(original), "copy", track_copy)
        assert (
            service.apply_labels_batch_checked(
                [
                    (target, labels, {1: "A", 2: "B"}, {"trial"})
                    for labels in ([1, 2], [2, 1])
                ]
            )
            == 2
        )
        assert len(copies) == 2
        assert target.get_mne() is copies[-1]
        np.testing.assert_array_equal(target.get_event_list()[0][:, -1], [2, 1])
        target.get_mne()._data[0, 0] = 1
        assert original._data[0, 0] == copies[0]._data[0, 0] == 0

    def test_failure_after_mne_swap_restores_shared_original(
        self, service, monkeypatch
    ):
        first, second = _recording("first"), _recording("second")
        original = first.get_mne()
        second.mne_data = original
        swap = second.set_mne_and_wipe_events

        def fail_after_swap(data):
            swap(data)
            monkeypatch.setattr(second, "set_mne_and_wipe_events", swap)
            raise RuntimeError("interrupted setter")

        monkeypatch.setattr(second, "set_mne_and_wipe_events", fail_after_swap)
        with pytest.raises(AtomicLabelApplyError) as raised:
            service.apply_timestamp_labels_atomically(
                [
                    (
                        raw,
                        [{"onset": 0.8, "duration": 0.1, "label": "L"}],
                        {"L": "Left"},
                    )
                    for raw in (first, second)
                ]
            )
        assert raised.value.phase == "commit"
        assert first.get_mne() is second.get_mne() is original
        _assert_unchanged(first, second)

    def test_batch_success(self, service):
        first, second = _recording("first"), _recording("second")
        result = service.apply_labels_batch_checked(
            [
                (first, [1, 2], {1: "A", 2: "B"}, {"trial"}),
                (second, [2, 1], {1: "A", 2: "B"}, {"trial"}),
            ]
        )
        assert result == 2
        for target, expected in (
            (first, [[25, 0, 1], [95, 0, 2]]),
            (second, [[25, 0, 2], [95, 0, 1]]),
        ):
            assert target.is_labels_imported() is True
            events, event_id = target.get_event_list()
            np.testing.assert_array_equal(events, expected)
            assert event_id == {"A": 1, "B": 2}

    def test_batch_accepts_numpy_sequence_labels(self, service):
        data = _recording("numpy")
        result = service.apply_labels_batch_checked(
            [
                (
                    data,
                    np.asarray([1, 2, 1]),
                    {1: "Left", 2: "Right"},
                    {"trial", "cue"},
                ),
            ]
        )
        assert result == 1
        assert data.is_labels_imported() is True
        events, event_id = data.get_event_list()
        np.testing.assert_array_equal(events, [[25, 0, 1], [60, 0, 2], [95, 0, 1]])
        assert event_id == {"Left": 1, "Right": 2}

    @pytest.mark.parametrize("phase", ["preparation", "commit"])
    def test_batch_late_failure_restores_every_target(self, service, phase):
        first, second = _recording("first"), _recording("second")
        operation = (
            "apply_labels_to_single_file"
            if phase == "preparation"
            else "_replace_raw_label_state"
        )
        original = getattr(service, operation)
        calls = 0

        def fail_second(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                if phase == "commit":
                    assert first.is_labels_imported() is True
                raise RuntimeError("second target failed")
            original(*args)

        with (
            patch.object(service, operation, side_effect=fail_second),
            pytest.raises(AtomicLabelApplyError) as raised,
        ):
            service.apply_labels_batch_checked(
                [
                    (first, [1, 2], {1: "left", 2: "right"}, {"trial"}),
                    (second, [2, 1], {1: "left", 2: "right"}, {"trial"}),
                ]
            )

        assert raised.value.phase == phase
        assert isinstance(raised.value.cause, RuntimeError)
        assert str(raised.value.cause) == "second target failed"
        _assert_unchanged(first, second)
