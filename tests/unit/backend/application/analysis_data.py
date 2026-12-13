"""Small or broadcast EEG inputs for analysis and resource admission."""

import numpy as np

from tests.split_data import materialized_dataset
from XBrainLab.backend.dataset.epochs import Epochs


def analysis_dataset(shape=(8, 2, 16), *, test_count=None):
    epoch = Epochs([])
    epoch.data = np.broadcast_to(np.float32(0), shape)
    epoch.label = np.zeros(shape[0], dtype=np.int64)
    epoch.label_map = {0: "Left"}
    epoch.ch_names = [f"C{i}" for i in range(shape[1])]
    epoch.sfreq = 128
    dataset = materialized_dataset(epoch)
    dataset.train_mask.fill(False)
    dataset.val_mask.fill(False)
    dataset.test_mask.fill(False)
    dataset.test_mask[:test_count] = True
    return dataset
