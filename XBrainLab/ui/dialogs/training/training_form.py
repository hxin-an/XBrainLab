"""Layout of Training Settings fields and native combo box sizing."""

from PyQt6.QtCore import QRect, QSize, Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionComboBox,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.styles.theme import Theme

# ``dark_dialog_stylesheet`` reserves 28 px for the combo arrow in
# addition to the shared horizontal input padding. Some native Windows
# styles report an edit-field rectangle that excludes only part of that
# stylesheet chrome, so keep a platform-independent lower bound too.
_COMBO_HORIZONTAL_CHROME_FALLBACK = 64


def add_section(
    content_layout: QVBoxLayout, title: str, toggle: QCheckBox | None = None
) -> QGridLayout:
    section = QFrame()
    section.setObjectName("TrainingSettingSectionCard")
    section.setStyleSheet(
        "QFrame#TrainingSettingSectionCard { "
        f"background: {Theme.BACKGROUND_MID}; "
        f"border: 1px solid {Theme.BACKGROUND_MID}; border-radius: 6px; "
        "}"
    )
    section_box = QVBoxLayout(section)
    section_box.setContentsMargins(12, 9, 12, 10)
    section_box.setSpacing(8)
    header = QLabel(title)
    header.setObjectName("TrainingSettingSectionHeader")
    header.setStyleSheet(
        f"font-size: 14px; font-weight: 700; color: {Theme.TEXT_PRIMARY};"
    )
    header_row = QHBoxLayout()
    header_row.addWidget(header)
    header_row.addStretch()
    if toggle is not None:
        header_row.addWidget(toggle)
    section_box.addLayout(header_row)
    section_layout = QGridLayout()
    section_layout.setContentsMargins(0, 0, 0, 0)
    section_layout.setHorizontalSpacing(12)
    section_layout.setVerticalSpacing(9)
    section_layout.setColumnMinimumWidth(0, 128)
    section_layout.setColumnStretch(1, 1)
    section_box.addLayout(section_layout)
    content_layout.addWidget(section)
    return section_layout


def _field_label(label: str, widget: QWidget) -> QLabel:
    lbl = QLabel(label)
    lbl.setObjectName("TrainingSettingLabel")
    lbl.setBuddy(widget)
    lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    return lbl


def add_simple_row(
    layout: QGridLayout, row: int, label: str, widget: QWidget
) -> QLabel:
    lbl = _field_label(label, widget)
    layout.addWidget(lbl, row, 0)
    widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    layout.addWidget(widget, row, 1)
    return lbl


def add_set_row(
    layout: QGridLayout,
    row: int,
    label: str,
    value_label: QLineEdit,
    button: QPushButton,
) -> None:
    lbl = _field_label(label, value_label)
    value_label.setReadOnly(True)
    value_label.setAccessibleName(label)
    value_label.textChanged.connect(value_label.setToolTip)
    value_label.setMinimumWidth(0)
    value_label.setSizePolicy(
        QSizePolicy.Policy.Ignored,
        QSizePolicy.Policy.Fixed,
    )
    button.setText("…")
    button.setAccessibleName(button.toolTip())
    button.setFixedWidth(36)
    button.setAutoDefault(False)
    button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
    field = QFrame()
    field.setObjectName("TrainingSelectionField")
    field.setStyleSheet(
        f"""
        QFrame#TrainingSelectionField {{
            background: {Theme.METRICS_TABLE_BG};
            border: 1px solid {Theme.METRICS_TABLE_BORDER};
            border-radius: 4px;
        }}
        QLineEdit {{ background: transparent; border: none; }}
        QPushButton {{
            background: transparent;
            border: 1px solid transparent;
            padding: 0;
            color: {Theme.TEXT_SECONDARY};
        }}
        QPushButton:hover, QPushButton:focus {{
            background: {Theme.BACKGROUND_LIGHT};
            color: {Theme.TEXT_PRIMARY};
        }}
        QPushButton:focus {{ border-color: {Theme.BLUE_FOCUS_BORDER}; }}
        """
    )
    field_layout = QHBoxLayout(field)
    field_layout.setContentsMargins(1, 1, 1, 1)
    field_layout.setSpacing(0)
    field_layout.addWidget(value_label, stretch=1)
    field_layout.addWidget(button)
    layout.addWidget(lbl, row, 0)
    layout.addWidget(field, row, 1)


def evaluation_width(combo: QComboBox, label_column_width: int) -> int:
    combo.ensurePolished()
    metrics = combo.fontMetrics()
    widest_item = max(
        (
            metrics.horizontalAdvance(combo.itemText(index))
            for index in range(combo.count())
        ),
        default=0,
    )
    fixed_dialog_width = 36 + label_column_width + 12 + 12 + 72
    screen = combo.screen()
    available_dialog_width = (
        max(screen.availableGeometry().width() - 48, 1) if screen is not None else 800
    )
    input_width_ceiling = max(
        min(available_dialog_width - fixed_dialog_width, 440),
        240,
    )
    probe_width = max(
        combo.width(),
        combo.sizeHint().width(),
        240,
    )
    option = QStyleOptionComboBox()
    option.initFrom(combo)
    option.rect = QRect(
        0,
        0,
        probe_width,
        max(combo.sizeHint().height(), 1),
    )
    option.currentText = combo.currentText()
    style = combo.style()
    native_chrome_width = 0
    native_content_width = 0
    if style is not None:
        edit_rect = style.subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            option,
            QStyle.SubControl.SC_ComboBoxEditField,
            combo,
        )
        native_chrome_width = max(probe_width - edit_rect.width(), 0)
        native_content_width = style.sizeFromContents(
            QStyle.ContentsType.CT_ComboBox,
            option,
            QSize(widest_item, metrics.height()),
            combo,
        ).width()
    evaluation_width = max(
        combo.sizeHint().width(),
        widest_item + native_chrome_width + 8,
        native_content_width,
        widest_item + _COMBO_HORIZONTAL_CHROME_FALLBACK,
    )
    input_column_width = min(
        max(240, evaluation_width),
        input_width_ceiling,
    )
    return input_column_width
