"""Import wizard page layout, viewport sizing and navigation chrome."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PyQt6.QtCore import QSize, Qt, QTimer
from PyQt6.QtGui import QResizeEvent, QShowEvent, QWheelEvent
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.ui.core.base_dialog import BaseDialog
from XBrainLab.ui.dialogs.dataset.wizard_state import WIZARD_STEPS
from XBrainLab.ui.styles.import_wizard import IMPORT_WIZARD_STYLE
from XBrainLab.ui.styles.theme import Theme


class _CurrentStepStackedWidget(QStackedWidget):
    """Stacked widget whose scroll size follows only the visible step."""

    def sizeHint(self) -> QSize:  # noqa: N802
        current = self.currentWidget()
        return current.sizeHint() if current is not None else super().sizeHint()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        current = self.currentWidget()
        if current is None:
            return super().minimumSizeHint()
        return current.minimumSizeHint()


class _StepScrollArea(QScrollArea):
    """Scroll area that ignores wheel input when the current step fits."""

    def wheelEvent(self, event: QWheelEvent | None) -> None:  # noqa: N802
        if event is None:
            super().wheelEvent(event)
            return
        if self.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff:
            scrollbar = self.verticalScrollBar()
            if scrollbar is not None:
                scrollbar.setValue(0)
            event.accept()
            return
        super().wheelEvent(event)


class ImportWizardFrame(BaseDialog):
    """Keep the visible page and footer sized independently of import decisions."""

    def _build_frame(
        self,
        builders: Sequence[Callable[[str, QVBoxLayout], None]],
        *,
        remap: bool,
        previous: Callable[[], None],
        advance: Callable[[], None],
        fit_trees: Callable[[], None],
        fit_review: Callable[[], None],
    ) -> None:
        self._fit_trees = fit_trees
        self._fit_review = fit_review
        self._working_step_height: int | None = None
        self.setStyleSheet(IMPORT_WIZARD_STYLE)
        self.setObjectName("DataImportWizardDialog")
        root_layout = QVBoxLayout(self)
        root_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root_layout.setContentsMargins(20, 18, 20, 16)
        root_layout.setSpacing(14)

        root_layout.addLayout(self._make_stepper())
        self.step_stack = _CurrentStepStackedWidget(self)
        self.step_stack.setObjectName("DataImportWizardSteps")
        self._review_target_indices: dict[str, int] = {}
        for title, build in zip(self._step_titles, builders, strict=True):
            panel = QWidget()
            panel.setObjectName("DataImportStepPanel")
            layout = QVBoxLayout(panel)
            layout.setContentsMargins(0, 2, 0, 0)
            layout.setSpacing(14)
            build(title, layout)
            layout.addStretch()
            self._review_target_indices[title] = self.step_stack.addWidget(panel)

        self.scroll_area = _StepScrollArea(self)
        self.scroll_area.setObjectName("DataImportStepScrollArea")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.scroll_area.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.scroll_area.setWidget(self.step_stack)
        root_layout.addWidget(self.scroll_area, stretch=1)

        self._add_footer(root_layout, remap, previous, advance)

    def _make_stepper(self) -> QHBoxLayout:
        stepper_layout = QHBoxLayout()
        stepper_layout.setContentsMargins(0, 0, 0, 0)
        stepper_layout.setSpacing(8)
        self._step_titles = [title for title, _ in WIZARD_STEPS]
        self.step_labels: list[QLabel] = []
        for index, title in enumerate(self._step_titles, start=1):
            step_label = QLabel(f"{index}. {title}")
            step_label.setObjectName("DataImportStepLabel")
            step_label.setAlignment(
                Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
            )
            step_label.setMinimumHeight(34)
            stepper_layout.addWidget(step_label, stretch=1)
            self.step_labels.append(step_label)

        return stepper_layout

    def _add_footer(
        self,
        root_layout: QVBoxLayout,
        remap: bool,
        previous: Callable[[], None],
        advance: Callable[[], None],
    ) -> None:
        separator = QFrame()
        separator.setObjectName("DataImportFooterSeparator")
        separator.setFrameShape(QFrame.Shape.HLine)
        separator.setFrameShadow(QFrame.Shadow.Sunken)
        root_layout.addWidget(separator)

        footer_frame = QFrame()
        footer_frame.setObjectName("DataImportFooter")
        footer_layout = QHBoxLayout(footer_frame)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        footer_layout.setSpacing(8)
        self.back_button = QPushButton("Back")
        self.back_button.setObjectName("DataImportSecondaryButton")
        self.back_button.setStyleSheet(self._secondary_button_style())
        self.back_button.clicked.connect(previous)
        self.next_button = QPushButton("Next")
        self.next_button.setObjectName("DataImportNextButton")
        self.next_button.setStyleSheet(self._primary_button_style())
        self.next_button.clicked.connect(advance)

        self.apply_button = QPushButton(
            "Apply Remap" if remap else "Confirm and Import"
        )
        self.apply_button.setObjectName("DataImportConfirmButton")
        self.apply_button.setStyleSheet(self._primary_button_style())
        self.apply_button.clicked.connect(self.accept)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("DataImportSecondaryButton")
        self.cancel_button.setStyleSheet(self._secondary_button_style())
        self.cancel_button.clicked.connect(self.reject)
        footer_layout.addWidget(self.cancel_button)
        footer_layout.addStretch()
        footer_layout.addWidget(self.back_button)
        footer_layout.addWidget(self.next_button)
        footer_layout.addWidget(self.apply_button)
        root_layout.addWidget(footer_frame)

    @staticmethod
    def _primary_button_style() -> str:
        return f"""
            QPushButton {{
                background-color: {Theme.BLUE_PRIMARY};
                color: #e8e8e8;
                border: 1px solid {Theme.BLUE_HOVER};
                border-radius: 4px;
                padding: 6px 14px;
                min-height: 20px;
                font-weight: 600;
            }}
            QPushButton:hover {{ background-color: {Theme.BLUE_HOVER}; }}
            QPushButton:pressed {{ background-color: {Theme.BLUE_PRESSED}; }}
            QPushButton:disabled {{
                background-color: {Theme.BTN_DISABLED_BG};
                color: {Theme.BTN_DISABLED_TEXT};
                border: 1px solid {Theme.BTN_DISABLED_BORDER};
            }}
        """

    @staticmethod
    def _secondary_button_style() -> str:
        return f"""
            QPushButton {{
                background-color: {Theme.BACKGROUND_MID};
                color: {Theme.TEXT_MUTED};
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                border-radius: 4px;
                padding: 6px 12px;
                min-height: 20px;
            }}
            QPushButton:hover {{
                color: #e8e8e8;
                border-color: {Theme.ACCENT_PRIMARY};
                background-color: {Theme.BACKGROUND_LIGHT};
            }}
            QPushButton:disabled {{
                color: {Theme.BTN_DISABLED_TEXT};
                background-color: {Theme.BTN_DISABLED_BG};
                border: 1px solid {Theme.BTN_DISABLED_BORDER};
            }}
        """

    def _reset_step_scroll_position(self) -> None:
        if not hasattr(self, "scroll_area"):
            return
        horizontal = self.scroll_area.horizontalScrollBar()
        vertical = self.scroll_area.verticalScrollBar()
        if horizontal is not None:
            horizontal.setValue(horizontal.minimum())
        if vertical is not None:
            vertical.setValue(vertical.minimum())

    def _sync_step_dialog_geometry(self) -> None:
        """Fit short pages to their content and restore the working height on return."""
        if not self.isVisible() or not hasattr(self, "scroll_area"):
            return
        restore_height = self._working_step_height
        if (
            self.step_stack.currentIndex()
            == self._review_target_indices["Match Labels"]
        ):
            if restore_height is not None:
                self._working_step_height = None
                self.resize_preserving_center(QSize(self.width(), restore_height))
            return

        if restore_height is None:
            restore_height = self.height()
            self._working_step_height = restore_height
        current_page = self.step_stack.currentWidget()
        viewport = self.scroll_area.viewport()
        if current_page is None or viewport is None or viewport.height() <= 0:
            return
        original_height = self.height()
        original_viewport_height = viewport.height()
        page_layout = current_page.layout()
        if page_layout is not None:
            page_layout.activate()
        content_height = self._step_content_height(current_page)
        chrome_height = max(self.height() - viewport.height(), 150)
        target_height = min(content_height + chrome_height, restore_height)
        if target_height != original_height:
            projected_height = max(
                1, original_viewport_height + target_height - original_height
            )
            self._sync_scroll_policy(projected_height)
            self.resize_preserving_center(QSize(self.width(), target_height))
            self._sync_scroll_policy(projected_height)

    def _step_content_height(self, current_page: QWidget) -> int:
        """Return the settled content height for scroll and window sizing."""
        final_page = (
            hasattr(self, "step_stack")
            and self.step_stack.count() > 0
            and current_page is self.step_stack.widget(self.step_stack.count() - 1)
        )
        if final_page:
            self._fit_review()
            page_layout = current_page.layout()
            if page_layout is not None:
                page_layout.activate()
            return current_page.minimumSizeHint().height()
        if current_page.hasHeightForWidth() and current_page in (
            self.step_stack.widget(0),
            self.step_stack.widget(1),
            self.step_stack.widget(2),
        ):
            return max(
                current_page.minimumSizeHint().height(),
                current_page.heightForWidth(current_page.width()),
            )
        return max(
            current_page.sizeHint().height(),
            current_page.minimumSizeHint().height(),
        )

    def _sync_step_labels(self, current: int) -> None:
        if not hasattr(self, "step_labels"):
            return
        self._sync_step_label_text()
        for index, label in enumerate(self.step_labels):
            if index < current:
                state = "done"
            elif index == current:
                state = "active"
            else:
                state = "upcoming"
            label.setProperty("stepState", state)
            style = label.style()
            if style is not None:
                style.unpolish(label)
                style.polish(label)
            label.updateGeometry()
            label.repaint()

    def _sync_step_label_text(self) -> None:
        if not hasattr(self, "step_labels"):
            return
        spacing = 8 * max(len(self._step_titles) - 1, 0)
        available_width = max(self.width() - 40 - spacing, 0)
        full_cell_widths = [
            label.fontMetrics().horizontalAdvance(f"{index}. {title}") + 20
            for index, (label, title) in enumerate(
                zip(self.step_labels, self._step_titles, strict=True),
                start=1,
            )
        ]
        full_width = max(full_cell_widths, default=0) * len(full_cell_widths)
        self._set_step_titles(compact=full_width > available_width)
        # Native font metrics can settle after the first layout pass.
        QTimer.singleShot(0, self._compact_clipped_step_labels)

    def _set_step_titles(self, *, compact: bool) -> None:
        for index, (label, title) in enumerate(
            zip(self.step_labels, self._step_titles, strict=True)
        ):
            caption = WIZARD_STEPS[index][1] if compact else title
            text = f"{index + 1}. {caption}"
            label.setText(self._elide_step_label_text(label, text) if compact else text)
            label.setToolTip(title if compact else "")

    @staticmethod
    def _elide_step_label_text(label: QLabel, text: str) -> str:
        """Fit one compact step label to its styled native content rectangle."""
        available_width = label.contentsRect().width()
        if available_width <= 0:
            return text
        metrics = label.fontMetrics()
        if metrics.horizontalAdvance(text) <= available_width:
            return text
        for elide_width in range(available_width, -1, -1):
            fitted = metrics.elidedText(
                text,
                Qt.TextElideMode.ElideRight,
                elide_width,
            )
            if metrics.horizontalAdvance(fitted) <= available_width:
                return fitted
        return ""

    def _compact_clipped_step_labels(self) -> None:
        """Use compact step titles when native layout allocation clips text."""
        if not hasattr(self, "step_labels"):
            return
        clipped = any(
            label.contentsRect().width() > 0
            and label.fontMetrics().horizontalAdvance(label.text())
            > label.contentsRect().width() + 1
            for label in self.step_labels
        )
        if clipped:
            self._set_step_titles(compact=True)
            for label in self.step_labels:
                label.updateGeometry()

    def resizeEvent(self, event: QResizeEvent | None) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_step_label_text()
        if hasattr(self, "scroll_area"):
            self._fit_trees()
            self._sync_scroll_policy()

    def showEvent(self, event: QShowEvent | None) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_step_dialog_geometry()
        QTimer.singleShot(0, self._fit_trees)
        QTimer.singleShot(0, self._sync_step_dialog_geometry)
        QTimer.singleShot(0, self._sync_scroll_policy)

    def _sync_scroll_policy(self, viewport_height: int | None = None) -> None:
        """Apply scrolling against an actual or projected viewport height."""
        if not hasattr(self, "scroll_area"):
            return
        if viewport_height is None:
            viewport = self.scroll_area.viewport()
            if viewport is None:
                return
            viewport_height = int(viewport.height())
        current = self.step_stack.currentWidget()
        if current is None or viewport_height <= 0:
            return
        content_height = self._step_content_height(current)
        needs_scroll = content_height > viewport_height + 4
        target_height = content_height if needs_scroll else viewport_height
        if self.step_stack.minimumHeight() != target_height:
            self.step_stack.setFixedHeight(target_height)
        policy = (
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if needs_scroll
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        if self.scroll_area.verticalScrollBarPolicy() != policy:
            self.scroll_area.setVerticalScrollBarPolicy(policy)
        if policy == Qt.ScrollBarPolicy.ScrollBarAlwaysOff:
            scrollbar = self.scroll_area.verticalScrollBar()
            if scrollbar is not None:
                scrollbar.setValue(0)
