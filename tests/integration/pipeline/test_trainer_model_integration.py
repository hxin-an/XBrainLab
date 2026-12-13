"""Trainer/model integration smokes on a real MNE-backed Dataset.

These tests intentionally construct epochs and split masks directly. They prove
real model execution and metrics, not the user-facing import-to-visualization
command workflow.
"""

from pathlib import Path

import numpy as np
import pytest

from scripts.validation.training_evidence_fixture import verify_real_training_artifacts
from tests.integration.backend.training_inputs import (
    make_synthetic_dataset,
    tiny_training_option,
)
from XBrainLab.backend.application.evaluation_render import (
    EvaluationPlanIdentity,
    EvaluationRunIdentity,
    EvaluationSummaryIdentity,
    build_prepared_evaluation_model_summary,
    prepare_evaluation_model_summary,
)
from XBrainLab.backend.model_base.EEGNet import EEGNet
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingEvaluation
from XBrainLab.backend.training.record import RecordKey
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import TrainingPlanHolder


class TestTrainerModelIntegration:
    """Focused trainer/evaluation integration on real Dataset objects."""

    @pytest.fixture
    def synthetic_dataset(self):
        """Create a tiny real Dataset with deterministic synthetic samples."""
        return make_synthetic_dataset()

    def test_train_and_evaluate_metrics(self, synthetic_dataset, tmp_path):
        """Real EEGNet execution produces finite training and evaluation records."""
        dataset, _n_classes, _n_channels, _n_samples = synthetic_dataset

        holder = ModelHolder(EEGNet, {}, None)
        option = tiny_training_option(output_dir=tmp_path / "training-output", epoch=2)

        plan = TrainingPlanHolder(holder, dataset, option, {})
        trainer = Trainer([plan])
        trainer.job()

        assert len(plan.train_record_list) == 1
        record = plan.train_record_list[0]

        # Metrics should exist
        assert RecordKey.LOSS in record.train
        assert RecordKey.ACC in record.train
        assert RecordKey.AUC in record.train

        # Loss should be list of floats
        losses = record.train[RecordKey.LOSS]
        assert len(losses) == 2  # 2 epochs
        for loss in losses:
            assert isinstance(loss, float)
            assert loss >= 0

        # Accuracy should be between 0 and 100 (percentage)
        accs = record.train[RecordKey.ACC]
        for acc in accs:
            assert 0.0 <= acc <= 100.0

        aucs = record.train[RecordKey.AUC]
        assert len(aucs) == 2
        assert all(np.isfinite(auc) for auc in aucs)

        # Eval record should exist
        assert record.eval_record is not None
        verify_real_training_artifacts(Path(record.target_path))

        plan_identity = EvaluationPlanIdentity(plan_index=0)
        preparation = prepare_evaluation_model_summary(
            [plan],
            EvaluationSummaryIdentity(
                plan=plan_identity,
                run=EvaluationRunIdentity(plan=plan_identity, run_index=0),
            ),
        )
        summary = build_prepared_evaluation_model_summary(preparation)
        assert "=== Run: Repeat-0 ===" in summary.text
        assert "EEGNet" in summary.text
        assert "Total params" in summary.text

    def test_sccnet_model(self, synthetic_dataset, tmp_path):
        """Pipeline also works with SCCNet model."""
        from XBrainLab.backend.model_base.SCCNet import SCCNet

        dataset, _n_classes, _n_channels, _n_samples = synthetic_dataset

        holder = ModelHolder(SCCNet, {}, None)
        option = tiny_training_option(
            output_dir=tmp_path / "training-output",
            evaluation=TrainingEvaluation.VAL_LOSS,
        )

        plan = TrainingPlanHolder(holder, dataset, option, {})
        trainer = Trainer([plan])
        trainer.job()

        assert len(plan.train_record_list) == 1
        record = plan.train_record_list[0]
        assert RecordKey.LOSS in record.train
        assert record.eval_record is not None
        verify_real_training_artifacts(Path(record.target_path))


class TestMultiRepeatTraining:
    """Tests for multi-repeat and multi-plan training scenarios."""

    def test_two_repeats(self, tmp_path):
        """Training with repeat_num=2 produces two records."""
        dataset, _n_cls, _n_ch, _n_samp = make_synthetic_dataset()

        holder = ModelHolder(EEGNet, {}, None)
        option = tiny_training_option(output_dir=tmp_path / "training-output", repeat=2)

        plan = TrainingPlanHolder(holder, dataset, option, {})
        trainer = Trainer([plan])
        trainer.job()

        assert len(plan.train_record_list) == 2
        for record in plan.train_record_list:
            assert RecordKey.LOSS in record.train
            assert record.eval_record is not None
            verify_real_training_artifacts(Path(record.target_path))
