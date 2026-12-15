"""Shared lightweight sections for preprocessing setting dialogs."""

from __future__ import annotations

from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.dialogs.common import normalize_dialog_button_box
from XBrainLab.ui.styles import icon_path

_DIALOG_MARGINS = (18, 12, 18, 12)
_DIALOG_SPACING = 12
_SECTION_SPACING = 6


def create_preprocess_switch(*, checked: bool) -> QCheckBox:
    """Native checked state with a compact, keyboard-focusable switch indicator."""
    button = QCheckBox()
    button.setObjectName("PreprocessSwitch")
    button.setChecked(checked)
    button.setStyleSheet(
        "QCheckBox#PreprocessSwitch { spacing: 0; padding: 2px;"
        " border: 1px solid transparent; border-radius: 6px; }"
        "QCheckBox#PreprocessSwitch:focus { border-color: #68a9d0; }"
        "QCheckBox#PreprocessSwitch::indicator { width: 40px; height: 22px;"
        " border: none; background: transparent; }"
        'QCheckBox#PreprocessSwitch::indicator:unchecked { image: url("'
        + icon_path("switch-off.svg")
        + '"); }'
        'QCheckBox#PreprocessSwitch::indicator:checked { image: url("'
        + icon_path("switch-on.svg")
        + '"); }'
    )
    return button


def configure_preprocess_dialog_layout(layout: QVBoxLayout) -> None:
    """Apply compact, DPI-safe spacing shared by preprocessing dialogs."""
    layout.setContentsMargins(*_DIALOG_MARGINS)
    layout.setSpacing(_DIALOG_SPACING)


def add_preprocess_buttons(dialog: QDialog, layout: QVBoxLayout) -> QPushButton:
    """Wire standard preprocessing actions and return OK for inline validation."""
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
    )
    normalize_dialog_button_box(buttons)
    ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
    if not isinstance(ok, QPushButton):
        raise RuntimeError(f"{dialog.windowTitle()} dialog OK button is unavailable")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    return ok


def create_preprocess_section(
    title: str,
    *,
    parent: QWidget | None = None,
) -> tuple[QFrame, QLabel, QVBoxLayout]:
    """Return an unframed titled section that remains readable at high DPI."""
    section = QFrame(parent)
    section.setObjectName("PreprocessSection")
    layout = QVBoxLayout(section)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(_SECTION_SPACING)
    title_label = QLabel(title, section)
    title_label.setObjectName("PreprocessSectionTitle")
    layout.addWidget(title_label)
    return section, title_label, layout
