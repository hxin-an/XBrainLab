from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from XBrainLab.backend.application.state_read_models import (
    TrainingStateReadModel,
)


def _runtime(plan: Any) -> Any:
    return SimpleNamespace(
        training_plan_holders=lambda: (plan,),
        current_training_plan_index=lambda: 0,
        is_training=lambda: True,
    )


def test_training_state_read_model_formats_history_without_controller_lookup() -> None:
    records = [SimpleNamespace(repeat=2), SimpleNamespace(repeat=3)]
    active_repeat = iter((2, 3))
    plan = SimpleNamespace(
        model_holder=SimpleNamespace(target_model=type("_TargetModel", (), {})),
        get_plans=lambda: records,
        get_training_repeat=lambda: next(active_repeat),
    )
    history = TrainingStateReadModel(_runtime(plan)).get_formatted_history()

    assert [row["is_current_run"] for row in history] == [True, False]
    assert history[0] == {
        "plan": plan,
        "record": records[0],
        "plan_index": 0,
        "run_index": 0,
        "group_name": "Group 1",
        "run_name": "1",
        "model_name": "_TargetModel",
        "is_active": True,
        "is_current_run": True,
    }


def test_training_state_read_failure_is_not_reported_as_idle() -> None:
    runtime = _runtime(None)
    runtime.is_training = lambda: (_ for _ in ()).throw(RuntimeError("boom"))

    with pytest.raises(RuntimeError, match="boom"):
        TrainingStateReadModel(runtime).is_training()
