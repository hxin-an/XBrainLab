import threading
from dataclasses import replace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from PyQt6.QtCore import QPoint, QRect, Qt, QTimer
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGroupBox,
    QMainWindow,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationViewPublication,
    EvaluateCommand,
    EvaluationCrossFoldIdentity,
    EvaluationPlanIdentity,
    EvaluationRenderData,
    EvaluationRenderPublication,
    EvaluationRenderRequest,
    EvaluationRunIdentity,
    EvaluationSummaryIdentity,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.results import ChangedState, CommandResult
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.application.state import ApplicationStateSnapshot
from XBrainLab.backend.application.view_publication import ApplicationViewStore
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import TrainingReadBoundary, TrainingStateToken
from XBrainLab.ui.application_capabilities import ApplicationUiRuntime
from XBrainLab.ui.panels.evaluation.confusion_matrix import ConfusionMatrixWidget
from XBrainLab.ui.panels.evaluation.metrics_bar_chart import MetricsBarChartWidget
from XBrainLab.ui.panels.evaluation.metrics_table import MetricsTableWidget
from XBrainLab.ui.panels.evaluation.panel import (
    INFO_SIDEBAR_WIDTH,
    EvaluationPanel,
    _EvaluationRenderJob,
)
from XBrainLab.ui.styles.theme import Theme


def _per_class_metrics():
    return {
        0: {
            "precision": 0.8,
            "recall": 0.9,
            "f1-score": 0.85,
            "support": 10,
        },
        1: {
            "precision": 0.7,
            "recall": 0.6,
            "f1-score": 0.65,
            "support": 10,
        },
        "macro_avg": {
            "precision": 0.75,
            "recall": 0.75,
            "f1-score": 0.75,
            "support": 20,
        },
    }


class StudyHost(QWidget):
    def __init__(self):
        super().__init__()
        self.study = Study()


def _mapped_rect(widget: QWidget, ancestor: QWidget) -> QRect:
    return QRect(widget.mapTo(ancestor, QPoint()), widget.size())


def _assert_controls_are_contained_and_disjoint(panel: EvaluationPanel) -> None:
    bar = panel.evaluation_controls_bar
    controls = (
        panel.model_combo,
        panel.run_combo,
        panel.split_combo,
        panel.chk_percentage,
    )
    rects = [_mapped_rect(control, bar) for control in controls]
    for rect in rects:
        assert bar.contentsRect().contains(rect)
    for index, rect in enumerate(rects):
        assert all(not rect.intersects(other) for other in rects[index + 1 :])


def test_evaluation_panel_layout(qtbot):
    """Test the layout of the redesigned EvaluationPanel."""
    panel = EvaluationPanel()
    qtbot.addWidget(panel)
    panel.resize(1000, 720)
    panel.show()
    qtbot.wait(50)

    # Check Splitter (Should be None now)
    splitter = panel.findChild(QSplitter)
    assert splitter is None

    # Check Groups existence
    groups = panel.findChildren(QGroupBox)
    assert len(groups) >= 2  # Matrix + Metrics (and possibly others inside sidebar)

    # Check Matrix Widget
    matrix_widget = panel.findChild(ConfusionMatrixWidget)
    assert matrix_widget is not None

    # Check Bar Chart Widget
    bar_chart = panel.findChild(MetricsBarChartWidget)
    assert bar_chart is not None

    # Check Metrics Table
    metrics_table = panel.findChild(MetricsTableWidget)
    assert metrics_table is not None

    # Check Actions Group (Should be Removed)
    action_group = next((g for g in groups if g.title() == "ACTIONS"), None)
    assert action_group is None

    # Check Toolbar Controls
    model_combo = panel.model_combo
    run_combo = panel.run_combo
    chk_percentage = panel.chk_percentage

    assert isinstance(model_combo, QComboBox)
    assert isinstance(run_combo, QComboBox)
    assert isinstance(chk_percentage, QCheckBox)

    assert hasattr(panel, "evaluation_controls_bar")
    plots_group = next(group for group in groups if group.title() == "EVALUATION PLOTS")
    plots_layout = plots_group.layout()
    assert plots_layout is not None
    assert plots_layout.indexOf(panel.evaluation_controls_bar) < plots_layout.indexOf(
        panel.plot_stack,
    )


def test_evaluation_plots_title_uses_standard_section_tone(qtbot):
    """Evaluation Plots must not be brighter than peer panel section titles."""
    panel = EvaluationPanel(parent=None)
    qtbot.addWidget(panel)
    panel.show()
    qtbot.wait(20)

    title_color = panel.plots_group.palette().color(QPalette.ColorRole.WindowText)

    assert title_color == QColor(Theme.TEXT_SECONDARY)


def test_evaluation_tabs_do_not_draw_platform_base_line(qtbot):
    panel = EvaluationPanel(parent=None)
    qtbot.addWidget(panel)

    assert panel.chart_tabs.tabBar().drawBase() is False
    assert panel.bottom_tabs.tabBar().drawBase() is False


def test_evaluation_metric_views_use_dataset_class_names(qtbot):
    metrics = _per_class_metrics()
    class_names = {0: "Left hand", 1: "Right hand"}
    chart = MetricsBarChartWidget()
    table = MetricsTableWidget()
    qtbot.addWidget(chart)
    qtbot.addWidget(table)

    chart.update_plot(metrics, class_names=class_names)
    table.update_data(metrics, class_names=class_names)

    assert [label.get_text() for label in chart.ax.get_xticklabels()] == [
        "Left hand",
        "Right hand",
    ]
    assert table.item(0, 0).text() == "Left hand"
    assert table.item(1, 0).text() == "Right hand"


def test_confusion_matrix_keeps_long_labels_readable_at_minimum_canvas(qtbot):
    widget = ConfusionMatrixWidget()
    qtbot.addWidget(widget)
    widget.resize(180, 217)
    widget.show()
    widget.update_plot(
        EvaluationRenderData(
            labels=np.array([0, 1]),
            outputs=np.array([[0.9, 0.1], [0.2, 0.8]]),
            metrics={},
            class_labels={0: "Left hand", 1: "Right hand"},
            summary_identity=EvaluationSummaryIdentity(
                plan=EvaluationPlanIdentity(plan_index=0),
            ),
            evaluation_split="test",
        )
    )
    widget.resize(180, 217)
    qtbot.wait(80)

    canvas = widget.canvas
    figure = widget.fig
    assert canvas is not None
    assert figure is not None
    assert widget.width() == 180
    assert canvas.width() >= 180
    canvas.draw()
    renderer = canvas.get_renderer()
    axis = next(item for item in figure.axes if item.axison)
    x_labels = [item for item in axis.get_xticklabels() if item.get_text()]
    y_labels = [item for item in axis.get_yticklabels() if item.get_text()]

    assert [" ".join(item.get_text().split()) for item in x_labels] == [
        "Left hand",
        "Right hand",
    ]
    assert [" ".join(item.get_text().split()) for item in y_labels] == [
        "Left hand",
        "Right hand",
    ]
    x_anchors = [
        item.get_transform().transform(item.get_position())[0] for item in x_labels
    ]
    assert x_anchors[1] - x_anchors[0] >= 18

    figure_width = float(figure.bbox.width)
    figure_height = float(figure.bbox.height)
    decorations = [
        *x_labels,
        *y_labels,
        axis.xaxis.label,
        axis.yaxis.label,
        axis.title,
    ]
    for decoration in decorations:
        bounds = decoration.get_window_extent(renderer=renderer)
        assert bounds.x0 >= 0
        assert bounds.y0 >= 0
        assert bounds.x1 <= figure_width
        assert bounds.y1 <= figure_height


def test_evaluation_controls_are_compact_toolbar(qtbot):
    main_window = QWidget()
    host_layout = QVBoxLayout(main_window)
    host_layout.setContentsMargins(0, 0, 0, 0)
    panel = EvaluationPanel(parent=main_window)
    host_layout.addWidget(panel)
    qtbot.addWidget(main_window)
    main_window.resize(1180, 760)
    main_window.show()
    qtbot.wait(50)

    assert panel.model_combo.maximumWidth() <= 360
    assert panel.run_combo.maximumWidth() <= 300
    assert panel.split_combo.maximumWidth() <= 150
    assert (
        panel.model_combo.sizePolicy().horizontalPolicy()
        == QSizePolicy.Policy.Preferred
    )
    assert (
        panel.run_combo.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Preferred
    )
    assert panel.evaluation_controls_bar.is_wrapped() is False
    model_pos = panel.model_combo.mapTo(panel.evaluation_controls_bar, QPoint())
    split_pos = panel.split_combo.mapTo(panel.evaluation_controls_bar, QPoint())
    percentage_pos = panel.chk_percentage.mapTo(
        panel.evaluation_controls_bar,
        QPoint(),
    )
    assert abs(model_pos.y() - split_pos.y()) <= 4
    assert split_pos.x() < percentage_pos.x()


@pytest.mark.parametrize("width", [520, 440])
def test_evaluation_controls_reflow_and_preserve_long_selection_tooltips(qtbot, width):
    panel = EvaluationPanel(parent=None)
    qtbot.addWidget(panel)
    long_model = (
        "Fold 1 (EEGNet with a deliberately long model label for constrained "
        "evaluation panel overflow verification)"
    )
    long_run = (
        "Run 1 (Finished, best validation accuracy across all validation sessions)"
    )
    panel.model_combo.blockSignals(True)
    panel.run_combo.blockSignals(True)
    panel.split_combo.blockSignals(True)
    panel.model_combo.addItem(long_model, object())
    panel.run_combo.addItem(long_run, object())
    panel.split_combo.addItem("Validation", "validation")
    panel.model_combo.blockSignals(False)
    panel.run_combo.blockSignals(False)
    panel.split_combo.blockSignals(False)

    panel.show()
    panel.setFixedWidth(width)
    panel.resize(width, 620)
    qtbot.waitUntil(lambda: panel.evaluation_controls_bar.width() < width)
    if width == 440:
        qtbot.waitUntil(panel.evaluation_controls_bar.is_wrapped)
    if panel.evaluation_controls_bar.is_wrapped():
        first = _mapped_rect(panel.model_combo, panel.evaluation_controls_bar)
        assert any(
            _mapped_rect(control, panel.evaluation_controls_bar).top() > first.bottom()
            for control in (panel.run_combo, panel.split_combo, panel.chk_percentage)
        )
    _assert_controls_are_contained_and_disjoint(panel)
    assert panel.model_combo.elided_current_text() != long_model
    assert panel.run_combo.elided_current_text() != long_run
    assert panel.model_combo.toolTip() == long_model
    assert panel.run_combo.toolTip() == long_run


def test_evaluation_controls_wrap_before_assistant_dock_clips_common_values(qtbot):
    panel = EvaluationPanel(parent=None)
    qtbot.addWidget(panel)
    panel.model_combo.blockSignals(True)
    panel.run_combo.blockSignals(True)
    panel.split_combo.blockSignals(True)
    model_label = "Fold 2 (EEGNet with constrained assistant dock width)"
    panel.model_combo.addItem(model_label, object())
    panel.run_combo.addItem("Run 2 — long descriptive result label", "run-2")
    panel.split_combo.addItem("Test", "test")
    panel.model_combo.blockSignals(False)
    panel.run_combo.blockSignals(False)
    panel.split_combo.blockSignals(False)

    panel.setFixedWidth(640)
    panel.resize(640, 620)
    panel.show()
    qtbot.wait(50)

    assert panel.evaluation_controls_bar.is_wrapped() is True
    model_pos = panel.model_combo.mapTo(panel.evaluation_controls_bar, QPoint())
    run_pos = panel.run_combo.mapTo(panel.evaluation_controls_bar, QPoint())
    split_pos = panel.split_combo.mapTo(panel.evaluation_controls_bar, QPoint())
    assert model_pos.y() <= run_pos.y() <= split_pos.y()
    assert split_pos.y() > model_pos.y()
    _assert_controls_are_contained_and_disjoint(panel)
    assert panel.model_combo.elided_current_text() != model_label
    assert panel.model_combo.toolTip() == model_label
    assert (
        panel.run_combo.elided_current_text() != "Run 2 — long descriptive result label"
    )
    assert panel.run_combo.toolTip() == "Run 2 — long descriptive result label"


def test_evaluation_charts_use_tabs_when_assistant_reduces_content_width(qtbot):
    panel = EvaluationPanel(parent=None)
    qtbot.addWidget(panel)
    panel.resize(760, 700)
    panel.show()
    qtbot.wait(50)

    chart_tabs = panel.findChild(QTabWidget, "EvaluationChartTabs")

    assert chart_tabs is not None
    assert chart_tabs.isVisible()
    assert chart_tabs.count() == 2
    assert chart_tabs.currentWidget() is panel.matrix_widget
    assert panel.matrix_widget.width() >= 400

    panel.resize(1280, 760)
    qtbot.wait(50)

    assert chart_tabs.isVisible() is False
    assert panel.matrix_widget.isVisible()
    assert panel.bar_chart.isVisible()


def test_evaluation_keeps_data_summary_in_fixed_right_sidebar_across_widths(
    qtbot,
):
    panel = EvaluationPanel(parent=None)
    qtbot.addWidget(panel)

    panel.resize(760, 700)
    panel.show()
    qtbot.wait(50)

    assert panel.info_panel.parentWidget() is panel.right_panel
    assert panel.right_layout.indexOf(panel.info_panel) == 0
    assert panel.right_panel.isVisible()
    plots_group = next(
        group
        for group in panel.findChildren(QGroupBox)
        if group.title() == "EVALUATION PLOTS"
    )
    assert plots_group.height() > panel.bottom_tabs.height()

    panel.resize(1000, 720)
    qtbot.wait(50)

    assert panel.info_panel.parentWidget() is panel.right_panel
    assert panel.right_layout.indexOf(panel.info_panel) == 0
    assert panel.right_panel.isVisible()


def test_evaluation_compact_summary_moves_into_results_tabs(qtbot):
    """Extremely narrow content keeps both the plot and summary readable."""
    panel = EvaluationPanel(parent=None)
    qtbot.addWidget(panel)

    panel.resize(440, 520)
    panel.show()
    qtbot.wait(80)

    assert panel.right_panel.isHidden()
    assert panel.chart_tabs.indexOf(panel.info_panel) >= 0
    assert panel.matrix_widget.width() >= 360

    panel.resize(760, 700)
    qtbot.wait(80)

    assert panel.chart_tabs.indexOf(panel.info_panel) == -1
    assert panel.info_panel.parentWidget() is panel.right_panel
    assert panel.right_panel.isVisible()
    assert panel.right_panel.width() == INFO_SIDEBAR_WIDTH
    assert panel.contentsRect().contains(panel.right_panel.geometry())
    assert not panel.left_widget.geometry().intersects(panel.right_panel.geometry())


def test_evaluation_preserves_readable_plot_height_at_product_minimum(qtbot):
    panel = EvaluationPanel(parent=None)
    qtbot.addWidget(panel)
    panel.resize(440, 470)
    panel.show()
    qtbot.wait(80)

    assert panel.chart_tabs.isVisible()
    assert panel.bottom_tabs.isVisible() is False
    assert {
        panel.chart_tabs.tabText(index) for index in range(panel.chart_tabs.count())
    } == {"Matrix", "Class", "Metrics", "Model", "Data"}
    assert panel.chart_tabs.indexOf(panel.info_panel) >= 0
    assert panel.chk_percentage.width() >= panel.chk_percentage.sizeHint().width()
    tab_bar = panel.chart_tabs.tabBar()
    assert tab_bar is not None
    for index in range(tab_bar.count()):
        text = tab_bar.tabText(index)
        assert tab_bar.tabRect(index).width() >= (
            tab_bar.fontMetrics().horizontalAdvance(text) + 8
        )
    assert panel.matrix_widget.width() >= 180
    assert panel.matrix_widget.height() >= 240
    assert panel.matrix_widget.canvas is not None
    assert panel.matrix_widget.canvas.width() >= 180

    panel.resize(760, 700)
    qtbot.wait(80)

    assert panel.bottom_tabs.isVisible()
    assert panel.chart_tabs.count() == 2
    assert panel.bottom_tabs.indexOf(panel.metrics_tab) == 0
    assert panel.bottom_tabs.indexOf(panel.summary_tab) == 1
    assert panel.info_panel.parentWidget() is panel.right_panel


def test_metrics_table_selection_uses_dark_theme(qtbot):
    table = MetricsTableWidget()
    qtbot.addWidget(table)

    stylesheet = table.styleSheet()

    assert "selection-background-color" in stylesheet
    assert f"selection-background-color: {Theme.TABLE_SELECTION}" in stylesheet
    assert f"alternate-background-color: {Theme.METRICS_TABLE_ALT_BG}" in stylesheet
    assert f"selection-color: {Theme.TEXT_PRIMARY}" in stylesheet
    assert "QTableView::item:selected:!active" in stylesheet
    assert "#ffffff" not in stylesheet.lower().replace(Theme.TEXT_PRIMARY, "")
    assert table.palette().color(QPalette.ColorRole.Base) == QColor(
        Theme.METRICS_TABLE_BG
    )
    assert table.palette().color(QPalette.ColorRole.AlternateBase) == QColor(
        Theme.METRICS_TABLE_ALT_BG
    )
    assert table.palette().color(QPalette.ColorRole.Text) == QColor(Theme.TEXT_PRIMARY)
    assert table.palette().color(QPalette.ColorRole.Highlight) == QColor(
        Theme.TABLE_SELECTION
    )
    assert table.palette().color(
        QPalette.ColorGroup.Inactive,
        QPalette.ColorRole.Highlight,
    ) == QColor(Theme.TABLE_SELECTION)
    assert table.palette().color(
        QPalette.ColorGroup.Inactive,
        QPalette.ColorRole.HighlightedText,
    ) == QColor(Theme.TEXT_PRIMARY)
    assert table.selectionMode() == QTableWidget.SelectionMode.NoSelection


def test_metrics_table_has_no_initial_selection_after_refresh(qtbot):
    table = MetricsTableWidget()
    qtbot.addWidget(table)

    metrics = _per_class_metrics()
    del metrics["macro_avg"]
    table.update_data(metrics)

    assert table.selectedItems() == []
    assert table.currentRow() == -1


def test_metrics_table_fits_small_result_without_empty_viewport(qtbot):
    table = MetricsTableWidget()
    qtbot.addWidget(table)
    table.update_data(
        {
            index: {
                "precision": 0.8,
                "recall": 0.9,
                "f1-score": 0.85,
                "support": 10,
            }
            for index in range(4)
        }
        | {
            "macro_avg": {
                "precision": 0.8,
                "recall": 0.9,
                "f1-score": 0.85,
                "support": 40,
            }
        }
    )
    table.show()
    qtbot.wait(1)

    last_row = table.visualItemRect(table.item(table.rowCount() - 1, 0))
    unused_height = table.viewport().height() - last_row.bottom()

    assert last_row.isValid()
    assert table.viewport().rect().contains(last_row)
    assert not table.verticalScrollBar().isVisible()
    assert unused_height <= 4


def test_metrics_table_sets_dark_background_on_every_metric_cell(qtbot):
    table = MetricsTableWidget()
    qtbot.addWidget(table)

    table.update_data(_per_class_metrics())

    expected_row_colors = [
        QColor(Theme.METRICS_TABLE_BG),
        QColor(Theme.METRICS_TABLE_ALT_BG),
        QColor(Theme.TABLE_SELECTION),
    ]
    for row, expected_color in enumerate(expected_row_colors):
        for column in range(table.columnCount()):
            item = table.item(row, column)
            assert item is not None
            assert item.background().color() == expected_color
            assert item.foreground().color() == QColor(Theme.TEXT_PRIMARY)
            assert not item.flags() & Qt.ItemFlag.ItemIsSelectable


def _serialized_evaluation_result(
    *,
    available: bool = True,
    second_run_finished: bool = False,
    second_run_splits: tuple[str, ...] = ("training", "validation", "test"),
    model_summary: tuple[EvaluationSummaryIdentity, str] | None = None,
    model_summary_status: str | None = None,
    generation: int = 4,
    fold_set_count: int = 1,
    ready_fold_set_count: int | None = None,
) -> CommandResult:
    ready_count = (
        fold_set_count if ready_fold_set_count is None else ready_fold_set_count
    )
    plans = [
        {
            "identity": {"plan_index": plan_index},
            "name": f"Plan {chr(ord('A') + plan_index)}",
            "run_count": 2,
            "finished_run_count": 1 + int(second_run_finished),
            "evaluation_splits": ["test"],
            "runs": [
                {
                    "identity": {
                        "plan_index": plan_index,
                        "run_index": run_index,
                    },
                    "name": f"Repeat-{run_index}",
                    "finished": run_index == 0 or second_run_finished,
                    "evaluation_split": "test" if run_index == 0 else None,
                    "evaluation_splits": (
                        ["training", "validation", "test"]
                        if run_index == 0
                        else list(second_run_splits)
                        if second_run_finished
                        else []
                    ),
                }
                for run_index in range(2)
            ],
        }
        for plan_index in range(2 * fold_set_count)
    ]
    diagnostics = {
        "payload_type": "evaluation_summary",
        "available": available,
        "plans": plans if available else [],
        "cross_fold_choices": (
            [
                {
                    "identity": {
                        "members": [
                            {
                                "plan_index": fold_set_index * 2 + member_offset,
                                "run_index": run_index,
                            }
                            for member_offset in range(2)
                        ]
                    },
                    "display_name": (
                        "All Folds"
                        if fold_set_count == 1
                        else f"Fold Set {fold_set_index + 1}"
                    ),
                    "run_label": f"Run {run_index + 1}",
                    "evaluation_splits": ["test"],
                    "fold_count": 2,
                    "sample_count": 40,
                }
                for fold_set_index in range(ready_count)
                for run_index in range(1 + int(second_run_finished))
            ]
            if available
            else []
        ),
        "evaluation_publication_generation": generation,
    }
    if model_summary is not None:
        identity, text = model_summary
        diagnostics["model_summary"] = {
            "identity": identity.to_dict(),
            "status": model_summary_status or ("ready" if text else "unavailable"),
            "text": text,
        }
    return CommandResult.success_result(
        command_name="evaluate",
        message="Evaluation summary ready.",
        state={},
        changed_state=ChangedState(),
        diagnostics=diagnostics,
    )


def _detached_render(request: EvaluationRenderRequest):
    selection = request.selection
    summary_identity = (
        EvaluationSummaryIdentity(plan=selection.plan, run=selection)
        if isinstance(selection, EvaluationRunIdentity)
        else EvaluationSummaryIdentity(plan=selection)
        if isinstance(selection, EvaluationPlanIdentity)
        else None
    )
    support = {"training": 30, "validation": 12, "test": 20}[request.split]
    metrics = _per_class_metrics()
    metrics[0]["support"] = support
    metrics["macro_avg"]["support"] = support * 2
    return EvaluationRenderPublication(
        request=request,
        generation=request.publication_generation,
        training_boundary=TrainingReadBoundary(
            trainer_identity="evaluation-panel-test",
            token=TrainingStateToken(generation=9, stable=True),
        ),
        data=EvaluationRenderData(
            labels=np.array([0, 1]),
            outputs=np.array([[0.9, 0.1], [0.2, 0.8]]),
            metrics=metrics,
            class_labels={0: "Left hand", 1: "Right hand"},
            summary_identity=summary_identity,
            evaluation_split=request.split,
        ),
        split_specification_fingerprint="split-specification-sha256",
        split_epoch_revision=12,
    )


class _EvaluationRenderFixture:
    """Supply detached numeric results and allow a test to block worker computation."""

    def __init__(self, **_ports):
        self.render = _detached_render
        self.publication = _application_publication()

    def publish(self, request):
        return self.render(request)


def _application_publication(
    *,
    generation: int = 4,
    revision: int | None = None,
    trainer_identity: str | None = "evaluation-panel-test",
) -> ApplicationViewPublication:
    initial = ApplicationViewStore(
        ApplicationStateSnapshot.empty(),
        TrainingReadBoundary.no_trainer(),
    ).read()
    effective_revision = generation if revision is None else revision
    state = replace(
        initial.state,
        dataset=replace(
            initial.state.dataset,
            split_specification_fingerprint="split-specification-sha256",
            split_epoch_revision=12,
        ),
        evaluation=replace(
            initial.state.evaluation,
            available=True,
            total_runs=effective_revision,
        ),
    )
    return replace(
        initial,
        generation=generation,
        revision=effective_revision,
        state=state,
        training_boundary=(
            TrainingReadBoundary(
                trainer_identity=trainer_identity,
                token=TrainingStateToken(
                    generation=generation,
                    stable=True,
                ),
            )
            if trainer_identity is not None
            else TrainingReadBoundary.no_trainer()
        ),
    )


def _install_evaluation_read_side(monkeypatch, execute=None, *, host=None, **catalog):
    study = host.study if host is not None else Study()
    # The service binds the publisher once, when constructing its owned worker.
    with monkeypatch.context() as setup:
        setup.setattr(
            "XBrainLab.backend.application.service.EvaluationRenderPublisher",
            _EvaluationRenderFixture,
        )
        service = get_application_service(study)
    source = service.evaluation_render
    assert isinstance(source, _EvaluationRenderFixture)

    def query(command, **kwargs):
        if execute is not None:
            return execute(None, command, **kwargs)
        return _serialized_evaluation_result(
            generation=source.publication.generation, **catalog
        )

    monkeypatch.setattr(service, "execute", query)
    monkeypatch.setattr(service, "get_view_publication", lambda: source.publication)
    return service


def _publish_revision(runtime, generation, **changes):
    publication = _application_publication(generation=generation, **changes)
    runtime.evaluation_render.publication = publication
    runtime.notify(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, publication)


def _evaluation_panel(service, parent=None):
    port = ApplicationUiRuntime(service.study)
    return EvaluationPanel(
        parent=parent, query_port=port, publication_port=port, action_port=port
    )


def _open_evaluation(qtbot, service=None, *, parent=None):
    panel = (
        _evaluation_panel(service, parent)
        if service is not None
        else EvaluationPanel(parent=parent)
    )
    qtbot.addWidget(panel)
    panel.update_panel()
    return panel


def _summary_identity(plan_index, run_index):
    plan = EvaluationPlanIdentity(plan_index)
    return EvaluationSummaryIdentity(
        plan=plan, run=EvaluationRunIdentity(plan, run_index)
    )


def _record_evaluation_queries(monkeypatch):
    calls = []

    def fake_execute(_panel, command, **_kwargs):
        calls.append(command)
        return _serialized_evaluation_result()

    runtime = _install_evaluation_read_side(monkeypatch, fake_execute)
    return runtime, calls


def test_evaluation_panel_logic_uses_detached_identity_bound_render(
    qtbot,
    monkeypatch,
):
    """The panel stores identities and renders only detached publication data."""
    runtime, calls = _record_evaluation_queries(monkeypatch)
    main_thread_id = threading.get_ident()
    render_thread_ids: list[int] = []

    def capture_render_thread(request):
        render_thread_ids.append(threading.get_ident())
        return _detached_render(request)

    runtime.evaluation_render.render = capture_render_thread
    panel = _open_evaluation(qtbot, runtime)
    qtbot.waitUntil(lambda: panel.metrics_table.rowCount() == 3, timeout=1_000)

    assert panel.model_combo.count() == 3
    assert panel.model_combo.itemText(0) == "Fold 1 (Plan A)"
    assert isinstance(panel.model_combo.itemData(0), EvaluationPlanIdentity)
    assert panel.run_combo.count() == 1
    assert panel.run_combo.itemText(0) == "Run 1"
    assert isinstance(panel.run_combo.itemData(0), EvaluationRunIdentity)
    assert panel.metrics_table.rowCount() == 3
    assert panel.metrics_table.item(0, 0).text() == "Left hand"
    assert render_thread_ids
    assert all(thread_id != main_thread_id for thread_id in render_thread_ids)
    assert panel.split_combo.currentData() == "test"
    assert [
        panel.split_combo.itemData(i) for i in range(panel.split_combo.count())
    ] == [
        "training",
        "validation",
        "test",
    ]
    assert calls[0] == EvaluateCommand()
    assert calls[1:] == [EvaluateCommand(summary_identity=_summary_identity(0, 0))]

    panel.bar_chart.update_plot = MagicMock()
    panel.run_combo.setCurrentIndex(1)
    assert panel.metrics_table.rowCount() == 0
    panel.bar_chart.update_plot.assert_called_with({})

    panel.model_combo.setCurrentIndex(1)
    assert panel.model_combo.currentData() == EvaluationPlanIdentity(plan_index=1)
    assert panel.run_combo.count() == 1


def _record_selection_requests(qtbot, monkeypatch, *, second_run_finished=False):
    requests = []
    runtime = _install_evaluation_read_side(
        monkeypatch, second_run_finished=second_run_finished
    )

    def capture_render(request):
        requests.append(request)
        return _detached_render(request)

    runtime.evaluation_render.render = capture_render
    panel = _open_evaluation(qtbot, runtime)
    return panel, requests


def test_evaluation_panel_exposes_explicit_cross_fold_summary(
    qtbot,
    monkeypatch,
):
    panel, requests = _record_selection_requests(qtbot, monkeypatch)
    panel.model_combo.setCurrentIndex(2)
    qtbot.waitUntil(
        lambda: bool(requests)
        and isinstance(requests[-1].selection, EvaluationCrossFoldIdentity),
    )
    qtbot.waitUntil(
        lambda: panel._evaluation_render is not None
        and isinstance(
            panel._evaluation_render.request.selection,
            EvaluationCrossFoldIdentity,
        ),
    )

    assert panel.model_combo.currentText() == "All Folds"
    assert panel.run_combo.count() == 1
    assert panel.run_combo.currentText() == "Run 1"
    assert isinstance(panel.run_combo.currentData(), EvaluationCrossFoldIdentity)
    assert panel.split_combo.currentData() == "test"
    assert isinstance(requests[-1].selection, EvaluationCrossFoldIdentity)
    assert panel.summary_text.toPlainText() == (
        "Model details are available for an individual fold or run."
    )


def test_same_trainer_append_preserves_selected_cross_fold_round(
    qtbot,
    monkeypatch,
) -> None:
    catalog = {"fold_set_count": 1, "ready_fold_set_count": 1}
    runtime = _install_evaluation_read_side(
        monkeypatch,
        lambda *_args, **_kwargs: _serialized_evaluation_result(
            generation=runtime.get_view_publication().generation, **catalog
        ),
    )
    assert isinstance(runtime.evaluation_render, _EvaluationRenderFixture)
    runtime.evaluation_render.publication = _application_publication(
        trainer_identity="trainer-1"
    )
    requests: list[EvaluationRenderRequest] = []

    def capture_render(request: EvaluationRenderRequest):
        requests.append(request)
        return _detached_render(request)

    runtime.evaluation_render.render = capture_render
    panel = _open_evaluation(qtbot, runtime)
    panel.model_combo.setCurrentIndex(panel.model_combo.findText("All Folds"))
    qtbot.waitUntil(
        lambda: bool(requests)
        and isinstance(requests[-1].selection, EvaluationCrossFoldIdentity)
    )
    first_round_identity = panel.run_combo.currentData()
    assert isinstance(first_round_identity, EvaluationCrossFoldIdentity)

    catalog["fold_set_count"] = 2
    for generation, ready_sets in [(5, 1), (6, 2)]:
        catalog["ready_fold_set_count"] = ready_sets
        _publish_revision(runtime, generation, trainer_identity="trainer-1")
        qtbot.waitUntil(
            lambda target=generation: panel._application_generation == target
            and bool(requests)
            and requests[-1].publication_generation == target,
            timeout=1_000,
        )
        assert panel.model_combo.currentText() == "Fold Set 1"
        assert panel.run_combo.currentData() == first_round_identity
        assert (panel.model_combo.findText("Fold Set 2") >= 0) is (ready_sets == 2)

    assert [
        panel.model_combo.itemText(index)
        for index in range(panel.model_combo.count() - 2, panel.model_combo.count())
    ] == ["Fold Set 1", "Fold Set 2"]
    panel.model_combo.setCurrentIndex(panel.model_combo.findText("Fold Set 2"))
    second_round_identity = panel.run_combo.currentData()
    assert isinstance(second_round_identity, EvaluationCrossFoldIdentity)
    assert tuple(
        member.plan.plan_index for member in second_round_identity.members
    ) == (2, 3)

    _publish_revision(runtime, 7, trainer_identity="trainer-2")

    qtbot.waitUntil(
        lambda: panel._application_generation == 7
        and panel.model_combo.currentText() == "Fold 1 (Plan A)",
        timeout=1_000,
    )


def test_all_folds_preparation_keeps_gui_responsive_and_drops_stale_result(
    qtbot,
    monkeypatch,
):
    """All Folds preparation must not block or repaint after selection changes."""
    runtime = _install_evaluation_read_side(monkeypatch)
    main_thread_id = threading.get_ident()
    started = threading.Event()
    release = threading.Event()
    worker_thread_ids = []
    events = []

    def delayed_cross_fold_render(request):
        if isinstance(request.selection, EvaluationCrossFoldIdentity):
            worker_thread_ids.append(threading.get_ident())
            started.set()
            release.wait(timeout=0.3)
            events.append("prepared")
        return _detached_render(request)

    runtime.evaluation_render.render = delayed_cross_fold_render
    panel = _open_evaluation(qtbot, runtime)

    rendered_summaries = []
    original_update_plot = panel.matrix_widget.update_plot

    def record_render(data, *args, **kwargs):
        if data is not None:
            rendered_summaries.append(data.summary_identity)
        return original_update_plot(data, *args, **kwargs)

    panel.matrix_widget.update_plot = record_render

    def switch_back_to_fold() -> None:
        events.append("switched")
        panel.model_combo.setCurrentIndex(0)
        release.set()

    QTimer.singleShot(30, switch_back_to_fold)
    panel.model_combo.setCurrentIndex(panel.model_combo.findText("All Folds"))

    qtbot.waitUntil(started.is_set, timeout=1_000)
    qtbot.waitUntil(
        lambda: len(events) == 2,
        timeout=1_000,
    )
    qtbot.wait(50)

    assert len(worker_thread_ids) == 1
    assert worker_thread_ids[0] != main_thread_id
    assert events == ["switched", "prepared"]
    assert panel.model_combo.currentText() == "Fold 1 (Plan A)"
    assert all(identity is not None for identity in rendered_summaries)
    assert panel._evaluation_render is not None
    assert not isinstance(
        panel._evaluation_render.request.selection,
        EvaluationCrossFoldIdentity,
    )


def _block_cross_fold_render(monkeypatch):
    runtime = _install_evaluation_read_side(monkeypatch)
    started = threading.Event()
    release = threading.Event()

    def blocking_render(request):
        if isinstance(request.selection, EvaluationCrossFoldIdentity):
            started.set()
            release.wait(timeout=1.0)
        return _detached_render(request)

    runtime.evaluation_render.render = blocking_render
    return runtime, started, release


def _show_blocked_fold(qtbot, monkeypatch, *, host=None, visible=True):
    runtime, started, release = _block_cross_fold_render(monkeypatch)
    panel = _evaluation_panel(runtime, host)
    if host is not None:
        host.setCentralWidget(panel)
    qtbot.addWidget(host or panel)
    if visible:
        (host or panel).show()
    panel.update_panel()
    panel.model_combo.setCurrentIndex(panel.model_combo.findText("All Folds"))
    qtbot.waitUntil(started.is_set, timeout=1_000)
    operation_id = panel.evaluation_background_work_snapshot()["operation_id"]
    assert operation_id
    return panel, runtime, release, operation_id


def test_all_folds_internal_cancel_releases_owned_worker_and_retry_publishes_new_identity(
    qtbot,
    monkeypatch,
) -> None:
    panel, runtime, release, first_operation_id = _show_blocked_fold(qtbot, monkeypatch)
    assert panel.evaluation_background_work_snapshot() == {
        "idle": False,
        "remaining_workers": 1,
        "alive_workers": 1,
        "operation_id": first_operation_id,
    }
    assert not hasattr(panel, "btn_cancel_evaluation")

    panel.cancel_evaluation_render()
    assert runtime.get_owned_operation(first_operation_id).cancel_requested is True
    release.set()
    qtbot.waitUntil(panel.evaluation_background_work_idle, timeout=1_000)

    assert runtime.owned_work.active_snapshots() == ()
    runtime.evaluation_render.render = _detached_render
    panel.update_views()
    qtbot.waitUntil(
        lambda: panel._evaluation_render is not None
        and panel._evaluation_render.operation_id != first_operation_id,
        timeout=1_000,
    )

    render = panel._evaluation_render
    assert render.generation == 4
    assert render.training_boundary.token.generation == 9
    assert render.split_specification_fingerprint == "split-specification-sha256"
    assert render.split_epoch_revision == 12
    np.testing.assert_equal(render.data.outputs, [[0.9, 0.1], [0.2, 0.8]])
    assert panel.metrics_table.item(0, 0).text() == "Left hand"
    assert panel.metrics_table.item(0, 4).text() == "20"
    assert runtime.owned_work.active_snapshots() == ()


def test_all_folds_internal_operation_does_not_claim_product_status_surface(
    qtbot,
    monkeypatch,
) -> None:
    host = QMainWindow()
    panel, runtime, release, _ = _show_blocked_fold(qtbot, monkeypatch, host=host)

    status_bar = host.statusBar()
    assert status_bar.property("operationId") is None

    release.set()
    qtbot.waitUntil(panel.evaluation_background_work_idle, timeout=1_000)
    assert runtime.owned_work.active_snapshots() == ()


def test_evaluation_close_cancels_but_retains_worker_until_terminal_cleanup(
    qtbot,
    monkeypatch,
) -> None:
    panel, runtime, release, operation_id = _show_blocked_fold(qtbot, monkeypatch)

    panel.close()

    assert not panel.evaluation_background_work_idle()
    assert runtime.get_owned_operation(operation_id).cancel_requested is True
    release.set()
    qtbot.waitUntil(panel.evaluation_background_work_idle, timeout=1_000)

    assert runtime.owned_work.active_snapshots() == ()
    assert panel.evaluation_background_work_idle()


def test_cancelled_desktop_close_retries_real_evaluation_panel_render(
    qtbot,
    monkeypatch,
) -> None:
    panel, runtime, release, first_operation_id = _show_blocked_fold(
        qtbot, monkeypatch, visible=False
    )

    panel.begin_evaluation_render_shutdown()

    assert runtime.get_owned_operation(first_operation_id).cancel_requested is True
    assert panel.evaluation_background_work_idle() is False

    panel.cancel_evaluation_render_shutdown()
    assert panel._render_job.pending is not None
    release.set()
    qtbot.waitUntil(
        lambda: panel._evaluation_render is not None
        and panel._evaluation_render.operation_id != first_operation_id,
        timeout=1_000,
    )
    qtbot.waitUntil(panel.evaluation_background_work_idle, timeout=1_000)

    assert panel.evaluation_background_work_idle() is True
    assert runtime.owned_work.active_snapshots() == ()


def test_all_folds_worker_requeues_active_request_after_discarded_result(
    qtbot,
    monkeypatch,
):
    panel, request, job = _active_evaluation_render(
        qtbot,
        monkeypatch,
        selection=EvaluationCrossFoldIdentity(
            tuple(EvaluationRunIdentity(EvaluationPlanIdentity(i), 0) for i in range(2))
        ),
    )
    different_request = replace(request, split="validation")

    current = different_request
    monkeypatch.setattr(panel, "_current_evaluation_render_request", lambda: current)
    panel._on_evaluation_render_ready(job, _detached_render(request))
    assert panel._render_job.result_seen is True
    assert panel._evaluation_render is None

    panel._request_evaluation_render(request)

    assert panel._render_job.pending == request

    current = request
    submissions = []
    monkeypatch.setattr(panel, "_request_evaluation_render", submissions.append)
    panel._on_evaluation_render_finished(job)

    assert submissions == [request]


def test_previous_evaluation_worker_cannot_publish_or_release_replacement(
    qtbot, monkeypatch
):
    panel, request, old = _active_evaluation_render(qtbot, monkeypatch)
    monkeypatch.setattr(panel, "_current_evaluation_render_request", lambda: request)
    panel._render_job = current = replace(
        old, worker=object(), operation_id="replacement"
    )
    panel._on_evaluation_render_ready(old, _detached_render(request))
    panel._on_evaluation_render_error(old, (RuntimeError, RuntimeError("stale"), ""))
    panel._on_evaluation_render_finished(old)
    assert not current.result_seen
    assert panel._evaluation_render is None
    assert panel._render_job is current
    panel._on_evaluation_render_finished(current)
    assert panel.evaluation_background_work_idle()


def _active_evaluation_render(qtbot, monkeypatch, *, selection=None):
    runtime = _install_evaluation_read_side(monkeypatch)
    panel = _evaluation_panel(runtime)
    qtbot.addWidget(panel)
    request = EvaluationRenderRequest(
        publication_generation=4,
        selection=selection or EvaluationPlanIdentity(0),
        trainer_identity="trainer-1",
        split_specification_fingerprint="split-specification-sha256",
        split_epoch_revision=12,
    )
    panel._render_job = _EvaluationRenderJob(object(), request, "active-render")
    return panel, request, panel._render_job


@pytest.mark.parametrize(
    ("changes", "accepted"),
    [
        ({"publication_generation": 5}, True),
        ({"trainer_identity": "replacement-trainer"}, False),
        (
            {
                "split_specification_fingerprint": "replacement-split-sha256",
                "split_epoch_revision": 13,
            },
            False,
        ),
        ({"selection": EvaluationPlanIdentity(1)}, False),
    ],
    ids=["generation-only", "trainer", "split", "plan"],
)
def test_evaluation_render_accepts_only_current_semantic_target(
    qtbot, monkeypatch, changes, accepted
):
    panel, request, job = _active_evaluation_render(qtbot, monkeypatch)
    current = replace(request, **changes)
    monkeypatch.setattr(panel, "_current_evaluation_render_request", lambda: current)
    render = _detached_render(request)
    # A later redraw could clear a wrongly admitted result.
    with patch.object(panel, "update_views") as redraw:
        panel._on_evaluation_render_ready(job, render)
        assert panel._evaluation_render is (render if accepted else None)
        assert redraw.call_count == int(accepted)
    panel._on_evaluation_render_finished(job)
    assert panel.evaluation_background_work_idle()
    assert panel._evaluation_render is (render if accepted else None)


def test_cross_fold_run_selector_keeps_repeats_separate(qtbot, monkeypatch) -> None:
    panel, requests = _record_selection_requests(
        qtbot, monkeypatch, second_run_finished=True
    )
    panel.model_combo.setCurrentIndex(2)
    assert [
        panel.run_combo.itemText(index) for index in range(panel.run_combo.count())
    ] == ["Run 1", "Run 2"]

    panel.run_combo.setCurrentIndex(1)
    qtbot.waitUntil(
        lambda: bool(requests)
        and isinstance(requests[-1].selection, EvaluationCrossFoldIdentity)
        and requests[-1].selection.run_index == 1,
    )
    qtbot.waitUntil(
        lambda: panel._evaluation_render is not None
        and isinstance(
            panel._evaluation_render.request.selection,
            EvaluationCrossFoldIdentity,
        )
        and panel._evaluation_render.request.selection.run_index == 1,
    )

    selection = requests[-1].selection
    assert isinstance(selection, EvaluationCrossFoldIdentity)
    assert selection.run_index == 1
    assert {member.run_index for member in selection.members} == {1}


def test_evaluation_split_selector_requests_and_renders_the_exact_split(
    qtbot,
    monkeypatch,
):
    panel, requests = _record_selection_requests(qtbot, monkeypatch)
    qtbot.waitUntil(
        lambda: bool(requests)
        and requests[-1].split == "test"
        and panel.evaluation_background_work_idle(),
        timeout=1_000,
    )
    training_index = panel.split_combo.findData("training")
    panel.split_combo.setCurrentIndex(training_index)

    qtbot.waitUntil(
        lambda: requests[-1].split == "training"
        and panel._evaluation_render is not None
        and panel._evaluation_render.data.evaluation_split == "training",
        timeout=1_000,
    )
    assert panel.metrics_table.item(0, 4).text() == "30"
    assert panel._evaluation_render.data.evaluation_split == "training"


def test_aggregate_offers_only_splits_saved_for_every_finished_run(
    qtbot,
    monkeypatch,
):
    runtime = _install_evaluation_read_side(
        monkeypatch, second_run_finished=True, second_run_splits=("test",)
    )
    panel = _open_evaluation(qtbot, runtime)
    qtbot.waitUntil(panel.evaluation_background_work_idle, timeout=1_000)

    panel.split_combo.setCurrentIndex(panel.split_combo.findData("validation"))
    assert panel.split_combo.currentData() == "validation"

    aggregate_index = panel.run_combo.findText("Summary")
    assert aggregate_index >= 0
    panel.run_combo.setCurrentIndex(aggregate_index)
    qtbot.waitUntil(
        lambda: panel._evaluation_render is not None
        and panel._evaluation_render.data.evaluation_split == "test",
        timeout=1_000,
    )

    assert [
        panel.split_combo.itemData(index) for index in range(panel.split_combo.count())
    ] == ["test"]
    assert panel.split_combo.currentData() == "test"
    assert panel._evaluation_render.data.evaluation_split == "test"


def test_evaluation_selectors_hide_incomplete_runs_and_folds(qtbot, monkeypatch):
    """Only backend-complete results may enter Evaluation selectors."""

    result = _serialized_evaluation_result()
    plans = result.diagnostics["plans"]

    def mark_incomplete(plan):
        plan["finished_run_count"] = 0
        for run in plan["runs"]:
            run.update(finished=False, evaluation_split=None, evaluation_splits=[])

    mark_incomplete(plans[1])
    result.diagnostics["cross_fold_choices"] = []

    runtime = _install_evaluation_read_side(
        monkeypatch, lambda *_args, **_kwargs: result
    )
    panel = _open_evaluation(qtbot, runtime)
    qtbot.waitUntil(panel.evaluation_background_work_idle, timeout=1_000)

    assert panel.model_combo.count() == 1
    assert panel.model_combo.currentData() == EvaluationPlanIdentity(plan_index=0)
    assert [
        panel.run_combo.itemText(index) for index in range(panel.run_combo.count())
    ] == [
        "Run 1",
    ]
    assert all(
        "Run 2" not in panel.run_combo.itemText(index)
        for index in range(panel.run_combo.count())
    )

    panel.mark_refresh_dirty()
    for plan in plans:
        mark_incomplete(plan)
    panel.update_panel()

    assert panel.model_combo.count() == 0
    assert panel.model_combo.isEnabled() is False
    assert panel.run_combo.count() == 0


def _rendered_evaluation_panel(qtbot, monkeypatch):
    runtime = _install_evaluation_read_side(monkeypatch)
    panel = _open_evaluation(qtbot, runtime)
    qtbot.waitUntil(
        lambda: panel._evaluation_render is not None
        and panel.evaluation_background_work_idle(),
        timeout=1_000,
    )
    return panel


def test_invalid_evaluation_selection_clears_cached_split_render(qtbot, monkeypatch):
    panel = _rendered_evaluation_panel(qtbot, monkeypatch)
    panel.run_combo.setCurrentIndex(1)

    assert panel._evaluation_render is None
    panel.matrix_widget.update_plot = MagicMock()
    panel.chk_percentage.setChecked(True)
    panel.matrix_widget.update_plot.assert_not_called()


def test_show_percentages_redraws_only_the_confusion_matrix(qtbot, monkeypatch):
    panel = _rendered_evaluation_panel(qtbot, monkeypatch)
    matrix = panel.matrix_widget
    with (
        patch.object(matrix, "update_plot", wraps=matrix.update_plot) as redraw,
        patch.object(panel.metrics_table, "update_data") as metrics,
        patch.object(panel.bar_chart, "update_plot") as bars,
    ):
        panel.chk_percentage.setChecked(True)

    redraw.assert_called_once()
    metrics.assert_not_called()
    bars.assert_not_called()
    assert [t.get_text() for t in matrix.fig.axes[0].texts] == [
        "100.0%",
        "0.0%",
        "0.0%",
        "100.0%",
    ]


@pytest.mark.parametrize("delivery", ["notification", "queued"])
def test_noop_publication_keeps_visible_matrix_percentage_toggle_working(
    qtbot,
    monkeypatch,
    delivery,
):
    runtime = _install_evaluation_read_side(monkeypatch)
    requests = []

    def render(request):
        requests.append(request)
        return _detached_render(request)

    runtime.evaluation_render.render = render
    panel = _open_evaluation(qtbot, runtime)
    qtbot.waitUntil(
        lambda: panel._evaluation_render is not None
        and panel.evaluation_background_work_idle(),
        timeout=1_000,
    )
    metrics = [
        panel.metrics_table.item(row, column).text()
        for row in range(panel.metrics_table.rowCount())
        for column in range(panel.metrics_table.columnCount())
    ]
    request_count = len(requests)
    old_publication = runtime.get_view_publication()
    assert isinstance(runtime.evaluation_render, _EvaluationRenderFixture)
    current = replace(
        old_publication,
        generation=old_publication.generation + 1,
        revision=old_publication.revision + 1,
    )
    runtime.evaluation_render.publication = current
    if delivery == "notification":
        runtime.notify(
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
            current,
        )
    else:
        # A queued revision can become equivalent after an earlier render commits.
        panel._application_render_ledger.queue(current)
    qtbot.waitUntil(
        lambda: panel._last_application_revision == current.revision,
    )

    for checked, expected_cells in (
        (True, ["100.0%", "0.0%", "0.0%", "100.0%"]),
        (False, ["1", "0", "0", "1"]),
    ):
        panel.chk_percentage.setChecked(checked)
        assert panel.plot_stack.currentIndex() == 0
        assert [
            text.get_text() for text in panel.matrix_widget.fig.axes[0].texts
        ] == expected_cells
        assert [
            panel.metrics_table.item(row, column).text()
            for row in range(panel.metrics_table.rowCount())
            for column in range(panel.metrics_table.columnCount())
        ] == metrics
    assert len(requests) == request_count


def test_evaluation_panel_blocks_non_held_out_render_without_retrying(
    qtbot,
    monkeypatch,
):
    def fake_execute(_panel, _command, **_kwargs):
        return _serialized_evaluation_result()

    def unavailable_render(*_args, **_kwargs):
        raise PreconditionError(
            "Training-split metrics are diagnostics, not final evaluation.",
            diagnostics={
                "evaluation_final_unavailable": True,
                "retryable": False,
            },
        )

    runtime = _install_evaluation_read_side(monkeypatch, fake_execute)
    runtime.evaluation_render.render = unavailable_render
    panel = _open_evaluation(qtbot, runtime)

    assert panel.plot_stack.currentIndex() == 1
    qtbot.waitUntil(
        lambda: panel.no_data_label.text()
        == "Training-split metrics are diagnostics, not final evaluation.",
        timeout=1_000,
    )
    assert panel.no_data_label.text() == (
        "Training-split metrics are diagnostics, not final evaluation."
    )
    assert panel.bottom_tabs.isVisible() is False
    assert panel.split_combo.currentData() == "test"


def test_evaluation_panel_fails_closed_when_application_query_is_blocked(qtbot):
    """A blocked summary must not leave stale Evaluation selections visible."""

    main_window = StudyHost()
    panel = EvaluationPanel(parent=main_window)
    qtbot.addWidget(panel)

    panel.update_panel()

    assert panel._evaluation_summary is None
    assert panel._evaluation_error is not None
    assert "Create a training plan" in panel._evaluation_error
    assert panel.model_combo.count() == 0
    assert panel.model_combo.isEnabled() is False
    assert "Create a training plan" in panel.model_combo.toolTip()
    assert panel.run_combo.count() == 0
    assert panel.bottom_tabs.isVisible() is False


def test_evaluation_panel_reuses_application_query_until_marked_dirty(
    qtbot,
    monkeypatch,
):
    """Navigation refreshes should not rerun the expensive evaluation query."""

    calls = []

    def fake_execute(_panel, command, **_kwargs):
        calls.append(command)
        return CommandResult.success_result(
            command_name="evaluate",
            message="No completed training runs are available for evaluation yet.",
            state={},
            changed_state=ChangedState(),
            diagnostics={
                "payload_type": "evaluation_summary",
                "available": False,
                "plans": [],
                "evaluation_publication_generation": _kwargs[
                    "expected_publication_generation"
                ],
            },
        )

    monkeypatch.setattr(
        "XBrainLab.ui.panels.evaluation.panel.execute_application_command",
        fake_execute,
    )

    panel = _open_evaluation(qtbot, parent=StudyHost())
    panel.update_panel()

    assert len(calls) == 1
    assert isinstance(calls[0], EvaluateCommand)
    assert calls[0] == EvaluateCommand()

    panel.mark_refresh_dirty()
    panel.update_panel()

    assert len(calls) == 2


def test_evaluation_panel_rejects_catalog_when_publication_generation_changes(
    qtbot,
    monkeypatch,
):
    """Catalog identities must never be rebound to a newer publication."""

    expected_generations = []

    def fake_execute(_panel, _command, **kwargs):
        expected_generations.append(kwargs["expected_publication_generation"])
        return _serialized_evaluation_result()

    publications = iter(
        [
            _application_publication(generation=4),
            _application_publication(generation=5),
        ]
    )
    monkeypatch.setattr(
        "XBrainLab.ui.panels.evaluation.panel.execute_application_command",
        fake_execute,
    )
    monkeypatch.setattr(
        "XBrainLab.ui.panels.evaluation.panel.get_application_view_publication",
        lambda _panel, **_kwargs: next(publications),
    )

    panel = _open_evaluation(qtbot, parent=StudyHost())

    assert expected_generations == [4]
    assert panel._application_generation is None
    assert panel._evaluation_summary is None
    assert panel._application_summary_dirty is True
    assert panel.model_combo.count() == 0
    assert panel.model_combo.toolTip() == (
        "Evaluation results are temporarily unavailable."
    )


def test_evaluation_panel_requests_identity_bound_model_summary(qtbot, monkeypatch):
    """Model-summary requests carry only the selected stable identity."""

    calls = []

    def fake_execute(_panel, command, **_kwargs):
        calls.append(command)
        return _serialized_evaluation_result(
            second_run_finished=True,
            model_summary=(
                command.summary_identity,
                "Service run 1 summary",
            )
            if command.summary_identity is not None
            else None,
        )

    runtime = _install_evaluation_read_side(monkeypatch, fake_execute)

    def fake_execute_async(_panel, command, *, on_result, **_kwargs):
        on_result(fake_execute(_panel, command))
        return True

    monkeypatch.setattr(
        "XBrainLab.ui.panels.evaluation.panel.execute_application_command_async",
        fake_execute_async,
    )
    panel = _open_evaluation(qtbot, runtime, parent=StudyHost())

    assert panel.model_combo.count() == 3
    assert panel.model_combo.itemText(0) == "Fold 1 (Plan A)"
    assert (
        panel.summary_text.toPlainText() == "Open Model Summary to load model details."
    )
    assert calls[0] == EvaluateCommand()

    panel.bottom_tabs.setCurrentWidget(panel.summary_tab)

    assert calls[-1] == EvaluateCommand(summary_identity=_summary_identity(0, 0))
    assert panel.summary_text.toPlainText() == "Service run 1 summary"

    panel.model_combo.setCurrentIndex(1)
    panel.run_combo.setCurrentIndex(1)

    assert calls[-1] == EvaluateCommand(summary_identity=_summary_identity(1, 1))


def test_evaluation_panel_ignores_reversed_stale_model_summary_callback(
    qtbot,
    monkeypatch,
):
    """A late A callback must not replace the selected B model summary."""

    runtime = _install_evaluation_read_side(monkeypatch)
    callbacks = []

    def capture_async(_panel, command, *, on_result, **_kwargs):
        callbacks.append((command.summary_identity, on_result))
        return True

    monkeypatch.setattr(
        "XBrainLab.ui.panels.evaluation.panel.execute_application_command_async",
        capture_async,
    )
    panel = _open_evaluation(qtbot, runtime, parent=StudyHost())
    panel.bottom_tabs.setCurrentWidget(panel.summary_tab)

    panel.model_combo.setCurrentIndex(1)

    assert len(callbacks) == 2
    first_identity, first_callback = callbacks[0]
    second_identity, second_callback = callbacks[1]
    assert first_identity != second_identity

    second_callback(
        _serialized_evaluation_result(
            model_summary=(second_identity, "Selected B model details"),
        )
    )
    assert panel.summary_text.toPlainText() == "Selected B model details"

    first_callback(
        _serialized_evaluation_result(
            model_summary=(first_identity, "Stale A model details"),
        )
    )

    assert panel.summary_text.toPlainText() == "Selected B model details"
    assert panel._model_summary_identity == second_identity


def test_evaluation_panel_keeps_empty_model_summary_pending_until_artifact_arrives(
    qtbot,
    monkeypatch,
):
    """An unpublished model artifact is pending, not a terminal load failure."""

    runtime = _install_evaluation_read_side(
        monkeypatch,
        lambda _panel, command, **_kwargs: _serialized_evaluation_result(
            model_summary=(command.summary_identity, "")
            if command.summary_identity is not None
            else None,
            model_summary_status="pending"
            if command.summary_identity is not None
            else None,
        ),
    )

    summaries = iter(("", "Published model details"))

    def fake_execute_async(_panel, command, *, on_result, **_kwargs):
        text = next(summaries)
        on_result(
            _serialized_evaluation_result(
                model_summary=(command.summary_identity, text),
                model_summary_status="ready" if text else "pending",
            )
        )
        return True

    monkeypatch.setattr(
        "XBrainLab.ui.panels.evaluation.panel.execute_application_command_async",
        fake_execute_async,
    )

    panel = _open_evaluation(qtbot, runtime, parent=StudyHost())
    panel.bottom_tabs.setCurrentWidget(panel.summary_tab)

    visible = panel.summary_text.toPlainText()
    assert visible == "Model details are still being prepared..."
    assert "unavailable" not in visible.lower()
    assert "could not be loaded" not in visible.lower()

    summary_identity = _summary_identity(0, 0)
    panel.mark_refresh_dirty()
    panel.update_model_summary(summary_identity)

    assert panel.summary_text.toPlainText() == "Published model details"


def test_evaluation_panel_does_not_sync_load_model_summary_when_worker_unavailable(
    qtbot,
    monkeypatch,
):
    """Model Summary must not block the UI by falling back to sync service calls."""

    runtime, calls = _record_evaluation_queries(monkeypatch)
    monkeypatch.setattr(
        "XBrainLab.ui.panels.evaluation.panel.execute_application_command_async",
        lambda *_args, **_kwargs: False,
    )

    panel = _open_evaluation(qtbot, runtime, parent=StudyHost())
    panel.bottom_tabs.setCurrentWidget(panel.summary_tab)

    assert len(calls) == 1
    assert calls[0] == EvaluateCommand()
    assert "could not start in the background" in panel.summary_text.toPlainText()


def test_evaluation_panel_query_none_fails_closed(
    qtbot,
    monkeypatch,
):
    """An invalid command response must clear the identity catalog."""

    monkeypatch.setattr(
        "XBrainLab.ui.panels.evaluation.panel.execute_application_command",
        lambda *_args, **_kwargs: None,
    )
    panel = _open_evaluation(qtbot, parent=StudyHost())

    assert panel.model_combo.count() == 0
    assert panel.model_combo.isEnabled() is False
    assert panel.model_combo.toolTip() == "No evaluation results available yet."
    assert panel.run_combo.count() == 0


def test_evaluation_panel_rejects_non_identity_combo_state(
    qtbot,
    monkeypatch,
):
    """Foreign combo payloads must not be interpreted as backend objects."""

    panel = EvaluationPanel(parent=StudyHost())
    qtbot.addWidget(panel)
    request_render = MagicMock(
        side_effect=AssertionError("invalid selection must not request a render"),
    )
    monkeypatch.setattr(panel, "_request_evaluation_render", request_render)
    stale_plan = MagicMock(spec=["get_name", "get_plans"])
    panel.model_combo.clear()
    panel.model_combo.addItem("Fold 1: Stale Plan", stale_plan)
    panel.run_combo.clear()
    panel.run_combo.addItem("Average", "average")

    panel.metrics_table.setRowCount(1)
    panel.update_views()

    request_render.assert_not_called()
    assert panel.metrics_table.rowCount() == 0
    assert panel.summary_text.toPlainText() == ""


def test_evaluation_panel_clears_metrics_when_detached_average_is_unavailable(
    qtbot,
    monkeypatch,
):
    """A missing pooled publication must clear the prior run metrics."""

    host = StudyHost()
    qtbot.addWidget(host)
    runtime = _install_evaluation_read_side(
        monkeypatch, second_run_finished=True, host=host
    )

    def render(request):
        if isinstance(request.selection, EvaluationPlanIdentity):
            raise PreconditionError(
                "No finished runs are available for this summary.",
                diagnostics={
                    "evaluation_final_unavailable": True,
                    "retryable": False,
                },
            )
        return _detached_render(request)

    runtime.evaluation_render.render = render

    panel = _open_evaluation(qtbot, parent=host)
    qtbot.waitUntil(
        lambda: panel.metrics_table.rowCount() > 0
        and panel.evaluation_background_work_idle(),
        timeout=1_000,
    )

    average_index = panel.run_combo.findText("Summary")
    assert average_index >= 0
    panel.run_combo.setCurrentIndex(average_index)

    qtbot.waitUntil(
        lambda: panel.metrics_table.rowCount() == 0
        and panel.evaluation_background_work_idle(),
        timeout=1_000,
    )


def test_evaluation_panel_clears_stale_plans_on_new_application_revision(
    qtbot,
    monkeypatch,
):
    """A new application revision clears stale evaluation plan selections."""
    runtime = _install_evaluation_read_side(monkeypatch)
    panel = _open_evaluation(qtbot, runtime)
    assert panel.model_combo.count() == 3
    assert panel.model_combo.itemText(0) == "Fold 1 (Plan A)"

    runtime.execute = lambda *_args, **_kwargs: _serialized_evaluation_result(
        available=False, generation=5
    )
    _publish_revision(runtime, 5)
    qtbot.waitUntil(lambda: panel._last_application_revision == 5)

    assert panel.model_combo.count() == 0
    assert panel.model_combo.isEnabled() is False
    assert panel.model_combo.toolTip() == "No evaluation results available yet."
    assert panel.run_combo.count() == 0


@pytest.mark.parametrize(
    ("generation", "expected_plan", "expected_run"),
    [(4, "Fold 2 (Plan B)", "Summary"), (5, "Fold 1 (Plan A)", "Run 1")],
)
def test_evaluation_selection_survives_revision_only_within_generation(
    qtbot, monkeypatch, generation, expected_plan, expected_run
):
    runtime = _install_evaluation_read_side(monkeypatch, second_run_finished=True)
    panel = _open_evaluation(qtbot, runtime)
    panel.model_combo.setCurrentIndex(1)
    panel.run_combo.setCurrentIndex(panel.run_combo.findText("Summary"))
    assert panel.model_combo.currentText() == "Fold 2 (Plan B)"
    assert panel.run_combo.currentText() == "Summary"

    _publish_revision(runtime, generation, revision=5)
    qtbot.waitUntil(lambda: panel._last_application_revision == 5, timeout=2_000)
    assert panel.model_combo.currentText() == expected_plan
    assert panel.run_combo.currentText() == expected_run


def test_evaluation_panel_adds_a_newly_completed_repeat_on_new_revision(
    qtbot,
    monkeypatch,
):
    """A revision keeps a run identity even when its status label changes."""
    second_run_finished = False

    def execute(*_args, **_kwargs):
        return _serialized_evaluation_result(
            second_run_finished=second_run_finished,
        )

    runtime = _install_evaluation_read_side(monkeypatch, execute)
    panel = _open_evaluation(qtbot, runtime)
    assert panel.run_combo.findText("Run 2") == -1
    target_identity = EvaluationRunIdentity(
        plan=EvaluationPlanIdentity(plan_index=0),
        run_index=1,
    )

    second_run_finished = True
    panel.mark_refresh_dirty()
    panel.update_panel()
    qtbot.waitUntil(lambda: panel.run_combo.count() == 3)
    run_index = next(
        index
        for index in range(panel.run_combo.count())
        if panel.run_combo.itemData(index) == target_identity
    )
    assert panel.run_combo.itemText(run_index) == "Run 2"
