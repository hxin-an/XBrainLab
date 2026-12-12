from itertools import pairwise

import mne
import numpy as np
import pytest

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.preprocessor.resample import Resample
from XBrainLab.backend.preprocessor.time_epoch import TimeEpoch


@pytest.mark.parametrize("first_samp", [0, 500])
def test_resample_keeps_last_sample_event_inside_recording(first_samp):
    raw = mne.io.RawArray(
        np.zeros((1, 1000)),
        mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg"),
        first_samp=first_samp,
        verbose="ERROR",
    )
    source = Raw("last-event-raw.fif", raw)
    source_events = np.array([[first_samp + 999, 0, 7]])
    source.set_event(source_events.copy(), {"cue": 7})

    result = Resample([source]).data_preprocess(10.0)[0]

    events, event_ids = result.get_event_list()
    assert events[0, 0] == result.get_mne().last_samp
    assert event_ids == {"cue": 7}
    np.testing.assert_array_equal(events[:, 1:], source_events[:, 1:])
    np.testing.assert_array_equal(source.get_event_list()[0], source_events)
    assert source.get_sfreq() == 100.0


def test_epoch_resample_rejects_changed_event_grid_without_mutating_source(monkeypatch):
    source = Raw(
        "reviewed-source.fif",
        mne.io.RawArray(
            np.zeros((1, 500)),
            mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg"),
            verbose=False,
        ),
    )
    source.set_event(np.asarray([[100, 0, 1]]), {"rest": 1})
    epoched = TimeEpoch([source]).data_preprocess(None, None, 0.0, 0.99)[0]
    events = epoched.get_mne().events.copy()
    metadata = epoched.get_mne().metadata.copy()
    original_resample = mne.BaseEpochs.resample

    def change_event_grid(epochs, *args, **kwargs):
        result = original_resample(epochs, *args, **kwargs)
        epochs.events[0, 0] += 1
        return result

    monkeypatch.setattr(mne.BaseEpochs, "resample", change_event_grid)
    with pytest.raises(ValueError, match="source event grid"):
        Resample([epoched]).data_preprocess(50.0)

    assert epoched.get_sfreq() == 100.0
    np.testing.assert_array_equal(epoched.get_mne().events, events)
    assert epoched.get_mne().metadata.equals(metadata)
    assert len(epoched.get_preprocess_history()) == 1


@pytest.mark.parametrize(
    "rate,positions", [(100.0, [100, 500]), (2000.0, [2000, 10000])]
)
def test_resample_scales_event_positions_and_preserves_source(
    recording, rate, positions
):
    raw = recording()
    result = Resample([raw]).data_preprocess(rate)[0]
    events, labels = result.get_event_list()
    assert result.get_sfreq() == rate
    assert labels == {"Event1": 1, "Event2": 2}
    np.testing.assert_array_equal(events, [[positions[0], 0, 1], [positions[1], 0, 2]])
    assert raw.get_sfreq() == 1000.0
    np.testing.assert_array_equal(raw.get_event_list()[0][:, 0], [1000, 5000])


def test_resample_without_events_keeps_recording_unlabelled(recording):
    result = Resample([recording(events=())]).data_preprocess(100.0)[0]
    assert not len(result.get_event_list()[0])
    assert not result.get_event_list()[1]
    assert result.get_sfreq() == 100.0


def test_resample_rejects_tail_nonfinite_before_fft_spreads_it(recording):
    raw = recording()
    raw.get_mne()._data[0, -127:] = np.nan
    original = raw.get_mne().get_data()
    with pytest.raises(
        ValueError, match=r"Resampling requires finite EEG data.*BAD_nonfinite"
    ):
        Resample([raw]).data_preprocess(100.0)
    assert raw.get_sfreq() == 1000.0
    np.testing.assert_array_equal(raw.get_mne().get_data(), original)
    np.testing.assert_array_equal(raw.get_event_list()[0][:, 0], [1000, 5000])


def test_finite_guard_reads_large_raw_in_bounded_chunks(recording, monkeypatch):
    raw = recording(samples=1_100_000)
    data = raw.get_mne()
    read = data.get_data
    reads = []

    def track(*, start, stop):
        reads.append((start, stop))
        return read(start=start, stop=stop)

    monkeypatch.setattr(data, "get_data", track)
    Resample._require_finite_input(raw)
    assert len(reads) >= 2
    assert reads[0][0] == 0 and reads[-1][1] == data.n_times
    assert all(end == start for (_, end), (start, _) in pairwise(reads))
    assert all(0 < stop - start <= 1_048_576 for start, stop in reads)
