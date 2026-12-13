"""Data splitting configuration dialog for train/validation/test partitioning.

Provides a visual preview canvas and configuration controls for splitting
EEG datasets into training, validation, and testing sets using various
strategies such as subject-wise, session-wise, or trial-wise splits.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum

from PyQt6.QtCore import QRect, Qt
from PyQt6.QtGui import QBrush, QColor, QPainter
from PyQt6.QtWidgets import (
    QWIDGETSIZE_MAX,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.backend.application.dataset_split_preview import (
    DatasetSplitContext,
    DatasetSplitPreviewPublication,
    DatasetSplitPreviewReceipt,
    DatasetSplitPreviewRequest,
)
from XBrainLab.backend.splitting.config import DataSplitter, DataSplittingConfig
from XBrainLab.backend.splitting.options import (
    SplitByType,
    TrainingType,
    ValSplitByType,
)
from XBrainLab.backend.splitting.specification import DatasetSplitSpecification
from XBrainLab.ui.core.base_dialog import BaseDialog
from XBrainLab.ui.dialogs.common import checkbox_stylesheet
from XBrainLab.ui.styles import icon_path
from XBrainLab.ui.styles.theme import Theme

from .data_splitting_preview_dialog import (
    DataSplittingPreviewDialog,
    split_control_defaults,
)

_NARROW_FLOW_BREAKPOINT = 800
_CHEVRON_DOWN_ICON = icon_path("chevron-down.svg")


class DrawColor(Enum):
    """Color definitions for data split preview regions.

    Attributes:
        TRAIN: Color used for training data regions.
        VAL: Color used for validation data regions.
        TEST: Color used for testing data regions.

    """

    TRAIN = QColor("#1f83d0")
    VAL = QColor("#7bb7c9")
    TEST = QColor("#2f9f64")


@dataclass(frozen=True, slots=True)
class _Region:
    """Every cell of a rectangular block uses the same horizontal fraction."""

    sessions: int
    subjects: int
    first_session: int = 0
    first_subject: int = 0
    start: float = 0
    end: float = 1

    def hold_out(self, strategy: str) -> tuple["_Region", "_Region"]:
        """Return the remainder and the illustrative holdout within this block."""
        if strategy == SplitByType.SESSION.value:
            last = max(0, self.sessions - 1)
            return replace(self, sessions=last), replace(self, first_session=last)
        if strategy == SplitByType.SUBJECT.value:
            last = max(0, self.subjects - 1)
            return replace(self, subjects=last), replace(self, first_subject=last)
        if strategy == SplitByType.TRIAL.value:
            boundary = self.end * 0.8
            return replace(self, end=boundary), replace(self, start=boundary)
        return self, _Region(0, 0)


class PreviewCanvas(QWidget):
    """Custom widget for rendering a visual preview of data split regions.

    Draws a grid representing subjects (rows) and sessions (columns),
    with colored regions indicating training, validation, and test splits.

    Attributes:
        regions: List of (_Region, DrawColor) tuples to render.
        subject_num: Number of subjects (rows) in the grid.
        session_num: Number of sessions (columns) in the grid.

    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("DataSplitPreviewCanvas")
        self.setMinimumSize(320, 260)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.regions = []  # List of (_Region, DrawColor)
        self.subject_num = 5
        self.session_num = 5

    def set_regions(self, regions):
        """Set the regions to draw and trigger a repaint.

        Args:
            regions: List of (_Region, DrawColor) tuples.

        """
        self.regions = regions
        self.update()

    @staticmethod
    def _grid_line_indices(count: int, *, maximum: int = 12) -> range:
        """Return bounded interior grid lines while preserving exact dimensions."""
        if count <= maximum:
            return range(1, count)
        step = max(1, (count - 1 + maximum - 2) // (maximum - 1))
        return range(step, count, step)

    def paintEvent(self, event):  # noqa: N802
        """Render the split preview with colored regions and grid lines.

        Args:
            event: The paint event.

        """
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#181a1d"))

        w = self.width() - 100
        h = self.height() - 50
        left = 50
        top = 20

        if self.subject_num <= 0 or self.session_num <= 0:
            painter.setPen(QColor("#edf2f7"))
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "No split groups available",
            )
            return

        delta_x = w / self.session_num
        delta_y = h / self.subject_num

        # Draw regions
        for region, color in self.regions:
            painter.setBrush(QBrush(color.value))
            painter.setPen(Qt.PenStyle.NoPen)

            for i in range(region.first_session, region.sessions):
                for j in range(region.first_subject, region.subjects):
                    x1 = left + delta_x * (i + region.start)
                    y1 = top + delta_y * j
                    x2 = left + delta_x * (i + region.end)
                    y2 = top + delta_y * (j + 1)

                    left_px = round(x1)
                    top_px = round(y1)
                    right_px = round(x2)
                    bottom_px = round(y2)
                    painter.drawRect(
                        QRect(
                            left_px,
                            top_px,
                            max(1, right_px - left_px),
                            max(1, bottom_px - top_px),
                        )
                    )

        # Draw box
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QColor("#d9e1ea"))
        painter.drawRect(left, top, int(w), int(h))

        # Grid lines
        painter.setPen(Qt.PenStyle.DashLine)
        for i in self._grid_line_indices(self.subject_num):
            d = top + h / self.subject_num * i
            painter.drawLine(left, int(d), int(left + w), int(d))

        for i in self._grid_line_indices(self.session_num):
            d = left + w / self.session_num * i
            painter.drawLine(int(d), top, int(d), int(top + h))

        # Labels
        painter.setPen(QColor("#edf2f7"))

        # X-axis Label
        painter.drawText(int(left + w / 2 - 20), int(top + h + 20), "Session")
        painter.drawText(
            int(left),
            int(top + h + 40),
            f"{self.subject_num} subjects · {self.session_num} sessions",
        )

        # Y-axis Label (Rotated)
        painter.save()
        # Translate to the position where we want the center of the text
        painter.translate(15, top + h / 2)
        painter.rotate(-90)
        # Draw text. Since we translated and rotated, (0,0) is the pivot.
        # We center the text horizontally (which is vertical on screen)
        # Assuming text width is approx 40-50px
        painter.drawText(-25, 0, "Subject")
        painter.restore()


class DataSplittingDialog(BaseDialog):
    """Dialog for configuring train/validation/test data splitting.

    Provides a visual preview of how data will be partitioned along with
    controls for selecting training type, testing strategy, validation
    strategy, and cross-validation options.

    Attributes:
        split_context: Detached counts and choices published by ApplicationService.
        subject_num: Number of subjects for preview grid.
        session_num: Number of sessions for preview grid.
        step2_window: Reference to the preview dialog (step 2).
        split_result: The finalized split result after confirmation.

    """

    def __init__(
        self,
        parent,
        *,
        split_context: DatasetSplitContext | None = None,
        publication_generation: int | None = None,
        preview_provider: (
            Callable[[DatasetSplitPreviewRequest], DatasetSplitPreviewPublication]
            | None
        ) = None,
        preview_canceller: Callable[[str], bool] | None = None,
        initial_values: dict[str, str] | None = None,
        initial_specification: DatasetSplitSpecification | None = None,
    ):
        self.initial_values = {
            str(key): str(value)
            for key, value in (initial_values or {}).items()
            if str(key).strip() and str(value).strip()
        }
        if initial_specification is not None and not isinstance(
            initial_specification,
            DatasetSplitSpecification,
        ):
            raise TypeError("initial_specification must be a DatasetSplitSpecification")
        self.initial_specification = initial_specification
        if split_context is not None and not isinstance(
            split_context,
            DatasetSplitContext,
        ):
            raise TypeError("split_context must be a DatasetSplitContext")
        if publication_generation is not None and (
            isinstance(publication_generation, bool)
            or not isinstance(publication_generation, int)
            or publication_generation < 1
        ):
            raise ValueError("publication_generation must be a positive integer")
        self.split_context = split_context
        self.publication_generation = publication_generation
        self.preview_provider = preview_provider
        self.preview_canceller = preview_canceller

        self.subject_num = (
            split_context.subject_count if split_context is not None else 0
        )
        self.session_num = (
            split_context.session_count if split_context is not None else 0
        )

        self.step2_window: DataSplittingPreviewDialog | None = None
        self.split_result: dict[str, object] | None = None
        self.split_preview_receipt: DatasetSplitPreviewReceipt | None = None

        # UI Elements
        self.canvas: PreviewCanvas | None = None
        self.train_type_combo: QComboBox | None = None
        self.test_combo: QComboBox | None = None
        self.val_combo: QComboBox | None = None
        self.cv_check: QCheckBox | None = None
        self.btn_confirm: QPushButton | None = None
        self.blocked_label: QLabel | None = None
        self.content_layout: QBoxLayout | None = None
        self.content_scroll: QScrollArea | None = None
        self.preview_group: QFrame | None = None
        self.options_group: QFrame | None = None

        super().__init__(parent, title="Data Splitting Setting")
        self.setObjectName("DataSplittingDialog")
        self.resize(860, 460)
        self.setStyleSheet(self._dialog_style())

        self._sync_availability()
        self.update_preview()

    def init_ui(self):
        """Initialize the dialog UI with preview canvas and split controls."""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(14)

        content_scroll = QScrollArea()
        self.content_scroll = content_scroll
        content_scroll.setObjectName("DataSplitContentScroll")
        content_scroll.setFrameShape(QFrame.Shape.NoFrame)
        content_scroll.setMinimumSize(500, 260)
        content_scroll.setWidgetResizable(True)
        content_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        content_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        content_widget = QWidget()
        content_widget.setObjectName("DataSplitContentWidget")
        content_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.content_layout = content_layout
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(16)
        content_widget.setLayout(content_layout)
        content_scroll.setWidget(content_widget)

        # Left: Preview
        preview_group = QFrame()
        self.preview_group = preview_group
        preview_group.setObjectName("DataSplitPreviewGroup")
        preview_group.setFrameShape(QFrame.Shape.NoFrame)
        left_layout = QVBoxLayout(preview_group)
        left_layout.setContentsMargins(12, 12, 12, 12)
        left_layout.setSpacing(12)
        preview_title = QLabel("Split strategy illustration")
        preview_title.setObjectName("DataSplitSectionTitle")
        left_layout.addWidget(preview_title)
        canvas = PreviewCanvas(self)
        canvas.subject_num = self.subject_num
        canvas.session_num = self.session_num
        self.canvas = canvas
        left_layout.addWidget(canvas)

        # Legend
        legend_layout = QHBoxLayout()
        legend_layout.setSpacing(8)
        for name, color in [
            ("Training", DrawColor.TRAIN),
            ("Validation", DrawColor.VAL),
            ("Testing", DrawColor.TEST),
        ]:
            lbl_color = QLabel("  ")
            lbl_color.setObjectName("DataSplitLegendSwatch")
            lbl_color.setStyleSheet(f"background-color: {color.value.name()};")
            legend_layout.addWidget(lbl_color)
            legend_layout.addWidget(QLabel(name))
        legend_layout.addStretch(1)
        left_layout.addLayout(legend_layout)
        content_layout.addWidget(preview_group, stretch=1)

        # Right: Options
        options_group = QFrame()
        self.options_group = options_group
        options_group.setObjectName("DataSplitOptionsGroup")
        options_group.setFrameShape(QFrame.Shape.NoFrame)
        options_group.setMinimumWidth(340)
        options_group.setMaximumWidth(360)
        options_group.setSizePolicy(
            QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Maximum,
        )
        right_layout = QVBoxLayout(options_group)
        right_layout.setContentsMargins(12, 12, 12, 12)
        right_layout.setSpacing(12)
        right_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        settings_title = QLabel("Split settings")
        settings_title.setObjectName("DataSplitSectionTitle")
        right_layout.addWidget(settings_title)

        settings_body = QWidget()
        settings_body.setObjectName("DataSplitSettingsBody")
        body_layout = QVBoxLayout(settings_body)
        body_layout.setContentsMargins(12, 0, 0, 0)
        body_layout.setSpacing(16)
        right_layout.addWidget(settings_body)
        form_layout = QGridLayout()
        form_layout.setContentsMargins(0, 0, 0, 0)
        form_layout.setHorizontalSpacing(12)
        form_layout.setVerticalSpacing(10)
        form_layout.setColumnStretch(1, 1)

        # Training Type
        train_type_combo = QComboBox()
        self.train_type_combo = train_type_combo
        train_type_combo.setObjectName("DataSplitTrainingModeInput")
        train_type_combo.addItems([i.value for i in TrainingType])
        self._configure_split_combo(train_type_combo)
        train_type_combo.currentTextChanged.connect(self._sync_strategy_options)

        # Testing Set
        test_combo = QComboBox()
        self.test_combo = test_combo
        test_combo.setObjectName("DataSplitTestingStrategyInput")
        self._configure_split_combo(test_combo)
        test_combo.currentTextChanged.connect(self._sync_strategy_options)

        # Validation Set
        val_combo = QComboBox()
        self.val_combo = val_combo
        val_combo.setObjectName("DataSplitValidationStrategyInput")
        self._configure_split_combo(val_combo)
        val_combo.currentTextChanged.connect(self.update_preview)
        for row, text, combo in (
            (0, "Training mode", train_type_combo),
            (1, "Testing", test_combo),
            (2, "Validation", val_combo),
        ):
            label = QLabel(text)
            label.setBuddy(combo)
            label.setWordWrap(True)
            form_layout.addWidget(label, row, 0)
            form_layout.addWidget(combo, row, 1)
        body_layout.addLayout(form_layout)

        cv_check = QCheckBox("Cross validation")
        self.cv_check = cv_check
        cv_check.setObjectName("DataSplitCrossValidationCheck")
        cv_check.stateChanged.connect(self.update_preview)
        body_layout.addWidget(cv_check)
        self._sync_strategy_options()
        if self.initial_specification is None:
            self._apply_initial_values()
        else:
            self._apply_initial_specification()

        blocked_label = QLabel("")
        self.blocked_label = blocked_label
        blocked_label.setWordWrap(True)
        blocked_label.setStyleSheet("color: #f59e0b;")
        body_layout.addWidget(blocked_label)
        content_layout.addWidget(options_group, stretch=0)
        content_layout.setAlignment(
            options_group,
            Qt.AlignmentFlag.AlignTop,
        )
        layout.addWidget(content_scroll, stretch=1)

        action_layout = QHBoxLayout()
        action_layout.addStretch(1)
        btn_confirm = QPushButton("Confirm")
        self.btn_confirm = btn_confirm
        btn_confirm.setObjectName("PrimaryConfirmButton")
        btn_confirm.setAutoDefault(False)
        btn_confirm.setDefault(False)
        btn_confirm.clicked.connect(self.confirm)
        action_layout.addWidget(btn_confirm)
        layout.addLayout(action_layout)
        self._update_content_flow(self.width())

    def resizeEvent(self, event):  # noqa: N802
        """Reflow preview and settings before narrow layouts can clip them."""
        self._update_content_flow(event.size().width())
        super().resizeEvent(event)

    def _update_content_flow(self, width: int) -> None:
        if (
            self.content_layout is None
            or self.preview_group is None
            or self.options_group is None
        ):
            return
        is_narrow = width < _NARROW_FLOW_BREAKPOINT
        direction = (
            QBoxLayout.Direction.TopToBottom
            if is_narrow
            else QBoxLayout.Direction.LeftToRight
        )
        if self.content_layout.direction() != direction:
            self.content_layout.setDirection(direction)

        if is_narrow:
            self.options_group.setMaximumWidth(QWIDGETSIZE_MAX)
            self.options_group.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Maximum,
            )
        else:
            self.options_group.setMaximumWidth(360)
            self.options_group.setSizePolicy(
                QSizePolicy.Policy.Fixed,
                QSizePolicy.Policy.Maximum,
            )
        self.content_layout.setAlignment(
            self.options_group,
            Qt.AlignmentFlag.AlignTop,
        )
        self.content_layout.invalidate()

    @staticmethod
    def _configure_split_combo(combo: QComboBox) -> None:
        combo.setMinimumWidth(148)
        combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        # The popup's margins belong to a separate window, outside the item view.
        view = combo.view()
        popup = view.window() if view is not None else None
        if popup is not None:
            popup.setStyleSheet("background-color: #25272a;")

    def _apply_initial_values(self) -> None:
        """Prefill only choices explicitly supplied by an assistant handoff."""
        train_type_combo = self.train_type_combo
        test_combo = self.test_combo
        val_combo = self.val_combo
        if train_type_combo is None or test_combo is None or val_combo is None:
            return

        training_mode = self.initial_values.get("training_mode", "").casefold()
        if training_mode == "individual":
            train_type_combo.setCurrentText(TrainingType.IND.value)
        elif training_mode == "full":
            train_type_combo.setCurrentText(TrainingType.FULL.value)

        strategy = self.initial_values.get("split_strategy", "").casefold()
        strategy_text = {
            "trial": (SplitByType.TRIAL.value, ValSplitByType.TRIAL.value),
            "session": (SplitByType.SESSION.value, ValSplitByType.SESSION.value),
            "subject": (SplitByType.SUBJECT.value, ValSplitByType.SUBJECT.value),
        }.get(strategy)
        if strategy_text is not None:
            test_combo.setCurrentText(strategy_text[0])
            val_combo.setCurrentText(strategy_text[1])

    def _apply_initial_specification(self) -> None:
        """Restore the last application-owned split before assistant draft hints."""
        specification = split_control_defaults(self.initial_specification)
        if specification is None:
            return
        if self.train_type_combo is not None:
            self.train_type_combo.setCurrentText(specification.train_type)
        if self.cv_check is not None:
            self.cv_check.setChecked(specification.is_cross_validation)
        if self.test_combo is not None and specification.test_splitters:
            self.test_combo.setCurrentText(specification.test_splitters[0].split_type)
        if self.val_combo is not None:
            if specification.val_splitters:
                self.val_combo.setCurrentText(specification.val_splitters[0].split_type)
            else:
                self.val_combo.setCurrentText(ValSplitByType.DISABLE.value)

    def _sync_strategy_options(self, *_args) -> None:
        """Render the current application-owned availability projection."""
        context = self.split_context
        if (
            context is None
            or self.train_type_combo is None
            or self.test_combo is None
            or self.val_combo is None
        ):
            self.update_preview()
            return
        is_individual = self.train_type_combo.currentText() == TrainingType.IND.value
        test_values = (
            context.individual_test_strategies
            if is_individual
            else context.full_test_strategies
        )
        self._replace_combo_items(self.test_combo, test_values)
        validation_values = context.validation_strategies_for(
            self.train_type_combo.currentText(),
            test_strategy=self.test_combo.currentText(),
        )
        self._replace_combo_items(self.val_combo, validation_values)
        reason = context.individual_subject_unavailable_reason if is_individual else ""
        self.test_combo.setToolTip(reason)
        self.val_combo.setToolTip(reason)
        self.update_preview()

    @staticmethod
    def _replace_combo_items(combo: QComboBox, values: tuple[str, ...]) -> None:
        selected = combo.currentText()
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(values)
        combo.setCurrentText(selected if selected in values else values[0])
        combo.blockSignals(False)

    def update_preview(self, *args):
        """Recalculate and redraw the split preview based on current settings."""
        if (
            not self.canvas
            or not self.train_type_combo
            or not self.test_combo
            or not self.val_combo
        ):
            return
        if self.subject_num <= 0 or self.session_num <= 0:
            self.canvas.set_regions([])
            return

        individual = self.train_type_combo.currentText() == TrainingType.IND.value
        scope = _Region(self.session_num, 1 if individual else self.subject_num)
        remaining, test = scope.hold_out(self.test_combo.currentText())
        train, validation = remaining.hold_out(self.val_combo.currentText())
        self.canvas.set_regions(
            [
                (train, DrawColor.TRAIN),
                (validation, DrawColor.VAL),
                (test, DrawColor.TEST),
            ]
        )

    def confirm(self):
        """Build the splitting config and open the preview dialog (step 2)."""
        if (
            not self.train_type_combo
            or not self.val_combo
            or not self.test_combo
            or not self.cv_check
        ):
            return
        if not self._sync_availability():
            return

        validation = ValSplitByType(self.val_combo.currentText())
        config = DataSplittingConfig(
            train_type=TrainingType(self.train_type_combo.currentText()),
            is_cross_validation=self.cv_check.isChecked(),
            val_splitter_list=[]
            if validation is ValSplitByType.DISABLE
            else [DataSplitter(validation)],
            test_splitter_list=[
                DataSplitter(SplitByType(self.test_combo.currentText()))
            ],
        )
        if self.initial_specification is not None:
            config.seed = self.initial_specification.seed

        self.step2_window = DataSplittingPreviewDialog(
            self.parent(),
            "Data Splitting Step 2",
            split_context=self.split_context,
            publication_generation=self.publication_generation,
            config=config,
            preview_provider=self.preview_provider,
            preview_canceller=self.preview_canceller,
            initial_values=self.initial_values,
            initial_specification=self.initial_specification,
        )
        if self.step2_window.exec():
            split_result = self.step2_window.get_result()
            preview_receipt = self.step2_window.get_preview_receipt()
            if split_result is None or preview_receipt is None:
                return
            self.split_result = split_result
            self.split_preview_receipt = preview_receipt
            super().accept()
        else:
            draft = self.step2_window.get_current_specification()
            if draft is not None:
                self.initial_specification = draft
            return

    def get_result(self):
        """Return the split configuration payload from the preview dialog.

        Returns:
            A serializable split configuration or None if not confirmed.

        """
        return self.split_result

    def get_preview_receipt(self) -> DatasetSplitPreviewReceipt | None:
        """Return detached evidence for the exact accepted split preview."""
        return self.split_preview_receipt

    def _sync_availability(self) -> bool:
        """Reflect whether detached context and preview service are available."""
        if self.split_context is None:
            message = "Dataset splitting context is unavailable."
        elif not self.split_context.epoch_available:
            message = "Create EEG epochs before splitting data."
        elif self.publication_generation is None:
            message = "Refresh the workflow before splitting data."
        elif self.preview_provider is None or self.preview_canceller is None:
            message = "Dataset split preview is unavailable."
        else:
            message = ""
        if self.btn_confirm is not None:
            self.btn_confirm.setEnabled(not message)
            self.btn_confirm.setToolTip(message)
        if self.blocked_label is not None:
            self.blocked_label.setText(message)
            self.blocked_label.setVisible(bool(message))
        return not message

    @staticmethod
    def _dialog_style() -> str:
        style = (
            """
        QDialog#DataSplittingDialog {
            background: #1b1b1d;
            color: #f2f5f8;
        }
        QScrollArea#DataSplitContentScroll,
        QScrollArea#DataSplitContentScroll > QWidget > QWidget,
        QWidget#DataSplitContentWidget,
        QWidget#DataSplitSettingsBody {
            border: none;
            background: transparent;
        }
        QLabel {
            background: transparent;
            color: #f2f5f8;
        }
        QFrame#DataSplitPreviewGroup,
        QFrame#DataSplitOptionsGroup {
            border: none;
            border-radius: 6px;
            background: #202225;
        }
        QLabel#DataSplitSectionTitle {
            color: #f2f5f8;
            font-weight: 700;
            font-size: 14px;
        }
        QLabel#DataSplitLegendSwatch {
            border-radius: 2px;
            min-width: 18px;
            max-width: 18px;
            min-height: 12px;
            max-height: 12px;
        }
        QWidget#DataSplitPreviewCanvas {
            background: #181a1d;
            border: 1px solid #3d454d;
            border-radius: 6px;
        }
        QComboBox {
            background: #25272a;
            color: #f2f5f8;
            border: 1px solid #3d454d;
            border-radius: 4px;
            padding: 5px 28px 5px 8px;
        }
        QComboBox::drop-down {
            subcontrol-origin: padding;
            subcontrol-position: top right;
            border: none;
            background: transparent;
            width: 24px;
        }
        QComboBox::down-arrow {
            image: url("__CHEVRON_DOWN_ICON__");
            width: 10px;
            height: 10px;
        }
        QComboBox QAbstractItemView {
            background: #25272a;
            color: #f2f5f8;
            selection-background-color: __TABLE_SELECTION__;
            selection-color: #ffffff;
        }
        QCheckBox#DataSplitCrossValidationCheck {
            background: transparent;
            border: none;
        }
        """
            + checkbox_stylesheet()
            + """
        QPushButton#PrimaryConfirmButton {
            min-width: 128px;
            padding: 7px 12px;
            border-radius: 4px;
            border: 1px solid #0a7fc7;
            background: #0069a8;
            color: #f2f5f8;
            font-weight: 700;
        }
        QPushButton#PrimaryConfirmButton:hover {
            background: #0a7fc7;
        }
        QPushButton#PrimaryConfirmButton:disabled {
            border-color: #3d454d;
            background: #2a2c30;
            color: #87909b;
        }
        """
        )
        return style.replace("__CHEVRON_DOWN_ICON__", _CHEVRON_DOWN_ICON).replace(
            "__TABLE_SELECTION__",
            Theme.TABLE_SELECTION,
        )
