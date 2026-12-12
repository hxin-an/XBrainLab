import mne
import numpy as np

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


def stub_internal_event_counts(monkeypatch, counts):
    """Supply a fresh MNE-style event summary for each source recording."""
    from XBrainLab.backend.load_data import internal_events

    def read_events(_path):
        return {
            "events": {
                code: {"count": count, "description": code}
                for code, count in counts.items()
            }
        }

    monkeypatch.setattr(internal_events, "_read_internal_events_for_file", read_events)
