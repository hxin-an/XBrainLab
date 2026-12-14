"""Real chart bounds protect long names without trading away readable text."""

import gc
import weakref
from itertools import pairwise

import numpy as np
import pytest
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtWidgets import QApplication, QScrollArea

from XBrainLab.backend.application import EvaluationRenderData
from XBrainLab.ui.panels.evaluation.confusion_matrix import ConfusionMatrixWidget
from XBrainLab.ui.panels.evaluation.metrics_bar_chart import MetricsBarChartWidget


@pytest.fixture(params=[ConfusionMatrixWidget, MetricsBarChartWidget])
def chart(request, qtbot):
    widget = request.param()
    qtbot.addWidget(widget)
    return widget


def _plot_classes(
    chart: ConfusionMatrixWidget | MetricsBarChartWidget, names: dict[int, str]
) -> None:
    if isinstance(chart, ConfusionMatrixWidget):
        chart.update_plot(
            EvaluationRenderData(
                labels=np.arange(len(names)),
                outputs=np.eye(len(names)),
                metrics={},
                class_labels=names,
                summary_identity=None,
                evaluation_split="test",
            )
            if names
            else None
        )
    else:
        chart.update_plot(
            {i: {"precision": 0.8, "recall": 0.7, "f1-score": 0.75} for i in names},
            class_names=names,
        )


def _scroll_area(chart):
    scroll = chart.findChild(QScrollArea)
    assert scroll is not None
    horizontal, vertical = scroll.horizontalScrollBar(), scroll.verticalScrollBar()
    assert horizontal is not None and vertical is not None
    return scroll, horizontal, vertical


def _draw(chart):
    canvas, figure = chart.canvas, chart.fig
    assert canvas is not None and figure is not None
    canvas.draw()
    return figure, figure.axes[0], canvas.get_renderer()


def _assert_separate(labels, renderer):
    boxes = [label.get_window_extent(renderer) for label in labels]
    for previous, following in pairwise(boxes):
        assert not previous.overlaps(following)


def test_clearing_matrix_releases_the_placeholder_figure(qtbot):
    chart = ConfusionMatrixWidget()
    qtbot.addWidget(chart)
    placeholder = weakref.ref(chart.fig)

    chart.update_plot(None)
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()

    assert placeholder() is None


@pytest.mark.parametrize("horizontal", [False, True])
@pytest.mark.parametrize("input_kind", ["wheel", "pixel", "pixel_and_angle"])
@pytest.mark.parametrize("inverted", [False, True])
def test_wheel_over_chart_scrolls_both_directions(
    qtbot,
    chart: ConfusionMatrixWidget | MetricsBarChartWidget,
    horizontal,
    input_kind,
    inverted,
):
    chart.resize(360, 240)
    with qtbot.waitExposed(chart):
        chart.show()
    names = {i: f"Imagined left hand movement condition {i}" for i in range(20)}
    _plot_classes(chart, names)
    QApplication.processEvents()
    _, horizontal_bar, vertical_bar = _scroll_area(chart)
    bar = horizontal_bar if horizontal else vertical_bar
    qtbot.waitUntil(lambda: bar.maximum() > 0, timeout=1000)

    def wheel(delta):
        assert chart.canvas is not None
        position = QPoint(50, 50)
        vector = QPoint(delta, 0) if horizontal else QPoint(0, delta)
        event = QWheelEvent(
            QPointF(position),
            QPointF(chart.canvas.mapToGlobal(position)),
            vector if input_kind != "wheel" else QPoint(),
            vector if input_kind != "pixel" else QPoint(),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.ScrollUpdate,
            inverted,
        )
        QApplication.sendEvent(chart.canvas, event)
        QApplication.processEvents()

    bar.setValue(0)
    step = 120 if input_kind == "wheel" else 30
    wheel(-step)
    advanced = bar.value()
    assert advanced > 0
    if input_kind != "wheel":
        assert advanced == step  # Pixels take precedence; do not also apply angleDelta.
    wheel(step)
    assert bar.value() < advanced
    if input_kind != "wheel":
        assert bar.value() == 0
        wheel(-1)
        wheel(-2)
        assert bar.value() == 3  # Preserve small, continuous touchpad movements.
    bar.setValue(0)
    wheel(120)
    assert bar.value() == 0
    bar.setValue(bar.maximum())
    wheel(-120)
    assert bar.value() == bar.maximum()


@pytest.mark.parametrize("chart", [ConfusionMatrixWidget], indirect=True)
def test_confusion_matrix_is_square_large_and_horizontally_centered(qtbot, chart):
    chart.resize(850, 520)
    with qtbot.waitExposed(chart):
        chart.show()
    _plot_classes(
        chart, {i: f"Left hand motor imagery condition {i}" for i in range(4)}
    )
    QApplication.processEvents()
    figure, axis, renderer = _draw(chart)
    bounds = axis.get_window_extent(renderer)
    assert abs(bounds.width - bounds.height) < 1
    assert bounds.width / chart.canvas.device_pixel_ratio >= 280
    assert abs((bounds.x0 + bounds.x1) / 2 - figure.bbox.width / 2) < 1


def test_four_ordinary_eeg_names_fit_the_actual_panel_viewport(
    qtbot, motor_imagery_names, chart
):
    names = motor_imagery_names
    # A full-width tab now protects the matrix's square shape and readable size.
    if isinstance(chart, ConfusionMatrixWidget):
        chart.resize(850, 520)
    else:
        chart.resize(460, 350)
    with qtbot.waitExposed(chart):
        chart.show()
    _plot_classes(chart, names)
    QApplication.processEvents()
    _, horizontal, vertical = _scroll_area(chart)
    assert horizontal.maximum() == vertical.maximum() == 0
    _, axis, renderer = _draw(chart)
    _assert_separate(axis.get_xticklabels(), renderer)
    _assert_separate(axis.get_yticklabels(), renderer)


@pytest.mark.parametrize("class_count", [3, 12])
def test_chart_long_labels_remain_complete_separate_and_scrollable(
    qtbot, chart, class_count
):
    names = {
        index: f"Imagined movement of the left hand and forearm class {index}"
        for index in range(class_count)
    }
    chart.resize(480, 420)
    with qtbot.waitExposed(chart):
        chart.show()
    _plot_classes(chart, names)

    for width in (480, 320, 900, 480):
        chart.resize(width, 420)
        QApplication.processEvents()
        figure, axis, renderer = _draw(chart)
        labels = axis.get_xticklabels()
        assert [" ".join(label.get_text().split()) for label in labels] == list(
            names.values()
        )
        assert all(float(label.get_fontsize()) >= 10 for label in labels)
        _assert_separate(labels, renderer)
        decorations = [*labels, axis.xaxis.label, axis.yaxis.label, axis.title]
        if isinstance(chart, ConfusionMatrixWidget):
            y_labels = axis.get_yticklabels()
            decorations.extend(y_labels)
            _assert_separate(y_labels, renderer)
        for text in decorations:
            bounds = text.get_window_extent(renderer)
            assert bounds.x0 >= 0 and bounds.y0 >= 0
            assert bounds.x1 <= figure.bbox.width
            assert bounds.y1 <= figure.bbox.height
        assert chart.width() == width
        scroll, horizontal, vertical = _scroll_area(chart)
        content, viewport = scroll.widget(), scroll.viewport()
        assert content is not None and viewport is not None
        assert viewport.width() <= width
        horizontal.setValue(horizontal.maximum())
        vertical.setValue(vertical.maximum())
        assert content.geometry().right() <= viewport.width()
        assert content.geometry().bottom() <= viewport.height()


def test_chart_short_or_empty_results_release_previous_scroll_extent(qtbot, chart):
    chart.resize(600, 420)
    with qtbot.waitExposed(chart):
        chart.show()

    _, horizontal, vertical = _scroll_area(chart)

    def update(names, *, overflow=False):
        _plot_classes(chart, names)
        QApplication.processEvents()
        qtbot.waitUntil(
            lambda: (max(horizontal.maximum(), vertical.maximum()) > 0) == overflow,
            timeout=1000,
        )

    long_names = {
        index: f"VeryLongUnbrokenClassIdentifierForMovement{index}"
        for index in range(4)
    }
    update(long_names, overflow=True)
    chart.resize(900, 700)
    update({0: "Left hand", 1: "Right hand"})
    assert horizontal.maximum() == vertical.maximum() == 0
    assert [label.get_text() for label in chart.fig.axes[0].get_xticklabels()] == [
        "Left hand",
        "Right hand",
    ]
    chart.resize(600, 420)
    update(long_names, overflow=True)
    update({})
    assert horizontal.maximum() == vertical.maximum() == 0
