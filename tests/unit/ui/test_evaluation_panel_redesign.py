import threading
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch

import numpy as np
import pytest
from PyQt6.QtCore import QPoint, QRect, QSignalBlocker, Qt, QTimer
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

from tests.unit.ui.evaluation_results import (
    EvaluationResults,
    detached_render,
    evaluation_publication,
    evaluation_result,
    per_class_metrics,
)
from tests.unit.ui.panel_support import forbid_calls
from tests.unit.ui.publication_support import hold_command_queue
from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    EvaluateCommand,
    EvaluationCrossFoldIdentity,
    EvaluationPlanIdentity,
    EvaluationRenderData,
    EvaluationRenderRequest,
    EvaluationRunIdentity,
    EvaluationSummaryIdentity,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.study import Study
from XBrainLab.ui.core.worker import PythonThreadWorker
from XBrainLab.ui.panels.evaluation.confusion_matrix import ConfusionMatrixWidget
from XBrainLab.ui.panels.evaluation.metrics_bar_chart import MetricsBarChartWidget
from XBrainLab.ui.panels.evaluation.metrics_table import MetricsTableWidget
from XBrainLab.ui.panels.evaluation.panel import (
    INFO_SIDEBAR_WIDTH,
    EvaluationPanel,
    _EvaluationRenderJob,
)
from XBrainLab.ui.styles.theme import Theme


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


def _show_evaluation(qtbot, size: tuple[int, int] | None = None):
    panel = EvaluationPanel()
    qtbot.addWidget(panel)
    if size is not None:
        panel.resize(*size)
    with qtbot.waitExposed(panel):
        panel.show()
    return panel


def test_evaluation_panel_layout(qtbot):
    """Test the layout of the redesigned EvaluationPanel."""
    panel = _show_evaluation(qtbot, (1000, 720))

    assert panel.findChild(QSplitter) is None
    groups = panel.findChildren(QGroupBox)
    assert len(groups) >= 2
    assert all(group.title() != "ACTIONS" for group in groups)
    assert panel.findChild(ConfusionMatrixWidget) is panel.matrix_widget
    assert panel.findChild(MetricsBarChartWidget) is panel.bar_chart
    assert panel.findChild(MetricsTableWidget) is panel.metrics_table
    assert isinstance(panel.model_combo, QComboBox)
    assert isinstance(panel.run_combo, QComboBox)
    assert isinstance(panel.chk_percentage, QCheckBox)
    assert hasattr(panel, "evaluation_controls_bar")
    plots_group = next(group for group in groups if group.title() == "EVALUATION PLOTS")
    plots_layout = plots_group.layout()
    assert plots_layout is not None
    assert plots_layout.indexOf(panel.evaluation_controls_bar) < plots_layout.indexOf(
        panel.plot_stack,
    )


def test_evaluation_plots_title_uses_standard_section_tone(qtbot):
    """Evaluation Plots must not be brighter than peer panel section titles."""
    panel = _show_evaluation(qtbot)

    title_color = panel.plots_group.palette().color(QPalette.ColorRole.WindowText)

    assert title_color == QColor(Theme.TEXT_SECONDARY)


def test_evaluation_tabs_do_not_draw_platform_base_line(qtbot):
    panel = EvaluationPanel(parent=None)
    qtbot.addWidget(panel)

    for tabs in (panel.chart_tabs, panel.bottom_tabs):
        bar = tabs.tabBar()
        assert bar is not None and not bar.drawBase()


def _metric_text(table: MetricsTableWidget, row: int, column: int):
    item = table.item(row, column)
    assert item is not None, f"Missing metric at ({row}, {column})"
    return item.text()


def _metric_cells(table: MetricsTableWidget):
    return [
        _metric_text(table, row, column)
        for row in range(table.rowCount())
        for column in range(table.columnCount())
    ]


def _matrix_cells(matrix: ConfusionMatrixWidget):
    assert matrix.fig is not None
    return [text.get_text() for text in matrix.fig.axes[0].texts]


def test_evaluation_metric_views_use_dataset_class_names(qtbot):
    metrics = per_class_metrics()
    class_names = {0: "Left hand", 1: "Right hand"}
    chart = MetricsBarChartWidget()
    table = MetricsTableWidget()
    qtbot.addWidget(chart)
    qtbot.addWidget(table)

    chart.update_plot(metrics, class_names=class_names)
    table.update_data(metrics, class_names=class_names)

    assert chart.ax is not None
    assert [label.get_text() for label in chart.ax.get_xticklabels()] == [
        "Left hand",
        "Right hand",
    ]
    assert _metric_text(table, 0, 0) == "Left hand"
    assert _metric_text(table, 1, 0) == "Right hand"


def test_confusion_matrix_keeps_long_labels_readable_at_minimum_canvas(qtbot):
    widget = ConfusionMatrixWidget()
    qtbot.addWidget(widget)
    widget.resize(180, 217)
    with qtbot.waitExposed(widget):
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
    with qtbot.waitExposed(main_window):
        main_window.show()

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


def _set_toolbar_labels(panel: EvaluationPanel, model: str, run: str, split: str):
    with (
        QSignalBlocker(panel.model_combo),
        QSignalBlocker(panel.run_combo),
        QSignalBlocker(panel.split_combo),
    ):
        panel.model_combo.addItem(model, EvaluationPlanIdentity(0))
        panel.run_combo.addItem(
            run, EvaluationRunIdentity(EvaluationPlanIdentity(0), 0)
        )
        panel.split_combo.addItem(split, split.lower())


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
    _set_toolbar_labels(panel, long_model, long_run, "Validation")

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
    model_label = "Fold 2 (EEGNet with constrained assistant dock width)"
    _set_toolbar_labels(
        panel, model_label, "Run 2 — long descriptive result label", "Test"
    )

    panel.setFixedWidth(640)
    panel.resize(640, 620)
    with qtbot.waitExposed(panel):
        panel.show()
    qtbot.waitUntil(panel.evaluation_controls_bar.is_wrapped)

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
    panel = _show_evaluation(qtbot, (760, 700))

    chart_tabs = panel.findChild(QTabWidget, "EvaluationChartTabs")

    assert chart_tabs is not None
    assert chart_tabs.isVisible()
    assert chart_tabs.count() == 2
    assert chart_tabs.currentWidget() is panel.matrix_widget
    assert panel.matrix_widget.width() >= 400

    panel.resize(1280, 760)
    qtbot.waitUntil(panel.bar_chart.isVisible)

    assert chart_tabs.isVisible() is False
    assert panel.matrix_widget.isVisible()
    assert panel.bar_chart.isVisible()


def test_evaluation_keeps_data_summary_in_fixed_right_sidebar_across_widths(
    qtbot,
):
    panel = _show_evaluation(qtbot, (760, 700))

    def assert_sidebar():
        assert panel.info_panel.parentWidget() is panel.right_panel
        assert panel.right_layout.indexOf(panel.info_panel) == 0
        assert panel.right_panel.isVisible()

    assert_sidebar()
    plots_group = next(
        group
        for group in panel.findChildren(QGroupBox)
        if group.title() == "EVALUATION PLOTS"
    )
    assert plots_group.height() > panel.bottom_tabs.height()
    initial_width = plots_group.width()
    panel.resize(1000, 720)
    qtbot.waitUntil(lambda: plots_group.width() > initial_width)
    assert_sidebar()


def test_evaluation_compact_summary_moves_into_results_tabs(qtbot):
    """Extremely narrow content keeps both the plot and summary readable."""
    panel = _show_evaluation(qtbot, (440, 520))

    assert panel.right_panel.isHidden()
    assert panel.chart_tabs.indexOf(panel.info_panel) >= 0
    assert panel.matrix_widget.width() >= 360

    panel.resize(760, 700)
    qtbot.waitUntil(panel.right_panel.isVisible)

    assert panel.chart_tabs.indexOf(panel.info_panel) == -1
    assert panel.info_panel.parentWidget() is panel.right_panel
    assert panel.right_panel.isVisible()
    assert panel.right_panel.width() == INFO_SIDEBAR_WIDTH
    assert panel.contentsRect().contains(panel.right_panel.geometry())
    assert not panel.left_widget.geometry().intersects(panel.right_panel.geometry())


def test_evaluation_preserves_readable_plot_height_at_product_minimum(qtbot):
    panel = _show_evaluation(qtbot, (440, 470))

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
    qtbot.waitUntil(panel.bottom_tabs.isVisible)

    assert panel.bottom_tabs.isVisible()
    assert panel.chart_tabs.count() == 2
    assert panel.bottom_tabs.indexOf(panel.metrics_tab) == 0
    assert panel.bottom_tabs.indexOf(panel.summary_tab) == 1
    assert panel.info_panel.parentWidget() is panel.right_panel


@pytest.fixture
def table(qtbot):
    table = MetricsTableWidget()
    qtbot.addWidget(table)
    return table


def test_metrics_table_selection_uses_dark_theme(table):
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


def test_metrics_table_has_no_initial_selection_after_refresh(table):
    metrics = per_class_metrics()
    del metrics["macro_avg"]
    table.update_data(metrics)

    assert table.selectedItems() == []
    assert table.currentRow() == -1


def test_metrics_table_fits_small_result_without_empty_viewport(qtbot, table):
    values = per_class_metrics()[0]
    table.update_data(
        {index: values.copy() for index in range(4)}
        | {"macro_avg": dict(values, support=40)}
    )
    with qtbot.waitExposed(table):
        table.show()

    viewport = table.viewport()
    scrollbar = table.verticalScrollBar()
    last = table.item(table.rowCount() - 1, 0)
    assert viewport is not None and scrollbar is not None and last is not None
    last_row = table.visualItemRect(last)
    unused_height = viewport.height() - last_row.bottom()

    assert last_row.isValid()
    assert viewport.rect().contains(last_row)
    assert not scrollbar.isVisible()
    assert unused_height <= 4


def test_metrics_table_sets_dark_background_on_every_metric_cell(table):
    table.update_data(per_class_metrics())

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


def _open_evaluation(qtbot, service=None, *, parent=None):
    panel = (
        service.panel(parent) if service is not None else EvaluationPanel(parent=parent)
    )
    qtbot.addWidget(panel)
    panel.update_panel()
    return panel


def _summary_identity(plan_index, run_index):
    plan = EvaluationPlanIdentity(plan_index)
    return EvaluationSummaryIdentity(
        plan=plan, run=EvaluationRunIdentity(plan, run_index)
    )


def test_evaluation_panel_logic_uses_detached_identity_bound_render(
    qtbot,
):
    """The panel stores identities and renders only detached publication data."""
    runtime = EvaluationResults()
    calls = runtime.commands
    main_thread_id = threading.get_ident()
    render_thread_ids = runtime.thread_ids
    panel = _open_evaluation(qtbot, runtime)
    qtbot.waitUntil(lambda: panel.metrics_table.rowCount() == 3, timeout=1_000)

    assert panel.model_combo.count() == 3
    assert panel.model_combo.itemText(0) == "Fold 1 (Plan A)"
    assert isinstance(panel.model_combo.itemData(0), EvaluationPlanIdentity)
    assert panel.run_combo.count() == 1
    assert panel.run_combo.itemText(0) == "Run 1"
    assert isinstance(panel.run_combo.itemData(0), EvaluationRunIdentity)
    assert panel.metrics_table.rowCount() == 3
    assert _metric_text(panel.metrics_table, 0, 0) == "Left hand"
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

    chart = panel.bar_chart
    with patch.object(chart, "update_plot", wraps=chart.update_plot) as redraw:
        panel.run_combo.setCurrentIndex(1)
    assert panel.metrics_table.rowCount() == 0
    redraw.assert_called_with({})
    assert chart.ax is not None
    assert [text.get_text() for text in chart.ax.texts] == ["No Data Available"]

    panel.model_combo.setCurrentIndex(1)
    assert panel.model_combo.currentData() == EvaluationPlanIdentity(plan_index=1)
    assert panel.run_combo.count() == 1


def _record_selection_requests(qtbot, *, second_run_finished=False):
    runtime = EvaluationResults(second_run_finished=second_run_finished)
    return _open_evaluation(qtbot, runtime), runtime.requests


def _wait_for_cross_fold(
    qtbot, panel: EvaluationPanel, requests: list[EvaluationRenderRequest], *, run=None
):
    def matches(request: EvaluationRenderRequest):
        selection = request.selection
        return isinstance(selection, EvaluationCrossFoldIdentity) and (
            run is None or selection.run_index == run
        )

    qtbot.waitUntil(lambda: bool(requests) and matches(requests[-1]))
    qtbot.waitUntil(
        lambda: panel._evaluation_render is not None
        and matches(panel._evaluation_render.request)
    )


def test_evaluation_panel_exposes_explicit_cross_fold_summary(
    qtbot,
):
    panel, requests = _record_selection_requests(
        qtbot,
    )
    panel.model_combo.setCurrentIndex(2)
    _wait_for_cross_fold(qtbot, panel, requests)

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
) -> None:
    runtime = EvaluationResults(fold_set_count=1, ready_fold_set_count=1)
    runtime.publication = evaluation_publication(trainer_identity="trainer-1")
    requests = runtime.requests
    panel = _open_evaluation(qtbot, runtime)
    panel.model_combo.setCurrentIndex(panel.model_combo.findText("All Folds"))
    qtbot.waitUntil(
        lambda: bool(requests)
        and isinstance(requests[-1].selection, EvaluationCrossFoldIdentity)
    )
    first_round_identity = panel.run_combo.currentData()
    assert isinstance(first_round_identity, EvaluationCrossFoldIdentity)

    for generation, ready_sets in [(5, 1), (6, 2)]:
        runtime.catalog.update(fold_set_count=2, ready_fold_set_count=ready_sets)
        runtime.publish(
            evaluation_publication(generation=generation, trainer_identity="trainer-1")
        )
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

    runtime.publish(evaluation_publication(generation=7, trainer_identity="trainer-2"))

    qtbot.waitUntil(
        lambda: panel._application_generation == 7
        and panel.model_combo.currentText() == "Fold 1 (Plan A)",
        timeout=1_000,
    )


def test_all_folds_preparation_keeps_gui_responsive_and_drops_stale_result(qtbot):
    """Change selection on the GUI loop while the aggregate is still held."""
    rendered_summaries = []
    with _blocked_fold(qtbot, visible=False) as (panel, runtime, operation_id):
        update = panel.matrix_widget.update_plot

        def record_render(data, *args, **kwargs):
            if data is not None:
                rendered_summaries.append(data.summary_identity)
            return update(data, *args, **kwargs)

        panel.matrix_widget.update_plot = record_render
        QTimer.singleShot(0, lambda: panel.model_combo.setCurrentIndex(0))
        qtbot.waitUntil(lambda: panel.model_combo.currentIndex() == 0, timeout=1000)
        assert (
            panel.evaluation_background_work_snapshot()["operation_id"] == operation_id
        )
        assert runtime.thread_ids[-1] != threading.get_ident()

    assert (
        sum(
            isinstance(request.selection, EvaluationCrossFoldIdentity)
            for request in runtime.requests
        )
        == 1
    )
    assert panel.model_combo.currentText() == "Fold 1 (Plan A)"
    assert rendered_summaries and all(
        identity is not None for identity in rendered_summaries
    )
    assert panel._evaluation_render is not None
    assert not isinstance(
        panel._evaluation_render.request.selection, EvaluationCrossFoldIdentity
    )


@contextmanager
def _blocked_fold(qtbot, *, host=None, visible=True):
    runtime = EvaluationResults()
    started = threading.Event()
    release = threading.Event()

    def blocking_render(request):
        if isinstance(request.selection, EvaluationCrossFoldIdentity):
            started.set()
            assert release.wait(timeout=2.0)
        return detached_render(request)

    runtime.render = blocking_render

    panel = runtime.panel(host)
    if host is not None:
        host.setCentralWidget(panel)
    qtbot.addWidget(host or panel)
    if visible:
        (host or panel).show()
    panel.update_panel()
    try:
        panel.model_combo.setCurrentIndex(panel.model_combo.findText("All Folds"))
        qtbot.waitUntil(started.is_set, timeout=1_000)
        operation_id = panel.evaluation_background_work_snapshot()["operation_id"]
        assert isinstance(operation_id, str) and operation_id
        yield panel, runtime, operation_id
    finally:
        release.set()
        qtbot.waitUntil(panel.evaluation_background_work_idle, timeout=1_000)
        assert runtime.service.owned_work.active_snapshots() == ()


def _wait_for_replacement(qtbot, panel, previous_id):
    qtbot.waitUntil(
        lambda: panel._evaluation_render is not None
        and panel._evaluation_render.operation_id != previous_id,
        timeout=1_000,
    )


@pytest.mark.parametrize("action", ["cancel", "close", "cancel_close"])
def test_all_folds_retains_cancelled_worker_until_terminal_cleanup(qtbot, action):
    with _blocked_fold(qtbot, visible=action != "cancel_close") as (
        panel,
        runtime,
        operation_id,
    ):
        assert panel.evaluation_background_work_snapshot() == {
            "idle": False,
            "remaining_workers": 1,
            "alive_workers": 1,
            "operation_id": operation_id,
        }
        assert not hasattr(panel, "btn_cancel_evaluation")
        if action == "cancel":
            panel.cancel_evaluation_render()
        elif action == "close":
            panel.close()
        else:
            panel.begin_evaluation_render_shutdown()

        assert (
            runtime.service.get_owned_operation(operation_id).cancel_requested is True
        )
        assert not panel.evaluation_background_work_idle()
        if action == "cancel_close":
            panel.cancel_evaluation_render_shutdown()
            assert (
                panel._render_job is not None and panel._render_job.pending is not None
            )

    assert panel.evaluation_background_work_idle()
    if action == "close":
        return
    if action == "cancel":
        runtime.render = detached_render
        panel.update_views()
    _wait_for_replacement(qtbot, panel, operation_id)
    assert panel.evaluation_background_work_idle()
    render = panel._evaluation_render
    assert render is not None
    assert render.generation == 4
    assert render.training_boundary.token.generation == 9
    assert render.split_specification_fingerprint == "split-specification-sha256"
    assert render.split_epoch_revision == 12
    np.testing.assert_equal(render.data.outputs, [[0.9, 0.1], [0.2, 0.8]])
    assert _metric_text(panel.metrics_table, 0, 0) == "Left hand"
    assert _metric_text(panel.metrics_table, 0, 4) == "20"
    assert runtime.service.owned_work.active_snapshots() == ()


def test_all_folds_internal_operation_does_not_claim_product_status_surface(
    qtbot,
) -> None:
    host = QMainWindow()
    with _blocked_fold(qtbot, host=host):
        status_bar = host.statusBar()
        assert status_bar is not None
        assert status_bar.property("operationId") is None


def test_all_folds_worker_requeues_active_request_after_discarded_result(
    qtbot,
    monkeypatch,
):
    panel, request, job = _active_evaluation_render(
        qtbot,
        selection=EvaluationCrossFoldIdentity(
            tuple(EvaluationRunIdentity(EvaluationPlanIdentity(i), 0) for i in range(2))
        ),
    )
    different_request = replace(request, split="validation")

    current = different_request
    monkeypatch.setattr(panel, "_current_evaluation_render_request", lambda: current)
    panel._on_evaluation_render_ready(job, detached_render(request))
    assert panel._render_job is job and job.result_seen is True
    assert panel._evaluation_render is None

    panel._request_evaluation_render(request)

    assert panel._render_job is job and job.pending == request

    current = request
    submissions = []
    monkeypatch.setattr(panel, "_request_evaluation_render", submissions.append)
    panel._on_evaluation_render_finished(job)

    assert submissions == [request]


def test_previous_evaluation_worker_cannot_publish_or_release_replacement(
    qtbot, monkeypatch
):
    panel, request, old = _active_evaluation_render(
        qtbot,
    )
    monkeypatch.setattr(panel, "_current_evaluation_render_request", lambda: request)
    panel._render_job = current = replace(
        old,
        worker=PythonThreadWorker(detached_render, request, name="replacement"),
        operation_id="replacement",
    )
    panel._on_evaluation_render_ready(old, detached_render(request))
    panel._on_evaluation_render_error(old, (RuntimeError, RuntimeError("stale"), ""))
    panel._on_evaluation_render_finished(old)
    assert not current.result_seen
    assert panel._evaluation_render is None
    assert panel._render_job is current
    panel._on_evaluation_render_finished(current)
    assert panel.evaluation_background_work_idle()


def _active_evaluation_render(qtbot, *, selection=None):
    runtime = EvaluationResults()
    panel = runtime.panel()
    qtbot.addWidget(panel)
    request = EvaluationRenderRequest(
        publication_generation=4,
        selection=selection or EvaluationPlanIdentity(0),
        trainer_identity="trainer-1",
        split_specification_fingerprint="split-specification-sha256",
        split_epoch_revision=12,
    )
    worker = PythonThreadWorker(detached_render, request, name="active-render")
    panel._render_job = _EvaluationRenderJob(worker, request, "active-render")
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
    panel, request, job = _active_evaluation_render(
        qtbot,
    )
    current = replace(request, **changes)
    monkeypatch.setattr(panel, "_current_evaluation_render_request", lambda: current)
    render = detached_render(request)
    # A later redraw could clear a wrongly admitted result.
    with patch.object(panel, "update_views") as redraw:
        panel._on_evaluation_render_ready(job, render)
        assert panel._evaluation_render is (render if accepted else None)
        assert redraw.call_count == int(accepted)
    panel._on_evaluation_render_finished(job)
    assert panel.evaluation_background_work_idle()
    assert panel._evaluation_render is (render if accepted else None)


def test_cross_fold_run_selector_keeps_repeats_separate(
    qtbot,
) -> None:
    panel, requests = _record_selection_requests(qtbot, second_run_finished=True)
    panel.model_combo.setCurrentIndex(2)
    assert [
        panel.run_combo.itemText(index) for index in range(panel.run_combo.count())
    ] == ["Run 1", "Run 2"]

    panel.run_combo.setCurrentIndex(1)
    _wait_for_cross_fold(qtbot, panel, requests, run=1)

    selection = requests[-1].selection
    assert isinstance(selection, EvaluationCrossFoldIdentity)
    assert selection.run_index == 1
    assert {member.run_index for member in selection.members} == {1}


def test_evaluation_split_selector_requests_and_renders_the_exact_split(
    qtbot,
):
    panel, requests = _record_selection_requests(
        qtbot,
    )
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
    assert _metric_text(panel.metrics_table, 0, 4) == "30"
    assert panel._evaluation_render is not None
    assert panel._evaluation_render.data.evaluation_split == "training"


def test_aggregate_offers_only_splits_saved_for_every_finished_run(
    qtbot,
):
    runtime = EvaluationResults(second_run_finished=True, second_run_splits=("test",))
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
    assert panel._evaluation_render is not None
    assert panel._evaluation_render.data.evaluation_split == "test"


def test_evaluation_selectors_hide_incomplete_runs_and_folds(
    qtbot,
):
    """Only backend-complete results may enter Evaluation selectors."""

    result = evaluation_result()
    plans = result.diagnostics["plans"]

    def mark_incomplete(plan):
        plan["finished_run_count"] = 0
        for run in plan["runs"]:
            run.update(finished=False, evaluation_split=None, evaluation_splits=[])

    mark_incomplete(plans[1])
    result.diagnostics["cross_fold_choices"] = []

    runtime = EvaluationResults(query=lambda _: result)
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


def _rendered_evaluation_panel(qtbot, runtime):
    panel = _open_evaluation(qtbot, runtime)
    qtbot.waitUntil(
        lambda: panel._evaluation_render is not None
        and panel.evaluation_background_work_idle(),
        timeout=1_000,
    )
    return panel


def test_invalid_evaluation_selection_clears_cached_split_render(
    qtbot,
):
    panel = _rendered_evaluation_panel(qtbot, EvaluationResults())
    panel.run_combo.setCurrentIndex(1)

    assert panel._evaluation_render is None
    with forbid_calls(panel.matrix_widget, "update_plot"):
        panel.chk_percentage.setChecked(True)


def test_show_percentages_redraws_only_the_confusion_matrix(
    qtbot,
):
    panel = _rendered_evaluation_panel(qtbot, EvaluationResults())
    matrix = panel.matrix_widget
    with (
        patch.object(matrix, "update_plot", wraps=matrix.update_plot) as redraw,
        forbid_calls(panel.metrics_table, "update_data"),
        forbid_calls(panel.bar_chart, "update_plot"),
    ):
        panel.chk_percentage.setChecked(True)

    redraw.assert_called_once()
    assert _matrix_cells(matrix) == [
        "100.0%",
        "0.0%",
        "0.0%",
        "100.0%",
    ]


@pytest.mark.parametrize("delivery", ["notification", "queued"])
def test_noop_publication_keeps_visible_matrix_percentage_toggle_working(
    qtbot,
    delivery,
):
    runtime = EvaluationResults()
    panel = _rendered_evaluation_panel(qtbot, runtime)
    metrics = _metric_cells(panel.metrics_table)
    request_count = len(runtime.requests)
    old_publication = runtime.get_view_publication()
    current = replace(
        old_publication,
        generation=old_publication.generation + 1,
        revision=old_publication.revision + 1,
    )
    runtime.publication = current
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
        assert _matrix_cells(panel.matrix_widget) == expected_cells
        assert _metric_cells(panel.metrics_table) == metrics
    assert len(runtime.requests) == request_count


def test_evaluation_panel_blocks_non_held_out_render_without_retrying(
    qtbot,
):
    def unavailable_render(*_args, **_kwargs):
        raise PreconditionError(
            "Training-split metrics are diagnostics, not final evaluation.",
            diagnostics={
                "evaluation_final_unavailable": True,
                "retryable": False,
            },
        )

    runtime = EvaluationResults()
    runtime.render = unavailable_render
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
    qtbot.waitUntil(panel.evaluation_background_work_idle, timeout=1_000)
    assert len(runtime.requests) == 1
    assert panel.bottom_tabs.isVisible() is False
    assert panel.split_combo.currentData() == "test"


def test_evaluation_panel_fails_closed_when_application_query_is_blocked(qtbot):
    """A blocked summary must not leave stale Evaluation selections visible."""

    panel = _open_evaluation(qtbot, parent=StudyHost())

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
):
    """Navigation refreshes should not rerun the expensive evaluation query."""

    runtime = EvaluationResults(available=False)
    calls = runtime.commands
    panel = _open_evaluation(qtbot, runtime)
    panel.update_panel()

    assert len(calls) == 1
    assert isinstance(calls[0], EvaluateCommand)
    assert calls[0] == EvaluateCommand()

    panel.mark_refresh_dirty()
    panel.update_panel()

    assert len(calls) == 2


@pytest.mark.parametrize("repeated", [False, True])
def test_evaluation_recovers_after_training_advances_during_catalog_read(
    qtbot, repeated
):
    from XBrainLab.backend.application.results import rejected_precondition

    def finish_job(command):
        assert command == EvaluateCommand()
        runtime.publication = evaluation_publication(
            generation=runtime.publication.generation + 1
        )
        if not repeated:
            runtime.query = None
        return rejected_precondition(
            command_name=command.name.value,
            message="Workflow state changed",
            state=runtime.publication.state,
            diagnostics={"stale_publication": True},
        )

    runtime = EvaluationResults(query=finish_job)
    panel = _open_evaluation(qtbot, runtime)
    assert runtime.generations == [4, 5]
    if repeated:
        assert panel.model_combo.count() == panel.run_combo.count() == 0
        assert not runtime.requests
        runtime.query = None
        panel.update_panel()
        assert runtime.generations == [4, 5, 6]

    qtbot.waitUntil(panel.evaluation_background_work_idle)
    assert panel.run_combo.count() > 0
    assert panel.metrics_table.rowCount() > 0
    assert [r.publication_generation for r in runtime.requests] == [
        runtime.publication.generation
    ]


def test_evaluation_panel_rejects_catalog_when_publication_generation_changes(
    qtbot,
):
    """Catalog identities must never be rebound to a newer publication."""

    def replace_publication(_command):
        runtime.publication = evaluation_publication(generation=5)
        return evaluation_result(generation=4)

    runtime = EvaluationResults(query=replace_publication)
    panel = _open_evaluation(qtbot, runtime)

    assert runtime.commands == [EvaluateCommand()]
    assert panel._application_generation is None
    assert panel._evaluation_summary is None
    assert panel._application_summary_dirty is True
    assert panel.model_combo.count() == 0
    assert panel.model_combo.toolTip() == (
        "Evaluation results are temporarily unavailable."
    )


def _open_summary_panel(qtbot, runtime):
    panel = runtime.panel()
    panel.resize(1000, 720)
    qtbot.addWidget(panel)
    with qtbot.waitExposed(panel):
        panel.show()
    panel.update_panel()
    qtbot.waitUntil(panel.evaluation_background_work_idle)
    return panel


def test_evaluation_panel_requests_identity_bound_model_summary(qtbot):
    """Model-summary requests carry only the selected stable identity."""

    runtime = EvaluationResults(
        summary=lambda: "Service run 1 summary", second_run_finished=True
    )
    calls = runtime.commands
    panel = _open_summary_panel(qtbot, runtime)

    assert panel.model_combo.count() == 3
    assert panel.model_combo.itemText(0) == "Fold 1 (Plan A)"
    assert (
        panel.summary_text.toPlainText() == "Open Model Summary to load model details."
    )
    assert calls[0] == EvaluateCommand()

    panel.bottom_tabs.setCurrentWidget(panel.summary_tab)

    qtbot.waitUntil(lambda: panel._model_summary_identity == _summary_identity(0, 0))
    assert calls[-1] == EvaluateCommand(summary_identity=_summary_identity(0, 0))
    assert panel.summary_text.toPlainText() == "Service run 1 summary"

    panel.model_combo.setCurrentIndex(1)
    qtbot.waitUntil(lambda: panel._model_summary_identity == _summary_identity(1, 0))
    panel.run_combo.setCurrentIndex(1)
    qtbot.waitUntil(lambda: panel._model_summary_identity == _summary_identity(1, 1))

    assert calls[-1] == EvaluateCommand(summary_identity=_summary_identity(1, 1))


@pytest.mark.parametrize("reselect", [False, True], ids=["A-B", "A-B-A"])
def test_evaluation_panel_ignores_reversed_stale_model_summary_callback(
    qtbot,
    monkeypatch,
    reselect,
):
    """A late A callback must not replace the selected B model summary."""

    runtime = EvaluationResults()
    queue = hold_command_queue(monkeypatch)
    panel = _open_evaluation(qtbot, runtime, parent=StudyHost())
    panel.bottom_tabs.setCurrentWidget(panel.summary_tab)

    panel.model_combo.setCurrentIndex(1)

    # Repainting the selected Fold while its summary is pending shares one read.
    panel.update_views()
    first, second = queue
    first_identity = first.command.summary_identity
    second_identity = second.command.summary_identity
    assert first_identity != second_identity

    stale = evaluation_result(model_summary=(first_identity, "Stale A model details"))
    if reselect:
        panel.model_combo.setCurrentIndex(0)
        _, _, current = queue
        assert current.command.summary_identity == first_identity
        first.on_result(stale)
        assert panel.summary_text.toPlainText() == "Loading model details..."
        second.on_result(evaluation_result(model_summary=(second_identity, "Stale B")))
        assert panel.summary_text.toPlainText() == "Loading model details..."
        expected = "Selected A model details"
    else:
        current = second
        expected = "Selected B model details"
    identity = current.command.summary_identity
    current.on_result(evaluation_result(model_summary=(identity, expected)))
    assert panel.summary_text.toPlainText() == expected
    first.on_result(stale)
    assert panel.summary_text.toPlainText() == expected
    assert panel._model_summary_identity == identity


def test_evaluation_panel_keeps_empty_model_summary_pending_until_artifact_arrives(
    qtbot,
):
    """An unpublished model artifact is pending, not a terminal load failure."""

    summaries = iter(("", "Published model details"))
    runtime = EvaluationResults(summary=lambda: next(summaries))
    panel = _open_summary_panel(qtbot, runtime)
    panel.bottom_tabs.setCurrentWidget(panel.summary_tab)

    qtbot.waitUntil(lambda: panel._model_summary_status == "pending")
    visible = panel.summary_text.toPlainText()
    assert visible == "Model details are still being prepared..."
    assert "unavailable" not in visible.lower()
    assert "could not be loaded" not in visible.lower()

    summary_identity = _summary_identity(0, 0)
    panel.mark_refresh_dirty()
    panel.update_model_summary(summary_identity)
    qtbot.waitUntil(lambda: panel._model_summary_status == "ready")
    assert (
        runtime.commands[-2:]
        == [EvaluateCommand(summary_identity=summary_identity)] * 2
    )
    assert panel.summary_text.toPlainText() == "Published model details"


def test_evaluation_panel_does_not_sync_load_model_summary_when_worker_unavailable(
    qtbot,
    monkeypatch,
):
    """Model Summary must not block the UI by falling back to sync service calls."""

    runtime = EvaluationResults()
    calls = runtime.commands
    monkeypatch.setattr(
        "XBrainLab.ui.panels.evaluation.panel.execute_application_command_async",
        lambda *_args, **_kwargs: False,
    )

    panel = _open_evaluation(qtbot, runtime, parent=StudyHost())
    panel.bottom_tabs.setCurrentWidget(panel.summary_tab)

    assert len(calls) == 1
    assert calls[0] == EvaluateCommand()
    assert "could not start in the background" in panel.summary_text.toPlainText()


def _assert_empty_catalog(panel: EvaluationPanel):
    assert panel.model_combo.count() == 0
    assert panel.model_combo.isEnabled() is False
    assert panel.model_combo.toolTip() == "No evaluation results available yet."
    assert panel.run_combo.count() == 0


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

    _assert_empty_catalog(panel)


def test_evaluation_panel_rejects_non_identity_combo_state(
    qtbot,
    monkeypatch,
):
    """Foreign combo payloads must not be interpreted as backend objects."""

    panel = EvaluationPanel(parent=StudyHost())
    qtbot.addWidget(panel)
    submissions = []
    monkeypatch.setattr(panel, "_request_evaluation_render", submissions.append)

    class StalePlan:
        def get_name(self):
            pytest.fail("Foreign plan name was read")

        def get_plans(self):
            pytest.fail("Foreign plan contents were read")

    stale_plan = StalePlan()
    panel.model_combo.clear()
    panel.model_combo.addItem("Fold 1: Stale Plan", stale_plan)
    panel.run_combo.clear()
    panel.run_combo.addItem("Average", "average")

    panel.metrics_table.setRowCount(1)
    panel.update_views()

    assert submissions == []
    assert panel.metrics_table.rowCount() == 0
    assert panel.summary_text.toPlainText() == ""


def test_evaluation_panel_clears_metrics_when_detached_average_is_unavailable(
    qtbot,
):
    """A missing pooled publication must clear the prior run metrics."""

    host = StudyHost()
    qtbot.addWidget(host)
    runtime = EvaluationResults(second_run_finished=True, study=host.study)

    def render(request):
        if isinstance(request.selection, EvaluationPlanIdentity):
            raise PreconditionError(
                "No finished runs are available for this summary.",
                diagnostics={
                    "evaluation_final_unavailable": True,
                    "retryable": False,
                },
            )
        return detached_render(request)

    runtime.render = render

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
):
    """A new application revision clears stale evaluation plan selections."""
    runtime = EvaluationResults()
    panel = _open_evaluation(qtbot, runtime)
    assert panel.model_combo.count() == 3
    assert panel.model_combo.itemText(0) == "Fold 1 (Plan A)"

    runtime.catalog["available"] = False
    runtime.publish(evaluation_publication(generation=5))
    qtbot.waitUntil(lambda: panel._last_application_revision == 5)

    _assert_empty_catalog(panel)


@pytest.mark.parametrize(
    ("generation", "expected_plan", "expected_run"),
    [(4, "Fold 2 (Plan B)", "Summary"), (5, "Fold 1 (Plan A)", "Run 1")],
)
def test_evaluation_selection_survives_revision_only_within_generation(
    qtbot, generation, expected_plan, expected_run
):
    runtime = EvaluationResults(second_run_finished=True)
    panel = _open_evaluation(qtbot, runtime)
    panel.model_combo.setCurrentIndex(1)
    panel.run_combo.setCurrentIndex(panel.run_combo.findText("Summary"))
    assert panel.model_combo.currentText() == "Fold 2 (Plan B)"
    assert panel.run_combo.currentText() == "Summary"

    runtime.publish(evaluation_publication(generation=generation, revision=5))
    qtbot.waitUntil(lambda: panel._last_application_revision == 5, timeout=2_000)
    assert panel.model_combo.currentText() == expected_plan
    assert panel.run_combo.currentText() == expected_run


def test_evaluation_panel_adds_a_newly_completed_repeat_on_new_revision(
    qtbot,
):
    """A revision keeps a run identity even when its status label changes."""
    runtime = EvaluationResults(second_run_finished=False)
    panel = _open_evaluation(qtbot, runtime)
    assert panel.run_combo.findText("Run 2") == -1
    target_identity = EvaluationRunIdentity(
        plan=EvaluationPlanIdentity(plan_index=0),
        run_index=1,
    )

    runtime.catalog["second_run_finished"] = True
    panel.mark_refresh_dirty()
    panel.update_panel()
    qtbot.waitUntil(lambda: panel.run_combo.count() == 3)
    run_index = next(
        index
        for index in range(panel.run_combo.count())
        if panel.run_combo.itemData(index) == target_identity
    )
    assert panel.run_combo.itemText(run_index) == "Run 2"
