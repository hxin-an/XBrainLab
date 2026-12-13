import mne
import numpy as np
import pytest

from tests.unit.backend.recording_fixtures import (
    _generate_mne,
    _set_event,
    base_duration,
    base_fs,
)
from XBrainLab.backend.dataset.recording import Raw


@pytest.fixture
def mne_raw_2():
    mne_raw = _generate_mne(50, ["O1", "O2"], "eeg")
    return mne_raw


# common
def test_add_preprocess(raw):
    raw.add_preprocess("test")
    assert raw.get_preprocess_history() == ["test"]


def test_file_info(raw):
    assert raw.get_filepath() == "tests/test_data/sub-01_ses-01_task-rest_eeg.fif"
    assert raw.get_filename() == "sub-01_ses-01_task-rest_eeg.fif"


def test_labels_imported_status(raw):
    # Default should be False
    assert raw.is_labels_imported() is False

    # Set to True
    raw.set_labels_imported(True)
    assert raw.is_labels_imported() is True

    # Set back to False
    raw.set_labels_imported(False)
    assert raw.is_labels_imported() is False


def test_runtime_details_roundtrip_and_copy(raw):
    raw.add_runtime_signal("duplicate channels")
    raw.set_runtime_detail(
        "gdf_duplicate_channel_names",
        {
            "generated_bases": ["EEG"],
            "generated_channels": ["EEG-0", "EEG-1"],
        },
    )

    assert raw.get_runtime_detail("gdf_duplicate_channel_names") is not None
    assert raw.get_gdf_duplicate_channel_detail() is not None
    detail = raw.get_gdf_duplicate_channel_detail()
    assert detail == {
        "generated_bases": ["EEG"],
        "generated_channels": ["EEG-0", "EEG-1"],
    }

    copied = raw.copy()
    copied_detail = copied.get_gdf_duplicate_channel_detail()
    copied_detail["generated_bases"].append("EKG")

    assert copied.get_runtime_signals() == ["duplicate channels"]
    assert raw.get_runtime_detail("gdf_duplicate_channel_names") == {
        "generated_bases": ["EEG"],
        "generated_channels": ["EEG-0", "EEG-1"],
    }


# set event
@pytest.mark.parametrize("source", ["raw", "stim_raw", "annot_raw", "epoch"])
def test_attached_events_and_source_events(source, request):
    recording = request.getfixturevalue(source)
    original, source_ids = recording.get_raw_event_list()
    _set_event(recording)
    events, ids = recording.get_event_list()
    assert recording.has_event()
    assert ids == {"a": 1, "b": 2, "c": 3, "d": 4}
    np.testing.assert_array_equal(events[:, -1], [1, 2, 3, 4])
    raw_events, raw_ids = recording.get_raw_event_list()
    if recording.is_raw():
        np.testing.assert_array_equal(raw_events, original)
        assert raw_ids == source_ids
    else:
        np.testing.assert_array_equal(raw_events, events)
        assert raw_ids == ids


def test_set_event_error(raw):
    events = np.array([[1, 0, 1], [2, 0, 2], [3, 0, 3], [4, 0, 4]])
    event_id = {"a": 1, "b": 2, "c": 3, "d": 4}
    with pytest.raises(ValueError):
        raw.set_event(np.array([1, 0, 1]), event_id)

    with pytest.raises(ValueError):
        raw.set_event(np.array([[1, 0]]), event_id)

    with pytest.raises(TypeError):
        raw.set_event(events, [1, 2, 3])


def test_set_event_consistency(epoch):
    events = np.array([[1, 0, 1], [2, 0, 2]])
    event_id = {"a": 1, "b": 2}
    with pytest.raises(ValueError):
        epoch.set_event(events, event_id)


# raw
def test_mne_raw_info(mne_raw, raw):
    assert mne_raw == raw.get_mne()
    assert raw.get_tmin() == 0.0
    assert raw.get_nchan() == 4
    assert raw.get_sfreq() == base_fs
    assert raw.get_filter_range() == (0, base_fs / 2)
    assert raw.get_epochs_length() == 1
    assert raw.get_epoch_duration() == base_fs * base_duration
    assert raw.is_raw()


def _assert_raw_replacement(mne_raw_2, raw):
    assert mne_raw_2 == raw.get_mne()
    assert raw.get_tmin() == 0.0
    assert raw.get_nchan() == 2
    assert raw.get_sfreq() == 50
    assert raw.get_filter_range() == (0, 25)
    assert raw.get_epochs_length() == 1
    assert raw.get_epoch_duration() == 50 * base_duration
    assert raw.is_raw()


# raw without event
def test_raw_empty_event(raw):
    assert raw.has_event() is False
    assert list(raw.get_event_list()[1]) == []
    events, event_id = raw.get_event_list()
    assert len(events) == 0
    assert len(event_id) == 0
    events, event_id = raw.get_raw_event_list()
    assert len(events) == 0
    assert len(event_id) == 0


# raw with stim event
@pytest.fixture
def mne_raw_stim():
    fs = 10
    info = mne.create_info(
        ch_names=["O1", "O2", "STI"], sfreq=fs, ch_types=["eeg", "eeg", "stim"]
    )
    data = np.random.RandomState(0).randn(3, fs)
    stim = [0, 1, 0, 2, 0, 0, 3, 0, 0, 0]
    data[2] = stim
    mne_raw = mne.io.RawArray(data, info)
    return mne_raw


@pytest.fixture
def stim_raw(mne_raw_stim):
    path = "tests/test_data/sub-01_ses-01_task-rest_eeg.fif"
    return Raw(path, mne_raw_stim)


def test_raw_stim_event(stim_raw):
    assert stim_raw.has_event() is True
    assert list(stim_raw.get_event_list()[1]) == ["1", "2", "3"]
    events, event_id = stim_raw.get_event_list()
    assert len(events) == 3
    assert len(event_id) == 3
    events, event_id = stim_raw.get_raw_event_list()
    assert len(events) == 3
    assert len(event_id) == 3


def test_get_event_list_caches_detected_raw_events(stim_raw, monkeypatch):
    calls = 0
    original = stim_raw.get_raw_event_list

    def counted_get_raw_event_list():
        nonlocal calls
        calls += 1
        return original()

    monkeypatch.setattr(stim_raw, "get_raw_event_list", counted_get_raw_event_list)

    events_1, event_id_1 = stim_raw.get_event_list()
    events_2, event_id_2 = stim_raw.get_event_list()

    assert calls == 1
    assert events_2 is events_1
    assert event_id_2 is event_id_1


def test_event_summary_can_skip_expensive_raw_event_scan(stim_raw, monkeypatch):
    monkeypatch.setattr(
        stim_raw,
        "get_raw_event_list",
        lambda: pytest.fail("event summary should not scan raw events"),
    )

    summary = stim_raw.get_event_summary(allow_scan=False)

    assert summary == {
        "available": False,
        "count": None,
        "labels": [],
        "source": "not_scanned",
        "scanned": False,
    }


def test_event_summary_uses_cached_raw_events(stim_raw):
    stim_raw.get_event_list()

    summary = stim_raw.get_event_summary(allow_scan=False)

    assert summary["available"] is True
    assert summary["count"] == 3
    assert summary["labels"] == ["1", "2", "3"]
    assert summary["source"] == "detected_events"


def test_set_event_invalidates_detected_event_cache(stim_raw):
    detected_events, _detected_event_id = stim_raw.get_event_list()
    imported_events = np.array([[1, 0, 9]])
    imported_event_id = {"external": 9}

    stim_raw.set_event(imported_events, imported_event_id)

    events, event_id = stim_raw.get_event_list()
    assert events is imported_events
    assert event_id is imported_event_id
    assert events is not detected_events


# raw with annotation event
@pytest.fixture
def mne_raw_annot():
    fs = 10
    info = mne.create_info(ch_names=["O1", "O2"], sfreq=fs, ch_types="eeg")
    data = np.random.RandomState(0).randn(2, fs)
    mne_raw = mne.io.RawArray(data, info)
    mne_raw.set_annotations(
        mne.Annotations(
            onset=[0.1, 0.3, 0.5], duration=[0.2, 0.2, 0.2], description=["a", "b", "c"]
        )
    )
    return mne_raw


@pytest.fixture
def annot_raw(mne_raw_annot):
    path = "tests/test_data/sub-01_ses-01_task-rest_eeg.fif"
    return Raw(path, mne_raw_annot)


def test_raw_annotation_event(annot_raw):
    assert annot_raw.has_event() is True
    assert list(annot_raw.get_event_list()[1]) == ["a", "b", "c"]
    events, event_id = annot_raw.get_event_list()
    assert len(events) == 3
    assert len(event_id) == 3
    events, event_id = annot_raw.get_raw_event_list()
    assert len(events) == 3
    assert len(event_id) == 3


# epoch
def _assert_epoch_replacement(mne_epoch, epoch):
    assert mne_epoch == epoch.get_mne()
    assert epoch.get_tmin() == 0.0
    assert epoch.get_nchan() == 2
    assert epoch.get_sfreq() == base_fs
    assert epoch.get_filter_range() == (0, base_fs / 2)
    assert epoch.get_epochs_length() == 4
    assert epoch.get_epoch_duration() == base_fs * 0.1 + 1
    assert not epoch.is_raw()


def test_epoch(epoch):
    assert epoch.has_event() is True
    assert list(epoch.get_event_list()[1]) == ["a", "b", "c", "d"]
    events, event_id = epoch.get_event_list()
    assert len(events) == 4
    assert len(event_id) == 4
    events, event_id = epoch.get_raw_event_list()
    assert len(events) == 4
    assert len(event_id) == 4


@pytest.mark.parametrize("target", ["raw", "epoch"])
@pytest.mark.parametrize("replacement", ["mne_raw_2", "mne_epoch"])
@pytest.mark.parametrize("mode", ["plain", "transfer", "wipe", "wipe_attached"])
def test_replace_recording_events(target, replacement, mode, request):
    recording = request.getfixturevalue(target)
    data = request.getfixturevalue(replacement).copy()
    epoch = isinstance(data, mne.BaseEpochs)
    expected = dict(data.event_id) if epoch else {}
    recording.get_event_list()
    if mode in {"transfer", "wipe_attached"}:
        recording.set_event(np.array([[n, 0, 9] for n in range(4)]), {"imported": 9})
    if mode.startswith("wipe"):
        recording.set_mne_and_wipe_events(data)
    else:
        recording.set_mne(data)
    if epoch:
        _assert_epoch_replacement(data, recording)
    else:
        _assert_raw_replacement(data, recording)
    events, ids = recording.get_event_list()
    if mode == "transfer":
        assert ids == {"imported": 9}
        np.testing.assert_array_equal(events[:, -1], [9] * 4)
    else:
        assert ids == expected


def test_incompatible_event_transfer_preserves_both_recordings(raw, mne_epoch):
    raw.set_event(np.array([[0, 0, 5]]), {"cue": 5})
    original = raw.get_mne()
    events = mne_epoch.events.copy()
    with pytest.raises(ValueError, match="does not match"):
        raw.set_mne(mne_epoch)
    np.testing.assert_array_equal(mne_epoch.events, events)
    assert raw.get_mne() is original
    assert raw.get_event_list()[1] == {"cue": 5}
