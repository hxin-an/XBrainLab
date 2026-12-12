from typing import Any, cast

import mne
import pytest

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.splitting.allocation import DatasetGenerator
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import TrainingType
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.trainer import Trainer


@pytest.fixture
def loaded_data_list():
    mne_data = mne.io.RawArray([[0]], mne.create_info(["test"], 100))
    return [Raw("test", mne_data)]


@pytest.fixture
def loaded_epoch_data_list():
    mne_data = mne.EpochsArray([[[0]]], mne.create_info(["test"], 100))
    return [Raw("test", mne_data)]


@pytest.mark.parametrize("force_update", [True, False])
def test_study_set_loaded_data_list(
    loaded_data_list, loaded_epoch_data_list, force_update
):
    study = Study()
    study.set_loaded_data_list(loaded_data_list, force_update)
    assert study.loaded_data_list == loaded_data_list
    assert study.epoch_data is None

    if not force_update:
        with pytest.raises(ValueError, match="clean_raw_data"):
            study.set_loaded_data_list(loaded_epoch_data_list)
        assert study.loaded_data_list == loaded_data_list
        assert study.epoch_data is None
        study.clean_raw_data()

    study.set_loaded_data_list(loaded_epoch_data_list, force_update)
    assert study.loaded_data_list == loaded_epoch_data_list
    assert study.preprocessed_data_list == loaded_epoch_data_list
    assert study.epoch_data is not None


@pytest.mark.parametrize("force_update", [True, False])
@pytest.mark.parametrize("initial_raw", [True, False])
def test_study_set_preprocessed_data_list(
    loaded_data_list, loaded_epoch_data_list, initial_raw, force_update
):
    original, processed = (
        (loaded_data_list, loaded_epoch_data_list)
        if initial_raw
        else (loaded_epoch_data_list, loaded_data_list)
    )
    study = Study()
    study.set_loaded_data_list(original, force_update)
    study.set_preprocessed_data_list(processed, force_update)
    assert study.loaded_data_list == original
    assert study.preprocessed_data_list == processed
    assert (study.epoch_data is not None) is initial_raw

    study.reset_preprocess()
    assert study.preprocessed_data_list == original
    assert (study.epoch_data is None) is initial_raw
    assert study.preprocessed_data_list[0].get_filepath() == "test"


def test_study_get_datasets_generator(loaded_epoch_data_list):
    config = DataSplittingConfig(
        TrainingType.FULL,
        is_cross_validation=False,
        val_splitter_list=[],
        test_splitter_list=[],
    )
    study = Study()
    study.set_loaded_data_list(loaded_epoch_data_list)
    assert isinstance(study.get_datasets_generator(config), DatasetGenerator)


def test_invalid_epoch_replacement_preserves_existing_trainer(loaded_epoch_data_list):
    study = Study()
    study.set_loaded_data_list(loaded_epoch_data_list)
    trainer = Trainer([])
    study.training_manager.trainer = trainer
    incompatible = loaded_epoch_data_list[0].copy()
    incompatible.get_mne().rename_channels({"test": "other"})
    with pytest.raises(ValueError, match="channel"):
        study.set_loaded_data_list(
            [*loaded_epoch_data_list, incompatible], force_update=True
        )
    assert study.trainer is trainer
    assert study.loaded_data_list is loaded_epoch_data_list


class FakeTrainer:
    def __init__(self):
        self.running = False
        self.interact = None
        self.interrupt = False

    def run(self, interact=False):
        self.running = True
        self.interact = interact

    def set_interrupt(self):
        self.interrupt = True

    def stop(self, wait_timeout=None):
        del wait_timeout
        self.set_interrupt()
        self.running = False
        return True

    def is_running(self):
        return self.running


@pytest.fixture
def trainer_study():
    study = Study()
    cast(Any, study).training_manager.trainer = FakeTrainer()
    return study


def test_study_training(trainer_study):
    assert not trainer_study.is_training()
    trainer_study.train(interact=True)
    assert trainer_study.is_training()
    assert trainer_study.trainer.interact is True
    trainer_study.stop_training()
    assert trainer_study.trainer.interrupt


def test_study_training_not_set():
    study = Study()
    assert not study.is_training()
    with pytest.raises(ValueError):
        study.train()
    assert not study.is_training()
    with pytest.raises(ValueError):
        study.stop_training()


def test_study_set_channels():
    class FakeEpochData:
        def __init__(self):
            self.channels = ["Cz"]

        def get_channel_names(self):
            return list(self.channels)

        def set_channels(self, channels, channel_types):
            self.channels = channels
            self.channel_types = channel_types

    study = Study()
    fake_epoch_data = FakeEpochData()
    cast(Any, study).data_manager.epoch_data = fake_epoch_data
    study.set_channels(["Cz"], [(0.0, 0.0, 1.0)])
    assert fake_epoch_data.channels == ["Cz"]
    assert fake_epoch_data.channel_types == [(0.0, 0.0, 1.0)]


def test_study_set_channels_not_set():
    study = Study()
    with pytest.raises(ValueError):
        study.set_channels([], [])


def test_study_blocks_channel_identity_change_after_dataset_generation():
    class FakeEpochData:
        def __init__(self):
            self.channels = ["C3", "C4"]

        def get_channel_names(self):
            return list(self.channels)

        def set_channels(self, channels, _positions):
            self.channels = list(channels)

    study = Study()
    fake_epoch_data = FakeEpochData()
    cast(Any, study).data_manager.epoch_data = fake_epoch_data
    cast(Any, study).data_manager.datasets = [object()]

    with pytest.raises(ValueError, match="before generating datasets"):
        study.set_channels(["C3"], [(0.0, 0.0, 1.0)])

    assert fake_epoch_data.channels == ["C3", "C4"]


def test_study_allows_position_update_for_same_channels_after_training():
    class FakeEpochData:
        def __init__(self):
            self.channels = ["C3", "C4"]
            self.positions = None

        def get_channel_names(self):
            return list(self.channels)

        def set_channels(self, channels, positions):
            self.channels = list(channels)
            self.positions = list(positions)

    study = Study()
    fake_epoch_data = FakeEpochData()
    cast(Any, study).data_manager.epoch_data = fake_epoch_data
    cast(Any, study).data_manager.datasets = [object()]
    positions = [(0.0, 0.0, 1.0), (0.1, 0.0, 0.9)]

    study.set_channels(["C3", "C4"], positions)

    assert fake_epoch_data.positions == positions
