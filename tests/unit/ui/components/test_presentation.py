from PyQt6.QtWidgets import QLabel

from XBrainLab.ui.components.presentation import ElidingComboBox, ResponsiveControlsBar


def test_eliding_combo_box_elides_display_without_losing_selection(qtbot):
    combo = ElidingComboBox()
    qtbot.addWidget(combo)
    selection = "Fold 1: EEGNet with a deliberately long model label"
    payload = object()
    combo.addItem(selection, payload)
    width = combo.fontMetrics().horizontalAdvance("Fold 1: EEGNet with a deliberately")
    combo.resize(width, combo.sizeHint().height())
    combo.show()
    qtbot.wait(0)

    visible = combo.elided_current_text()
    assert visible.startswith("Fold") and visible.endswith(("…", "..."))
    assert combo.currentText() == selection
    assert combo.currentData() is payload
    assert combo.toolTip() == selection


def test_responsive_controls_bar_stacks_trailing_controls_at_narrow_width(qtbot):
    model = ElidingComboBox()
    run = ElidingComboBox()
    percent = QLabel("Percent")
    provenance = QLabel("Final · Test split")
    bar = ResponsiveControlsBar(
        [("Model", model), ("Run", run)],
        [percent, provenance],
        wrap_width=600,
    )
    qtbot.addWidget(bar)
    bar.resize(240, 180)
    bar.show()
    qtbot.wait(0)

    assert bar.is_wrapped() is True
    assert percent.y() > run.geometry().bottom()
    assert provenance.y() > percent.geometry().bottom()
    assert percent.geometry().right() <= bar.contentsRect().right()
    assert provenance.geometry().right() <= bar.contentsRect().right()


def test_greedy_controls_bar_ignores_hidden_trailing_width_and_reflows_on_show(
    qtbot,
    monkeypatch,
):
    model = ElidingComboBox()
    model.setMinimumWidth(100)
    percent = QLabel("Percent")
    hidden_cancel = QLabel("Hidden cancel action")
    hidden_cancel.setFixedWidth(300)
    hidden_cancel.hide()
    bar = ResponsiveControlsBar(
        [("Model", model)],
        [percent, hidden_cancel],
        greedy_wrap=True,
    )
    qtbot.addWidget(bar)
    bar.resize(360, 120)
    bar.show()
    qtbot.wait(0)

    assert bar.is_wrapped() is False

    refresh_count = 0
    refresh_layout = bar.refresh_layout

    def counted_refresh_layout() -> None:
        nonlocal refresh_count
        refresh_count += 1
        refresh_layout()

    monkeypatch.setattr(bar, "refresh_layout", counted_refresh_layout)
    hidden_cancel.show()
    qtbot.waitUntil(bar.is_wrapped, timeout=1_000)
    qtbot.wait(30)

    assert refresh_count <= 4
    assert bar._settled_reflow_pending is False


def test_greedy_controls_reflow_for_width_membership_and_explicit_refresh(qtbot):
    model = ElidingComboBox()
    model.setMinimumWidth(100)
    first = QLabel("First action")
    replacement = QLabel("Other action")
    first.setMinimumWidth(120)
    replacement.setMinimumWidth(120)
    replacement.hide()
    bar = ResponsiveControlsBar(
        [("Model", model)], [first, replacement], greedy_wrap=True
    )
    qtbot.addWidget(bar)
    bar.resize(420, 140)
    bar.show()
    qtbot.waitUntil(lambda: first.isVisible() and not bar.is_wrapped())

    bar.resize(240, 140)
    qtbot.waitUntil(bar.is_wrapped)
    bar.resize(420, 140)
    qtbot.waitUntil(lambda: not bar.is_wrapped())

    # Same width and row count, but a different optional control must be packed.
    first.hide()
    replacement.show()
    qtbot.waitUntil(lambda: replacement.parentWidget() is not bar)
    assert not first.isVisible()
    assert replacement.isVisible()
    assert (
        replacement.mapTo(bar, replacement.rect().topLeft()).x()
        > model.mapTo(bar, model.rect().topRight()).x()
    )

    # Choose a label that fits on its own but cannot share the current row,
    # even with the narrower Windows offscreen font.
    glyph_width = replacement.fontMetrics().horizontalAdvance("W")
    replacement.setText("W" * ((bar.width() - 50) // glyph_width))
    assert (
        bar.width() - model.minimumWidth()
        < replacement.sizeHint().width()
        <= bar.width()
    )
    bar.refresh_layout()
    qtbot.waitUntil(bar.is_wrapped)
    assert (
        replacement.mapTo(bar, replacement.rect().topLeft()).y()
        > model.mapTo(bar, model.rect().bottomLeft()).y()
    )
