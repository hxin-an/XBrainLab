"""Run one training epoch and validate before publishing its checkpoint."""

from __future__ import annotations

import threading
import time

import torch
import torch.utils.data as torch_data

from .evaluator import EpochMetrics, Evaluator
from .record import TrainRecordKey
from .record.train import TrainRecord
from .utils import move_batch_to_model_device, require_finite_tensor


class EpochRunner:
    """Check cancellation at batch boundaries and publish only a complete epoch."""

    def __init__(
        self,
        interrupt: threading.Event,
        checkpoint_epoch: int | None = None,
    ) -> None:
        self._interrupt = interrupt
        self._checkpoint_epoch = checkpoint_epoch or 0

    def run(
        self,
        model: torch.nn.Module,
        train_loader: torch_data.DataLoader,
        val_loader: torch_data.DataLoader | None,
        optimizer: torch.optim.Optimizer,
        criterion: torch.nn.Module,
        train_record: TrainRecord,
        validation_criterion: torch.nn.Module,
    ) -> None:
        start_time = time.time()
        summary = self._train_batches(model, train_loader, optimizer, criterion)
        if summary is None:
            return
        duration = time.time() - start_time
        train_record.update_train(summary)
        train_record.update_statistic(
            {
                TrainRecordKey.LR: optimizer.param_groups[0]["lr"],
                TrainRecordKey.TIME: duration,
            }
        )

        # The test split is evaluated only after model selection.
        if val_loader:
            train_record.update_validation(
                Evaluator.evaluate_metrics(model, val_loader, validation_criterion)
            )
        train_record.step()
        if (
            self._checkpoint_epoch
            and train_record.get_epoch() % self._checkpoint_epoch == 0
        ):
            train_record.export_checkpoint()

    def _train_batches(
        self,
        model: torch.nn.Module,
        train_loader: torch_data.DataLoader,
        optimizer: torch.optim.Optimizer,
        criterion: torch.nn.Module,
    ) -> dict[str, float | None] | None:
        """Release batch tensors and the final computation graph before validation."""
        model.train()
        metrics = EpochMetrics()
        for batch in train_loader:
            if self._interrupt.is_set():
                return None
            inputs, labels = move_batch_to_model_device(model, *batch)
            require_finite_tensor(inputs, context="Training input")
            optimizer.zero_grad()
            outputs = model(inputs)
            require_finite_tensor(outputs, context="Training model output")
            loss = criterion(outputs, labels)
            require_finite_tensor(loss, context="Training loss")
            loss.backward()
            optimizer.step()
            metrics.add(outputs, labels, loss)

        if self._interrupt.is_set() or not metrics.count:
            return None
        return metrics.summary()
