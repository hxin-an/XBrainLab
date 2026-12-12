"""Unit tests for training/evaluator — AUC computation and model testing."""

import numpy as np
import pytest
import torch

from XBrainLab.backend.training.evaluator import Evaluator
from XBrainLab.backend.training.record.key import RecordKey


class TestComputeAuc:
    @pytest.mark.parametrize(
        ("labels", "logits", "expected"),
        [
            ([], [], None),
            ([0, 0], [[0.9, 0.1], [0.8, 0.2]], None),
            ([0, 1], [[0.9, 0.1, 0.0], [0.2, 0.8, 0.0]], None),
            ([0, 1], [[0.9, 0.1], [0.2, 0.8]], 1.0),
        ],
        ids=("empty", "single-class", "missing-model-class", "perfect-binary"),
    )
    def test_saved_prediction_auc_preconditions(self, labels, logits, expected):
        result = Evaluator.compute_auc(np.asarray(labels), torch.tensor(logits))
        if expected is None:
            assert result is None
        else:
            assert result == pytest.approx(expected)

    @pytest.mark.parametrize(
        ("labels", "logits", "expected"),
        [
            (
                [0, 1, 2, 0, 1, 2],
                [[3.0, 0.1, 0.1], [0.1, 3.0, 0.1], [0.1, 0.1, 3.0]] * 2,
                1.0,
            ),
            (
                [0, 0, 1, 1],
                [[2.0, -1.0], [-1.0, 2.0], [-1.0, 2.0], [-0.5, 1.5]],
                0.625,
            ),
        ],
        ids=("perfect-multiclass", "imperfect-binary-with-tie"),
    )
    def test_saved_prediction_auc_rankings(self, labels, logits, expected):
        assert Evaluator.compute_auc(
            np.asarray(labels), torch.tensor(logits)
        ) == pytest.approx(expected)

    def test_logits_and_probability_inputs_preserve_their_auc_conventions(self):
        labels = np.array([0, 1])
        logits = np.array([[100.0, 5.0], [0.0, 1.0]])
        # Tensor inputs are logits; ndarray inputs are already class scores.
        # Softmax changes this ranking, so this also protects against double
        # normalization or silently changing the ndarray convention.
        assert Evaluator.compute_auc(labels, logits) == 0.0
        assert Evaluator.compute_auc(labels, torch.from_numpy(logits)) == 1.0

    def test_imperfect_multiclass_auc_matches_hand_ranked_ovr_scores(self):
        labels = np.array([0, 1, 2])
        probabilities = np.array([[0.6, 0.3, 0.1], [0.5, 0.4, 0.1], [0.2, 0.5, 0.3]])
        logits = np.log(probabilities)
        # One-vs-rest AUCs are 1, 1/2 and 1: macro AUC = 5/6.
        expected = pytest.approx(5 / 6)
        assert Evaluator.compute_auc(labels, probabilities) == expected
        assert Evaluator.compute_auc(labels, torch.from_numpy(logits)) == expected

    def test_binary_auc(self):
        y_true = np.array([0, 0, 1, 1])
        y_pred = np.array([[0.9, 0.1], [0.8, 0.2], [0.2, 0.8], [0.1, 0.9]])
        auc = Evaluator.compute_auc(y_true, y_pred)
        assert 0.9 <= auc <= 1.0

    def test_multiclass_auc(self):
        y_true = np.array([0, 1, 2, 0, 1, 2])
        y_pred = np.array(
            [
                [0.8, 0.1, 0.1],
                [0.1, 0.8, 0.1],
                [0.1, 0.1, 0.8],
                [0.7, 0.2, 0.1],
                [0.2, 0.7, 0.1],
                [0.1, 0.2, 0.7],
            ]
        )
        auc = Evaluator.compute_auc(y_true, y_pred)
        assert 0.0 <= auc <= 1.0

    def test_tensor_inputs(self):
        y_true = torch.tensor([0, 1, 0, 1])
        y_pred = torch.tensor([[0.9, 0.1], [0.2, 0.8], [0.7, 0.3], [0.1, 0.9]])
        auc = Evaluator.compute_auc(y_true, y_pred)
        assert 0.9 <= auc <= 1.0

    def test_none_inputs(self):
        assert Evaluator.compute_auc(None, None) is None

    def test_returns_none_when_auc_is_undefined(self):
        # A single-class split cannot define ROC AUC and must not rank checkpoints.
        y_true = np.array([0, 0, 0])
        y_pred = np.array([[0.9, 0.1], [0.8, 0.2], [0.7, 0.3]])
        auc = Evaluator.compute_auc(y_true, y_pred)
        assert auc is None

    @pytest.mark.parametrize("invalid", [np.nan, np.inf])
    @pytest.mark.parametrize("as_tensor", [False, True])
    def test_rejects_nonfinite_predictions(self, invalid, as_tensor):
        y_true = np.array([0, 1, 0, 1])
        y_pred = np.array(
            [[0.9, 0.1], [0.2, 0.8], [0.7, 0.3], [0.1, invalid]],
        )
        if as_tensor:
            y_pred = torch.from_numpy(y_pred)

        with pytest.raises(
            ValueError,
            match="AUC prediction array contains NaN or infinite values",
        ):
            Evaluator.compute_auc(y_true, y_pred)


class TestEvaluateMetrics:
    def test_metrics_and_record_match_ordered_predictions_across_batches(self):
        logits = torch.tensor(
            [[4.0, 0.0], [1.0, 3.0], [0.0, 4.0], [2.0, 1.0], [4.0, 1.0]]
        )
        labels = torch.tensor([0, 1, 1, 0, 1])
        loader = torch.utils.data.DataLoader(
            torch.utils.data.TensorDataset(logits.flip(1), labels), batch_size=2
        )
        model = torch.nn.Linear(2, 2, bias=False)
        with torch.no_grad():
            model.weight.copy_(torch.eye(2).flip(1))

        metrics = Evaluator.evaluate_metrics(model, loader, torch.nn.CrossEntropyLoss())
        record = Evaluator.evaluate(model, loader, evaluation_split="test")

        assert isinstance(metrics, dict)
        assert metrics[RecordKey.ACC] == pytest.approx(80)
        assert metrics[RecordKey.AUC] == pytest.approx(5 / 6)
        assert metrics[RecordKey.LOSS] == pytest.approx(
            torch.nn.functional.cross_entropy(logits, labels).item()
        )
        assert record.evaluation_split == "test"
        np.testing.assert_array_equal(record.label, labels.numpy())
        np.testing.assert_array_equal(record.output, logits.numpy())

    def test_loss_is_weighted_by_sample_count_for_uneven_batches(self):
        logits = torch.tensor(
            [[4.0, 0.0], [3.0, 0.0], [0.0, 4.0]],
            dtype=torch.float32,
        )
        labels = torch.tensor([0, 0, 0], dtype=torch.long)
        loader = torch.utils.data.DataLoader(
            torch.utils.data.TensorDataset(logits, labels),
            batch_size=2,
            shuffle=False,
        )

        result = Evaluator.evaluate_metrics(
            torch.nn.Identity(),
            loader,
            torch.nn.CrossEntropyLoss(),
        )

        expected = torch.nn.functional.cross_entropy(logits, labels).item()
        assert result[RecordKey.LOSS] == pytest.approx(expected)

    def test_empty_loader(self):
        model = torch.nn.Linear(4, 2)
        empty_dataset = torch.utils.data.TensorDataset(
            torch.empty(0, 4), torch.empty(0, dtype=torch.long)
        )
        loader = torch.utils.data.DataLoader(empty_dataset, batch_size=1)
        criterion = torch.nn.CrossEntropyLoss()
        result = Evaluator.evaluate_metrics(model, loader, criterion)
        assert result[RecordKey.ACC] == 0
        assert result[RecordKey.AUC] is None
        assert result[RecordKey.LOSS] == 0

        record = Evaluator.evaluate(model, loader, evaluation_split="val")
        assert record.evaluation_split == "val"
        assert record.label.shape == (0,)
        assert record.output.shape == (0, 0)


@pytest.mark.parametrize("invalid", [torch.nan, torch.inf])
@pytest.mark.parametrize("metrics", [True, False], ids=["metrics", "record"])
def test_evaluate_rejects_nonfinite_model_outputs(invalid, metrics):
    class NonFiniteModel(torch.nn.Module):
        def forward(self, inputs):
            return torch.full((len(inputs), 2), invalid)

    loader = torch.utils.data.DataLoader(
        torch.utils.data.TensorDataset(
            torch.ones((4, 3)),
            torch.tensor([0, 1, 0, 1]),
        ),
        batch_size=2,
    )

    with pytest.raises(
        ValueError,
        match="Evaluation model output contains NaN or infinite values",
    ):
        if metrics:
            Evaluator.evaluate_metrics(
                NonFiniteModel(), loader, torch.nn.CrossEntropyLoss()
            )
        else:
            Evaluator.evaluate(NonFiniteModel(), loader, evaluation_split="test")
