"""Preprocessing panel for signal filtering, resampling, and epoching."""

from XBrainLab.backend.application.owned_work import OwnedWorkKind
from XBrainLab.backend.application.preprocess_render import (
    PreprocessRenderPublication,
    PreprocessSignalState,
)
from XBrainLab.backend.application.view_publication import (
    ApplicationViewPublication,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui.application_capabilities import (
    ApplicationViewPublicationPort,
    resolve_application_port,
)
from XBrainLab.ui.core.base_panel import BasePanel
from XBrainLab.ui.panels.preprocess.data_query import (
    PreprocessRenderDataUnavailableError,
    query_preprocess_render,
)
from XBrainLab.ui.panels.preprocess.history_widget import HistoryWidget
from XBrainLab.ui.panels.preprocess.plotters.preprocess_plotter import PreprocessPlotter
from XBrainLab.ui.panels.preprocess.preview_widget import PreviewWidget
from XBrainLab.ui.panels.preprocess.sidebar import PreprocessSidebar


class PreprocessPanel(BasePanel):
    """Panel for signal preprocessing.
    Features: Plotting (Time/Freq), Operations (Filter, Resample, etc.), History.
    Refactored to compose PreviewWidget, HistoryWidget, and Sidebar.
    Renders application publications and delegates actions to the command runtime.
    """

    def __init__(
        self,
        parent=None,
        *,
        publication_port: ApplicationViewPublicationPort | None = None,
        desktop_dispatch: bool = False,
    ):
        super().__init__(parent=parent, publication_port=publication_port)
        self._publication_port = resolve_application_port(self, publication_port)

        self.preview_widget = PreviewWidget(self)
        self.history_widget = HistoryWidget(self)
        self.sidebar = PreprocessSidebar(self, self)

        self.plotter = PreprocessPlotter(self.preview_widget)

        self.preview_widget.request_plot_update.connect(self.update_plot_only)

        self._subscribe_to_publications(
            self._publication_port, desktop_dispatch=desktop_dispatch
        )
        self.init_ui()

    def _application_publication_for_controls(
        self,
    ) -> ApplicationViewPublication | None:
        """Return ledger-owned truth without starting another runtime read."""
        pending = self._application_render_ledger.pending_publication
        if pending is not None and pending.revision > self._last_application_revision:
            return pending
        return self._application_view_publication

    def import_is_finishing(self) -> bool:
        """Return whether Data Import still owns review or apply work."""
        runtime = self.application_runtime
        if runtime is None:
            return False
        try:
            return any(
                runtime.get_active_owned_operation(kind) is not None
                for kind in (OwnedWorkKind.IMPORT_REVIEW, OwnedWorkKind.IMPORT_APPLY)
            )
        except Exception:
            logger.error(
                "Preprocess could not read active Data Import work.",
                exc_info=True,
            )
            return True

    def init_ui(self):
        """Build the panel layout with preview, history, and sidebar widgets."""
        main_layout, left_widget, left_layout = self._panel_columns()

        left_layout.addWidget(self.preview_widget, stretch=1)
        left_layout.addWidget(self.history_widget, stretch=0)

        # --- Right Side: Sidebar ---
        main_layout.addWidget(left_widget, stretch=1)
        main_layout.addWidget(self.sidebar, stretch=0)

    def closeEvent(self, event) -> None:  # noqa: N802
        """Quiesce native plot callbacks before Qt tears down the panel."""
        if not self.preview_widget.finalize_native_plot_shutdown():
            event.ignore()
            return
        self.cleanup()
        super().closeEvent(event)

    def update_panel(self, *args):
        """Refresh Preprocess and commit a direct render only after success."""
        self._update_panel_content(*args)
        self._application_render_ledger.finish_direct_render(
            self._application_view_publication
        )

    def _update_panel_content(self, *args):
        """Refresh the sidebar, history, and preview from application truth."""
        application_publication = self._read_panel_publication(self._publication_port)
        self.sidebar.update_sidebar(publication=application_publication)

        if self._publication_port is not None and (
            application_publication is None or not application_publication.usable
        ):
            self.history_widget.show_no_data()
            self.preview_widget.reset_view()
            return

        publication = self._query_render_publication()
        if publication is None:
            self.history_widget.show_no_data()
            return
        self._apply_render_publication(publication, update_history=True)

    def update_plot_only(self):
        """Trigger a plot refresh without updating the sidebar or history."""
        publication = self._query_render_publication()
        if publication is None:
            return
        self._apply_render_publication(publication, update_history=False)

    def _apply_render_publication(
        self,
        publication: PreprocessRenderPublication,
        *,
        update_history: bool,
    ) -> None:
        data = publication.data
        if update_history:
            if data.state is PreprocessSignalState.NO_DATA:
                self.history_widget.show_no_data()
            else:
                self.history_widget.update_history(
                    list(data.history),
                    data.state is PreprocessSignalState.LOCKED,
                )

        if data.state is PreprocessSignalState.NO_DATA:
            self.preview_widget.reset_view()
            return
        if data.state is PreprocessSignalState.LOCKED:
            self.preview_widget.show_locked_message(
                "Preprocessing locked",
            )
            return

        preview = self.preview_widget
        preview.update_channels(data.channels, data.selected_channel_index)
        preview.time_spin.setRange(0.0, data.cursor_max_seconds)
        preview.time_slider.setRange(
            0,
            int(data.cursor_max_seconds * 10),
        )
        self.plotter.plot_sample_data(publication)

    def _query_render_publication(self) -> PreprocessRenderPublication | None:
        channel_index = max(0, self.preview_widget.chan_combo.currentIndex())
        start_seconds = max(0.0, float(self.preview_widget.time_spin.value()))
        try:
            view = self._application_view_publication
            if view is not None and not view.usable:
                self.preview_widget.reset_view()
                return None
            publication = query_preprocess_render(
                self,
                publication_generation=view.generation if view is not None else None,
                channel_index=channel_index,
                start_seconds=start_seconds,
            )
        except PreprocessRenderDataUnavailableError as error:
            self.preview_widget.show_unavailable_message(str(error))
            return None
        if publication is None:
            self.preview_widget.reset_view()
        return publication
