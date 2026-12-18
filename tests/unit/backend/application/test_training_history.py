from types import SimpleNamespace

import numpy as np
import pytest

from XBrainLab.backend.application.training_history import (
    project_training_history_rows,
)
from XBrainLab.backend.training.option import TrainingEvaluation
from XBrainLab.backend.training.record.eval import EvalRecord


@pytest.mark.parametrize(
    ("finished", "status"), [(False, "Failed"), (True, "Completed")]
)
def test_only_failed_training_history_rows_publish_failure_detail(finished, status):
    plan = SimpleNamespace(error="CUDA out of memory during training.")
    (row,) = project_training_history_rows(
        [
            {
                "plan": plan,
                "record": SimpleNamespace(is_finished=lambda: finished),
                "metrics": {},
                "epoch": int(finished),
                "max_epochs": 1,
            }
        ]
    )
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
        train={"loss": [0.5, float("nan")]},
        val={},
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

    (row,) = project_training_history_rows([{"record": record}])
    record.class_weighting["resolved"]["weights"][0] = 99.0
    record.train["loss"][0] = 1.0
    test.label[0] = 1
    assert row["metrics"]["test"]["accuracy"] == [100.0]
    assert row["metrics"]["train"]["loss"] == [0.5, None]
    assert row["class_weighting"]["requested"]["mode"] == "custom"
    assert row["class_weighting"]["resolved"]["weights"] == [2.0, 1.0]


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
        early_stopping={"stopped_early": True, "stop_epoch": 8, "patience": 2},
        best_record={
            "best_val_loss_epoch": 0,
            "best_val_accuracy_epoch": 2,
            "best_val_auc_epoch": 4,
        },
    )
    (row,) = project_training_history_rows(
        [{"plan": plan, "record": record, "metrics": {}}]
    )
    assert row["status"] == "Completed early"
    assert row["status_detail"].endswith(f"selected checkpoint epoch {selected}.")
