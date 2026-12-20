"""Small or broadcast EEG inputs for analysis and resource admission."""

from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import create_autospec

import numpy as np

from tests.split_data import materialized_dataset
from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.commands import SaliencyCommand
from XBrainLab.backend.application.saliency_render import SaliencyRenderPublisher
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    DatasetStateSnapshot,
)
from XBrainLab.backend.application.training_runtime import TrainingRuntimePort
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.training.manager import (
    PostTrainingSaliencyTarget,
    post_training_saliency_target,
)
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyScheduleDisposition,
    PostTrainingSaliencyScheduleReason,
    TrainingReadBoundary,
    TrainingRunIdentity,
)


def render_publication(
    generation: int = 3,
    *,
    boundary: TrainingReadBoundary | None = None,
    fingerprint: str | None = None,
    revision: int | None = None,
) -> ApplicationViewPublication:
    state = replace(
        ApplicationStateSnapshot.empty(),
        dataset=DatasetStateSnapshot(
            split_specification_fingerprint=fingerprint, split_epoch_revision=revision
        ),
    )
    return ApplicationViewPublication(
        generation,
        state,
        build_capability_policy(state),
        training_boundary=boundary or TrainingReadBoundary.no_trainer(),
    )


def saliency_publisher(holders, *, generation=4, montage_provider=None):
    publication = render_publication(generation)
    runtime = create_autospec(TrainingRuntimePort, instance=True, spec_set=True)
    runtime.has_trainer.return_value = True
    runtime.training_plan_holders.return_value = holders
    return SaliencyRenderPublisher(
        training_runtime=runtime,
        get_publication=lambda: publication,
        capture_training_boundary=lambda: publication.training_boundary,
        effective_montage_provider=montage_provider,
    )


def saved_saliency_holder(dataset, record, identity):
    """Bind one loaded evaluation to the independently expected producer."""
    run = SimpleNamespace(get_saliency_eval_record=lambda: record)

    def producer(selected, *, evaluation_split, sealed_epoch_data_fingerprint):
        assert selected is run
        assert evaluation_split == record.evaluation_split
        assert (
            sealed_epoch_data_fingerprint
            == record.saliency_context.epoch_data_fingerprint
        )
        return identity

    return SimpleNamespace(
        get_plans=lambda: (run,),
        get_dataset=lambda: dataset,
        build_saliency_producer_identity=producer,
    )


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


def expected_plan(*, include_unfinished=False):
    """Exact detached Plan A contract for both handler and public command."""
    runs = [
        {
            "identity": {"plan_index": 0, "run_index": 0},
            "name": "Repeat-0",
            "finished": True,
            "evaluation_split": "test",
            "evaluation_splits": ["test"],
        }
    ]
    if include_unfinished:
        runs.append(
            {
                "identity": {"plan_index": 0, "run_index": 1},
                "name": "Repeat-0",
                "finished": False,
                "evaluation_split": "unknown",
                "evaluation_splits": [],
            }
        )
    return {
        "identity": {"plan_index": 0},
        "name": "Plan A",
        "run_count": len(runs),
        "finished_run_count": 1,
        "evaluation_splits": ["test"],
        "runs": runs,
    }


def recommended_saliency_command():
    return SaliencyCommand(
        method="Gradient",
        params={"profile": "recommended", "methods": ["Gradient", "Gradient * Input"]},
    )


@contextmanager
def stale_schedule(trainer_id):
    target = PostTrainingSaliencyTarget(
        run=TrainingRunIdentity(trainer_id=trainer_id, run_id=1),
        finished_runs_after=1,
    )
    with post_training_saliency_target(target):
        yield target


def assert_stale_schedule(target, message, diagnostics):
    schedule = target.schedule_outcome
    assert schedule is not None
    assert schedule.disposition is PostTrainingSaliencyScheduleDisposition.STALE
    assert schedule.reason is PostTrainingSaliencyScheduleReason.TRAINER_UNAVAILABLE
    assert schedule.status.phase is PostTrainingSaliencyPhase.CANCELLED
    assert message == schedule.message == schedule.status.message
    assert diagnostics["post_training_saliency_schedule"] == schedule.to_dict()
