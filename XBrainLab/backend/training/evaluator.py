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
        """Compute aggregate metrics for a model and data loader.

        Args:
            model: The PyTorch model to evaluate.
            data_loader: DataLoader providing input-label pairs.
            criterion: Loss function used to compute evaluation loss.

        Returns:
            A dictionary containing accuracy (``RecordKey.ACC``),
            AUC (``RecordKey.AUC``), and loss (``RecordKey.LOSS``).

        """
        model.eval()

        running_loss = 0.0
        total_count = 0
        correct = 0.0
        y_true_parts: list[torch.Tensor] = []
        y_pred_parts: list[torch.Tensor] = []

        with torch.no_grad():
            for inputs, labels in data_loader:
                batch_inputs, batch_labels = move_batch_to_model_device(
                    model,
                    inputs,
                    labels,
                )
                outputs = model(batch_inputs)
                require_finite_tensor(
                    outputs,
                    context="Evaluation model output",
                )
                loss = criterion(outputs, batch_labels)
                require_finite_tensor(
                    loss,
                    context="Evaluation loss",
                )
                batch_count = len(batch_labels)
                running_loss += loss.item() * batch_count

                correct += (outputs.argmax(axis=1) == batch_labels).float().sum().item()
                total_count += batch_count

                y_true_parts.append(batch_labels.detach().cpu())
                y_pred_parts.append(outputs.detach().cpu())

        y_true = torch.cat(y_true_parts) if y_true_parts else None  # pyright: ignore[reportPrivateImportUsage]
        y_pred = torch.cat(y_pred_parts) if y_pred_parts else None  # pyright: ignore[reportPrivateImportUsage]

        if total_count == 0:
            return {RecordKey.ACC: 0, RecordKey.AUC: None, RecordKey.LOSS: 0}

        running_loss /= total_count
        acc = correct / total_count * 100

        # Calculate AUC using shared helper
        auc = Evaluator.compute_auc(y_true, y_pred)

        return {RecordKey.ACC: acc, RecordKey.AUC: auc, RecordKey.LOSS: running_loss}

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
                batch_inputs, batch_labels = move_batch_to_model_device(
                    model,
                    inputs,
                    labels,
                )
                outputs = model(batch_inputs)
                require_finite_tensor(
                    outputs,
                    context="Evaluation model output",
                )
                output_list.append(outputs.detach().cpu().numpy())
                label_list.append(batch_labels.detach().cpu().numpy())

        if not output_list or not label_list:
            return EvalRecord(
                np.array([], dtype=int),
                np.empty((0, 0)),
                {},
                {},
                {},
                {},
                {},
                evaluation_split=evaluation_split,
            )

        return EvalRecord(
            np.concatenate(label_list),
            np.concatenate(output_list),
            {},
            {},
            {},
            {},
            {},
            evaluation_split=evaluation_split,
        )
