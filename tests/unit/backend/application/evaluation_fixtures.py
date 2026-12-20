"""Shared evaluation records without model training or artifact persistence."""

import numpy as np

from tests.unit.backend.training.plan_fixtures import prediction_record
from XBrainLab.backend.training.record import TrainRecord


class EvaluationRun(TrainRecord):
    """Exercise TrainRecord's split lookup without opening an output directory."""

    def __init__(
        self,
        labels=None,
        outputs=None,
        *,
        dataset=None,
        model=None,
        repeat=0,
        finished=True,
        split="test",
    ):
        self.dataset = dataset
        self.model = model
        self.repeat = repeat
        self.finished = finished
        self.eval_record = None
        self.evaluation_records = {}
        if finished or labels is not None:
            if labels is None:
                labels, outputs = np.array([0]), np.array([[1.0, 0.0]])
            self.eval_record = prediction_record(labels, outputs, split=split)
            self.evaluation_records[split] = self.eval_record

    def is_finished(self):
        return self.finished


class EvaluationPlan:
    def __init__(self, runs, *, name="EEGNet", dataset=None, training_round_id=None):
        self.dataset = dataset or (runs[0].dataset if runs else None)
        self.runs = runs
        self.name = name
        self.training_round_id = training_round_id

    def get_name(self):
        return self.name

    def get_plans(self):
        return list(self.runs)
