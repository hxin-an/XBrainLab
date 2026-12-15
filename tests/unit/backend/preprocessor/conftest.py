"""Continuous EEG signals shared by preprocessing behavior tests."""

import mne
import numpy as np
import pytest

from XBrainLab.backend.dataset.recording import Raw


@pytest.fixture
def recording():
    def create(events=((1000, 0, 1), (5000, 0, 2)), *, sfreq=1000.0, samples=10000):
        data = np.sin(2 * np.pi * 10 * np.arange(samples) / sfreq)[None, :]
        raw = Raw(
            "signal.fif", mne.io.RawArray(data, mne.create_info(["Cz"], sfreq, "eeg"))
        )
        if events:
            event_table = np.asarray(events, dtype=int)
            raw.set_event(
                event_table, {f"Event{code}": int(code) for code in event_table[:, 2]}
            )
        return raw

    return create


@pytest.fixture
def raw():
    info = mne.create_info(["Fp1", "Fp2", "F3", "F4"], sfreq=500, ch_types="eeg")
    data = np.random.RandomState(0).randn(4, 5000)
    return Raw(
        "tests/test_data/sub-01_ses-01_task-rest_eeg.fif", mne.io.RawArray(data, info)
    )
