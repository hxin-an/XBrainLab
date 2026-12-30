import numpy as np
import pytest

from tests.unit.backend.training.plan_fixtures import prediction_record


@pytest.mark.parametrize(
    ("labels", "predicted", "expected"),
    [
        pytest.param(
            [0, 0, 0, 0, 1, 1, 2],
            [0, 0, 1, 2, 1, 2, 1],
            {
                0: (1.0, 1 / 2, 2 / 3, 4),
                1: (1 / 3, 1 / 2, 2 / 5, 2),
                2: (0.0, 0.0, 0.0, 1),
                "macro_avg": (4 / 9, 1 / 3, 16 / 45, 7),
            },
            id="asymmetric-errors-distinguish-macro-from-weighted",
        ),
        pytest.param(
            [0, 1, 2, 0, 1, 2],
            [0, 1, 2, 0, 1, 2],
            {
                0: (1.0, 1.0, 1.0, 2),
                1: (1.0, 1.0, 1.0, 2),
                2: (1.0, 1.0, 1.0, 2),
                "macro_avg": (1.0, 1.0, 1.0, 6),
            },
            id="perfect",
        ),
        pytest.param(
            [0, 0],
            [0, 0],
            {
                0: (1.0, 1.0, 1.0, 2),
                1: (0.0, 0.0, 0.0, 0),
                2: (0.0, 0.0, 0.0, 0),
                "macro_avg": (1 / 3, 1 / 3, 1 / 3, 2),
            },
            id="missing-classes-count-in-macro",
        ),
    ],
)
def test_fixed_class_metrics(labels, predicted, expected):
    record = prediction_record(np.array(labels), np.eye(3)[predicted])
    metrics = record.get_per_class_metrics()
    assert metrics.keys() == expected.keys()
    for key, (precision, recall, f1, support) in expected.items():
        assert metrics[key] == pytest.approx(
            {
                "precision": precision,
                "recall": recall,
                "f1-score": f1,
                "support": support,
            }
        )


def test_empty_labels_preserve_sklearn_input_precondition():
    record = prediction_record(np.array([], dtype=int), np.empty((0, 3)))
    with pytest.raises(ValueError, match="Found empty input array"):
        record.get_per_class_metrics()
