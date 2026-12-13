"""Base panel class providing a standardized interface for all application panels."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6 import sip
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QWidget

from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.ui.application_publication_renderer import (
    is_valid_application_view_publication,
)
from XBrainLab.ui.core.observer_bridge import QtObserverBridge

if TYPE_CHECKING:
    from collections.abc import Callable

    from XBrainLab.backend.application.view_publication import (
        ApplicationViewPublication,
    )
    from XBrainLab.ui.application_capabilities import (
        ApplicationViewPublicationPort,
    )
    from XBrainLab.ui.application_publication_renderer import (
        ApplicationPublicationRenderLedger,
    )


class BasePanel(QWidget):
    """Panels initialize their UI and bridges after their own setup."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.main_window = parent if getattr(parent, "study", None) else None
        self._bridges: list[QtObserverBridge] = []

    def init_ui(self) -> None:
        """Build the panel contents."""
        raise NotImplementedError

    def update_panel(self, *args, **kwargs) -> None:
        """Refresh on observer or navigation events when needed."""

    _application_view_publication: ApplicationViewPublication | None
    _application_render_ledger: ApplicationPublicationRenderLedger
    _last_application_revision: int

    def _read_panel_publication(
        self,
        port: ApplicationViewPublicationPort | None,
        *,
        fallback: Callable[[], ApplicationViewPublication | None] | None = None,
    ) -> ApplicationViewPublication | None:
        """Prefer pending work and preserve the latest committed revision."""
        pending = self._application_render_ledger.pending_publication
        if pending is not None and pending.revision > self._last_application_revision:
            self._application_view_publication = pending
            return pending
        if port is None:
            return fallback() if fallback is not None else None
        try:
            publication = port.get_view_publication()
        except Exception:
            logger.error(
                "%s application publication is unavailable.",
                type(self).__name__.removesuffix("Panel"),
                exc_info=True,
            )
            self._application_view_publication = None
            return None
        if not is_valid_application_view_publication(publication):
            self._application_view_publication = None
        elif publication.revision >= self._last_application_revision:
            self._application_view_publication = publication
        return self._application_view_publication

    def _create_bridge(
        self,
        controller: Observable | None,
        event: str,
        handler: Callable,
    ) -> QtObserverBridge | None:
        """Keep the subscription alive until panel cleanup."""
        if controller is None:
            return None
        bridge = QtObserverBridge(controller, event, self)
        bridge.connect_to(handler)
        self._bridges.append(bridge)
        return bridge

    def set_busy(self, busy: bool):
        """Set the panel's busy state, updating cursor and interactivity.

        Args:
            busy: If ``True``, shows a wait cursor and disables the widget.

        """
        if sip.isdeleted(self):
            return
        try:
            cursor = Qt.CursorShape.WaitCursor if busy else Qt.CursorShape.ArrowCursor
            self.setCursor(cursor)
            self.setEnabled(not busy)
        except RuntimeError:
            return

    def cleanup(self) -> None:
        """Clean up resources, bridges, or threads on close.

        Unsubscribes all observer bridges created via ``_create_bridge``.
        Subclasses should call ``super().cleanup()`` when overriding.
        """
        for bridge in self._bridges:
            bridge.cleanup()
        self._bridges.clear()
