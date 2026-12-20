import mne
import numpy as np
import pytest

import XBrainLab.backend.dataset.epochs as epochs_module
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.preprocessor.time_epoch import TimeEpoch

base_fs = 50
base_duration = 1


def _generate_mne(fs, ch_names, ch_types, length=base_duration):
    info = mne.create_info(ch_names=ch_names, sfreq=fs, ch_types=ch_types)
    data = np.random.RandomState(0).randn(len(ch_names), fs * length)
    return mne.io.RawArray(data, info)


def _set_event(raw):
    events = np.array([[1, 0, 1], [2, 0, 2], [3, 0, 3], [4, 0, 4]])
    event_id = {"a": 1, "b": 2, "c": 3, "d": 4}
    # add event
    raw.set_event(events, event_id)


def stub_internal_event_counts(monkeypatch, counts, *, descriptions=None):
    """Supply a fresh MNE-style event summary for each source recording."""
    from XBrainLab.backend.load_data import internal_events

    descriptions = descriptions or {}

    def read_events(_path):
        return {
            "events": {
                code: {"count": count, "description": descriptions.get(code, code)}
                for code, count in counts.items()
            }
        }

    monkeypatch.setattr(internal_events, "_read_internal_events_for_file", read_events)


def recording_epochs(
    filepath: str,
    event_samples: list[int],
    *,
    labels: list[int] | None = None,
    sample_count: int | None = None,
    epoch_duration: float = 1.0,
) -> Raw:
    sfreq = 100.0
    labels = labels or [index % 2 + 1 for index in range(len(event_samples))]
    info = mne.create_info(["Cz"], sfreq=sfreq, ch_types="eeg")
    raw = mne.io.RawArray(
        np.zeros(
            (1, sample_count if sample_count is not None else max(event_samples) + 300)
        ),
        info,
        verbose=False,
    )
    events = np.column_stack(
        (
            np.asarray(event_samples),
            np.zeros(len(event_samples), dtype=int),
            np.asarray(labels),
        ),
    )
    event_id = {f"class-{label}": label for label in sorted(set(labels))}
    mne_epochs = mne.Epochs(
        raw,
        events,
        event_id=event_id,
        tmin=0.0,
        tmax=epoch_duration - 1 / sfreq,
        baseline=None,
        preload=True,
        verbose=False,
    )
    wrapped = Raw(filepath, mne_epochs)
    epochs_module.mark_xbrainlab_raw_event_source_epochs(wrapped)
    return wrapped


epoch_duration = 3
n_class = 2
n_trial = 3
fs = 5
block_size = n_class * n_trial
subject_list = ["1", "2", "3"]
session_list = ["1", "2"]
event_id = {"c1": 0, "c2": 1}
ch_names = ["O1", "O2"]


def subject_session_recordings(event_names: dict[str, int]) -> list[Raw]:
    class_count = len(event_names)
    events = np.zeros((class_count * n_trial, 3), dtype=int)
    events[:, 0] = np.arange(events.shape[0])
    events[:, 2] = np.arange(class_count).repeat(n_trial)

    result = []
    for subject in subject_list:
        for session in session_list:
            base = int(subject) * 100000 + int(session) * 1000
            info = mne.create_info(ch_names=ch_names, sfreq=fs, ch_types="eeg")
            data = np.zeros((len(events), len(ch_names), epoch_duration * fs))
            data[:] = (base + events[:, 0])[:, None, None]
            epochs = mne.EpochsArray(
                data, info, events=events, tmin=0, event_id=event_names
            )
            raw = Raw(f"test/sub-{subject}_ses-{session}.fif", epochs)
            raw.set_subject_name(subject)
            raw.set_session_name(session)
            result.append(raw)
    return result


@pytest.fixture
def preprocessed_data_list():
    return subject_session_recordings(event_id)


@pytest.fixture
def epochs(preprocessed_data_list):
    return Epochs(preprocessed_data_list)


def reviewed_rest_epoch(
    *, sfreq: float = 100.0, samples: int = 500, tmin: float = 0.0
) -> Raw:
    source = Raw(
        "reviewed-source.fif",
        mne.io.RawArray(
            np.zeros((1, samples)),
            mne.create_info(["Cz"], sfreq=sfreq, ch_types="eeg"),
            verbose=False,
        ),
    )
    source.set_event(np.asarray([[100, 0, 1]]), {"rest": 1})
    return TimeEpoch([source]).data_preprocess(None, None, tmin, 0.99)[0]


def unverified_epochs_array(samples, event_id):
    """Six synthetic windows with event indices but no verified raw timeline."""
    info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
    events = np.column_stack((samples, np.zeros(6, dtype=int), [1, 2, 1, 2, 1, 2]))
    return mne.EpochsArray(
        np.zeros((6, 1, 100)), info, events=events, event_id=event_id, verbose=False
    )
