from unittest.mock import MagicMock

import mne
import numpy as np
import pytest

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.load_data.event_loader import EventLoader


@pytest.fixture
def mock_raw():
    raw = MagicMock(spec=Raw)
    raw.is_raw.return_value = True
    raw.get_mne.return_value = MagicMock()
    return raw


def test_timestamp_import():
    info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
    mne_raw = mne.io.RawArray(np.zeros((1, 300)), info, verbose=False)
    raw = Raw("timestamp.fif", mne_raw)
    loader = EventLoader(raw)
    # Simulate list of dicts from CSV
    loader.label_list = [
        {"onset": 1.0, "duration": 0.5, "label": "Event A"},
        {"onset": 2.0, "duration": 0.5, "label": "Event B"},
    ]

    events, event_id = loader.create_event({})
    loader.apply()

    assert loader.annotations is not None
    assert len(loader.annotations) == 2
    assert loader.annotations.onset[0] == 1.0
    assert loader.annotations.description[0] == "Event A"
    assert events is not None
    assert events[:, 0].tolist() == [100, 200]
    assert event_id == {"Event A": 1, "Event B": 2}


def test_smart_filter(mock_raw):
    loader = EventLoader(mock_raw)
    mock_raw.has_event.return_value = True
    events = np.array([[1, 0, 7], [2, 0, 7], [3, 0, 7], [4, 0, 2]])
    mock_raw.get_event_list.return_value = (events, {"A": 7, "B": 2})

    assert loader.smart_filter(3) == [7]
    assert loader.smart_filter(1) == [2]
    assert loader.smart_filter(2) == [7]  # First observed ID wins a tie.
    mock_raw.get_event_list.return_value = (events[:0], {})
    assert loader.smart_filter(3) == []
