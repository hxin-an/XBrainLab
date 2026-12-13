"""Smart metadata parser dialog for extracting file metadata from filenames.

Provides multiple parsing strategies (split, regex, folder structure, fixed
position) with a live preview table showing extracted metadata for each file.
"""

import os
import re
import sys

if sys.version_info >= (3, 12):
    from typing import override
else:
    from typing_extensions import override

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QShowEvent
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.backend.load_data.metadata import RECORDING_ENTITIES
from XBrainLab.backend.utils.filename_parser import FilenameParser
from XBrainLab.ui.core.base_dialog import BaseDialog
from XBrainLab.ui.qt_settings import application_settings
from XBrainLab.ui.styles.theme import Theme

_PARSER_MODE_MIN_WIDTH = 116
_PARSER_SETTINGS_LABEL_MIN_WIDTH = 72
_PARSER_MODE_SETTINGS_GAP = 20
_PARSER_PAGE_BOTTOM_PADDING = 10
_PREVIEW_ROW_VERTICAL_PADDING = 10
_MIN_PREVIEW_ROWS = 3
_MAX_PREVIEW_ROWS = 8


class SmartParserDialog(BaseDialog):
    """Dialog for configuring automated metadata extraction from filenames.

    Supports simple split, advanced regex, folder structure, and fixed
    position parsing strategies with a live preview table. Settings are
    persisted via QSettings.

    Attributes:
        filenames: List of file paths to parse.
        parsed_data: Dictionary mapping filepath to
            ``(subject, session, task, run)`` tuples.
        mode_group: QButtonGroup for selecting the parsing mode.
        settings_stack: QStackedWidget holding mode-specific settings pages.
        table: QTableWidget displaying the live parsing preview.

    """

    def __init__(self, filenames: list[str], parent=None):
        self.filenames = filenames
        self.parsed_data: dict[str, tuple[str, str, str, str]] = {}

        self._centered_on_show = False
        super().__init__(parent, title="Smart Metadata Parser")
        self.setMinimumWidth(720)

        # Load previous settings after UI init
        self.load_settings()
        self.update_preview()
        size_hint = self.sizeHint()
        self.resize(max(size_hint.width(), 760), max(size_hint.height(), 440))

    @override
    def showEvent(self, event: QShowEvent | None) -> None:
        """Center the parser over the import dialog when it is shown."""
        self._refresh_compact_control_widths()
        self._fit_settings_stack(self.settings_stack.currentIndex())
        layout = self.layout()
        if layout is not None:
            layout.activate()
        hint = self.sizeHint()
        self.resize(max(self.width(), hint.width()), max(self.height(), hint.height()))
        super().showEvent(event)
        if self._centered_on_show:
            return
        self._center_on_parent_or_screen()
        self._centered_on_show = True

    def _center_on_parent_or_screen(self) -> None:
        frame = self.frameGeometry()
        parent = self.parentWidget()
        if parent is not None:
            frame.moveCenter(parent.frameGeometry().center())
            self.move(frame.topLeft())
            return

        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            frame.moveCenter(screen.availableGeometry().center())
            self.move(frame.topLeft())

    def init_ui(self):
        """Initialize dialog UI with parsing mode controls and preview table."""
        self.setObjectName("SmartParserDialog")
        self.setStyleSheet(self._style_sheet())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 22, 18, 14)
        layout.setSpacing(12)

        header = QFrame()
        header.setObjectName("SmartParserHeader")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(4)
        title_label = QLabel("Smart Parse Metadata")
        title_label.setObjectName("SmartParserTitle")
        subtitle_label = QLabel(
            "Extract subject, session, task, and run from file names."
        )
        subtitle_label.setObjectName("SmartParserSubtitle")
        header_layout.addWidget(title_label)
        header_layout.addWidget(subtitle_label)
        layout.addWidget(header)

        # 1. Configuration Area
        config_group = QFrame()
        config_group.setObjectName("SmartParserMethodPanel")
        config_group.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Maximum,
        )
        config_layout = QVBoxLayout(config_group)
        config_layout.setContentsMargins(12, 10, 12, 12)
        config_layout.setSpacing(0)
        method_title = QLabel("Parsing method")
        method_title.setObjectName("SmartParserMethodTitle")
        config_layout.addWidget(method_title)
        config_layout.addSpacing(8)

        # Mode Selection
        mode_layout = QHBoxLayout()
        mode_layout.setContentsMargins(0, 0, 0, 0)
        mode_layout.setSpacing(4)
        self.mode_group = QButtonGroup(self)

        self.radio_split = QRadioButton("Simple Split")
        self.radio_regex = QRadioButton("BIDS / Regex")
        self.radio_folder = QRadioButton("Folder Names")
        self.radio_fixed = QRadioButton("Fixed Position")

        # Persisted IDs follow page order, independent of the visual order.
        for page, radio in enumerate(
            (self.radio_split, self.radio_regex, self.radio_folder, self.radio_fixed)
        ):
            self.mode_group.addButton(radio, page)
        self.radio_split.setChecked(True)
        mode_radios = (
            self.radio_split,
            self.radio_regex,
            self.radio_fixed,
            self.radio_folder,
        )
        self._configure_mode_radios(mode_radios)
        for radio in mode_radios:
            radio.toggled.connect(self.toggle_mode)
            mode_layout.addWidget(radio)
        mode_layout.addStretch()
        config_layout.addLayout(mode_layout)
        config_layout.addSpacing(_PARSER_MODE_SETTINGS_GAP)

        # Settings Stack
        self.settings_stack = QStackedWidget()
        self.settings_stack.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )

        # --- Page 0: Split Settings ---
        page_split = QWidget()
        layout_split = self._parser_grid_layout(page_split)

        self.split_sep_combo = QComboBox()
        self.split_sep_combo.addItems(
            ["Underscore (_)", "Hyphen (-)", "Space ( )", "Dot (.)"],
        )
        self._fit_control_width(self.split_sep_combo, minimum=150, maximum=220)
        self.split_sep_combo.currentIndexChanged.connect(self.update_preview)

        self.split_sub_idx = self._position_control(1, "Part ")
        self.split_sess_idx = self._position_control(2, "Part ")

        self._add_settings_row(layout_split, 0, "Separator", self.split_sep_combo)
        self._add_settings_row(layout_split, 1, "Subject is", self.split_sub_idx)
        self._add_settings_row(layout_split, 2, "Session is", self.split_sess_idx)

        self.settings_stack.addWidget(page_split)

        # --- Page 1: Regex Settings ---
        page_regex = QWidget()
        layout_regex = self._parser_grid_layout(page_regex)

        self.regex_preset_combo = QComboBox()
        self.regex_preset_combo.addItems(
            [
                "Custom",
                "Subject_Session (e.g. Sub01_Ses01)",
                "BIDS (sub-01_ses-01_task-mi_run-1)",
            ],
        )
        self._fit_control_width(self.regex_preset_combo, minimum=280, maximum=460)
        self.regex_preset_combo.currentIndexChanged.connect(
            self.on_regex_preset_changed,
        )

        self.regex_input = QLineEdit()
        self.regex_input.setPlaceholderText(r"(.*)_(.*)")
        self.regex_input.setMinimumWidth(320)
        self.regex_input.setMaximumWidth(460)
        self.regex_input.textChanged.connect(self.update_preview)

        self.regex_sub_idx = self._position_control(1, "Group ")
        self.regex_sess_idx = self._position_control(2, "Group ")

        group_widget = QWidget()
        group_row = QHBoxLayout()
        group_widget.setLayout(group_row)
        group_row.setContentsMargins(0, 0, 0, 0)
        group_row.setSpacing(6)
        group_row.addWidget(self._inline_field_label("Subject"))
        group_row.addWidget(self.regex_sub_idx)
        group_row.addSpacing(8)
        group_row.addWidget(self._inline_field_label("Session"))
        group_row.addWidget(self.regex_sess_idx)
        group_row.addStretch()

        self._add_settings_row(layout_regex, 0, "Preset", self.regex_preset_combo)
        self._add_settings_row(layout_regex, 1, "Pattern", self.regex_input)
        self._add_settings_row(layout_regex, 2, "Groups", group_widget)

        self.settings_stack.addWidget(page_regex)

        # --- Page 2: Folder Settings ---
        page_folder = QWidget()
        layout_folder = self._parser_grid_layout(page_folder)
        folder_hint = QLabel("Subject folder / session folder / EEG file")
        folder_hint.setObjectName("SmartParserFolderHint")
        folder_hint.setWordWrap(False)
        folder_hint.setMaximumWidth(520)
        self._add_settings_row(layout_folder, 0, "Pattern", folder_hint)
        self._add_settings_row(
            layout_folder,
            1,
            "Example",
            self._folder_example_widget(),
        )

        self.settings_stack.addWidget(page_folder)

        # --- Page 3: Fixed Position Settings ---
        page_fixed = QWidget()
        layout_fixed = self._parser_grid_layout(page_fixed)

        self.fixed_sub_start = self._position_control(1)
        self.fixed_sub_len = self._position_control(3)
        self.fixed_sess_start = self._position_control(4)
        self.fixed_sess_len = self._position_control(1)

        fixed_grid = self._fixed_position_widget()
        layout_fixed.addWidget(
            fixed_grid,
            0,
            0,
            1,
            3,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
        )

        self.settings_stack.addWidget(page_fixed)
        self.settings_stack.currentChanged.connect(self._fit_settings_stack)
        self._fit_settings_stack(self.settings_stack.currentIndex())

        config_layout.addWidget(self.settings_stack)

        layout.addWidget(config_group)

        # 2. Preview Table
        preview_label = QLabel("Preview")
        preview_label.setObjectName("SmartParserSectionTitle")
        layout.addWidget(preview_label)
        self.table = QTableWidget()
        self.table.setObjectName("SmartParserPreviewTable")
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(
            ["File", *(key.title() for key in RECORDING_ENTITIES)],
        )
        self.table.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        table_header = self.table.horizontalHeader()
        if table_header is not None:
            table_header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        vertical_header = self.table.verticalHeader()
        if vertical_header is not None:
            vertical_header.setVisible(False)
            row_height = max(
                30,
                self.table.fontMetrics().height() + _PREVIEW_ROW_VERTICAL_PADDING,
            )
            vertical_header.setDefaultSectionSize(row_height)
            vertical_header.setMinimumSectionSize(row_height)
        self._sync_preview_table_height()
        layout.addWidget(self.table, stretch=1)

        # 3. Buttons
        btn_layout = QHBoxLayout()
        btn_layout.setContentsMargins(0, 0, 0, 0)
        self.apply_btn = QPushButton("Apply metadata")
        self.apply_btn.setObjectName("SmartParserApplyButton")
        self.apply_btn.clicked.connect(self.accept)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setObjectName("SmartParserSecondaryButton")
        self.cancel_btn.clicked.connect(self.reject)

        btn_layout.addWidget(self.cancel_btn)
        btn_layout.addStretch()
        btn_layout.addWidget(self.apply_btn)
        layout.addLayout(btn_layout)

        self.toggle_mode()  # Init visibility

    def _position_control(self, value: int, prefix: str = "") -> QSpinBox:
        control = QSpinBox()
        control.setRange(1, 10 if prefix else 50)
        control.setValue(value)
        control.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        if prefix:
            control.setPrefix(prefix)
            self._fit_control_width(control, minimum=82, maximum=120)
        control.valueChanged.connect(self.update_preview)
        return control

    @staticmethod
    def _parser_grid_layout(parent: QWidget) -> QGridLayout:
        layout = QGridLayout(parent)
        layout.setContentsMargins(0, 0, 0, _PARSER_PAGE_BOTTOM_PADDING)
        layout.setHorizontalSpacing(5)
        layout.setVerticalSpacing(10)
        layout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        layout.setColumnMinimumWidth(0, _PARSER_SETTINGS_LABEL_MIN_WIDTH)
        layout.setColumnStretch(1, 0)
        layout.setColumnStretch(2, 1)
        return layout

    @staticmethod
    def _inline_field_label(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("SmartParserInlineFieldLabel")
        return label

    @staticmethod
    def _configure_mode_radios(radios: tuple[QRadioButton, ...]) -> None:
        for radio in radios:
            radio.setObjectName("SmartParserModeRadio")
        target_width = max(
            _PARSER_MODE_MIN_WIDTH,
            *(radio.sizeHint().width() + 6 for radio in radios),
        )
        for radio in radios:
            radio.setMinimumWidth(target_width)
            radio.setSizePolicy(
                QSizePolicy.Policy.Minimum,
                QSizePolicy.Policy.Fixed,
            )

    @staticmethod
    def _fit_control_width(
        control: QWidget,
        *,
        minimum: int,
        maximum: int,
    ) -> None:
        """Keep text-bearing controls readable without making forms full-width."""
        target_width = max(minimum, control.sizeHint().width())
        control.setMinimumWidth(target_width)
        control.setMaximumWidth(max(maximum, target_width))

    def _refresh_compact_control_widths(self) -> None:
        """Resolve styled control widths after platform font metrics settle."""
        self._configure_mode_radios(
            (
                self.radio_split,
                self.radio_regex,
                self.radio_fixed,
                self.radio_folder,
            )
        )
        for control, minimum, maximum in (
            (self.split_sep_combo, 150, 220),
            (self.split_sub_idx, 82, 120),
            (self.split_sess_idx, 82, 120),
            (self.regex_preset_combo, 280, 460),
            (self.regex_sub_idx, 82, 120),
            (self.regex_sess_idx, 82, 120),
        ):
            self._fit_control_width(
                control,
                minimum=minimum,
                maximum=maximum,
            )

    @staticmethod
    def _add_settings_row(
        layout: QGridLayout,
        row: int,
        label_text: str,
        field: QWidget,
    ) -> None:
        label = QLabel(label_text)
        label.setObjectName("SmartParserSettingsLabel")
        label.setMinimumWidth(
            max(_PARSER_SETTINGS_LABEL_MIN_WIDTH, label.sizeHint().width()),
        )
        label.setMinimumHeight(field.sizeHint().height())
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(
            label,
            row,
            0,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )
        layout.addWidget(field, row, 1, 1, 2, Qt.AlignmentFlag.AlignLeft)

    @staticmethod
    def _folder_example_widget() -> QFrame:
        frame = QFrame()
        frame.setObjectName("SmartParserFolderExample")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        for text, object_name in (
            (".../", "SmartParserFolderMuted"),
            ("Subject01", "SmartParserFolderChip"),
            ("/", "SmartParserFolderMuted"),
            ("Session02", "SmartParserFolderChip"),
            ("/file.gdf", "SmartParserFolderMuted"),
        ):
            label = QLabel(text)
            label.setObjectName(object_name)
            layout.addWidget(label)
        layout.addStretch()
        return frame

    def _fixed_position_widget(self) -> QWidget:
        widget = QWidget()
        layout = QGridLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(8)
        layout.setVerticalSpacing(7)
        layout.setColumnMinimumWidth(0, 86)
        layout.setColumnMinimumWidth(1, 72)
        layout.setColumnMinimumWidth(2, 72)

        for column, text in enumerate(("Field", "Start", "Length")):
            label = QLabel(text)
            label.setObjectName("SmartParserFixedHeader")
            label.setAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            )
            layout.addWidget(label, 0, column)

        rows = (
            ("Subject", self.fixed_sub_start, self.fixed_sub_len),
            ("Session", self.fixed_sess_start, self.fixed_sess_len),
        )
        for row, (name, start_widget, length_widget) in enumerate(
            rows,
            start=1,
        ):
            field_label = QLabel(name)
            field_label.setObjectName("SmartParserFixedField")
            field_label.setAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            )
            start_widget.setFixedWidth(72)
            length_widget.setFixedWidth(72)
            layout.addWidget(field_label, row, 0)
            layout.addWidget(start_widget, row, 1)
            layout.addWidget(length_widget, row, 2)

        layout.setColumnStretch(3, 1)
        return widget

    def toggle_mode(self):
        """Switch the settings stack page based on the selected parsing mode."""
        mode = self.mode_group.checkedId()
        if mode >= 0:
            self.settings_stack.setCurrentIndex(mode)
        self.update_preview()

    def _fit_settings_stack(self, index: int) -> None:
        """Give the active parsing form only the height its controls need."""
        page = self.settings_stack.widget(index)
        if page is None:
            return
        self._sync_settings_row_heights(page)
        page_layout = page.layout()
        if page_layout is not None:
            page_layout.activate()
        target_height = max(
            page.sizeHint().height(),
            page.minimumSizeHint().height(),
            48,
        )
        self.settings_stack.setFixedHeight(target_height)
        self.settings_stack.updateGeometry()

    @staticmethod
    def _sync_settings_row_heights(page: QWidget) -> None:
        """Align labels to styled controls after Qt has resolved platform metrics."""
        layout = page.layout()
        if not isinstance(layout, QGridLayout):
            return
        for row in range(layout.rowCount()):
            label_item = layout.itemAtPosition(row, 0)
            field_item = layout.itemAtPosition(row, 1)
            if label_item is None or field_item is None:
                continue
            label = label_item.widget()
            field = field_item.widget()
            if not isinstance(label, QLabel) or field is None:
                continue
            label.setMinimumHeight(field.sizeHint().height())

    def on_regex_preset_changed(self, index):
        """Populate the regex input with a preset pattern.

        Args:
            index: Index of the selected preset in the combo box.

        """
        if index == 1:  # Subject_Session
            self.regex_input.setText(r"([^_]+)_([^_]+)")
        elif index == 2:  # BIDS
            self.regex_input.setText(r"sub-([^_]+)(?:_ses-([^_]+))?")

    def _parse_recording(
        self, filepath: str, filename: str
    ) -> tuple[str, str, str, str]:
        bids = self._bids_metadata_from_filename(filename)
        if any(value != "-" for value in bids):
            return bids

        if self.radio_split.isChecked():
            subject, session = FilenameParser.parse_by_split(
                filename,
                {0: "_", 1: "-", 2: " ", 3: "."}.get(
                    self.split_sep_combo.currentIndex(), "_"
                ),
                self.split_sub_idx.value(),
                self.split_sess_idx.value(),
            )
        elif self.radio_regex.isChecked():
            subject, session = FilenameParser.parse_by_regex(
                filename,
                self.regex_input.text(),
                self.regex_sub_idx.value(),
                self.regex_sess_idx.value(),
            )
        elif self.radio_folder.isChecked():
            subject, session = FilenameParser.parse_by_folder(filepath)
        elif self.radio_fixed.isChecked():
            subject, session = FilenameParser.parse_by_fixed_position(
                filename,
                self.fixed_sub_start.value(),
                self.fixed_sub_len.value(),
                self.fixed_sess_start.value(),
                self.fixed_sess_len.value(),
            )
        else:
            subject = session = "-"
        return (
            self._clean_metadata_value(subject),
            self._clean_metadata_value(session),
            "-",
            "-",
        )

    def update_preview(self):
        """Re-parse all filenames and refresh the preview table."""
        self.table.setRowCount(len(self.filenames))
        self.parsed_data = {}
        colors = {"subject": "#1f5e3a", "session": "#214c7a"}
        for row, filepath in enumerate(self.filenames):
            filename = os.path.basename(filepath)

            file_item = QTableWidgetItem(filename)
            file_item.setToolTip(filepath)
            self.table.setItem(row, 0, file_item)

            values = self._parse_recording(filepath, filename)
            for column, (field, value) in enumerate(
                zip(RECORDING_ENTITIES, values, strict=True), 1
            ):
                item = QTableWidgetItem(value)
                if value != "-":
                    item.setBackground(QColor(colors.get(field, "#3d4154")))
                    item.setForeground(QColor("#ffffff"))
                self.table.setItem(row, column, item)
            if any(value != "-" for value in values):
                self.parsed_data[filepath] = values

        self._sync_preview_table_height()

    def _sync_preview_table_height(self) -> None:
        """Show a bounded number of complete preview rows without dead space."""
        if not self.table:
            return
        header = self.table.horizontalHeader()
        vertical_header = self.table.verticalHeader()
        header_height = header.sizeHint().height() if header is not None else 0
        row_height = (
            vertical_header.defaultSectionSize() if vertical_header is not None else 30
        )
        visible_rows = min(
            max(self.table.rowCount(), _MIN_PREVIEW_ROWS),
            _MAX_PREVIEW_ROWS,
        )
        target_height = (
            header_height + (row_height * visible_rows) + (2 * self.table.frameWidth())
        )
        self.table.setFixedHeight(target_height)

    def get_result(self):
        """Return the parsed metadata mapping.

        Returns:
            Dictionary mapping file paths to
            ``(subject, session, task, run)`` tuples.

        """
        return self.parsed_data

    @staticmethod
    def _clean_metadata_value(value: object) -> str:
        text = str(value or "").strip()
        return text if text and text != "None" else "-"

    @staticmethod
    def _bids_metadata_from_filename(filename: str) -> tuple[str, str, str, str]:
        fields = []
        for key in RECORDING_ENTITIES.values():
            match = re.search(rf"(?:^|_){key}-([^_]+)", filename)
            fields.append(match.group(1) if match else "-")
        return (fields[0], fields[1], fields[2], fields[3])

    @staticmethod
    def _style_sheet() -> str:
        return f"""
            QDialog#SmartParserDialog {{
                background-color: {Theme.BACKGROUND_DARK};
                color: #e8e8e8;
                font-family: 'Segoe UI', sans-serif;
            }}
            QFrame#SmartParserHeader {{
                background-color: transparent;
                border: none;
            }}
            QLabel#SmartParserTitle {{
                color: #ffffff;
                font-size: 18px;
                font-weight: 700;
            }}
            QLabel#SmartParserSubtitle {{
                color: {Theme.TEXT_SECONDARY};
                font-size: 12px;
            }}
            QLabel#SmartParserSectionTitle {{
                color: #e8e8e8;
                font-size: 14px;
                font-weight: 700;
            }}
            QFrame#SmartParserMethodPanel {{
                background-color: transparent;
                border: 1px solid #323232;
                border-radius: 4px;
            }}
            QLabel#SmartParserMethodTitle {{
                color: #e8e8e8;
                background-color: transparent;
                border: none;
                font-size: 13px;
                font-weight: 700;
            }}
            QRadioButton {{
                color: #e8e8e8;
                background-color: transparent;
                border: none;
                spacing: 7px;
            }}
            QRadioButton:checked {{
                color: #ffffff;
                font-weight: 600;
            }}
            QRadioButton::indicator {{
                width: 13px;
                height: 13px;
                border-radius: 7px;
                border: 1px solid #8a8a8a;
                background-color: {Theme.BACKGROUND_DARK};
            }}
            QRadioButton::indicator:hover {{
                border-color: {Theme.BLUE_FOCUS_BORDER};
            }}
            QRadioButton::indicator:checked {{
                background-color: {Theme.BLUE_PRIMARY};
                border: 2px solid #9bd8ff;
            }}
            QLabel {{
                color: #e8e8e8;
                background-color: transparent;
                border: none;
            }}
            QLabel#SmartParserSettingsLabel,
            QLabel#SmartParserInlineFieldLabel,
            QLabel#SmartParserFixedHeader,
            QLabel#SmartParserFixedField,
            QLabel#SmartParserFolderHint,
            QLabel#SmartParserFolderMuted {{
                color: {Theme.TEXT_SECONDARY};
                font-size: 12px;
            }}
            QLabel#SmartParserFixedHeader {{
                color: #9f9f9f;
                font-weight: 600;
            }}
            QLabel#SmartParserFixedField {{
                color: #e0e0e0;
            }}
            QLabel#SmartParserSettingsLabel {{
                color: #e0e0e0;
            }}
            QFrame#SmartParserFolderExample {{
                background-color: transparent;
                border: none;
            }}
            QLabel#SmartParserFolderChip {{
                color: #eeeeee;
                background-color: transparent;
                border: none;
                padding: 0;
                font-size: 12px;
                font-weight: 600;
            }}
            QComboBox,
            QLineEdit,
            QSpinBox {{
                background-color: {Theme.BACKGROUND_MID};
                color: #e8e8e8;
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                border-radius: 4px;
                padding: 4px 6px;
                min-height: 20px;
            }}
            QComboBox:hover,
            QLineEdit:hover,
            QSpinBox:hover {{
                border-color: {Theme.ACCENT_PRIMARY};
            }}
            QTableWidget#SmartParserPreviewTable {{
                background-color: {Theme.BACKGROUND_DARK};
                alternate-background-color: #252526;
                color: #e8e8e8;
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                border-radius: 4px;
                gridline-color: #303030;
                selection-background-color: {Theme.TABLE_SELECTION};
            }}
            QTableWidget#SmartParserPreviewTable::item {{
                padding: 3px 6px;
            }}
            QHeaderView::section {{
                background-color: #2a2a2a;
                color: {Theme.TEXT_MUTED};
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                padding: 5px 6px;
                font-weight: 500;
            }}
            QTableCornerButton::section {{
                background-color: #2a2a2a;
                border: 1px solid {Theme.BACKGROUND_LIGHT};
            }}
            QPushButton#SmartParserApplyButton {{
                background-color: {Theme.BLUE_PRIMARY};
                color: #e8e8e8;
                border: 1px solid {Theme.BLUE_HOVER};
                border-radius: 4px;
                padding: 6px 14px;
                min-height: 20px;
                font-weight: 600;
            }}
            QPushButton#SmartParserApplyButton:hover {{
                background-color: {Theme.BLUE_HOVER};
            }}
            QPushButton#SmartParserApplyButton:pressed {{
                background-color: {Theme.BLUE_PRESSED};
            }}
            QPushButton#SmartParserSecondaryButton {{
                background-color: {Theme.BACKGROUND_MID};
                color: {Theme.TEXT_MUTED};
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                border-radius: 4px;
                padding: 6px 12px;
                min-height: 20px;
            }}
            QPushButton#SmartParserSecondaryButton:hover {{
                color: #e8e8e8;
                border-color: {Theme.ACCENT_PRIMARY};
                background-color: {Theme.BACKGROUND_LIGHT};
            }}
        """

    def accept(self):
        """Save current settings and accept the dialog."""
        self.save_settings()  # Save settings on apply
        super().accept()

    def _position_settings(self) -> tuple[tuple[str, QSpinBox, int], ...]:
        return (
            ("split_sub_idx", self.split_sub_idx, 1),
            ("split_sess_idx", self.split_sess_idx, 2),
            ("regex_sub_idx", self.regex_sub_idx, 1),
            ("regex_sess_idx", self.regex_sess_idx, 2),
            ("fixed_sub_start", self.fixed_sub_start, 1),
            ("fixed_sub_len", self.fixed_sub_len, 3),
            ("fixed_sess_start", self.fixed_sess_start, 4),
            ("fixed_sess_len", self.fixed_sess_len, 1),
        )

    def save_settings(self):
        """Persist current parsing settings to QSettings."""
        settings = application_settings("SmartParser")
        settings.setValue("mode", self.mode_group.checkedId())
        settings.setValue("split_sep", self.split_sep_combo.currentIndex())
        settings.setValue("regex_preset", self.regex_preset_combo.currentIndex())
        settings.setValue("regex_pattern", self.regex_input.text())
        for key, control, _default in self._position_settings():
            settings.setValue(key, control.value())

    def load_settings(self):
        """Restore parsing settings from QSettings."""
        settings = application_settings("SmartParser")
        button = self.mode_group.button(settings.value("mode", 0, type=int))
        if button is not None:
            button.setChecked(True)
        self.split_sep_combo.setCurrentIndex(settings.value("split_sep", 0, type=int))
        self.regex_preset_combo.setCurrentIndex(
            settings.value("regex_preset", 0, type=int)
        )
        self.regex_input.setText(settings.value("regex_pattern", "", type=str))
        for key, control, default in self._position_settings():
            control.setValue(settings.value(key, default, type=int))
