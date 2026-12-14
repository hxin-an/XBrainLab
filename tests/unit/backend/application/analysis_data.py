"""Small or broadcast EEG inputs for analysis and resource admission."""

from types import SimpleNamespace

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


def partial_saliency_record():
    return SimpleNamespace(
        saliency_context=SimpleNamespace(
            class_map=((769, "Left hand"), (770, "Right hand")),
            channel_names=("C3", "C4"),
            epoch_sample_count=2,
        ),
        saliency_context_status="verified",
        gradient={
            0: np.ones((1, 2, 2), dtype=np.float32),
            1: np.empty((0, 2, 2), dtype=np.float32),
        },
        gradient_input={
            0: np.full((1, 2, 2), 0.5, dtype=np.float32),
            1: np.full((1, 2, 2), 0.25, dtype=np.float32),
        },
        smoothgrad={},
        smoothgrad_sq={},
        vargrad={},
    )


def gradient_maps(*names: str, seed: int):
    from XBrainLab.backend.application.saliency_render import SaliencyRenderData

    rng = np.random.default_rng(seed)
    return SaliencyRenderData(
        method="Gradient",
        saliency_by_class={
            i: rng.standard_normal((4, 4, 64), dtype=np.float32)
            for i in range(len(names))
        },
        class_map=tuple(enumerate(names)),
        event_ids={name: i for i, name in enumerate(names)},
        channel_names=("C3", "C4", "Cz", "Pz"),
        channel_positions=(
            (-0.04, 0.0, 0.08),
            (0.04, 0.0, 0.08),
            (0.0, 0.03, 0.09),
            (0.0, -0.04, 0.07),
        ),
        sfreq=128.0,
        tmin=-0.2,
    )
