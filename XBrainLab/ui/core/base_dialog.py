"""Base dialog class providing standardized initialization for all dialogs."""

from __future__ import annotations

from PyQt6.QtCore import QPoint, QRect, QSize, QTimer
from PyQt6.QtGui import QGuiApplication, QIcon, QMoveEvent, QPaintEvent, QShowEvent
from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QPushButton

from XBrainLab.ui.dialogs.common import dark_dialog_stylesheet
from XBrainLab.ui.window_placement import center_widget_on_screen

_DIALOG_SCREEN_MARGIN = 24


class BaseDialog(QDialog):
    """Abstract base class for all application dialogs.

    Standardizes initialization (title and size) and
    enforces subclass implementation of ``init_ui`` and ``get_result``.

    """

    def __init__(
        self,
        parent=None,
        title: str = "",
        width: int | None = None,
        height: int | None = None,
        *,
        defer_first_frame: bool = False,
    ):
        """Initialize the dialog with optional size.

        Args:
            parent: Optional parent widget.
            title: The dialog window title.
            width: Optional initial width in pixels.
            height: Optional initial height in pixels.
            defer_first_frame: Reveal the Windows dialog after its initial paint.

        """
        self._content_anchor_center: QPoint | None = None
        self._setting_stable_geometry = False
        self._first_frame_reveal: QTimer | None = None
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setStyleSheet(dark_dialog_stylesheet())

        if width or height:
            self.resize(width or self.width(), height or self.height())
        self.init_ui()
        self._normalize_dialog_buttons()
        self._fit_to_available_screen()
        if defer_first_frame and QGuiApplication.platformName() == "windows":
            # A newly shown HWND can expose white pixels before Qt flushes its
            # first backing-store paint. Reveal after that paint, not a delay.
            self.setWindowOpacity(0)
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._reveal_first_frame)
            self._first_frame_reveal = timer

    def paintEvent(self, event: QPaintEvent | None) -> None:  # noqa: N802
        super().paintEvent(event)
        timer = self._first_frame_reveal
        if timer is not None and not timer.isActive():
            # The queued turn runs after the children paint and the store flushes.
            timer.start(0)

    def _reveal_first_frame(self) -> None:
        timer = self._first_frame_reveal
        self._first_frame_reveal = None
        if timer is not None:
            timer.deleteLater()
        self.setWindowOpacity(1)

    def showEvent(self, event: QShowEvent | None) -> None:  # noqa: N802
        """Keep top-level dialogs usable on the screen where they open."""
        self._fit_to_available_screen()
        super().showEvent(event)
        self._content_anchor_center = QPoint(self.geometry().center())

    def moveEvent(self, event: QMoveEvent | None) -> None:  # noqa: N802
        """Treat an explicit window move as the new dynamic-content anchor."""
        super().moveEvent(event)
        if self.isVisible() and not self._setting_stable_geometry:
            self._content_anchor_center = QPoint(self.geometry().center())

    def _fit_to_available_screen(self) -> None:
        screen = self.screen()
        if screen is None:
            return
        margin = 2 * _DIALOG_SCREEN_MARGIN
        limit = (screen.availableGeometry().size() - QSize(margin, margin)).expandedTo(
            QSize(1, 1)
        )
        minimum = self.minimumSize()
        if minimum != minimum.boundedTo(limit):
            self.setMinimumSize(minimum.boundedTo(limit))
        self.resize(self.size().expandedTo(QSize(1, 1)).boundedTo(limit))
        center_widget_on_screen(self, screen)

    def resize_preserving_center(self, target_size: QSize) -> None:
        """Resize dynamic content without letting the dialog drift on screen."""
        screen = self.screen()
        if screen is None:
            self.resize(target_size)
            return

        available = screen.availableGeometry().adjusted(
            _DIALOG_SCREEN_MARGIN,
            _DIALOG_SCREEN_MARGIN,
            -_DIALOG_SCREEN_MARGIN,
            -_DIALOG_SCREEN_MARGIN,
        )
        if available.width() <= 0 or available.height() <= 0:
            available = screen.availableGeometry()

        size = (
            target_size.expandedTo(self.minimumSize())
            .expandedTo(QSize(1, 1))
            .boundedTo(self.maximumSize())
            .boundedTo(available.size())
        )
        current_geometry = self.geometry()
        center = self._content_anchor_center
        if center is None:
            center = (
                current_geometry.center()
                if current_geometry.isValid()
                else available.center()
            )
        target = QRect(QPoint(), size)
        target.moveCenter(center)
        if target.left() < available.left():
            target.moveLeft(available.left())
        if target.right() > available.right():
            target.moveRight(available.right())
        if target.top() < available.top():
            target.moveTop(available.top())
        if target.bottom() > available.bottom():
            target.moveBottom(available.bottom())
        self._setting_stable_geometry = True
        try:
            self.setGeometry(target)
        finally:
            self._setting_stable_geometry = False
        self._content_anchor_center = QPoint(target.center())

    def fit_to_content(
        self,
        *,
        minimum_width: int = 0,
        minimum_height: int = 0,
        maximum_width: int | None = None,
        maximum_height: int | None = None,
    ) -> None:
        """Fit visible content while preserving the current visual anchor."""
        layout = self.layout()
        if layout is not None:
            layout.activate()
        hint = self.sizeHint()
        width = max(minimum_width, hint.width())
        height = max(minimum_height, hint.height())
        if maximum_width is not None:
            width = min(width, maximum_width)
        if maximum_height is not None:
            height = min(height, maximum_height)
        self.resize_preserving_center(QSize(width, height))

    def _normalize_dialog_buttons(self) -> None:
        """Normalize dialog buttons without removing intentional action icons.

        Some Qt platform styles draw an enter/return indicator for default or
        auto-default buttons. XBrainLab dialogs use explicit button labels, so
        the platform glyph adds noise. Standard OK/Cancel icons are also hidden,
        while icons on explicit product actions remain intact.
        """
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
            button.setDefault(False)
        for button_box in self.findChildren(QDialogButtonBox):
            for standard_button in (
                QDialogButtonBox.StandardButton.Ok,
                QDialogButtonBox.StandardButton.Cancel,
            ):
                standard_widget = button_box.button(standard_button)
                if standard_widget is not None:
                    standard_widget.setIcon(QIcon())

    def init_ui(self) -> None:
        """Build the dialog contents before button and screen normalization."""
        raise NotImplementedError

    def get_result(self):
        """Return the dialog-specific result after acceptance."""
        raise NotImplementedError
