import pytest
from PyQt6.QtCore import QSize
from PyQt6.QtGui import QIcon, QPixmap
from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QPushButton, QVBoxLayout

from XBrainLab.ui.core.base_dialog import BaseDialog


class ConcreteDialog(BaseDialog):
    def init_ui(self):
        pass

    def get_result(self):
        return "result"


@pytest.fixture
def dialog(qtbot):
    dlg = ConcreteDialog(title="Test Dialog", width=200, height=100)
    qtbot.addWidget(dlg)
    return dlg


def test_init_defaults(qtbot):
    dlg = ConcreteDialog()
    qtbot.addWidget(dlg)
    assert isinstance(dlg, QDialog)
    assert dlg.windowTitle() == ""
    assert "QDialog" in dlg.styleSheet()
    assert "background-color" in dlg.styleSheet()
    assert "QListWidget:disabled" in dlg.styleSheet()
    assert "QScrollBar::handle:vertical" in dlg.styleSheet()


def test_dialog_size_is_clamped_to_available_screen(qtbot):
    dlg = ConcreteDialog(width=5000, height=5000)
    qtbot.addWidget(dlg)
    screen = dlg.screen()
    assert screen is not None
    available = screen.availableGeometry()

    assert dlg.width() <= available.width() - 48
    assert dlg.height() <= available.height() - 48


def test_init_params(dialog):
    assert dialog.windowTitle() == "Test Dialog"
    assert dialog.width() == 200
    assert dialog.height() == 100


def test_resize_preserving_center_keeps_dynamic_dialog_anchored(dialog, qtbot):
    dialog.show()
    qtbot.wait(0)

    def assert_anchored(size):
        before = dialog.geometry().center()
        dialog.resize_preserving_center(size)
        assert dialog.size() == size
        delta = dialog.geometry().center() - before
        assert abs(delta.x()) <= 1 and abs(delta.y()) <= 1

    assert_anchored(QSize(320, 180))
    dialog.move(dialog.x() + 40, dialog.y() + 24)
    qtbot.wait(0)
    assert_anchored(QSize(260, 140))


def test_abstract_methods(qtbot):
    with pytest.raises(NotImplementedError):
        BaseDialog()

    class PartialDialog(BaseDialog):
        def init_ui(self):
            pass

    dlg = PartialDialog()
    qtbot.addWidget(dlg)
    with pytest.raises(NotImplementedError):
        dlg.get_result()


def test_concrete_implementation(dialog):
    assert dialog.get_result() == "result"


def test_base_dialog_normalizes_standard_buttons_without_removing_custom_icons(qtbot):
    standard = (
        QDialogButtonBox.StandardButton.Ok,
        QDialogButtonBox.StandardButton.Cancel,
    )

    class ButtonDialog(ConcreteDialog):
        def init_ui(self):
            layout = QVBoxLayout(self)
            self.custom_button = QPushButton("Custom action")
            self.custom_button.setIcon(QIcon(QPixmap(1, 1)))
            layout.addWidget(self.custom_button)
            self.button_box = QDialogButtonBox(standard[0] | standard[1])
            for role in standard:
                button = self.button_box.button(role)
                assert button is not None
                button.setIcon(QIcon(QPixmap(1, 1)))
            layout.addWidget(self.button_box)

    dlg = ButtonDialog()
    qtbot.addWidget(dlg)

    assert not dlg.custom_button.autoDefault()
    assert not dlg.custom_button.isDefault()
    assert not dlg.custom_button.icon().isNull()
    for role in standard:
        button = dlg.button_box.button(role)
        assert button is not None
        assert not button.autoDefault()
        assert not button.isDefault()
        assert button.icon().isNull()
