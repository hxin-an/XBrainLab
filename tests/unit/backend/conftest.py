import pytest


# raw without event
@pytest.fixture
def mne_raw():
    from .recording_fixtures import _generate_mne, base_fs

    return _generate_mne(base_fs, ["Fp1", "Fp2", "F3", "F4"], "eeg")


@pytest.fixture
def raw(mne_raw):
    from XBrainLab.backend.dataset.recording import Raw

    path = "tests/test_data/sub-01_ses-01_task-rest_eeg.fif"
    return Raw(path, mne_raw)


@pytest.fixture
def mne_epoch():
    import mne
    import numpy as np

    from .recording_fixtures import _generate_mne, base_fs

    mne_raw = _generate_mne(base_fs, ["O1", "O2"], "eeg")

    events = np.array([[1, 0, 1], [2, 0, 2], [3, 0, 3], [4, 0, 4]])
    event_id = {"a": 1, "b": 2, "c": 3, "d": 4}
    epochs = mne.Epochs(
        mne_raw, events, event_id, tmin=0, tmax=0.1, baseline=None, preload=True
    )
    return epochs


@pytest.fixture
def epoch(mne_epoch):
    from XBrainLab.backend.dataset.recording import Raw

    path = "tests/test_data/sub-01_ses-01_task-rest_eeg.fif"
    return Raw(path, mne_epoch)
