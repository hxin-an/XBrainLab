"""Base panel class providing a standardized interface for all application panels."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from PyQt6 import sip
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget

from XBrainLab.backend.application.view_publication import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationViewPublication,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.ui.application_capabilities import ApplicationUiRuntime
from XBrainLab.ui.application_publication_renderer import (
    ApplicationPublicationRenderLedger,
    is_valid_application_view_publication,
)
from XBrainLab.ui.core.observer_bridge import QtObserverBridge

if TYPE_CHECKING:
    from collections.abc import Callable

    from XBrainLab.backend.utils.observer import ObserverDeliveryStatus
    from XBrainLab.ui.application_capabilities import (
        ApplicationPublicationSubscriptionPort,
        ApplicationViewPublicationPort,
    )


class BasePanel(QWidget):
    """Panels initialize their UI and bridges after their own setup."""

    def __init__(
        self,
        parent=None,
        *,
        publication_port: ApplicationPublicationSubscriptionPort | None = None,
    ):
        super().__init__(parent)
        study = getattr(parent, "study", None)
        self.main_window = parent if study is not None else None
        self.application_runtime = (
            publication_port
            if isinstance(publication_port, ApplicationUiRuntime)
            else ApplicationUiRuntime.for_study(study)
        )
        self._last_rendered_signature: object = None
        self._bridges: list[QtObserverBridge] = []
        self._reset_publication_renderer()

    def _reset_publication_renderer(self) -> None:
        """Start with a fresh revision sequence when binding a new runtime."""
        self._application_view_publication: ApplicationViewPublication | None = None
        self._application_render_ledger = ApplicationPublicationRenderLedger(
            panel_name=type(self).__name__.removesuffix("Panel"),
            render_publication=self._render_application_publication,
            commit_publication=self._commit_application_publication,
            parent=self,
        )

    def _subscribe_to_publications(
        self,
        port: ApplicationPublicationSubscriptionPort | None,
        *,
        desktop_dispatch: bool,
    ) -> None:
        if desktop_dispatch:
            return
        self._create_bridge(
            cast("Observable | None", port),
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
            self._on_application_view_publication_changed,
        )

    def reset_publication_sequence(self) -> None:
        """Replacement services restart revisions. Preserve transient bridges."""
        self._application_render_ledger.cleanup()
        self._application_render_ledger.deleteLater()
        self._reset_publication_renderer()

    def queue_desktop_publication(
        self, publication: ApplicationViewPublication
    ) -> None:
        """Let the panel timer own retries once the desktop has queued a render."""
        pending = self._application_render_ledger.pending_publication
        if pending is not None and pending.revision >= publication.revision:
            return
        try:
            self._application_render_ledger.queue(
                publication, apply_inline=self._apply_publication_inline
            )
        except Exception:
            logger.exception("Could not queue %s publication.", type(self).__name__)

    @property
    def _last_application_revision(self) -> int:
        return self._application_render_ledger.last_rendered_revision

    def _on_application_view_publication_changed(self, publication: object) -> bool:
        if not is_valid_application_view_publication(publication):
            logger.error(
                "Ignored malformed %s application publication.",
                type(self).__name__.removesuffix("Panel"),
            )
            return False
        return self._application_render_ledger.queue(
            cast(ApplicationViewPublication, publication),
            apply_inline=self._apply_publication_inline,
        )

    def _apply_publication_inline(
        self, publication: ApplicationViewPublication
    ) -> bool:
        """Return True only if the panel needs no further rendering."""
        return False

    def _render_application_publication(
        self, publication: ApplicationViewPublication
    ) -> bool | None | ObserverDeliveryStatus:
        self._application_view_publication = publication
        return self.update_panel() is not False

    def _commit_application_publication(
        self, publication: ApplicationViewPublication
    ) -> None:
        """Only the ledger commits a projection after a successful render."""
        self._last_rendered_signature = self._publication_signature(publication)

    @staticmethod
    def _publication_signature(publication: ApplicationViewPublication) -> object:
        """Panels with selective refresh project only their displayed fields."""
        return None

    def _projection_changed(self, publication: ApplicationViewPublication) -> bool:
        return self._publication_signature(publication) != self._last_rendered_signature

    def _panel_columns(
        self, *, margin: int = 20, vertical_margin: int = 20, spacing: int = 10
    ) -> tuple[QHBoxLayout, QWidget, QVBoxLayout]:
        """Build the shared content column. Each panel adds it and its own sidebar."""
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(margin, vertical_margin, margin, vertical_margin)
        layout.setSpacing(spacing)
        return row, content, layout

    def init_ui(self) -> None:
        """Build the panel contents."""
        raise NotImplementedError

    def update_panel(self, *args, **kwargs) -> bool | None:
        """Refresh on observer or navigation events when needed."""

    def _read_panel_publication(
        self,
        port: ApplicationViewPublicationPort | None,
    ) -> ApplicationViewPublication | None:
        """Prefer pending work and preserve the latest committed revision."""
        pending = self._application_render_ledger.pending_publication
        if pending is not None and pending.revision > self._last_application_revision:
            self._application_view_publication = pending
            return pending
        if port is None:
            return None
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
        self._application_render_ledger.cleanup()
        for bridge in self._bridges:
            bridge.cleanup()
        self._bridges.clear()
