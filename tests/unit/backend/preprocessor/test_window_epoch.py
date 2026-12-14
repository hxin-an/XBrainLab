"""Unit tests for preprocessor/window_epoch — WindowEpoch."""

import mne
import numpy as np
import pytest

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.preprocessor.normalize import Normalize
from XBrainLab.backend.preprocessor.window_epoch import WindowEpoch


@pytest.fixture
def rest():
    info = mne.create_info(["Cz", "Fz"], sfreq=256, ch_types="eeg")
    data = np.random.default_rng(0).standard_normal((2, 2560))
    source = mne.io.RawArray(data, info)
    source.set_annotations(mne.Annotations([0.0], [10.0], ["rest"]))
    raw = Raw("test.gdf", source)
    raw.set_event(np.array([[0, 0, 1]]), {"rest": 1})
    return raw


@pytest.mark.parametrize("overlap,count", [(0.0, 5), (1.0, 9), ("", 5)])
def test_window_epoch_retains_class_and_records_overlap(rest, overlap, count):
    result = WindowEpoch([rest]).data_preprocess(duration=2.0, overlap=overlap)[0]
    epochs = result.get_mne()
    assert isinstance(epochs, mne.BaseEpochs)
    assert len(epochs) == count
    assert epochs.event_id == {"rest": 0}
    assert result.get_preprocess_history() == [
        f"Epoching 2.0s ({overlap}s overlap) by sliding window"
    ]
    assert rest.is_raw()


def test_pending_normalization_is_applied_per_window(rest):
    queued = Normalize([rest]).data_preprocess("z-score")

    result = WindowEpoch(queued).data_preprocess(duration=2.0, overlap=0.0)[0]

    epochs = result.get_mne()
    assert isinstance(epochs, mne.BaseEpochs)
    data = epochs.get_data()
    assert data.shape == (5, 2, 512)
    assert np.allclose(data.mean(axis=-1), 0.0, atol=1e-7)
    assert np.allclose(data.std(axis=-1), 1.0, atol=1e-7)
    detail = result.get_runtime_detail("normalization")
    assert detail is not None
    assert detail["status"] == "applied"
    assert detail["requested_on"] == "raw"


def test_all_bad_windows_fail_without_replacing_source(rest):
    mne_raw = rest.get_mne()
    assert isinstance(mne_raw, mne.io.BaseRaw)
    mne_raw.set_annotations(mne.Annotations([0.0], [10.0], ["BAD_motion"]))
    original = mne_raw.get_data()

    with pytest.raises(ValueError, match="No usable epochs remain"):
        WindowEpoch([rest]).data_preprocess(duration=2.0, overlap=0.0)

    assert rest.get_mne() is mne_raw
    assert rest.is_raw()
    np.testing.assert_array_equal(mne_raw.get_data(), original)
    assert rest.get_preprocess_history() == []
