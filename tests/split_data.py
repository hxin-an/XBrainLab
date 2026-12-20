"""Two-channel 12-trial split data and a fixed 6/3/3 selection."""

import numpy as np

from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.dataset.epochs import Epochs, EpochWindowProvenance
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import TrainingType


def split_epochs(
    *,
    stride: int,
    samples: int = 512,
    class_names: tuple[str, str] = ("Left", "Right"),
    pairs: int = 6,
    recording_id: str | None = None,
) -> Epochs:
    labels = np.asarray([0, 1] * pairs, dtype=int)
    epoch = Epochs([])
    epoch.data = np.zeros((len(labels), 2, samples), dtype=np.float32)
    epoch.event_id = {name: index for index, name in enumerate(class_names)}
    epoch.label_map = dict(enumerate(class_names))
    epoch.label = labels
    epoch.subject = np.zeros(len(labels), dtype=int)
    epoch.session = np.zeros(len(labels), dtype=int)
    epoch.idx = np.arange(len(labels), dtype=int)
    epoch.trial_group = np.arange(len(labels), dtype=int)
    epoch.subject_map = {0: "S01"}
    epoch.session_map = {0: "001"}
    epoch.ch_names = ["C3", "C4"]
    epoch.sfreq = 128.0
    epoch.epoch_window_provenance = tuple(
        EpochWindowProvenance(
            source_recording_id=recording_id or f"content-sha256:{index:064x}",
            event_sample=index * stride,
            window_start_sample=index * stride,
            window_end_sample_exclusive=index * stride + samples,
            source_sfreq=128.0,
            epoch_sfreq=128.0,
            tmin_seconds=0.0,
            tmax_seconds=(samples - 1) / epoch.sfreq,
            source_coordinates_verified=True,
        )
        for index in range(len(labels))
    )
    return epoch


def materialized_dataset(epoch: Epochs) -> Dataset:
    dataset = Dataset(
        epoch,
        DataSplittingConfig(
            train_type=TrainingType.IND,
            is_cross_validation=False,
            val_splitter_list=[],
            test_splitter_list=[],
        ),
    )
    dataset.name = "S01"
    dataset.train_mask[:6] = True
    dataset.val_mask[6:9] = True
    dataset.test_mask[9:] = True
    return dataset


def configured_trial_split(study, *, training_mode: str):
    """Use a real recording and saved split without allocating training datasets."""
    import mne

    from XBrainLab.backend.application import (
        ConfigureTrainingCommand,
        SaveDatasetSplitCommand,
        get_application_service,
    )
    from XBrainLab.backend.dataset.recording import Raw

    service = get_application_service(study)
    info = mne.create_info(["C3", "C4"], 128, ch_types="eeg")
    recording = Raw(
        "/test-data/assistant-split.fif",
        mne.io.RawArray(np.zeros((2, 12 * 512)), info, verbose=False),
    )
    recording.set_subject_name("S01")
    recording.set_session_name("001")
    study.data_manager.loaded_data_list = [recording]
    study.data_manager.preprocessed_data_list = [recording]
    study.data_manager.epoch_data = split_epochs(stride=512)
    saved = service.execute(
        SaveDatasetSplitCommand(split_strategy="trial", training_mode=training_mode)
    )
    assert saved.ok, saved.message
    assert saved.state.dataset.split_spec_saved is True
    assert saved.state.active_dataset.has_saved_split is True
    assert saved.state.dataset.available is False
    assert saved.state.dataset.split_materialized is False
    assert study.datasets == []
    configured = service.execute(
        ConfigureTrainingCommand(
            model_name="EEGNet",
            epoch=1,
            batch_size=2,
            learning_rate=0.001,
            device="cpu",
        )
    )
    assert configured.ok, configured.message
    return service
