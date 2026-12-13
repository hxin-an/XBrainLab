"""Two-channel 12-trial split data and a fixed 6/3/3 selection."""

import numpy as np

from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.dataset.epochs import Epochs, EpochWindowProvenance
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import TrainingType


def split_epochs(
    *, stride: int, samples: int = 512, class_names: tuple[str, str] = ("Left", "Right")
) -> Epochs:
    labels = np.asarray([0, 1] * 6, dtype=int)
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
            source_recording_id=f"content-sha256:{index:064x}",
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
