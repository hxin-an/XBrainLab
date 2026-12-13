"""Validate training epochs and record predictions with the selected weights."""

from __future__ import annotations

import logging

import numpy as np
import torch
import torch.utils.data as torch_data
from sklearn.metrics import roc_auc_score

from .record import EvalRecord, RecordKey
from .utils import (
    move_batch_to_model_device,
    require_finite_array,
    require_finite_tensor,
)


def _evaluate_batch(
    model: torch.nn.Module, inputs: torch.Tensor, labels: torch.Tensor
) -> tuple[torch.Tensor, torch.Tensor]:
    """Run both metric and prediction batches with the same device and output checks."""
    inputs, labels = move_batch_to_model_device(model, inputs, labels)
    outputs = model(inputs)
    require_finite_tensor(outputs, context="Evaluation model output")
    return outputs, labels


class EpochMetrics:
    """Accumulate per-sample loss and accuracy, ranking all logits together for AUC."""

    def __init__(self) -> None:
        self.count = 0
        self._loss = 0.0
        self._correct = 0.0
        self._labels: list[torch.Tensor] = []
        self._outputs: list[torch.Tensor] = []

    def add(
        self, outputs: torch.Tensor, labels: torch.Tensor, loss: torch.Tensor
    ) -> None:
        self.count += len(labels)
        self._loss += loss.item() * len(labels)
        self._correct += (outputs.argmax(dim=1) == labels).float().sum().item()
        self._labels.append(labels.detach().cpu())
        self._outputs.append(outputs.detach().cpu())

    def summary(self) -> dict[str, float | None]:
        if not self.count:
            return {RecordKey.ACC: 0, RecordKey.AUC: None, RecordKey.LOSS: 0}
        labels = torch.cat(self._labels)  # pyright: ignore[reportPrivateImportUsage]
        logits = torch.cat(self._outputs)  # pyright: ignore[reportPrivateImportUsage]
        return {
            RecordKey.ACC: self._correct / self.count * 100,
            RecordKey.AUC: Evaluator.compute_auc(labels, logits),
            RecordKey.LOSS: self._loss / self.count,
        }


class Evaluator:
    """Helper class for model evaluation, testing, and metric computation."""

    @staticmethod
    def compute_auc(y_true, y_pred, multi_class="ovr") -> float | None:
        """Compute AUC score safely, handling tensor conversion and edge cases.

        Args:
            y_true: Ground truth labels as a tensor or numpy array.
            y_pred: Tensor logits, or numpy class scores (probabilities for
                multiclass). Only tensor inputs are normalized with softmax.
            multi_class: Multi-class strategy for AUC computation.
                Defaults to ``'ovr'`` (one-vs-rest).

        Returns:
            The computed AUC score, or ``None`` when AUC is undefined.

        """
        if y_true is None or y_pred is None:
            logging.getLogger(__name__).warning("No data to compute AUC")
            return None

        raw_predictions = (
            y_pred.detach().cpu().numpy()
            if isinstance(y_pred, torch.Tensor)
            else np.asarray(y_pred)
        )
        require_finite_array(
            raw_predictions,
            context="AUC prediction array",
        )

        try:
            # Detach and CPU if tensors
            if isinstance(y_true, torch.Tensor):
                y_true = y_true.detach().cpu().numpy()
            y_true = np.asarray(y_true)
            if np.unique(y_true).size < 2:
                logging.getLogger(__name__).warning(
                    "AUC is undefined because the split contains fewer than two classes"
                )
                return None

            # Handle predictions
            if isinstance(y_pred, torch.Tensor):
                probs = (
                    torch.nn.functional.softmax(y_pred, dim=1).detach().cpu().numpy()
                )
            else:
                probs = raw_predictions

            if probs.shape[-1] <= 2:
                # Binary case
                auc = roc_auc_score(y_true, probs[:, 1])
            else:
                # Multi-class
                auc = roc_auc_score(y_true, probs, multi_class=multi_class)

        except Exception as e:
            logger = logging.getLogger(__name__)
            logger.warning("Failed to calculate AUC: %s", e)
            return None
        else:
            # roc_auc_score may return nan for undefined cases (e.g. single class)
            if np.isnan(auc):
                return None
            return float(auc)

    @staticmethod
    def evaluate_metrics(
        model: torch.nn.Module,
        data_loader: torch_data.DataLoader,
        criterion: torch.nn.Module,
    ) -> dict[str, float | None]:
        """Score a validation split without changing the training criterion."""
        model.eval()
        metrics = EpochMetrics()
        with torch.no_grad():
            for inputs, labels in data_loader:
                outputs, batch_labels = _evaluate_batch(model, inputs, labels)
                loss = criterion(outputs, batch_labels)
                require_finite_tensor(loss, context="Evaluation loss")
                metrics.add(outputs, batch_labels, loss)
        return metrics.summary()

    @staticmethod
    def evaluate(
        model: torch.nn.Module,
        data_loader: torch_data.DataLoader,
        *,
        evaluation_split: str = "unknown",
    ) -> EvalRecord:
        """Evaluate model outputs without saliency attribution.

        This is the default training-completion path. Saliency maps are
        computed only after the user explicitly configures saliency analysis.
        """
        model.eval()

        output_list = []
        label_list = []

        with torch.no_grad():
            for inputs, labels in data_loader:
                outputs, batch_labels = _evaluate_batch(model, inputs, labels)
                output_list.append(outputs.detach().cpu().numpy())
                label_list.append(batch_labels.detach().cpu().numpy())

        return EvalRecord(
            np.concatenate(label_list) if label_list else np.array([], dtype=int),
            np.concatenate(output_list) if output_list else np.empty((0, 0)),
            {},
            {},
            {},
            {},
            {},
            evaluation_split=evaluation_split,
        )
