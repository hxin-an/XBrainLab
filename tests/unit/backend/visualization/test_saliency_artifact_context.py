from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import numpy as np
import pytest

from tests.unit.backend.training.plan_fixtures import two_class_saliency_record
from XBrainLab.backend.application.saliency_render import (
    SaliencyPlanIdentity,
    SaliencyRenderData,
    SaliencyRenderPublisher,
    SaliencyRenderRequest,
    SaliencyRunIdentity,
)
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.saliency.provenance import (
    SaliencyArtifactContext,
    SaliencyContextError,
    SaliencyProducerIdentity,
)
from XBrainLab.backend.training.record.eval import EvalRecord
from XBrainLab.backend.training.state import TrainingReadBoundary
from XBrainLab.backend.visualization.base import Visualizer


def _epochs() -> Epochs:
    epoch = Epochs([])
    epoch.label_map = {0: "left", 1: "right"}
    epoch.event_id = {"left": 0, "right": 1}
    epoch.label = np.array([0, 1, 0, 1])
    epoch.subject = np.zeros(4, dtype=int)
    epoch.subject_map = {0: "S01"}
    epoch.ch_names = ["C3", "C4"]
    epoch.sfreq = 100.0
    epoch.tmin = -0.2
    epoch.data = np.zeros((4, 2, 51), dtype=np.float32)
    epoch.channel_position = [(-0.04, 0.0, 0.08), (0.04, 0.0, 0.08)]
    return epoch


def _record(epoch_data: Epochs) -> EvalRecord:
    return two_class_saliency_record(
        split="test",
        context=SaliencyArtifactContext.from_epoch_data(
            epoch_data,
            class_count=2,
            producer_identity=SaliencyProducerIdentity.from_components(
                dataset={"name": "visualizer"},
                split={"name": "visualizer"},
                run={"name": "visualizer"},
                model={"name": "visualizer"},
            ),
        ),
    )


def _publish(
    record: EvalRecord, epoch_data: Epochs, *, view="channel_time"
) -> SaliencyRenderData:
    """Use the real validation/copy boundary with only the runtime shell substituted."""
    identity = SaliencyProducerIdentity.from_components(
        dataset={"name": "visualizer"},
        split={"name": "visualizer"},
        run={"name": "visualizer"},
        model={"name": "visualizer"},
    )
    run = SimpleNamespace(get_saliency_eval_record=lambda: record)
    holder = SimpleNamespace(
        get_plans=lambda: (run,),
        get_dataset=lambda: SimpleNamespace(
            get_epoch_data=lambda: epoch_data,
            test_mask=np.array([False, False, True, True]),
        ),
        build_saliency_producer_identity=lambda *_args, **_kwargs: identity,
    )
    boundary = TrainingReadBoundary.no_trainer()
    publication = SimpleNamespace(generation=1, usable=True, training_boundary=boundary)
    publisher = SaliencyRenderPublisher(
        training_runtime=cast(
            Any,
            SimpleNamespace(
                has_trainer=lambda: True,
                training_plan_holders=lambda: (holder,),
            ),
        ),
        get_publication=lambda: cast(Any, publication),
        capture_training_boundary=lambda: boundary,
    )
    return publisher.publish(
        SaliencyRenderRequest(
            publication_generation=1,
            run=SaliencyRunIdentity(SaliencyPlanIdentity(0), 0),
            method="Gradient",
            view=view,
        )
    ).data


@pytest.mark.parametrize(
    ("change", "expected_detail"),
    [
        ({"label_map": {0: "right", 1: "left"}}, "class map"),
        ({"ch_names": ["C4", "C3"]}, "channel order"),
        ({"sfreq": 200.0}, "sampling frequency"),
        ({"tmin": -0.1}, "epoch window"),
        ({"channel_position": [(-0.05, 0.0, 0.08), (0.05, 0.0, 0.08)]}, "montage"),
    ],
    ids=[
        "<lambda>-class map",
        "<lambda>-channel order",
        "<lambda>-sampling frequency",
        "<lambda>-epoch window",
        "<lambda>-montage",
    ],
)
def test_visualizer_rejects_context_drift_instead_of_rebinding_indices(
    change, expected_detail: str
) -> None:
    epoch_data = _epochs()
    record = _record(epoch_data)
    vars(epoch_data).update(change)
    with pytest.raises(SaliencyContextError, match=expected_detail):
        Visualizer(_publish(record, epoch_data)).iter_saliency_by_label("Gradient")


def test_rebind_rejects_mutated_eeg_even_with_original_sealed_fingerprint() -> None:
    epoch_data = _epochs()
    record = _record(epoch_data)
    original_context = record.saliency_context
    assert original_context is not None
    epoch_data.data.flat[0] += 1
    with pytest.raises(SaliencyContextError, match="dataset content"):
        record.bind_saliency_context(
            epoch_data,
            producer_identity=original_context.producer_identity,
            _sealed_epoch_data_fingerprint=original_context.epoch_data_fingerprint,
        )


def test_visualizer_rejects_safe_artifact_without_identity_context(tmp_path) -> None:
    epoch_data = _epochs()
    _record(epoch_data).export(str(tmp_path))
    manifest_path = tmp_path / "eval"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["payload"]["saliency_context"] = None
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    loaded = EvalRecord.load(str(tmp_path))
    assert loaded is not None
    assert loaded.saliency_context_status == "legacy_missing"

    with pytest.raises(SaliencyContextError, match=r"legacy.*identity context"):
        Visualizer(_publish(loaded, epoch_data)).iter_saliency_by_label("Gradient")


def test_visualizer_uses_persisted_class_identity_after_round_trip(tmp_path) -> None:
    epoch_data = _epochs()
    record = _record(epoch_data)
    record.export(str(tmp_path))
    loaded = EvalRecord.load(str(tmp_path))
    assert loaded is not None

    labels = Visualizer(_publish(loaded, epoch_data)).iter_saliency_by_label("Gradient")

    assert [(key, name) for key, name, _values in labels] == [
        (0, "left"),
        (1, "right"),
    ]


def test_visualizer_validates_without_rebinding_artifact_identity() -> None:
    epoch_data = _epochs()
    record = _record(epoch_data)

    with patch.object(
        record,
        "bind_saliency_context",
        side_effect=AssertionError("renderer must not bind artifact identity"),
    ):
        labels = Visualizer(_publish(record, epoch_data)).iter_saliency_by_label(
            "Gradient"
        )

    assert [(key, name) for key, name, _values in labels] == [
        (0, "left"),
        (1, "right"),
    ]


def test_3d_publication_rejects_channel_drift_before_rendering() -> None:
    epoch_data = _epochs()
    record = _record(epoch_data)
    epoch_data.ch_names = ["C4", "C3"]
    with pytest.raises(SaliencyContextError, match="channel order"):
        _publish(record, epoch_data, view="three_dimensional")
