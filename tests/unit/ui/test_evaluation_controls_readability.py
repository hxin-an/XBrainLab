"""User-visible Evaluation selector and table layout regressions."""

from dataclasses import replace

import numpy as np
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QScrollArea, QVBoxLayout, QWidget

from tests.unit.ui.button_pixels import assert_result_popup
from tests.unit.ui.panel_support import table_item
from tests.unit.ui.test_evaluation_panel_redesign import (
    _detached_render,
    _evaluation_panel,
    _install_evaluation_read_side,
)
from XBrainLab.backend.application import EvaluationPlanIdentity
from XBrainLab.ui.panels.evaluation.panel import EvaluationPanel


@pytest.fixture
def panel_parent(qtbot):
    parent = QWidget()

    def close_panel(host):
        panel = host.findChild(EvaluationPanel)
        if panel is not None:
            panel.close()

    qtbot.addWidget(parent, before_close_func=close_panel)
    return parent


def test_long_labels_use_full_width_chart_tabs_and_restore_parallel_layout(
    qtbot, motor_imagery_names, monkeypatch, panel_parent
):
    runtime = _install_evaluation_read_side(monkeypatch, second_run_finished=True)
    names = motor_imagery_names

    def render(request):
        result = _detached_render(request)
        return replace(
            result,
            data=replace(
                result.data,
                labels=np.arange(4),
                outputs=np.eye(4),
                class_labels=names,
                metrics={
                    i: {"precision": 0.8, "recall": 0.7, "f1-score": 0.75, "support": 1}
                    for i in names
                },
            ),
        )

    monkeypatch.setattr(runtime.evaluation_render, "render", render)
    parent = panel_parent
    panel = _evaluation_panel(runtime, parent)
    layout = QVBoxLayout(parent)
    layout.addWidget(panel)
    parent.resize(1280, 920)
    parent.show()
    panel.update_panel()
    qtbot.waitUntil(
        lambda: panel._charts_are_tabbed and panel.metrics_table.rowCount() == 4
    )
    assert panel.chart_tabs.currentWidget() is panel.matrix_widget
    assert panel.matrix_widget.width() > 750
    matrix_scroll = panel.matrix_widget.findChild(QScrollArea)
    assert matrix_scroll is not None
    horizontal = matrix_scroll.horizontalScrollBar()
    vertical = matrix_scroll.verticalScrollBar()
    assert horizontal is not None and vertical is not None
    qtbot.waitUntil(lambda: vertical.maximum() == 0)
    assert horizontal.maximum() == 0
    original_selection = panel.run_combo.currentData()
    panel.chart_tabs.setCurrentWidget(panel.bar_chart)
    assert panel.bar_chart.isVisible()
    for width in (1500, 1600):
        parent.resize(width, 920)
        QApplication.processEvents()
        qtbot.waitUntil(lambda: panel._charts_are_tabbed)
        panel.chart_tabs.setCurrentWidget(panel.matrix_widget)
        qtbot.waitUntil(lambda: horizontal.maximum() == 0)
    parent.resize(1800, 920)
    qtbot.waitUntil(lambda: not panel._charts_are_tabbed)
    assert panel.matrix_widget.isVisible() and panel.bar_chart.isVisible()
    parent.resize(1280, 920)
    qtbot.waitUntil(lambda: panel._charts_are_tabbed)
    assert panel.run_combo.currentData() == original_selection
    assert panel.matrix_widget.canvas is not None
    assert panel.matrix_widget.fig is not None
    panel.matrix_widget.canvas.draw()
    bounds = panel.matrix_widget.fig.axes[0].get_window_extent()
    assert abs(bounds.width - bounds.height) < 1


@pytest.mark.parametrize("second_finished", [False, True])
def test_summary_requires_multiple_completed_runs(
    qtbot, monkeypatch, second_finished, panel_parent
):
    runtime = _install_evaluation_read_side(
        monkeypatch, second_run_finished=second_finished
    )
    parent = panel_parent
    panel = _evaluation_panel(runtime, parent)
    panel.update_panel()
    qtbot.waitUntil(panel.evaluation_background_work_idle, timeout=2000)
    expected = ["Run 1", "Run 2", "Summary"] if second_finished else ["Run 1"]
    assert [
        panel.run_combo.itemText(i) for i in range(panel.run_combo.count())
    ] == expected
    if second_finished:
        assert panel.run_combo.itemData(2) == EvaluationPlanIdentity(plan_index=0)


@pytest.fixture
def panel(qtbot):
    panel = EvaluationPanel()
    qtbot.addWidget(panel)
    return panel


def test_many_metric_rows_scroll_without_stealing_plot_height(panel):
    panel.resize(1280, 760)
    panel.show()
    metric = {"precision": 0.8, "recall": 0.7, "f1-score": 0.75, "support": 10}
    panel.metrics_table.update_data(dict.fromkeys(range(3), metric))
    QApplication.processEvents()
    initial_plot_height = panel.plots_group.height()
    panel.metrics_table.update_data(dict.fromkeys(range(40), metric))
    QApplication.processEvents()
    assert panel.plots_group.height() >= initial_plot_height - 2
    assert panel.plots_group.height() > panel.bottom_tabs.height()
    table = panel.metrics_table
    scrollbar = table.verticalScrollBar()
    assert scrollbar is not None and scrollbar.isVisible()
    last = table_item(table, 39, 0)
    table.scrollToItem(last)
    QApplication.processEvents()
    viewport = table.viewport()
    assert viewport is not None
    assert viewport.rect().contains(table.visualItemRect(last).center())


def test_full_class_name_remains_available_in_metric_table(panel):
    label = "Imagined movement of the left hand and forearm"
    panel.metrics_table.update_data(
        {0: {"precision": 0.8, "recall": 0.7, "f1-score": 0.75, "support": 10}},
        class_names={0: label},
    )
    item = table_item(panel.metrics_table, 0, 0)
    assert item.text() == label
    assert item.toolTip() == label


@pytest.mark.parametrize("selector", ["model_combo", "run_combo", "split_combo"])
@pytest.mark.parametrize("count", [2, 50])
def test_evaluation_popup_edges_and_last_item(
    panel, qtbot, qapp, tmp_path, selector, count
):
    panel.resize(1100, 700)
    assert_result_popup(
        qtbot,
        qapp,
        panel,
        selector,
        count,
        tmp_path / f"{selector}-{count}.png",
        keys=[Qt.Key.Key_End],
    )


def test_queued_resize_cannot_reparent_charts_after_close(qtbot, panel):
    panel.resize(1800, 920)
    panel.show()
    qtbot.waitUntil(lambda: not panel._charts_are_tabbed)
    before = panel.matrix_widget.parentWidget()
    panel.resize(560, 620)
    assert panel.matrix_widget.parentWidget() is before
    panel.close()
    assert panel.matrix_widget.canvas is None
    QApplication.processEvents()
    assert panel.matrix_widget.parentWidget() is before
