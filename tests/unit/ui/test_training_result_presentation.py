"""Training status, historical metrics, and unavailable result surfaces."""

from contextlib import closing
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
import torch

from tests.split_data import materialized_dataset, split_epochs
from tests.unit.ui.panel_support import StudyWindow, table_item
from XBrainLab import Study
from XBrainLab.backend.application import (
    ApplicationService,
    ConfigureTrainingCommand,
    ErrorType,
    QueryStateCommand,
)
from XBrainLab.backend.model_base.EEGNet import EEGNet
from XBrainLab.backend.model_base.SCCNet import SCCNet
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption
from XBrainLab.backend.training.state import TrainingOutcomeState
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import TrainingPlanHolder
from XBrainLab.ui.panels.evaluation.panel import EvaluationPanel
from XBrainLab.ui.panels.training.panel import TrainingPanel
from XBrainLab.ui.panels.visualization.panel import VisualizationPanel


def _ui_text(value: str) -> Any:
    """Represent text-field values passed through runtime validation."""
    return cast(Any, value)


@pytest.fixture
def real_training_option(tmp_path):
    """Create a real TrainingOption with minimal epochs for testing."""
    return TrainingOption(
        output_dir=str(tmp_path / "training-output"),
        optim=torch.optim.Adam,
        optim_params={},
        use_cpu=True,
        gpu_idx=None,
        epoch=_ui_text("2"),
        bs=_ui_text("4"),
        lr=_ui_text("0.001"),
        checkpoint_epoch=_ui_text("1"),
        evaluation_option=TrainingEvaluation.VAL_ACC,
        repeat_num=_ui_text("1"),
    )


@pytest.fixture
def configured_study(real_training_option):
    study = Study()
    study.training_manager.apply_configuration(training_option=real_training_option)
    # A later model selection must not relabel the existing SCCNet record.
    study.training_manager.apply_configuration(model_holder=ModelHolder(EEGNet, {}))
    return study


def _plan(option):
    return TrainingPlanHolder(
        ModelHolder(SCCNet, {}),
        materialized_dataset(split_epochs(stride=512)),
        option,
        {},
    )


def _attach_running_history(study, option, epoch, value_type):
    """Restore both numeric and textual metric series without launching a worker."""
    from copy import copy

    option = copy(option)
    option.epoch = 10
    plan = _plan(option)
    plan.status = "Running"
    record = plan.get_plans()[0]
    record.epoch = epoch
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
    trainer = Trainer([plan])
    trainer.is_running = MagicMock(return_value=True)
    study.training_manager.trainer = trainer


def _panel(qtbot, panel_type, study):
    parent = StudyWindow(study)
    qtbot.addWidget(parent, before_close_func=StudyWindow.close_service)
    panel = panel_type(parent=parent)
    qtbot.addWidget(panel)
    return parent, panel


def test_repeated_training_no_duplicate_messages(qtbot, configured_study):
    parent, panel = _panel(qtbot, TrainingPanel, configured_study)
    status = parent.statusBar()
    assert status is not None
    assert panel.training_completed_shown is False
    with (
        patch("PyQt6.QtWidgets.QMessageBox.information") as modal,
        patch.object(
            panel,
            "_training_terminal_outcome",
            return_value=(TrainingOutcomeState.COMPLETED, None),
        ),
    ):
        for _ in range(3):
            panel.training_finished()
            modal.assert_not_called()
            assert status.currentMessage() == "Training complete · Review results"


@pytest.mark.parametrize("value_type", [float, str])
def test_history_and_charts_show_restored_metrics(
    qtbot, configured_study, real_training_option, value_type
):
    _attach_running_history(configured_study, real_training_option, 1, value_type)
    _, panel = _panel(qtbot, TrainingPanel, configured_study)
    panel.update_loop()
    table = panel.history_table
    assert table.rowCount() == 1
    assert [table_item(table, 0, i).text() for i in range(11)] == [
        "Group 1",
        "1",
        "SCCNet",
        "Running",
        "1/10",
        "0.5000",
        "0.80%",
        "0.6000",
        "0.75%",
        "—",
        "0.001",
    ]
    assert panel.tab_acc.epochs == panel.tab_loss.epochs == [1]
    assert panel.tab_acc.train_vals == [0.8]
    assert panel.tab_acc.val_vals == [0.75]
    assert panel.tab_loss.train_vals == [0.5]
    assert panel.tab_loss.val_vals == [0.6]
    assert isinstance(panel.tab_acc.val_vals[0], float)


@pytest.mark.parametrize(
    ("phase", "message"),
    [
        ("missing", "Create a training plan before evaluating results."),
        ("pending", "Complete at least one training run before evaluating results."),
        ("running", "Complete at least one training run before evaluating results."),
    ],
)
def test_evaluation_requires_finished_training(
    qtbot, real_training_option, phase, message
):
    study = Study()
    if phase == "running":
        _attach_running_history(study, real_training_option, 1, float)
    elif phase == "pending":
        study.training_manager.trainer = Trainer([_plan(real_training_option)])
    _, panel = _panel(qtbot, EvaluationPanel, study)
    panel.update_panel()
    assert panel.model_combo.count() == panel.run_combo.count() == 0
    assert panel.model_combo.isEnabled() is False
    assert panel.no_data_label.text() == message


def test_visualization_uses_command_blocked_reason(qtbot):
    _, panel = _panel(qtbot, VisualizationPanel, Study())
    panel.update_panel()

    qtbot.waitUntil(
        lambda: (
            panel.last_application_query is not None
            and panel.tabs.currentWidget() is panel.tab_map
            and not panel.tab_map.error_label.isHidden()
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
    current_widget = panel.tab_map
    assert panel.tabs.currentWidget() is current_widget
    assert current_widget.error_label.isHidden() is False
    assert current_widget.error_label.text() == panel.last_application_query.message


def test_progress_bar_calculation_with_string_epoch(
    qtbot, tmp_path, real_training_option
):
    with closing(ApplicationService()) as service:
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

    _attach_running_history(study, real_training_option, 5, float)
    _, panel = _panel(qtbot, TrainingPanel, study)
    panel.update_loop()

    assert panel.history_table.rowCount() == 1
    assert table_item(panel.history_table, 0, 3).text() == "Running"
    assert table_item(panel.history_table, 0, 4).text() == "5/10"
