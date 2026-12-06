import mne
import numpy as np
import pytest

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.preprocessor import Filtering


@pytest.fixture
def mock_raw_data():
    # Create a dummy MNE Raw object with 50Hz noise
    info = mne.create_info(ch_names=["Fz", "Cz", "Pz"], sfreq=250, ch_types="eeg")
    times = np.arange(1000) / 250.0
    data = np.random.randn(3, 1000)

    # Add 50Hz sine wave to channel 0
    noise_50hz = np.sin(2 * np.pi * 50 * times)
    data[0] += noise_50hz * 5.0  # Strong 50Hz noise

    raw = mne.io.RawArray(data, info)
    x_raw = Raw("dummy.gdf", raw)
    return x_raw


def test_filtering_bandpass(mock_raw_data):
    """Test standard bandpass filtering."""
    # Capture original 50Hz power
    orig_data = mock_raw_data.get_mne().get_data()
    orig_psd = np.abs(np.fft.rfft(orig_data[0])) ** 2
    freqs = np.fft.rfftfreq(1000, 1 / 250.0)
    idx_50 = np.argmin(np.abs(freqs - 50))
    orig_power_50 = orig_psd[idx_50]

    filt = Filtering([mock_raw_data])

    # Apply 1-40Hz bandpass
    filt.data_preprocess(l_freq=1.0, h_freq=40.0)

    processed = filt.get_preprocessed_data_list()[0]
    assert "Filtering 1.0 ~ 40.0 Hz" in processed.get_preprocess_history()[-1]

    # Verify 50Hz power is significantly reduced
    data = processed.get_mne().get_data()
    psd = np.abs(np.fft.rfft(data[0])) ** 2
    assert psd[idx_50] < orig_power_50 * 0.1, "50Hz power not sufficiently reduced"


def test_filtering_notch(mock_raw_data):
    """Test notch filtering."""
    # Capture original 50Hz power
    orig_data = mock_raw_data.get_mne().get_data()
    orig_psd = np.abs(np.fft.rfft(orig_data[0])) ** 2
    freqs = np.fft.rfftfreq(1000, 1 / 250.0)
    idx_50 = np.argmin(np.abs(freqs - 50))
    orig_power_50 = orig_psd[idx_50]

    filt = Filtering([mock_raw_data])

    # Apply Notch at 50Hz
    filt.data_preprocess(l_freq=None, h_freq=None, notch_freqs=50.0)

    processed = filt.get_preprocessed_data_list()[0]
    history = processed.get_preprocess_history()[-1]

    # Verify history contains Notch but NOT Filtering
    assert "Notch 50 Hz" in history
    assert "Filtering" not in history

    # Verify 50Hz power is reduced
    data = processed.get_mne().get_data()
    psd = np.abs(np.fft.rfft(data[0])) ** 2
    assert psd[idx_50] < orig_power_50 * 0.5, "Notch did not reduce 50Hz power"


def test_filtering_combined(mock_raw_data):
    """Test combined bandpass and notch filtering."""
    filt = Filtering([mock_raw_data])

    filt.data_preprocess(l_freq=1.0, h_freq=100.0, notch_freqs=50.0)

    processed = filt.get_preprocessed_data_list()[0]
    history = processed.get_preprocess_history()[-1]
    assert "Filtering 1.0 ~ 100.0 Hz" in history
    assert "Notch 50 Hz" in history


def test_filtering_preserves_and_marks_nonfinite_raw_segments():
    info = mne.create_info(ch_names=["C3", "C4"], sfreq=100, ch_types="eeg")
    times = np.arange(2000) / 100.0
    data = np.vstack(
        [
            np.sin(2 * np.pi * 10 * times),
            np.cos(2 * np.pi * 12 * times),
        ]
    )
    data[:, -20:] = np.nan
    wrapped = Raw("trailing-gap.gdf", mne.io.RawArray(data, info))

    processed = Filtering([wrapped]).data_preprocess(l_freq=1.0, h_freq=30.0)[0]
    filtered = processed.get_mne().get_data()

    assert np.isfinite(filtered[:, :-20]).all()
    assert np.isnan(filtered[:, -20:]).all()
    assert "BAD_nonfinite" in set(processed.get_mne().annotations.description)
    assert processed.get_runtime_detail("filter_nonfinite_segments") == {
        "status": "preserved_as_bad_annotations",
        "annotation": "BAD_nonfinite",
        "segment_count": 1,
        "sample_count": 20,
        "channels_with_nonfinite": ["C3", "C4"],
    }


def test_filtering_rejects_nonfinite_epoched_input():
    info = mne.create_info(ch_names=["Cz"], sfreq=100, ch_types="eeg")
    data = np.ones((2, 1, 200), dtype=float)
    data[1, 0, 50] = np.inf
    events = np.array([[0, 0, 1], [200, 0, 1]])
    epochs = mne.EpochsArray(data, info, events=events, event_id={"task": 1})

    with pytest.raises(
        ValueError,
        match="Epoched EEG data contains NaN or infinite values",
    ):
        Filtering([Raw("nonfinite-epo.fif", epochs)]).data_preprocess(
            l_freq=1.0,
            h_freq=30.0,
        )


@pytest.mark.parametrize("dated", [False, True])
def test_filtering_nonfinite_annotations_preserve_acquisition_time(dated):
    from datetime import UTC, datetime

    info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
    samples = np.sin(2 * np.pi * 10 * np.arange(2000) / 100.0)[None, :]
    samples[:, 1000:1020] = np.nan
    raw = mne.io.RawArray(samples, info, first_samp=500, verbose="ERROR")
    if dated:
        raw.set_meas_date(datetime(2020, 1, 1, tzinfo=UTC))
    raw.set_annotations(mne.Annotations([2.0], [0.0], ["cue"]))
    original_onset = raw.annotations.onset.copy()
    source = Raw("offset-raw.fif", raw)
    original_events, original_ids = source.get_event_list()

    result = Filtering([source]).data_preprocess(1.0, 30.0)[0]
    annotations = result.get_mne().annotations

    np.testing.assert_array_equal(
        annotations.onset[annotations.description == "cue"], original_onset
    )
    np.testing.assert_allclose(
        annotations.onset[annotations.description == "BAD_nonfinite"], [15.0]
    )
    filtered = result.get_mne().get_data()
    assert np.isfinite(filtered[:, :1000]).all()
    assert np.isnan(filtered[:, 1000:1020]).all()
    assert np.isfinite(filtered[:, 1020:]).all()
    events, event_ids = result.get_event_list()
    np.testing.assert_array_equal(events, original_events)
    assert event_ids == original_ids
    np.testing.assert_array_equal(raw.annotations.onset, original_onset)
