"""
Training UI and Study compatibility regression tests.

These tests exercise UI panel update behavior and lower-level Study training
delegation with mocked trainers. Product workflow success evidence belongs in
ApplicationService command/query smokes, not direct mutable Study assertions.
"""

from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
import torch
from PyQt6.QtWidgets import QMainWindow, QWidget

from XBrainLab import Study
from XBrainLab.backend.application import (
    ApplicationService,
    ConfigureTrainingCommand,
    ErrorType,
    QueryStateCommand,
)
from XBrainLab.backend.model_base.SCCNet import SCCNet
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption
from XBrainLab.backend.training.state import TrainingOutcomeState, TrainingStateToken
from XBrainLab.ui.panels.evaluation.panel import EvaluationPanel
from XBrainLab.ui.panels.training.panel import TrainingPanel
from XBrainLab.ui.panels.visualization.panel import VisualizationPanel


def _ui_text(value: str) -> Any:
    """Represent text-field values passed through runtime validation."""
    return cast(Any, value)


class _StableMockTrainer(MagicMock):
    """Trainer double with an explicit, non-fabricated snapshot contract."""

    def get_state_snapshot_identity(self) -> str:
        return "e2e-stable-mock-trainer"

    def get_state_snapshot_token(self) -> TrainingStateToken:
        return TrainingStateToken(generation=0, stable=True)


def _stable_mock_trainer() -> MagicMock:
    trainer = _StableMockTrainer()
    trainer.get_current_index.return_value = 0
    return trainer


@pytest.fixture
def real_training_option(tmp_path):
    """Create a real TrainingOption with minimal epochs for testing."""
    return TrainingOption(
        output_dir=str(tmp_path / "training-output"),
        optim=torch.optim.Adam,
        optim_params={},
        use_cpu=True,
        gpu_idx=None,
        epoch=_ui_text("2"),  # Minimal epochs for fast testing
        bs=_ui_text("4"),
        lr=_ui_text("0.001"),
        checkpoint_epoch=_ui_text("1"),
        evaluation_option=TrainingEvaluation.VAL_ACC,
        repeat_num=_ui_text("1"),
    )


def _attach_running_history(study, epoch, value_type):
    """Supply the historical metric types seen in sessions restored from disk."""
    trainer = _stable_mock_trainer()
    plan = MagicMock()
    record = MagicMock()
    record.repeat = 0
    record.is_finished.return_value = False
    record.get_epoch.return_value = epoch
    record.get_saved_evaluation_record.return_value = None
    record.train = {
        key: [value_type(value)]
        for key, value in {
            "loss": 0.5,
            "accuracy": 0.8,
            "auc": 0.9,
            "lr": 0.001,
        }.items()
    }
    record.val = {
        key: [value_type(value)]
        for key, value in {"loss": 0.6, "accuracy": 0.75, "auc": 0.85}.items()
    }
    plan.get_plans.return_value = [record]
    plan.get_training_status.return_value = "Running"
    plan.get_training_repeat.return_value = 0
    plan.model_holder.target_model.__name__ = "TestModel"
    plan.option.epoch = 10
    trainer.get_training_plan_holders.return_value = [plan]
    trainer.is_running.return_value = True
    trainer.current_idx = 0
    study.training_manager.trainer = trainer


class TestTrainingPanelRealUsage:
    """Test TrainingPanel with realistic user workflow."""

    def test_repeated_training_no_duplicate_messages(self, qtbot, real_training_option):
        """
        Verify that training completion message only shows once,
        not on every update.
        """
        # Setup study with real option

        study = Study()
        study.training_manager.apply_configuration(training_option=real_training_option)
        model_holder = ModelHolder(SCCNet, {})
        study.training_manager.apply_configuration(model_holder=model_holder)

        # Create panel
        parent = cast(Any, QMainWindow())
        parent.study = study
        panel = TrainingPanel(parent=parent)
        qtbot.addWidget(panel)

        # Verify flag is initialized
        assert isinstance(panel.training_completed_shown, bool)
        assert panel.training_completed_shown is False

        # Simulate starting training
        panel.training_completed_shown = False

        # Simulate multiple calls to training_finished (like update_loop does)
        with (
            patch("PyQt6.QtWidgets.QMessageBox.information") as mock_msg,
            patch.object(
                panel,
                "_training_terminal_outcome",
                return_value=(TrainingOutcomeState.COMPLETED, None),
            ),
        ):
            panel.training_finished()
            assert mock_msg.call_count == 0, "Completion should use the status bar"
            assert parent.statusBar().currentMessage() == (
                "Training complete · Review results"
            )

            # Simulate update_loop calling it again
            panel.training_finished()
            assert mock_msg.call_count == 0, "Should not show a modal later"

            panel.training_finished()
            assert mock_msg.call_count == 0, "Should still not show a modal"

    def test_update_loop_type_safety(self, qtbot, real_training_option):
        """Verify that update_loop handles type conversions correctly."""

        study = Study()
        study.training_manager.apply_configuration(training_option=real_training_option)
        model_holder = ModelHolder(SCCNet, {})
        study.training_manager.apply_configuration(model_holder=model_holder)

        parent = cast(Any, QWidget())
        parent.study = study

        _attach_running_history(study, 1, float)
        panel = TrainingPanel(parent=parent)
        qtbot.addWidget(panel)
        panel.update_loop()

        assert panel.history_table.rowCount() == 1

        def cell_text(column: int) -> str:
            item = panel.history_table.item(0, column)
            assert item is not None
            return item.text()

        assert cell_text(0) == "Group 1"
        assert cell_text(1) == "1"
        assert cell_text(2) == "TestModel"
        assert cell_text(3) == "Running"
        assert cell_text(4) == "1/10"
        assert cell_text(5) == "0.5000"
        assert cell_text(6) == "0.80%"
        assert cell_text(7) == "0.6000"
        assert cell_text(8) == "0.75%"
        assert cell_text(9) == "—"
        assert cell_text(10) == "0.001"


class TestEvaluationPanelIntegration:
    """Test that evaluation panel works with trained models."""

    def test_evaluation_panel_with_no_trainer(self, qtbot):
        """Verify evaluation panel handles missing trainer gracefully."""

        study = Study()
        # No trainer set

        parent = cast(Any, QWidget())
        parent.study = study

        panel = EvaluationPanel(parent=parent)
        qtbot.addWidget(panel)

        # Verify panel state when no trainer
        panel.update_panel()
        assert panel.model_combo.count() == 0
        assert panel.model_combo.isEnabled() is False
        assert (
            panel.no_data_label.text()
            == "Create a training plan before evaluating results."
        )
        assert panel.run_combo.count() == 0

    def test_evaluation_panel_with_unfinished_trainer_shows_unavailable_state(
        self,
        qtbot,
    ):
        """Verify unfinished trainer data does not render as evaluation success."""

        study = Study()

        # Mock trainer with plan holders that have proper methods
        mock_trainer = _stable_mock_trainer()
        mock_plan = MagicMock()
        mock_plan.get_name.return_value = "TestPlan"

        # Configure plan properties needed by EvaluationController.get_model_summary_str
        mock_plan.dataset.get_epoch_data().get_model_args.return_value = {}
        mock_plan.model_holder.get_model.return_value = MagicMock()
        mock_plan.option.bs = 4
        mock_plan.option.get_device.return_value = "cpu"

        mock_trainer.training_plan_holders = [mock_plan]
        mock_trainer.get_training_plan_holders.return_value = [mock_plan]
        study.training_manager.trainer = mock_trainer

        parent = cast(Any, QWidget())
        parent.study = study

        # The important thing is that service-backed evaluation state owns display.
        panel = EvaluationPanel(parent=parent)
        qtbot.addWidget(panel)

        panel.update_panel()
        assert panel.model_combo.count() == 0
        assert panel.model_combo.isEnabled() is False
        assert (
            panel.no_data_label.text()
            == "Complete at least one training run before evaluating results."
        )
        assert panel.run_combo.count() == 0


class TestVisualizationPanelIntegration:
    """Test that visualization panel works correctly."""

    def test_visualization_panel_without_ready_state_uses_command_blocked_reason(
        self,
        qtbot,
    ):
        """Verify unavailable visualization state comes from Command API truth."""
        study = Study()

        parent = cast(Any, QWidget())
        parent.study = study

        panel = VisualizationPanel(parent=parent)
        qtbot.addWidget(panel)

        panel.update_panel()

        qtbot.waitUntil(
            lambda: (
                panel.last_application_query is not None
                and not cast(Any, panel.tabs.currentWidget()).error_label.isHidden()
            )
        )
        assert panel.last_application_query is not None
        assert panel.last_application_query.failed
        assert (
            panel.last_application_query.message
            == "Create EEG epochs, complete training, or configure saliency before "
            "opening visualization views."
        )
        assert panel.last_application_query.error_type is ErrorType.PRECONDITION
        assert (
            panel.last_application_query.diagnostics.get("exception_type")
            != "PreconditionError"
        )
        assert panel.plan_combo.count() == 0
        assert panel.plan_combo.placeholderText() == "Select a fold"
        assert not panel.plan_combo.isEnabled()
        assert panel.run_combo.count() == 0
        current_widget = cast(Any, panel.tabs.currentWidget())
        assert current_widget.error_label.isHidden() is False
        assert (
            current_widget.error_label.text()
            == "Create EEG epochs, complete training, or configure saliency "
            "before opening visualization views."
        )


class TestTrainingWorkflowWithUI:
    """Test complete training workflow including UI updates."""

    def test_progress_bar_calculation_with_string_epoch(self, qtbot, tmp_path):
        """Test that progress bar works even if epoch types are mixed."""

        service = ApplicationService()
        study = service.study
        configure_result = service.execute(
            ConfigureTrainingCommand(
                output_dir=str(tmp_path / "training-output"),
                device="cpu",
                epoch=_ui_text("10"),
                batch_size=_ui_text("4"),
                learning_rate=_ui_text("0.001"),
                save_checkpoints_every=_ui_text("1"),
                evaluation_option="val_acc",
                repeat=_ui_text("1"),
            ),
        )
        assert configure_result.ok is True

        query_result = service.execute(QueryStateCommand(query="state"))
        assert query_result.ok is True
        training_option = query_result.diagnostics["state"]["training"][
            "training_option"
        ]
        assert isinstance(training_option["epoch"], int)
        assert training_option["epoch"] == 10
        service.close()

        # Create panel
        parent = cast(Any, QWidget())
        parent.study = study
        _attach_running_history(study, 5, float)
        panel = TrainingPanel(parent=parent)
        qtbot.addWidget(panel)
        # Update should work without type errors
        panel.update_loop()

        assert panel.history_table.rowCount() == 1
        status_item = panel.history_table.item(0, 3)
        assert status_item is not None
        assert status_item.text() == "Running"
        progress_item = panel.history_table.item(0, 4)
        assert progress_item is not None
        assert progress_item.text() == "5/10"

    def test_update_loop_handles_string_metrics(self, qtbot, real_training_option):
        """Test that update_loop handles string metrics from trainer correctly."""

        study = Study()
        study.training_manager.apply_configuration(training_option=real_training_option)
        model_holder = ModelHolder(SCCNet, {})
        study.training_manager.apply_configuration(model_holder=model_holder)

        parent = cast(Any, QWidget())
        parent.study = study

        _attach_running_history(study, 1, str)
        panel = TrainingPanel(parent=parent)
        qtbot.addWidget(panel)
        panel.update_loop()

        assert panel.tab_acc.epochs == [1]
        assert panel.tab_acc.train_vals == [0.8]
        assert panel.tab_acc.val_vals == [0.75]
        assert panel.tab_loss.epochs == [1]
        assert panel.tab_loss.train_vals == [0.5]
        assert panel.tab_loss.val_vals == [0.6]
        assert isinstance(panel.tab_acc.val_vals[0], float)
