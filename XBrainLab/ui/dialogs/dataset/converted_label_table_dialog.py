"""Format help for importing a converted trial or event label table."""

from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.core.base_dialog import BaseDialog


class ConvertedLabelTableDialog(BaseDialog):
    """Explain the converted label table format."""

    def __init__(self, parent: QWidget | None = None) -> None:
        self.close_button: QPushButton
        super().__init__(
            parent=parent,
            title="Load Converted Label Table",
            width=760,
            height=660,
        )

    def init_ui(self) -> None:
        self.setObjectName("DataImportConvertedLabelDialog")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(14)

        header = QFrame()
        header.setObjectName("DataImportPanelHeader")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(4)
        title = QLabel("XBrainLab label table")
        title.setObjectName("DataImportPanelTitle")
        detail = QLabel(
            "Create this CSV/TSV when XBrainLab can load a label file but cannot "
            "tell which values are labels or where they belong in the EEG."
        )
        detail.setObjectName("DataImportPanelSubtitle")
        detail.setWordWrap(True)
        header_layout.addWidget(title)
        header_layout.addWidget(detail)
        layout.addWidget(header)

        structure_title = QLabel("Required structure")
        structure_title.setObjectName("DataImportSourceTitle")
        layout.addWidget(structure_title)

        requirements = (
            (
                "One row per label",
                "Each row describes one trial, event, sample, or interval.",
            ),
            (
                "Column named label",
                "This is the class or target value used for training.",
            ),
            (
                "One placement column",
                "This tells XBrainLab where the label belongs in the EEG.",
            ),
        )
        structure_grid = self._card_grid()
        for column, (heading, description) in enumerate(requirements):
            structure_grid.addWidget(
                self._label_table_requirement_card(
                    str(column + 1), heading, description
                ),
                0,
                column,
            )

        layout.addLayout(structure_grid)

        placement_title = QLabel("Choose the placement that matches your file")
        placement_title.setObjectName("DataImportSourceTitle")
        layout.addWidget(placement_title)
        placements = (
            (
                "EEG event code",
                "event_code,label",
                "Use when label rows refer to event codes in the EEG file.",
            ),
            (
                "Timestamp",
                "onset_seconds,label",
                "Use when labels have event start times in seconds.",
            ),
            (
                "Sample index",
                "sample,label",
                "Use when labels point to EEG sample numbers.",
            ),
            (
                "Interval",
                "onset_seconds,duration_seconds,label",
                "Use when labels cover a time range.",
            ),
        )
        placement_grid = self._card_grid()
        for index, (heading, columns, description) in enumerate(placements):
            placement_grid.addWidget(
                self._label_table_alignment_tile(heading, columns, description),
                *divmod(index, 2),
            )

        layout.addLayout(placement_grid)

        examples = (
            (
                "Example: labels follow EEG event codes",
                "event_code,label\n769,left_hand\n770,right_hand",
            ),
            (
                "Example: labels have timestamps",
                "onset_seconds,label\n12.50,left_hand\n16.00,right_hand",
            ),
        )
        example_grid = self._card_grid()
        for column, (heading, body) in enumerate(examples):
            example_grid.addWidget(
                self._label_table_example_card(heading, body), 0, column
            )

        layout.addLayout(example_grid)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.addStretch()
        self.close_button = QPushButton("Close")
        self.close_button.setObjectName("DataImportPrimaryButton")
        self.close_button.clicked.connect(self.accept)
        footer.addWidget(self.close_button)
        layout.addLayout(footer)

    @staticmethod
    def _card_grid() -> QGridLayout:
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        return grid

    def get_result(self) -> dict[str, Any]:
        return {}

    @staticmethod
    def _label_table_requirement_card(
        number: str,
        title: str,
        detail: str,
    ) -> QFrame:
        card = QFrame()
        card.setObjectName("DataImportFormatRequirement")
        layout = QHBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(9)
        number_label = QLabel(number)
        number_label.setObjectName("DataImportStepNumber")
        number_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        number_label.setFixedSize(24, 24)
        text_layout = QVBoxLayout()
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(3)
        title_label = QLabel(title)
        title_label.setObjectName("DataImportSourceTitle")
        detail_label = QLabel(detail)
        detail_label.setObjectName("DataImportSourceDetail")
        detail_label.setWordWrap(True)
        text_layout.addWidget(title_label)
        text_layout.addWidget(detail_label)
        layout.addWidget(number_label, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addLayout(text_layout, stretch=1)
        return card

    @staticmethod
    def _label_table_alignment_tile(title: str, columns: str, detail: str) -> QFrame:
        tile = QFrame()
        tile.setObjectName("DataImportFormatTile")
        layout = QVBoxLayout(tile)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)
        title_label = QLabel(title)
        title_label.setObjectName("DataImportSourceTitle")
        columns_label = QLabel(columns)
        columns_label.setObjectName("DataImportCodeInline")
        detail_label = QLabel(detail)
        detail_label.setObjectName("DataImportSourceDetail")
        detail_label.setWordWrap(True)
        layout.addWidget(title_label)
        layout.addWidget(columns_label)
        layout.addWidget(detail_label)
        return tile

    @staticmethod
    def _label_table_example_card(title: str, body: str) -> QFrame:
        card = QFrame()
        card.setObjectName("DataImportCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(7)
        title_label = QLabel(title)
        title_label.setObjectName("DataImportSourceTitle")
        body_label = QLabel(body)
        body_label.setObjectName("DataImportCodeBlock")
        body_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(title_label)
        layout.addWidget(body_label)
        return card
