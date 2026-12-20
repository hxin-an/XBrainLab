from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import mne
import numpy as np
import pytest

from tests.unit.backend.application.analysis_data import render_publication
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.preprocess_render import (
    PreprocessRenderPublisher,
    PreprocessRenderRequest,
    PreprocessSignalState,
)
from XBrainLab.backend.dataset.recording import Raw


def _publisher(current=None, original=None):
    return PreprocessRenderPublisher(
        dataset=SimpleNamespace(
            get_preprocessed_data_list=lambda: [] if current is None else [current],
            get_loaded_data_list=lambda: [] if original is None else [original],
        ),
        get_publication=render_publication,
    )


def _signal(samples, rate, *, first_samp=0):
    channels = ["Cz"] if len(samples) == 1 else ["C3", "C4"]
    return mne.io.RawArray(
        samples, mne.create_info(channels, rate, "eeg"), first_samp=first_samp
    )


def test_raw_publication_is_bounded_detached_and_generation_bound() -> None:
    current_values = np.arange(2000, dtype=np.float64).reshape(2, 1000)
    original_values = np.arange(1000, dtype=np.float64).reshape(2, 500)
    current_signal = _signal(current_values, 100)
    current_signal.set_annotations(
        mne.Annotations([0.5, 1.5, 8.0], [0, 0.4, 0], ["before", "cue", "after"])
    )
    original_signal = _signal(original_values, 50)
    recording = Raw("current.fif", current_signal)
    recording.add_preprocess("Band-pass")
    publisher = _publisher(recording, Raw("original.fif", original_signal))
    request = PreprocessRenderRequest(
        publication_generation=3,
        channel_index=1,
        start_seconds=1.0,
        duration_seconds=2.0,
    )

    with (
        patch.object(
            current_signal, "get_data", wraps=current_signal.get_data
        ) as current_read,
        patch.object(
            original_signal, "get_data", wraps=original_signal.get_data
        ) as original_read,
    ):
        publication = publisher.publish(request)

    assert publication.request == request
    assert publication.generation == 3
    assert publication.data.state is PreprocessSignalState.RAW
    assert publication.data.channels == ("C3", "C4")
    assert publication.data.selected_channel_index == 1
    assert publication.data.selected_channel_name == "C4"
    assert publication.data.sampling_frequency == 100.0
    assert publication.data.cursor_max_seconds == pytest.approx(9.99)
    assert publication.data.history == ("Band-pass",)
    current_read.assert_called_once_with(start=100, stop=300, picks=[1])
    original_read.assert_called_once_with(start=50, stop=150, picks=[1])

    current = publication.data.current
    original = publication.data.original
    assert current is not None
    assert original is not None
    assert current.sampling_frequency == 100.0
    assert original.sampling_frequency == 50.0
    assert current.time_seconds[[0, -1]].tolist() == pytest.approx([1.0, 2.99])
    assert original.time_seconds[[0, -1]].tolist() == pytest.approx([1.0, 2.98])
    assert current.values_volts.flags.writeable is False
    assert original.values_volts.flags.writeable is False
    assert not np.shares_memory(current.values_volts, current_values)
    assert not np.shares_memory(original.values_volts, original_values)
    assert [
        (event.onset_seconds, event.label) for event in publication.data.events
    ] == [(1.5, "cue")]

    current_values[1, 100] = -999.0
    recording.add_preprocess("Mutated")
    assert current.values_volts[0] != -999.0
    assert publication.data.history == ("Band-pass",)
    with pytest.raises(ValueError):
        current.values_volts[0] = 0.0
    with pytest.raises(ValueError):
        current.values_volts.setflags(write=True)


@pytest.mark.parametrize("start", [0.0, 2.0])
def test_original_trace_uses_channel_name_and_never_repeats_its_last_sample(start):
    current = Raw("current.fif", _signal(np.zeros((2, 500)), 100))
    values = np.arange(200, dtype=float).reshape(2, 100)
    original = _signal(values, 50)
    original.reorder_channels(["C4", "C3"])
    data = (
        _publisher(current, Raw("original.fif", original))
        .publish(PreprocessRenderRequest(3, start_seconds=start, duration_seconds=1.0))
        .data
    )
    assert data.current is not None
    assert data.selected_channel_name == "C3"
    if start == 0:
        assert data.original is not None
        np.testing.assert_array_equal(data.original.values_volts, np.arange(50))
    else:
        assert data.original is None


def test_no_data_publication_has_no_signal_payload() -> None:
    publisher = _publisher()
    publication = publisher.publish(PreprocessRenderRequest(publication_generation=3))

    assert publication.data.state is PreprocessSignalState.NO_DATA
    assert publication.data.channels == ()
    assert publication.data.current is None
    assert publication.data.original is None
    assert publication.data.events == ()


@pytest.mark.parametrize("first_samp", [0, 500])
def test_real_recording_event_markers_share_signal_relative_timeline(first_samp):
    signal = _signal(np.zeros((1, 1000)), 100, first_samp=first_samp)
    signal.set_annotations(mne.Annotations([1.5], [0.4], ["cue"]))
    original_onsets = signal.annotations.onset.copy()
    publisher = _publisher(Raw("offset.fif", signal))
    data = publisher.publish(
        PreprocessRenderRequest(
            publication_generation=3, start_seconds=1.0, duration_seconds=2.0
        )
    ).data
    assert data.current is not None
    assert data.current.time_seconds[0] == pytest.approx(1.0)
    assert len(data.events) == 1
    assert data.events[0].onset_seconds == pytest.approx(1.5)
    assert data.events[0].duration_seconds == pytest.approx(0.4)
    assert data.events[0].label == "cue"
    np.testing.assert_array_equal(signal.annotations.onset, original_onsets)


def test_epoched_data_publishes_locked_state_without_reading_samples() -> None:
    epochs = mne.EpochsArray(
        np.ones((1, 2, 100)), mne.create_info(["C3", "C4"], 100, "eeg")
    )
    data = Raw("epochs.fif", epochs)
    data.add_preprocess("Epoching")
    with patch.object(epochs, "get_data", wraps=epochs.get_data) as read:
        publication = _publisher(data, data).publish(PreprocessRenderRequest(3))
    read.assert_not_called()
    assert publication.data.state is PreprocessSignalState.LOCKED
    assert publication.data.channels == ("C3", "C4")
    assert publication.data.history == ("Epoching",)
    assert publication.data.current is None


def test_outdated_channel_index_falls_back_to_first_channel() -> None:
    signal = _signal(np.ones((2, 100)), 100)
    publisher = _publisher(Raw("recording.fif", signal))
    with patch.object(signal, "get_data", wraps=signal.get_data) as read:
        publication = publisher.publish(PreprocessRenderRequest(3, channel_index=99))
    read.assert_called_once_with(start=0, stop=100, picks=[0])
    assert publication.data.selected_channel_index == 0
    assert publication.data.selected_channel_name == "C3"


@pytest.mark.parametrize(
    "stale_before", [True, False], ids=["before-read", "during-read"]
)
def test_stale_generation_never_publishes_samples(stale_before):
    signal = _signal(np.ones((1, 10)), 10)
    initial = 4 if stale_before else 3
    publications = iter([render_publication(initial), render_publication(4)])
    data = Raw("recording.fif", signal)
    reads = []

    def current():
        reads.append(data)
        return [data]

    publisher = PreprocessRenderPublisher(
        dataset=SimpleNamespace(
            get_preprocessed_data_list=current, get_loaded_data_list=list
        ),
        get_publication=lambda: next(publications),
    )
    with (
        patch.object(signal, "get_data", wraps=signal.get_data) as read,
        pytest.raises(PreconditionError) as exc_info,
    ):
        publisher.publish(PreprocessRenderRequest(3))
    if stale_before:
        assert not reads
        read.assert_not_called()
    else:
        assert reads == [data]
        read.assert_called_once_with(start=0, stop=10, picks=[0])
    assert exc_info.value.diagnostics["preprocess_render_stale"] is True
    assert exc_info.value.diagnostics["publication_generation_before"] == initial
    assert exc_info.value.diagnostics["publication_generation_after"] == 4


@pytest.mark.parametrize(
    ("start", "duration", "samples"),
    [
        (0.0, 30.0, (0, 999)),
        (9.9, 5.0, (990, 999)),
        (100.0, 5.0, (999, 999)),
        (0.0, 0.001, (0, 0)),
    ],
)
def test_real_preview_window_clips_to_recording_without_padding(
    start, duration, samples
):
    values = np.arange(1000, dtype=float)[None, :]
    wrapped = Raw("bounds.fif", _signal(values, 100))
    publisher = _publisher(wrapped)
    data = publisher.publish(
        PreprocessRenderRequest(
            publication_generation=3, start_seconds=start, duration_seconds=duration
        )
    ).data
    assert data.current is not None
    first, last = samples
    np.testing.assert_array_equal(
        data.current.values_volts, values[0, first : last + 1]
    )
    np.testing.assert_array_equal(
        data.current.time_seconds, np.arange(first, last + 1) / 100
    )
    assert data.cursor_max_seconds == 9.99


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("publication_generation", True, ValueError),
        ("publication_generation", 0, ValueError),
        ("channel_index", -1, ValueError),
        ("channel_index", 0.5, ValueError),
        ("start_seconds", -0.1, ValueError),
        ("start_seconds", float("nan"), ValueError),
        ("duration_seconds", float("inf"), ValueError),
        ("duration_seconds", 0.0, ValueError),
        ("duration_seconds", 30.01, ValueError),
        ("duration_seconds", True, TypeError),
        ("start_seconds", "0", TypeError),
    ],
)
def test_preview_request_rejects_unbounded_or_invalid_coordinates(field, value, error):
    kwargs = {"publication_generation": 3, field: value}
    with pytest.raises(error, match=field):
        PreprocessRenderRequest(**kwargs)


@pytest.mark.parametrize(("rate", "n_times"), [(100, 30), (250, 1002)])
def test_preview_final_cursor_uses_final_sample_despite_float_roundoff(rate, n_times):
    values = np.arange(n_times, dtype=float)[None, :]
    wrapped = Raw(
        "final-sample.fif",
        _signal(values, rate),
    )
    publisher = _publisher(wrapped)
    data = publisher.publish(
        PreprocessRenderRequest(publication_generation=3, start_seconds=100.0)
    ).data
    assert data.current is not None
    np.testing.assert_array_equal(data.current.values_volts, [n_times - 1])
    np.testing.assert_array_equal(data.current.time_seconds, [data.cursor_max_seconds])
