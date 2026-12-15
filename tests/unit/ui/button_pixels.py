from PyQt6.QtCore import QSignalBlocker, Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QAbstractButton


def button_contains_color(button: QAbstractButton, color: str) -> bool:
    image = button.grab().toImage()
    expected = QColor(color)
    matching = 0
    sampled = 0
    for x in range(4, image.width() - 4):
        for y in range(4, image.height() - 4):
            sampled += 1
            pixel = image.pixelColor(x, y)
            if (
                abs(pixel.red() - expected.red()) <= 3
                and abs(pixel.green() - expected.green()) <= 3
                and abs(pixel.blue() - expected.blue()) <= 3
            ):
                matching += 1
    return sampled > 0 and matching / sampled >= 0.2


def assert_iconless_dialog_buttons(dialog):
    from PyQt6.QtWidgets import QDialogButtonBox

    buttons = dialog.findChild(QDialogButtonBox)
    assert buttons is not None
    for standard in (
        QDialogButtonBox.StandardButton.Ok,
        QDialogButtonBox.StandardButton.Cancel,
    ):
        button = buttons.button(standard)
        assert button is not None
        assert button.icon().isNull()
    return buttons


def assert_result_popup(qtbot, qapp, panel, selector, count, capture, *, keys):
    """Inspect the native popup frame and navigate to the final visible result."""
    previous_style = qapp.style().objectName()
    combo = getattr(panel, selector)
    try:
        qapp.setStyle("Fusion")
        with QSignalBlocker(combo):
            combo.clear()
            combo.addItems([f"Result {index + 1}" for index in range(count)])
            combo.setMaxVisibleItems(8)
            combo.setEnabled(True)
            with qtbot.waitExposed(panel):
                panel.show()
            combo.showPopup()
            view = combo.view()
            popup = view.window()
            qtbot.waitUntil(popup.isVisible)
            qapp.processEvents()
            pixmap = popup.grab()
            image = pixmap.toImage()
            assert pixmap.save(str(capture))
            for y in (2, image.height() - 3):
                pixels = [image.pixelColor(x, y) for x in range(3, image.width() - 3)]
                white = sum(min(c.red(), c.green(), c.blue()) >= 220 for c in pixels)
                assert white / len(pixels) < 0.1, f"White band at {y} in {capture}"

            for key in keys:
                qtbot.keyClick(view, key)
            current = view.currentIndex()
            assert current.row() == count - 1
            qtbot.waitUntil(
                lambda: view.viewport()
                .rect()
                .contains(view.visualRect(current).center()),
                timeout=1000,
            )
            qtbot.keyClick(view, Qt.Key.Key_Return)
            assert combo.currentIndex() == count - 1
            assert not popup.isVisible()
    finally:
        combo.hidePopup()
        qapp.setStyle(previous_style)
