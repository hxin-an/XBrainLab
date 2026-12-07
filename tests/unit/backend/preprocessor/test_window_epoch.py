"""Unit tests for preprocessor/window_epoch — WindowEpoch."""

import mne
import numpy as np
import pytest

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.preprocessor.normalize import Normalize
from XBrainLab.backend.preprocessor.window_epoch import WindowEpoch


def _make_raw_with_single_event(duration=10.0):
    """Create raw data with exactly one event label (required by WindowEpoch)."""
    sfreq = 256
    info = mne.create_info(["Cz", "Fz"], sfreq=sfreq, ch_types="eeg")
    n_samples = int(duration * sfreq)
    data = np.random.randn(2, n_samples)
    raw_mne = mne.io.RawArray(data, info)

    # Add a single annotation spanning the full signal
    raw_mne.set_annotations(
        mne.Annotations(onset=[0.0], duration=[duration], description=["rest"])
    )
    raw = Raw("test.gdf", raw_mne)
    # Manually set event list for single-event raw
    events = np.array([[0, 0, 1]])
    event_id = {"rest": 1}
    raw.set_event(events, event_id)
    return raw


@pytest.mark.parametrize("overlap,count", [(0.0, 5), (1.0, 9), ("", 5)])
def test_window_epoch_retains_class_and_records_overlap(overlap, count):
    raw = _make_raw_with_single_event(duration=10.0)
    result = WindowEpoch([raw]).data_preprocess(duration=2.0, overlap=overlap)[0]
    assert isinstance(result.get_mne(), mne.BaseEpochs)
    assert len(result.get_mne()) == count
    assert result.get_mne().event_id == {"rest": 0}
    assert result.get_preprocess_history() == [
        f"Epoching 2.0s ({overlap}s overlap) by sliding window"
    ]
    assert raw.is_raw()


def test_pending_normalization_is_applied_per_window():
    raw = _make_raw_with_single_event(duration=10.0)
    queued = Normalize([raw]).data_preprocess("z-score")

    result = WindowEpoch(queued).data_preprocess(duration=2.0, overlap=0.0)[0]

    data = result.get_mne().get_data()
    assert np.allclose(data.mean(axis=-1), 0.0, atol=1e-7)
    assert np.allclose(data.std(axis=-1), 1.0, atol=1e-7)
    assert result.get_runtime_detail("normalization")["status"] == "applied"
    assert result.get_runtime_detail("normalization")["requested_on"] == "raw"


def test_all_bad_windows_fail_without_replacing_source():
    raw = _make_raw_with_single_event(duration=10.0)
    mne_raw = raw.get_mne()
    mne_raw.set_annotations(mne.Annotations([0.0], [10.0], ["BAD_motion"]))
    original = mne_raw.get_data().copy()

    with pytest.raises(ValueError, match="No usable epochs remain"):
        WindowEpoch([raw]).data_preprocess(duration=2.0, overlap=0.0)

    assert raw.get_mne() is mne_raw
    assert raw.is_raw()
    np.testing.assert_array_equal(mne_raw.get_data(), original)
    assert raw.get_preprocess_history() == []
