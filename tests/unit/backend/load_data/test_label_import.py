import mne
import numpy as np

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.load_data.event_loader import EventLoader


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

    annotations = raw.get_mne().annotations
    np.testing.assert_allclose(annotations.onset, [1.0, 2.0])
    np.testing.assert_allclose(annotations.duration, [0.5, 0.5])
    assert annotations.description.tolist() == ["Event A", "Event B"]
    assert events is not None
    assert events[:, 0].tolist() == [100, 200]
    assert event_id == {"Event A": 1, "Event B": 2}


def test_smart_filter(raw):
    loader = EventLoader(raw)
    assert loader.smart_filter(3) == []
    events = np.array([[1, 0, 7], [2, 0, 7], [3, 0, 7], [4, 0, 2]])
    raw.set_event(events, {"A": 7, "B": 2})

    assert loader.smart_filter(3) == [7]
    assert loader.smart_filter(1) == [2]
    assert loader.smart_filter(2) == [7]  # First observed ID wins a tie.
    raw.set_event(events[:0], {"A": 7})
    assert loader.smart_filter(3) == []
