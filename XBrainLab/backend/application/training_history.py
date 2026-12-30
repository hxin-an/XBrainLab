"""Detached training-history rows for application readers."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any


def project_plan_history(
    plan: Any, runs: list[Any], plan_index: int, model_name: str, active: bool
) -> Iterable[dict[str, Any]]:
    """Detach each run against the same active repeat for the whole plan."""
    repeat = plan.get_training_repeat() if active and runs else None
    for run_index, record in enumerate(runs):
        current = active and repeat == getattr(record, "repeat", None)
        epoch = _record_epoch(record)
        max_epochs = _maximum_epochs(plan, record)
        early_stopping = getattr(record, "early_stopping", {})
        stopped_early = isinstance(early_stopping, Mapping) and bool(
            early_stopping.get("stopped_early", False)
        )
        status = _training_status(
            plan,
            record,
            epoch=epoch,
            is_current_run=current,
            stopped_early=stopped_early,
        )
        yield {
            "identity": {"plan_index": plan_index, "run_index": run_index},
            "group_name": f"Group {plan_index + 1}",
            "run_name": str(run_index + 1),
            "model_name": model_name,
            "status": status,
            "status_detail": _training_status_detail(
                plan,
                record,
                status=status,
                early_stopping=early_stopping if stopped_early else None,
                max_epochs=max_epochs,
            ),
            "epoch": epoch,
            "max_epochs": max_epochs,
            "is_active": active,
            "is_current_run": current,
            "start_timestamp": _finite_float(getattr(record, "start_timestamp", None)),
            "end_timestamp": _finite_float(getattr(record, "end_timestamp", None)),
            "metrics": _metrics(record),
            "runtime_device": _runtime_device(plan, record),
            "class_weighting": deepcopy(getattr(record, "class_weighting", {}) or {}),
        }


def _runtime_device(plan: Any, record: Any) -> str:
    """Detach the effective device after TrainingOption fallback resolution."""
    for option in (getattr(plan, "option", None), getattr(record, "option", None)):
        getter = getattr(option, "get_device", None)
        if not callable(getter):
            continue
        try:
            device = str(getter() or "").strip().casefold()
        except Exception:
            device = ""
        if device == "cpu" or device.startswith("cuda:"):
            return device
    return ""


def _record_epoch(record: Any) -> int:
    getter = getattr(record, "get_epoch", None)
    value = getter() if callable(getter) else getattr(record, "epoch", 0)
    return _non_negative_int(value) or 0


def _maximum_epochs(plan: Any, record: Any) -> int:
    plan_option = getattr(plan, "option", None)
    record_option = getattr(record, "option", None)
    value = getattr(plan_option, "epoch", getattr(record_option, "epoch", 0))
    return _non_negative_int(value) or 0


def _training_status(
    plan: Any,
    record: Any,
    *,
    epoch: int,
    is_current_run: bool,
    stopped_early: bool,
) -> str:
    finished = False
    is_finished = getattr(record, "is_finished", None)
    if callable(is_finished):
        try:
            finished = bool(is_finished())
        except Exception:
            finished = False
    if finished:
        return "Completed early" if stopped_early else "Completed"
    error = getattr(plan, "error", None)
    if isinstance(error, str) and error:
        return "Failed"
    plan_status = ""
    getter = getattr(plan, "get_training_status", None)
    if callable(getter):
        try:
            plan_status = str(getter() or "")
        except Exception:
            plan_status = ""
    status_lower = plan_status.lower()
    if "out of memory" in status_lower or status_lower.startswith("failed"):
        return "Failed"
    if is_current_run:
        return "Running"
    if epoch == 0:
        return "Pending"
    return "Stopped"


def _training_status_detail(
    plan: Any,
    record: Any,
    *,
    status: str,
    early_stopping: Mapping[str, Any] | None = None,
    max_epochs: int = 0,
) -> str | None:
    """Detach the terminal explanation for the row that actually failed."""
    if status == "Completed early" and early_stopping is not None:
        # Keep the application projection importable without loading PyTorch.
        from ..training.option import TrainingEvaluation  # noqa: PLC0415
        from ..training.record.train import validation_metric  # noqa: PLC0415

        strategy = getattr(getattr(plan, "option", None), "evaluation_option", None)
        metric_name = str(getattr(strategy, "value", strategy) or "validation metric")
        if not isinstance(strategy, TrainingEvaluation):
            # Older history readers supply the serialized enum value.
            try:
                strategy = TrainingEvaluation(metric_name)
            except ValueError:
                strategy = None
        metric = validation_metric(strategy) if strategy is not None else None
        best_record = getattr(record, "best_record", {})
        selected_epoch = (
            best_record.get(f"best_val_{metric}_epoch")
            if isinstance(best_record, Mapping) and metric is not None
            else None
        )
        if isinstance(selected_epoch, int) and not isinstance(selected_epoch, bool):
            selected_epoch += 1
        patience = early_stopping.get("patience")
        return (
            f"Stopped at epoch {early_stopping.get('stop_epoch')} of {max_epochs}; "
            f"{metric_name}, patience {patience}; selected checkpoint epoch "
            f"{selected_epoch}."
        )
    if status != "Failed":
        return None
    error = getattr(plan, "error", None)
    if isinstance(error, str) and error.strip():
        return error.strip()
    return None


def _metrics(record: Any) -> dict[str, dict[str, list[float | None]]]:
    """Only saved test results supply held-out accuracy, expressed as a percent."""
    train = getattr(record, "train", {})
    validation = getattr(record, "val", {})
    test = record.get_saved_evaluation_record("test")
    get_accuracy = getattr(test, "get_acc", None)
    accuracy = _finite_float(get_accuracy()) if callable(get_accuracy) else None
    scores = ("loss", "accuracy", "auc")
    return {
        "train": {
            key: _copy_metric_series(train, key) for key in (*scores, "lr", "time")
        },
        "validation": {key: _copy_metric_series(validation, key) for key in scores},
        "test": {
            "accuracy": [] if accuracy is None else [_finite_float(accuracy * 100.0)]
        },
    }


def _copy_metric_series(source: Any, key: str) -> list[float | None]:
    values = source.get(key, ()) if hasattr(source, "get") else ()
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        return []
    return [_finite_float(value) for value in values]


def _finite_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        integer = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return integer if integer >= 0 else None


__all__ = ["project_plan_history"]
