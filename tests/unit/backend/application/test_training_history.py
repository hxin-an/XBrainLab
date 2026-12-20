from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest

from XBrainLab.backend.application.training_history import (
    project_plan_history,
)
from XBrainLab.backend.training.option import TrainingEvaluation
from XBrainLab.backend.training.record.eval import EvalRecord


@pytest.mark.parametrize(
    ("finished", "status"), [(False, "Failed"), (True, "Completed")]
)
def test_only_failed_training_history_rows_publish_failure_detail(finished, status):
    plan = SimpleNamespace(error="CUDA out of memory during training.")
    record = SimpleNamespace(
        is_finished=lambda: finished,
        get_saved_evaluation_record=lambda _: None,
        epoch=int(finished),
    )
    (row,) = project_plan_history(plan, [record], 0, "CNN", active=False)
    assert row["status"] == status
    assert row["status_detail"] == (None if finished else plan.error)
    assert "record" not in row and "plan" not in row


def test_completed_history_detaches_metrics_and_class_weighting():
    test = EvalRecord(
        np.array([0, 1]),
        np.array([[0.9, 0.1], [0.2, 0.8]]),
        {},
        {},
        {},
        {},
        {},
        evaluation_split="test",
    )
    record = SimpleNamespace(
        train={
            "loss": [0.5, float("nan")],
            "auc": [0.71],
            "accuracy": [75.0],
            "time": [3.0],
            "lr": [0.02],
        },
        val={"loss": [0.6], "auc": [float("-inf")], "accuracy": [50.0, float("inf")]},
        epoch=2,
        is_finished=lambda: True,
        get_saved_evaluation_record={"test": test}.get,
    )
    record.class_weighting = {
        "requested": {
            "mode": "custom",
            "custom_class_weights": {"left": 2.0, "right": 1.0},
            "class_map_fingerprint": "a" * 64,
        },
        "resolved": {
            "class_names": ["left", "right"],
            "class_order": [0, 1],
            "class_counts": [3, 6],
            "weights": [2.0, 1.0],
        },
    }

    expected_weights = deepcopy(record.class_weighting)
    (row,) = project_plan_history(SimpleNamespace(), [record], 0, "CNN", active=False)
    record.class_weighting["resolved"]["weights"][0] = 99.0
    record.train["loss"][0] = 1.0
    test.label[0] = 1
    assert row["metrics"] == {
        "train": {
            "loss": [0.5, None],
            "auc": [0.71],
            "accuracy": [75.0],
            "time": [3.0],
            "lr": [0.02],
        },
        "validation": {"loss": [0.6], "auc": [None], "accuracy": [50.0, None]},
        "test": {"accuracy": [100.0]},
    }
    assert row["class_weighting"] == expected_weights


@pytest.mark.parametrize(
    ("strategy", "selected"),
    [
        (TrainingEvaluation.VAL_LOSS, 1),
        (TrainingEvaluation.VAL_ACC, 3),
        (TrainingEvaluation.VAL_AUC, 5),
        (TrainingEvaluation.VAL_ACC.value, 3),
        ("unknown", None),
        (None, None),
    ],
)
def test_completed_early_reports_selected_checkpoint_as_one_based(strategy, selected):
    plan = SimpleNamespace(option=SimpleNamespace(epoch=10, evaluation_option=strategy))
    record = SimpleNamespace(
        is_finished=lambda: True,
        get_saved_evaluation_record=lambda _: None,
        early_stopping={"stopped_early": True, "stop_epoch": 8, "patience": 2},
        best_record={
            "best_val_loss_epoch": 0,
            "best_val_accuracy_epoch": 2,
            "best_val_auc_epoch": 4,
        },
    )
    (row,) = project_plan_history(plan, [record], 0, "CNN", active=False)
    assert row["status"] == "Completed early"
    assert row["status_detail"].endswith(f"selected checkpoint epoch {selected}.")


def test_invalid_test_accuracy_and_timestamps_are_not_published():
    test = SimpleNamespace(get_acc=lambda: float("nan"))
    record = SimpleNamespace(
        get_saved_evaluation_record={"test": test}.get,
        start_timestamp=float("-inf"),
        end_timestamp=float("inf"),
    )
    (row,) = project_plan_history(SimpleNamespace(), [record], 0, "CNN", active=False)
    assert row["metrics"]["test"]["accuracy"] == []
    assert row["start_timestamp"] is None
    assert row["end_timestamp"] is None
