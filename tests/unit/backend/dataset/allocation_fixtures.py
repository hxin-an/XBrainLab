"""Real array-backed Epochs for allocation tests independent of file loading."""

import numpy as np

from XBrainLab.backend.dataset.epochs import Epochs


def allocation_epochs(labels, trial_groups=None, sessions=None, *, subjects=None):
    count = len(labels)
    epochs = Epochs([])
    epochs.data = np.zeros((count, 1, 8), dtype=np.float32)
    epochs.label = np.asarray(labels)
    epochs.idx = np.arange(count)
    epochs.subject = (
        np.zeros(count, dtype=int) if subjects is None else np.asarray(subjects)
    )
    epochs.session = (
        np.zeros(count, dtype=int) if sessions is None else np.asarray(sessions)
    )
    epochs.trial_group = (
        np.arange(count) if trial_groups is None else np.asarray(trial_groups)
    )
    epochs.subject_map = {int(i): f"S{i + 1:02d}" for i in np.unique(epochs.subject)}
    epochs.session_map = {int(i): f"ses-{i}" for i in np.unique(epochs.session)}
    epochs.label_map = {int(i): f"class-{i}" for i in np.unique(epochs.label)}
    return epochs
