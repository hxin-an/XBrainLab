"""Unit tests for DataManager — data lifecycle management."""

import mne
import numpy as np
import pytest

from XBrainLab.backend.data_manager import DataManager
from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import TrainingType


@pytest.fixture
def dm():
    return DataManager()


@pytest.fixture
def raw_data():
    """A single-element list of Raw wrapping a RawArray."""
    info = mne.create_info(["Cz"], sfreq=256, ch_types="eeg")
    mne_raw = mne.io.RawArray(np.random.randn(1, 256), info)
    return [Raw("test.gdf", mne_raw)]


@pytest.fixture
def epoch_data():
    """A single-element list of Raw wrapping an EpochsArray."""
    info = mne.create_info(["Cz"], sfreq=256, ch_types="eeg")
    data = np.random.randn(3, 1, 256)
    mne_epochs = mne.EpochsArray(data, info)
    return [Raw("test.gdf", mne_epochs)]


def test_load_and_clear_preserve_guarded_recordings(dm, raw_data):
    assert not dm.has_raw_data()
    assert not dm.has_datasets()
    assert dm.preprocessed_data_list == []
    assert dm.epoch_data is dm.dataset_generator is dm.backup_loaded_data_list is None
    assert not dm.dataset_locked
    with pytest.raises(TypeError):
        dm.set_loaded_data_list(["not_a_raw"])
    dm.set_loaded_data_list(raw_data)
    dm.lock_dataset()
    assert dm.has_raw_data() and dm.dataset_locked
    assert dm.epoch_data is None
    assert dm.preprocessed_data_list[0] is raw_data[0]
    with pytest.raises(ValueError):
        dm.set_loaded_data_list(raw_data)
    with pytest.raises(ValueError):
        dm.clean_raw_data(force_update=False)
    assert dm.loaded_data_list == raw_data
    dm.clean_raw_data()
    assert not dm.has_raw_data() and not dm.dataset_locked
    assert dm.preprocessed_data_list == []


def test_reset_replaces_processing_and_invalidates_real_splits(dm, epoch_data):
    dm.set_loaded_data_list(epoch_data)
    assert dm.epoch_data is not None
    processed = epoch_data[0].copy()
    dm.set_preprocessed_data_list([processed])
    config = DataSplittingConfig(TrainingType.IND, False, [], [])
    fold = Dataset(dm.epoch_data, config)
    dm.set_datasets([fold])
    assert dm.has_datasets()
    with pytest.raises(ValueError):
        dm.clean_datasets(force_update=False)
    with pytest.raises(ValueError):
        dm.reset_preprocess()
    assert dm.datasets == [fold]
    assert dm.preprocessed_data_list == [processed]
    dm.reset_preprocess(force_update=True)
    assert dm.preprocessed_data_list == epoch_data
    assert dm.epoch_data is not None
    assert not dm.has_datasets()
    dm.set_datasets([])
    assert dm.datasets == []


@pytest.mark.parametrize("replace_loaded", [False, True])
def test_incompatible_epochs_preserve_the_complete_previous_dataset(
    dm, epoch_data, replace_loaded
):
    dm.set_loaded_data_list(epoch_data)
    dm.lock_dataset()
    dm.backup_loaded_data_list = list(epoch_data)
    previous = vars(dm).copy()
    incompatible = epoch_data[0].copy()
    incompatible.get_mne().rename_channels({"Cz": "Fz"})
    replace = (
        dm.set_loaded_data_list if replace_loaded else dm.set_preprocessed_data_list
    )
    with pytest.raises(ValueError, match="channel"):
        replace([epoch_data[0], incompatible], force_update=True)
    assert all(getattr(dm, key) is value for key, value in previous.items())


def test_replacement_clears_channel_selection_backup(dm, raw_data):
    dm.backup_loaded_data_list = [raw_data[0].copy()]
    dm.set_loaded_data_list(raw_data, force_update=True)
    assert dm.backup_loaded_data_list is None
    dm.reset_preprocess(force_update=True)
    assert dm.loaded_data_list == raw_data
