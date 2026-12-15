import mne
import numpy as np
import pytest

from XBrainLab.backend import preprocessor
from XBrainLab.backend.dataset.recording import Raw


def _four_events(onsets):
    events = np.array([[sample, 0, code] for code, sample in enumerate(onsets, 1)])
    return events, {"a": 1, "b": 2, "c": 3, "d": 4}


@pytest.fixture
def epoch(raw):
    epochs = mne.Epochs(
        raw.get_mne(),
        *_four_events([1, 2, 3, 4]),
        tmin=0,
        tmax=5,
        baseline=None,
        preload=True,
    )
    return Raw(raw.get_filepath(), epochs)


@pytest.fixture(params=["raw", "epoch"])
def target(request):
    return request.getfixturevalue(request.param)


def test_channel_selection(target):
    processor = preprocessor.ChannelSelection([target])

    with pytest.raises(ValueError):
        processor.data_preprocess([])

    processor.data_preprocess(["Fp1", "Fp2"])
    result = processor.get_preprocessed_data_list()[0]
    assert target.get_nchan() == 4
    assert result.get_nchan() == 2
    assert result.get_preprocess_history()[0] == "Select 2 Channel"


def test_filtering(target):
    result = preprocessor.Filtering([target]).data_preprocess(1, 100)[0]
    assert target.get_filter_range() == (0, 250)
    assert result.get_filter_range() == (1, 100)
    assert result.get_preprocess_history()[0] == "Filtering 1 ~ 100 Hz"


def test_resample(target):
    continuous = isinstance(target.get_mne(), mne.io.BaseRaw)
    result = preprocessor.Resample([target]).data_preprocess(50)[0]
    assert target.get_sfreq() == 500
    assert result.get_sfreq() == 50
    assert result.get_preprocess_history()[-1] == "Resample to 50Hz"

    events, labels = _four_events([15, 20, 30, 40])
    target.set_event(events, labels)
    result = preprocessor.Resample([target]).data_preprocess(100)[0]
    assert result.get_sfreq() == 100
    assert result.get_preprocess_history()[-1] == "Resample to 100Hz"
    # Only continuous recordings have event positions on the resampled grid.
    if continuous:
        new_events, _ = result.get_event_list()
        np.testing.assert_allclose(new_events[:, 0] * 5, events[:, 0])


@pytest.mark.parametrize("method", [preprocessor.TimeEpoch, preprocessor.WindowEpoch])
def test_epoch_wrong_type(method, epoch):
    with pytest.raises(ValueError, match=r"Only raw data can be epoched, got epochs"):
        method([epoch])


@pytest.mark.parametrize("method", [preprocessor.TimeEpoch, preprocessor.WindowEpoch])
def test_epoch_wrong_events(method, raw):
    with pytest.raises(ValueError, match=r"No event markers found.*"):
        method([raw])


def test_sliding_epoch_error(raw):
    raw.set_event(*_four_events([1, 2, 3, 4]))
    with pytest.raises(ValueError, match=r"Should only contain single event label.*"):
        preprocessor.WindowEpoch([raw])


@pytest.fixture
def annotated_raw():
    info = mne.create_info(["Fp1", "Fp2"], sfreq=1, ch_types="eeg")
    # Interleaved odd and even samples identify both the channel and the time.
    data = np.arange(1, 21).reshape(10, 2).T
    source = Raw(
        "tests/test_data/sub-01_ses-01_task-rest_eeg.fif", mne.io.RawArray(data, info)
    )
    source.set_event(*_four_events([1, 3, 5, 7]))
    return source


@pytest.mark.parametrize(
    "baseline, expected",
    [
        (
            None,
            [
                [[3, 5], [4, 6]],
                [[7, 9], [8, 10]],
                [[11, 13], [12, 14]],
                [[15, 17], [16, 18]],
            ],
        ),
        ((-1, 0), [[[0, 2], [0, 2]]] * 4),
    ],
    ids=["without-baseline", "with-baseline"],
)
def test_time_epoch(annotated_raw, baseline, expected):
    result = preprocessor.TimeEpoch([annotated_raw]).data_preprocess(
        baseline=baseline, selected_event_names=["a", "b", "c", "d"], tmin=0, tmax=1
    )[0]
    assert list(result.get_event_list()[1]) == ["a", "b", "c", "d"]
    data = result.get_mne().get_data()
    assert data.shape == (4, 2, 2)
    np.testing.assert_allclose(data, expected)
    assert (
        result.get_preprocess_history()[0]
        == f"Epoching 0 ~ 1 by event ({baseline} baseline)"
    )


def test_window_epoch(annotated_raw):
    annotated_raw.set_event(np.array([[0, 0, 1]]), {"a": 1})
    result = preprocessor.WindowEpoch([annotated_raw]).data_preprocess(
        duration=2, overlap=1
    )[0]
    assert list(result.get_event_list()[1]) == ["a"]
    data = result.get_mne().get_data()
    assert data.shape == (9, 2, 2)
    np.testing.assert_allclose(
        data,
        np.array(
            [
                [[1, 3], [2, 4]],
                [[3, 5], [4, 6]],
                [[5, 7], [6, 8]],
                [[7, 9], [8, 10]],
                [[9, 11], [10, 12]],
                [[11, 13], [12, 14]],
                [[13, 15], [14, 16]],
                [[15, 17], [16, 18]],
                [[17, 19], [18, 20]],
            ]
        ),
    )
    assert (
        result.get_preprocess_history()[0]
        == "Epoching 2s (1s overlap) by sliding window"
    )


def test_raw_normalization_is_deferred_without_reading_recording_statistics(raw):
    original = raw.get_mne().get_data().copy()
    result = preprocessor.Normalize([raw]).data_preprocess("z score")[0]

    np.testing.assert_array_equal(result.get_mne().get_data(), original)
    assert result.get_runtime_detail("normalization") == {
        "method": "z score",
        "scope": "per_epoch_per_channel",
        "status": "pending",
        "requested_on": "raw",
        "uses_recording_statistics": False,
    }
    assert result.get_preprocess_history()[-1] == (
        "z score normalization requested (deferred to per-epoch application)"
    )


def test_pending_raw_normalization_is_applied_after_event_epoching(annotated_raw):
    queued = preprocessor.Normalize([annotated_raw]).data_preprocess("zscore")
    result = preprocessor.TimeEpoch(queued).data_preprocess(
        baseline=None,
        selected_event_names=["a", "b", "c", "d"],
        tmin=0,
        tmax=1,
    )[0]

    data = result.get_mne().get_data()
    assert np.allclose(data.mean(axis=-1), 0, atol=1e-7)
    assert np.allclose(data.std(axis=-1), 1, atol=1e-7)
    assert result.get_runtime_detail("normalization") == {
        "method": "z score",
        "scope": "per_epoch_per_channel",
        "status": "applied",
        "requested_on": "raw",
        "uses_recording_statistics": False,
    }
    assert result.get_preprocess_history()[-2:] == [
        "Epoching 0 ~ 1 by event (None baseline)",
        "z score normalization applied independently per epoch and channel",
    ]


@pytest.mark.parametrize(
    "method, name, first_stat, second_stat",
    [("z-score", "z score", np.mean, np.std), ("min-max", "minmax", np.min, np.max)],
    ids=["z-score", "min-max"],
)
def test_epoched_normalization_is_per_epoch_and_channel(
    epoch, method, name, first_stat, second_stat
):
    result = preprocessor.Normalize([epoch]).data_preprocess(method)[0]
    data = result.get_mne().get_data()
    assert np.allclose(first_stat(data, axis=-1), 0, atol=1e-7)
    assert np.allclose(second_stat(data, axis=-1), 1, atol=1e-7)
    assert result.get_runtime_detail("normalization")["requested_on"] == "epochs"
    assert result.get_preprocess_history()[-1] == (
        f"{name} normalization applied independently per epoch and channel"
    )
