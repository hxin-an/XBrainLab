import os

import numpy as np
import pytest

from XBrainLab.backend.evaluation.metrics import calculate_confusion
from XBrainLab.backend.training.record.eval import (
    EvalRecord,
    SaliencyArtifactContext,
    SaliencyProducerIdentity,
)


def _saliency_context() -> SaliencyArtifactContext:
    producer_identity = SaliencyProducerIdentity.from_components(
        dataset={"name": "test"},
        split={"name": "test"},
        run={"name": "test"},
        model={"name": "test"},
    )
    return SaliencyArtifactContext(
        class_map=(("123", "test"),),
        channel_names=("Cz",),
        sampling_frequency_hz=1.0,
        epoch_start_seconds=0.0,
        epoch_end_seconds=0.0,
        epoch_sample_count=1,
        montage_fingerprint=None,
        epoch_data_fingerprint=producer_identity.dataset_fingerprint,
        producer_identity=producer_identity,
    )


@pytest.mark.parametrize(
    "output, label, expected",
    [
        (
            np.array([[0.1, 0.2, 0.7], [0.3, 0.4, 0.3], [0.5, 0.2, 0.3]]),
            np.array([2, 1, 0]),
            np.array([[1, 0, 0], [0, 1, 0], [0, 0, 1]]),
        ),
        (
            np.array([[0.1, 0.2, 0.7], [0.3, 0.4, 0.3], [0.5, 0.2, 0.3]]),
            np.array([0, 1, 2]),
            np.array([[0, 0, 1], [0, 1, 0], [1, 0, 0]]),
        ),
        (
            np.array(
                [[0.1, 0.2, 0.7], [0.1, 0.2, 0.7], [0.3, 0.4, 0.3], [0.5, 0.2, 0.3]]
            ),
            np.array([2, 2, 1, 0]),
            np.array([[1, 0, 0], [0, 1, 0], [0, 0, 2]]),
        ),
        (
            np.array(
                [[0.9, 0.2, 0.7], [0.1, 0.2, 0.7], [0.3, 0.4, 0.3], [0.5, 0.2, 0.3]]
            ),
            np.array([2, 2, 1, 0]),
            np.array([[1, 0, 0], [0, 1, 0], [1, 0, 1]]),
        ),
    ],
)
def test_calculate_confusion(output, label, expected):
    confusion = calculate_confusion(output, label)
    assert confusion.shape == (3, 3)
    assert (confusion == expected).all()


@pytest.mark.parametrize(
    "label, output, expected",
    [
        (
            np.array([0, 1, 2]),
            np.array([[0.1, 0.2, 0.7], [0.3, 0.4, 0.3], [0.5, 0.2, 0.3]]),
            1 / 3,
        ),
        (
            np.array([0, 1, 2]),
            np.array([[0.9, 0.2, 0.7], [0.3, 0.4, 0.3], [0.5, 0.2, 0.3]]),
            2 / 3,
        ),
        (
            np.array([0, 1, 0]),
            np.array([[0.9, 0.2, 0.7], [0.3, 0.4, 0.3], [0.5, 0.2, 0.3]]),
            3 / 3,
        ),
    ],
)
def test_acc(label, output, expected):
    gradient = {}
    eval_record = EvalRecord(label, output, gradient, {}, {}, {}, {})
    assert np.isclose(eval_record.get_acc(), expected)


def test_export(tmp_path):
    gradient = {0: np.array([1.0], dtype=np.float32)}
    label = np.array([1, 2])
    output = np.array([1])
    eval_record = EvalRecord(
        label,
        output,
        gradient,
        {},
        {},
        {},
        {},
        evaluation_split="test",
        saliency_context=_saliency_context(),
    )

    eval_record.export(str(tmp_path))

    assert os.path.exists(tmp_path / "eval")
    assert os.path.exists(tmp_path / "eval.npz")
    loaded = EvalRecord.load(str(tmp_path))
    assert loaded is not None
    np.testing.assert_array_equal(loaded.label, label)
    np.testing.assert_array_equal(loaded.output, output)
    np.testing.assert_array_equal(loaded.gradient[0], gradient[0])
    assert loaded.evaluation_split == "test"
    assert loaded.saliency_context == _saliency_context()
    assert loaded.saliency_integrity_manifest is not None
    assert loaded.saliency_integrity_manifest["manifest_sha256"]


def test_export_supports_a_named_prediction_split_artifact(tmp_path) -> None:
    record = EvalRecord(
        np.array([0, 1]),
        np.array([[0.8, 0.2], [0.1, 0.9]]),
        {},
        {},
        {},
        {},
        {},
        evaluation_split="validation",
    )

    record.export(str(tmp_path), artifact_basename="eval-validation")
    loaded = EvalRecord.load(
        str(tmp_path),
        artifact_basename="eval-validation",
    )

    assert loaded is not None
    assert loaded.evaluation_split == "validation"
    assert (tmp_path / "eval-validation").exists()
    assert (tmp_path / "eval-validation.npz").exists()


def test_load_returns_none_when_evaluation_artifact_is_missing(tmp_path):
    assert EvalRecord.load(str(tmp_path / "missing")) is None
