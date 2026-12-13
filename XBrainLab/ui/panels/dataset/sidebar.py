"""Sidebar widget for the dataset panel: info and primary dataset actions."""

from typing import Any

from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QPushButton,
    QSizePolicy,
    QSpacerItem,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.backend.application.commands import (
    ApplyMontageCommand,
    CommandName,
    PreprocessCommand,
    PreprocessOperation,
    QueryStateCommand,
)
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    PreparedCommandBoundary,
)
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.ui.application_capabilities import (
    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
    blocked_reason,
    execute_application_command,
    get_application_view_publication,
    get_command_capability,
    has_real_application_context,
    is_application_runtime_deferred,
    is_stale_publication_result,
    published_capability,
)
from XBrainLab.ui.components.info_panel import AggregateInfoPanel, SidebarScrollArea
from XBrainLab.ui.components.modal_presentation import (
    show_error,
    show_warning,
)
from XBrainLab.ui.components.user_error_presentation import (
    UnexpectedErrorContext,
    present_unexpected_error,
)
from XBrainLab.ui.interaction_outcome import InteractionOutcome
from XBrainLab.ui.montage_positions import normalize_montage_positions
from XBrainLab.ui.status import show_status_message
from XBrainLab.ui.styles.stylesheets import Stylesheets

ChannelSelectionDialog: Any | None = None
_SIDEBAR_WIDTH = 260
_ACTION_TEXT_HORIZONTAL_PADDING = 26
_DATASET_SIDEBAR_BUTTON_STYLE = f"""
    {Stylesheets.SIDEBAR_BTN}
    QPushButton {{
        padding-left: {_ACTION_TEXT_HORIZONTAL_PADDING // 2}px;
        padding-right: {_ACTION_TEXT_HORIZONTAL_PADDING // 2}px;
    }}
"""
_DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE = (
    "Data interpretation availability is unavailable right now."
)
_RECIPE_RELOAD_AVAILABILITY_UNAVAILABLE = (
    "Recipe reload availability is unavailable right now."
)
_CHANNEL_SELECTION_AVAILABILITY_UNAVAILABLE = (
    "Channel selection availability is unavailable right now."
)
_CHANNELS_CHANGED_MESSAGE = (
    "Nothing was applied. Review the latest channels and try again."
)
_DATASET_CHANGED_MESSAGE = (
    "Nothing was applied. Review the latest dataset and try again."
)
_IMPORT_HINT = "Choose EEG files or a folder, review metadata and labels, then import"
_RELOAD_HINT = "Review a saved import recipe before applying it"
_CHANNEL_HINT = "Select specific channels to keep"
_CHANNEL_BLOCKED = "Load raw data before selecting channels."


def _electrode_layout_dialog_class():
    from XBrainLab.ui.dialogs.visualization.montage_picker_dialog import (  # noqa: PLC0415
        PickMontageDialog,
    )

    return PickMontageDialog


def _channel_selection_dialog_class():
    patched = globals()["ChannelSelectionDialog"]
    if patched is not None:
        return patched
    from XBrainLab.ui.dialogs.dataset.channel_selection_dialog import (  # noqa: PLC0415
        ChannelSelectionDialog,
    )

    return ChannelSelectionDialog


def _channel_selection_raw_identity(
    state: ApplicationStateSnapshot,
) -> tuple[int, tuple[str, ...], tuple[str, ...]]:
    raw = state.raw
    return raw.count, tuple(raw.files), tuple(raw.channels)


class DatasetSidebar(QWidget):
    """Sidebar for ``DatasetPanel`` containing information and action controls.

    Hosts an aggregate info panel, primary import buttons, and channel selection.
    Metadata parsing and external labels live in the Data Import wizard.

    Attributes:
        panel: The parent ``DatasetPanel`` reference.
        info_panel: ``AggregateInfoPanel`` displaying summary statistics.
        import_btn: Button to import EEG data files.
        reload_recipe_btn: Button to reload a saved import recipe.
        chan_select_btn: Button to open channel selection dialog.

    """

    def __init__(self, panel, parent=None):
        """Initialize the dataset sidebar.

        Args:
            panel: The parent ``DatasetPanel``.
            parent: Optional parent widget.

        """
        super().__init__(parent)
        self.panel = panel  # Reference to main panel (for actions access)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.init_ui()

    @property
    def main_window(self):
        """QMainWindow: The application main window reference."""
        return self.panel.main_window

    def _show_status(self, message: str) -> None:
        show_status_message(self.panel, message)

    def init_ui(self):
        """Build sidebar layout: info panel, operation and execution buttons."""
        self.setFixedWidth(_SIDEBAR_WIDTH)
        self.setObjectName("RightPanel")
        self.setStyleSheet(Stylesheets.SIDEBAR_CONTAINER)

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        self.scroll_area = SidebarScrollArea(self)
        root_layout.addWidget(self.scroll_area)
        layout = self.scroll_area.content_layout

        # 1. Aggregate Info
        self.info_panel = AggregateInfoPanel(self.main_window)
        layout.addWidget(self.info_panel)

        # Separator
        self.info_separator_before = QSpacerItem(
            0,
            10,
            QSizePolicy.Policy.Minimum,
            QSizePolicy.Policy.Fixed,
        )
        layout.addItem(self.info_separator_before)
        self.info_separator_line = QFrame()
        self.info_separator_line.setFrameShape(QFrame.Shape.HLine)
        self.info_separator_line.setFrameShadow(QFrame.Shadow.Sunken)
        self.info_separator_line.setStyleSheet(Stylesheets.SEPARATOR_HORIZONTAL)
        self.info_separator_line.setFixedHeight(1)
        layout.addWidget(self.info_separator_line)
        self.info_separator_after = QSpacerItem(
            0,
            10,
            QSizePolicy.Policy.Minimum,
            QSizePolicy.Policy.Fixed,
        )
        layout.addItem(self.info_separator_after)

        # 2. Import Group
        self.ops_group = QGroupBox("IMPORT")
        self.ops_group.setStyleSheet(Stylesheets.GROUP_BOX_MINIMAL)
        self.ops_group.setMinimumHeight(Stylesheets.SIDEBAR_PRIMARY_GROUP_MIN_HEIGHT)
        self.ops_layout = QGridLayout(self.ops_group)
        self.ops_layout.setContentsMargins(0, 10, 0, 0)
        self.ops_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.import_btn = QPushButton("Import Data")
        self.import_btn.setToolTip(_IMPORT_HINT)
        self.import_btn.setStyleSheet(_DATASET_SIDEBAR_BUTTON_STYLE)
        self.import_btn.clicked.connect(self.panel.action_handler.import_data)
        self.ops_layout.addWidget(self.import_btn, 0, 0)

        self.reload_recipe_btn = QPushButton("Reload recipe")
        self.reload_recipe_btn.setToolTip(_RELOAD_HINT)
        self.reload_recipe_btn.setStyleSheet(_DATASET_SIDEBAR_BUTTON_STYLE)
        self.reload_recipe_btn.clicked.connect(
            self.panel.action_handler.reload_interpretation_recipe,
        )
        self.ops_layout.addWidget(self.reload_recipe_btn, 1, 0)

        self.import_cancel_btn = QPushButton("Cancel Import")
        self.import_cancel_btn.setObjectName("OwnedOperationCancelButton")
        self.import_cancel_btn.setToolTip("Cancel the active import safely")
        self.import_cancel_btn.setStyleSheet(Stylesheets.BTN_WARNING)
        self.import_cancel_btn.setVisible(False)
        self.import_cancel_btn.setEnabled(False)
        self.ops_layout.addWidget(self.import_cancel_btn, 2, 0)

        layout.addWidget(self.ops_group)
        layout.addSpacing(Stylesheets.SIDEBAR_GROUP_GAP)

        # 3. Dataset Group
        exec_group = QGroupBox("DATASET")
        exec_group.setStyleSheet(Stylesheets.GROUP_BOX_MINIMAL)
        self.exec_layout = QVBoxLayout(exec_group)
        self.exec_layout.setContentsMargins(0, 10, 0, 0)
        self.exec_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.chan_select_btn = QPushButton("Channels")
        self.chan_select_btn.setToolTip(_CHANNEL_HINT)
        self.chan_select_btn.setStyleSheet(_DATASET_SIDEBAR_BUTTON_STYLE)
        self.chan_select_btn.clicked.connect(self.open_channel_selection)
        self.exec_layout.addWidget(self.chan_select_btn)

        self.electrode_layout_btn = QPushButton("Electrode Layout")
        initial_layout_text = (
            "No electrode layout configured. Load EEG data to review positions."
        )
        self.electrode_layout_btn.setToolTip(initial_layout_text)
        self.electrode_layout_btn.setAccessibleDescription(initial_layout_text)
        self._last_layout_status: tuple[str, str | None, int, int] | None = None
        self._active_electrode_layout_dialog: Any | None = None
        self.electrode_layout_btn.setStyleSheet(_DATASET_SIDEBAR_BUTTON_STYLE)
        self.electrode_layout_btn.clicked.connect(self.open_electrode_layout)
        self.exec_layout.addWidget(self.electrode_layout_btn)

        layout.addWidget(exec_group)

        layout.addStretch()
        self._action_buttons = (
            self.import_btn,
            self.reload_recipe_btn,
            self.import_cancel_btn,
            self.chan_select_btn,
            self.electrode_layout_btn,
        )
        for button in self._action_buttons:
            full_label = button.text()
            button.setProperty("datasetFullLabel", full_label)
            button.setAccessibleName(full_label)
        self._update_import_actions(None, busy=False)
        self._fit_action_labels()

    def open_electrode_layout(
        self,
        _checked: bool = False,
        *,
        default_montage: str | None = None,
        warning: str = "",
    ) -> InteractionOutcome:
        """Open the one Dataset-owned layout review surface."""
        capability = get_command_capability(self, CommandName.APPLY_MONTAGE)
        publication = get_application_view_publication(self)
        reviewed_generation = (
            publication.generation if publication is not None else None
        )
        query = execute_application_command(
            self,
            QueryStateCommand(query="state"),
            expected_publication_generation=reviewed_generation,
        )
        if query is None or query.failed:
            message = (
                query.message
                if query is not None
                else CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
            )
            show_warning(self, "Electrode Layout blocked", message)
            return InteractionOutcome.blocked(message)
        state = (getattr(query, "diagnostics", {}) or {}).get("state", {})
        if not isinstance(state, dict):
            state = {}
        layout = self._electrode_layout_dialog_snapshot(
            state.get("electrode_layout", {}), state.get("visualization", {})
        )
        epoch = state.get("epoch", {})
        raw = state.get("raw", {})
        channels = epoch.get("channel_names") or raw.get("channels") or []
        if not isinstance(channels, list) or not channels:
            message = "No EEG channel names are available for electrode layout."
            show_warning(self, "Electrode Layout blocked", message)
            return InteractionOutcome.blocked(message)
        if warning:
            self._show_status(" ".join(str(warning).split()))
        dialog_type = _electrode_layout_dialog_class()
        kwargs = {"default_montage": default_montage} if default_montage else {}
        active_training = state.get("active_training", {})
        interpretation = state.get("interpretation", {})
        dialog = dialog_type(
            self,
            channels,
            current_layout=layout,
            is_bids_source=interpretation.get("source_kind") == "bids",
            layout_changes_allowed=(
                capability.enabled
                if capability is not None
                else not bool(active_training.get("has_trainer"))
            ),
            **kwargs,
        )
        self._active_electrode_layout_dialog = dialog
        try:
            accepted = dialog.exec()
        finally:
            self._active_electrode_layout_dialog = None
        if not accepted:
            return InteractionOutcome.cancelled("Electrode layout was cancelled.")
        restore_bids_requested = getattr(dialog, "restore_bids_requested", None)
        if callable(restore_bids_requested) and restore_bids_requested() is True:
            return self._apply_electrode_layout(
                ApplyMontageCommand(restore_bids=True),
                reviewed_generation,
            )
        selected_channels, positions = dialog.get_result()
        if not selected_channels or positions is None or len(positions) == 0:
            return InteractionOutcome.blocked("No electrode layout was selected.")
        try:
            normalized = normalize_montage_positions(selected_channels, positions)
        except Exception:
            present_unexpected_error(self, UnexpectedErrorContext.MONTAGE_SETUP)
            return InteractionOutcome.failed("Electrode layout could not be applied.")
        montage_combo = getattr(dialog, "montage_combo", None)
        montage_name = (
            montage_combo.currentText()
            if isinstance(montage_combo, QComboBox) and montage_combo is not None
            else None
        )
        return self._apply_electrode_layout(
            ApplyMontageCommand(
                channels=list(selected_channels),
                positions=normalized,
                montage_name=montage_name,
                electrode_names=dialog.get_electrode_names(),
            ),
            reviewed_generation,
        )

    def _apply_electrode_layout(
        self,
        command: ApplyMontageCommand,
        reviewed_generation: int | None,
    ) -> InteractionOutcome:
        result = execute_application_command(
            self,
            command,
            expected_publication_generation=reviewed_generation,
        )
        if result is None or result.failed:
            message = (
                result.message
                if result is not None
                else CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
            )
            show_warning(
                self,
                (
                    "Review Electrode Layout Again"
                    if result is not None and is_stale_publication_result(result)
                    else "Electrode Layout blocked"
                ),
                message,
            )
            return InteractionOutcome.blocked(message)
        status = (
            "BIDS electrode layout restored"
            if command.restore_bids
            else "Electrode layout applied"
        )
        self._show_status(status)
        return InteractionOutcome.completed(f"{status}.")

    def resizeEvent(self, event) -> None:  # noqa: N802
        """Refit action labels after the fixed sidebar viewport settles."""
        super().resizeEvent(event)
        self._fit_action_labels()
        QTimer.singleShot(0, self._fit_action_labels)

    def showEvent(self, event) -> None:  # noqa: N802
        """Apply native style metrics after first polish."""
        super().showEvent(event)
        self._fit_action_labels()

    def changeEvent(self, event: QEvent | None) -> None:  # noqa: N802
        """Refit labels when the application font or native style changes."""
        super().changeEvent(event)
        if (
            event is not None
            and event.type()
            in {
                QEvent.Type.FontChange,
                QEvent.Type.ApplicationFontChange,
                QEvent.Type.StyleChange,
            }
            and hasattr(self, "_action_buttons")
        ):
            self._fit_action_labels()
            QTimer.singleShot(0, self._fit_action_labels)

    def _fit_action_labels(self) -> None:
        """Elide labels inside the fixed product width and retain full tooltips."""
        for button in getattr(self, "_action_buttons", ()):
            if button.isHidden():
                continue
            full_label = button.property("datasetFullLabel")
            if not isinstance(full_label, str) or not full_label:
                continue
            metrics = button.fontMetrics()
            text_width = max(
                button.contentsRect().width() - _ACTION_TEXT_HORIZONTAL_PADDING,
                1,
            )
            rendered = metrics.elidedText(
                full_label,
                Qt.TextElideMode.ElideRight,
                text_width,
            )
            while 1 < text_width < metrics.horizontalAdvance(rendered):
                overflow = metrics.horizontalAdvance(rendered) - text_width
                text_width = max(text_width - overflow - 1, 1)
                rendered = metrics.elidedText(
                    full_label,
                    Qt.TextElideMode.ElideRight,
                    text_width,
                )
            button.setText(rendered)

            tooltip_prefix = f"{full_label}\n\n"
            tooltip = button.toolTip()
            if tooltip.startswith(tooltip_prefix):
                tooltip = tooltip[len(tooltip_prefix) :]
            button.setToolTip(
                tooltip_prefix + tooltip if rendered != full_label else tooltip
            )

    def _update_import_actions(
        self, publication: ApplicationViewPublication | None, *, busy: bool
    ) -> None:
        for button, command, hint, blocked, unavailable in (
            (
                self.import_btn,
                CommandName.SCAN_SOURCE,
                _IMPORT_HINT,
                "Data interpretation is not available right now.",
                _DATA_INTERPRETATION_AVAILABILITY_UNAVAILABLE,
            ),
            (
                self.reload_recipe_btn,
                CommandName.RELOAD_INTERPRETATION_RECIPE,
                _RELOAD_HINT,
                "Recipe reload is not available right now.",
                _RECIPE_RELOAD_AVAILABILITY_UNAVAILABLE,
            ),
            (
                self.chan_select_btn,
                CommandName.PREPROCESS,
                _CHANNEL_HINT,
                _CHANNEL_BLOCKED,
                _CHANNEL_SELECTION_AVAILABILITY_UNAVAILABLE,
            ),
        ):
            capability = published_capability(publication, command)
            if capability is None:
                button.setEnabled(False)
                button.setToolTip(unavailable)
                continue
            button.setEnabled(capability.enabled and not busy)
            button.setToolTip(
                hint if capability.enabled else blocked_reason(capability, blocked)
            )

    def _uses_startup_bootstrap_state(self) -> bool:
        """Avoid constructing the full command spine for first-paint decoration."""
        return is_application_runtime_deferred(self)

    def update_sidebar(self):
        """Project one application publication onto all actions."""
        busy = self.panel.action_handler._data_interpretation.is_busy
        publication = get_application_view_publication(self)
        if publication is None and not has_real_application_context(self):
            return
        deferred = self._uses_startup_bootstrap_state()
        self._update_import_actions(None if deferred else publication, busy=busy)
        if not deferred:
            if publication is None:
                self.electrode_layout_btn.setEnabled(False)
            else:
                self._update_layout_action(publication, busy=busy)
        self._fit_action_labels()

    def _update_layout_action(
        self, publication: ApplicationViewPublication, *, busy: bool
    ) -> None:
        state = publication.state
        capability = published_capability(publication, CommandName.APPLY_MONTAGE)
        # Existing channels permit read-only review while changes are blocked.
        self.electrode_layout_btn.setEnabled(
            capability is not None
            and bool(
                capability.enabled or state.epoch.channel_names or state.raw.channels
            )
            and not busy
        )
        layout = state.electrode_layout
        layout_text = self._electrode_layout_description(layout)
        self.electrode_layout_btn.setToolTip(layout_text)
        self.electrode_layout_btn.setAccessibleDescription(layout_text)
        self._refresh_active_electrode_layout_dialog(
            self._electrode_layout_dialog_snapshot(
                layout, getattr(state, "visualization", None)
            )
        )
        current = (
            layout.status,
            layout.source,
            layout.positioned_channel_count,
            layout.channel_count,
        )
        if current == self._last_layout_status:
            return
        self._last_layout_status = current
        if layout.source == "bids" and layout.status in {"ready", "limited", "failed"}:
            self._show_status(
                f"Electrode layout {layout.status} from BIDS — "
                f"{layout.positioned_channel_count}/{layout.channel_count} "
                "EEG channels positioned."
            )

    @staticmethod
    def _electrode_layout_dialog_snapshot(
        layout: Any,
        visualization: Any,
    ) -> dict[str, Any]:
        """Adapt the already-published state for one active dialog presentation."""

        def value(source: Any, name: str, default: Any = None) -> Any:
            if isinstance(source, dict):
                return source.get(name, default)
            return getattr(source, name, default)

        return {
            "source": value(layout, "source"),
            "status": value(layout, "status", "not_configured"),
            "positioned_channel_count": value(layout, "positioned_channel_count", 0),
            "channel_count": value(layout, "channel_count", 0),
            "coordinate_summary": value(layout, "coordinate_summary"),
            "name": value(layout, "name"),
            "bids_restore_available": value(layout, "bids_restore_available", False),
            "channel_names": value(layout, "channel_names", []),
            "electrode_names": value(layout, "electrode_names", []),
            "preparation_state": value(visualization, "montage_preparation_state"),
            "preparation_reason": value(visualization, "montage_preparation_reason"),
        }

    def _refresh_active_electrode_layout_dialog(
        self,
        layout: dict[str, Any],
    ) -> None:
        dialog = self._active_electrode_layout_dialog
        refresh = getattr(dialog, "refresh_bids_layout", None)
        if callable(refresh):
            refresh(layout)

    @staticmethod
    def _electrode_layout_description(layout: Any) -> str:
        """Translate published layout truth for the button's assistive metadata."""
        status = str(getattr(layout, "status", "not_configured"))
        source = str(getattr(layout, "source", "") or "").lower()
        positioned = int(getattr(layout, "positioned_channel_count", 0) or 0)
        channel_count = int(getattr(layout, "channel_count", 0) or 0)
        if status in {"pending", "preparing"}:
            return "Preparing BIDS electrode layout"
        if status == "failed":
            return "BIDS electrode layout unavailable"
        if not source:
            return "No electrode layout configured"
        source_label = "BIDS" if source == "bids" else "Manual"
        status_label = "ready" if status == "ready" else status.replace("_", " ")
        return (
            f"{source_label} layout {status_label} · {positioned} of "
            f"{channel_count} EEG channels positioned"
        )

    # --- Actions moved from Panel ---

    def open_channel_selection(self) -> InteractionOutcome:
        """Open the channel selection dialog.

        Blocked if the dataset is locked or no data is loaded.
        The dialog's OK action is the single confirmation before applying.
        """
        publication = get_application_view_publication(self)
        capability = published_capability(publication, CommandName.PREPROCESS)
        if publication is None or capability is None or not capability.enabled:
            message = (
                _CHANNEL_SELECTION_AVAILABILITY_UNAVAILABLE
                if capability is None
                else blocked_reason(capability, _CHANNEL_BLOCKED)
            )
            show_warning(self, "Channel Selection Blocked", message)
            return InteractionOutcome.blocked(message)

        channels = [str(channel) for channel in publication.state.raw.channels]
        dialog = _channel_selection_dialog_class()(self, channels)
        boundary = PreparedCommandBoundary(
            publication_generation=publication.generation,
            publication_revision=publication.revision,
            state=publication.state,
        )
        selected = dialog.get_result() if dialog.exec() else None
        if not selected:
            return InteractionOutcome.cancelled("Channel Selection was cancelled.")
        try:
            result = execute_application_command(
                self,
                PreprocessCommand(
                    operation=PreprocessOperation.SELECT_CHANNELS,
                    channels=list(selected),
                ),
                expected_publication_generation=publication.generation,
                reviewed_preprocess_boundary=boundary,
            )
            if result is None:
                message = CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
                show_warning(self, "Channel Selection Blocked", message)
                return InteractionOutcome.failed(message)
            if is_stale_publication_result(result) or (
                isinstance(result.diagnostics, dict)
                and result.diagnostics.get("stale_prepared_preprocess") is True
            ):
                changed = isinstance(result.state, ApplicationStateSnapshot) and (
                    _channel_selection_raw_identity(boundary.state)
                    != _channel_selection_raw_identity(result.state)
                )
                message = (
                    _CHANNELS_CHANGED_MESSAGE if changed else _DATASET_CHANGED_MESSAGE
                )
                show_warning(
                    self, "Channels Changed" if changed else "Dataset Changed", message
                )
                return InteractionOutcome.blocked(message)
            if result.failed:
                show_error(self, "Error", f"Channel selection failed: {result.message}")
                return InteractionOutcome.failed(result.message)
            self._show_status("Channel selection applied")
            return InteractionOutcome.completed("Channel selection applied.")
        except Exception:
            present_unexpected_error(
                self, UnexpectedErrorContext.DATASET_CHANNEL_SELECTION
            )
            return InteractionOutcome.failed("Channel selection could not be applied.")
