import mne
import numpy as np
import pytest

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.preprocessor import Filtering


@pytest.mark.parametrize(
    "params,description,max_ratio",
    [
        ({"l_freq": 1.0, "h_freq": 40.0}, "Filtering 1.0 ~ 40.0 Hz", 0.1),
        ({"l_freq": None, "h_freq": None, "notch_freqs": 50.0}, "Notch 50 Hz", 0.5),
        (
            {"l_freq": 1.0, "h_freq": 100.0, "notch_freqs": 50.0},
            "Filtering 1.0 ~ 100.0 Hz",
            0.5,
        ),
    ],
)
def test_filter_suppresses_line_noise_but_keeps_eeg_band(
    params, description, max_ratio
):
    sfreq = 250
    samples = np.arange(2000) / sfreq
    signal = np.sin(2 * np.pi * 10 * samples) + 5 * np.sin(2 * np.pi * 50 * samples)
    source = Raw(
        "signal.fif",
        mne.io.RawArray(signal[None, :], mne.create_info(["Cz"], sfreq, "eeg")),
    )
    result = Filtering([source]).data_preprocess(**params)[0]
    before, after = (
        np.abs(np.fft.rfft(raw.get_mne().get_data()[0])) ** 2
        for raw in (source, result)
    )
    bins = np.fft.rfftfreq(len(signal), 1 / sfreq)
    eeg, noise = (int(np.argmin(abs(bins - freq))) for freq in (10, 50))
    assert after[noise] < before[noise] * max_ratio
    assert after[eeg] > before[eeg] * 0.8
    np.testing.assert_array_equal(source.get_mne().get_data()[0], signal)
    history = result.get_preprocess_history()[-1]
    assert description in history
    assert ("Notch 50 Hz" in history) == ("notch_freqs" in params)
    assert ("Filtering" in history) == (params["l_freq"] is not None)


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
