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
    """Abstract base class for all application panels.

    Enforces a consistent interface for initialization, update, and
    cleanup. Subclasses must call ``init_ui()`` and optionally
    ``_setup_bridges()`` explicitly after their own setup.

    Attributes:
        main_window: Reference to the parent ``MainWindow``, or ``None``.

    """

    def __init__(self, parent=None):
        """Initialize the base panel.

        Args:
            parent: Optional parent widget (typically ``MainWindow``).

        """
        super().__init__(parent)
        # Attempt to resolve main_window from parent
        self.main_window = parent if getattr(parent, "study", None) else None

        # Registry for bridges created via _create_bridge
        self._bridges: list[QtObserverBridge] = []

        # Note: We do NOT call _setup_bridges() or init_ui() here to allow
        # subclasses to perform necessary setup (like creating actions/helpers)
        # before UI initialization. Subclasses must call these methods explicitly.

    def init_ui(self) -> None:
        """Initialize UI components.

        Must be implemented by subclasses.

        Raises:
            NotImplementedError: Always, unless overridden.

        """
        raise NotImplementedError

    def update_panel(self, *args, **kwargs) -> None:
        """Refresh panel content when backend state changes.

        Called by observers or the navigation system. Override in
        subclasses to implement refresh logic.

        Args:
            *args: Variable positional arguments from observers.
            **kwargs: Variable keyword arguments from observers.

        """

    def _setup_bridges(self) -> None:
        """Set up observer bridges connecting controller events to UI.

        Optional override for subclasses that need reactive updates.
        """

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
        """Create and register a ``QtObserverBridge``.

        Convenience helper that reduces boilerplate in
        ``_setup_bridges`` overrides.  All created bridges are stored in
        ``self._bridges`` so they remain referenced for the lifetime of
        the panel.

        Args:
            controller: The backend controller to observe.
            event: The event name to subscribe to.
            handler: Callback invoked when the event fires.

        Returns:
            The created ``QtObserverBridge`` instance.

        """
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
            if busy:
                self.setCursor(Qt.CursorShape.WaitCursor)
                self.setEnabled(False)
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)
                self.setEnabled(True)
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
