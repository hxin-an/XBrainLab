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
