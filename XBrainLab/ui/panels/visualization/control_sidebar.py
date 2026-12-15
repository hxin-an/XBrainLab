"""Sidebar widget for the visualization panel with configuration controls."""

from PyQt6.QtWidgets import (
    QPushButton,
)

from XBrainLab.backend.application import (
    CommandName,
    SaliencyCommand,
)
from XBrainLab.ui.application_capabilities import (
    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
    blocked_reason,
    execute_application_command,
    get_command_capability,
    get_command_review_context,
    has_real_application_context,
    is_stale_publication_result,
)
from XBrainLab.ui.components.info_panel import (
    PanelSidebar,
    add_sidebar_button,
    sidebar_group,
)
from XBrainLab.ui.components.modal_presentation import show_warning
from XBrainLab.ui.dialogs.visualization import (
    SaliencySettingDialog,
)
from XBrainLab.ui.interaction_outcome import InteractionOutcome
from XBrainLab.ui.styles.stylesheets import Stylesheets
from XBrainLab.ui.styles.theme import Theme


class ControlSidebar(PanelSidebar):
    """Sidebar for Visualization Panel configuration."""

    def __init__(self, panel, parent=None):
        super().__init__(panel, parent)
        layout = self.scroll_area.content_layout

        self.scroll_area.add_separator()

        # Group 1: Configuration
        config_group, config_layout = sidebar_group("CONFIGURATION", primary=True)

        self.btn_saliency = add_sidebar_button(
            config_layout, "Saliency Settings", self.set_saliency
        )
        self.btn_reset_view = add_sidebar_button(
            config_layout, "Reset view", self._reset_active_view
        )
        self.btn_reset_view.setObjectName("VisualizationResetView")
        self.btn_reset_view.hide()
        config_layout.addWidget(self.btn_reset_view)

        self.three_d_controls_group, three_d_layout = sidebar_group("3D PLOT")
        self.three_d_controls_group.setObjectName("Visualization3DControls")

        def scene_toggle(label, name, on_toggled):
            button = QPushButton(label)
            button.setObjectName(name)
            button.setCheckable(True)
            button.setChecked(True)
            button.setStyleSheet(
                Stylesheets.SIDEBAR_BTN + "\nQPushButton:checked {"
                f" background-color: {Theme.TABLE_SELECTION};"
                f" color: {Theme.TEXT_PRIMARY};"
                f" border: 1px solid {Theme.ACCENT_PRIMARY};"
                "}"
            )
            button.toggled.connect(on_toggled)
            three_d_layout.addWidget(button)
            return button

        self.btn_3d_electrodes = scene_toggle(
            "Electrodes", "Visualization3DElectrodesToggle", self._toggle_3d_electrodes
        )
        self.btn_3d_head_surface = scene_toggle(
            "Head surface",
            "Visualization3DHeadSurfaceToggle",
            self._toggle_3d_head_surface,
        )

        self.three_d_controls_group.hide()

        layout.addWidget(config_group)
        layout.addSpacing(Stylesheets.SIDEBAR_GROUP_GAP)
        layout.addWidget(self.three_d_controls_group)
        layout.addSpacing(Stylesheets.SIDEBAR_GROUP_GAP)
        layout.addStretch()

    def refresh_view_controls(self) -> None:
        """Show only the controls that apply to the currently visible view."""
        tabs = getattr(self.panel, "tabs", None)
        current_view = tabs.currentWidget() if tabs is not None else None
        three_d_view = getattr(self.panel, "tab_3d", None)
        is_three_d = current_view is three_d_view
        scene_ready = bool(getattr(three_d_view, "scene_ready", False))
        detail_active = bool(
            not is_three_d
            and getattr(self.panel, "saliency_combo", None) is not None
            and self.panel.saliency_combo.currentData() is not None
        )

        self.btn_reset_view.setVisible(detail_active or (is_three_d and scene_ready))
        self.three_d_controls_group.setVisible(is_three_d and scene_ready)
        if is_three_d and scene_ready:
            self._toggle_3d_electrodes(self.btn_3d_electrodes.isChecked())
            self._toggle_3d_head_surface(self.btn_3d_head_surface.isChecked())

    def _reset_active_view(self) -> None:
        """Reset the current detail canvas or the ready 3D camera."""
        current_view = self.panel.tabs.currentWidget()
        if current_view is getattr(self.panel, "tab_3d", None):
            reset_camera = getattr(current_view, "_reset_camera", None)
            if callable(reset_camera):
                reset_camera()
            return
        reset_view = getattr(current_view, "reset_view", None)
        if callable(reset_view):
            reset_view()

    def _toggle_3d_electrodes(self, checked: bool) -> None:
        three_d_view = getattr(self.panel, "tab_3d", None)
        toggle = getattr(three_d_view, "_toggle_electrodes", None)
        if callable(toggle):
            toggle(checked)

    def _toggle_3d_head_surface(self, checked: bool) -> None:
        toggle = getattr(getattr(self.panel, "tab_3d", None), "_toggle_head", None)
        if callable(toggle):
            toggle(checked)

    # --- Actions ---

    def set_saliency(self) -> InteractionOutcome:
        """Stage saliency settings without starting computation."""

        def blocked(
            message: str, title: str = "Saliency blocked"
        ) -> InteractionOutcome:
            show_warning(self, title, message)
            return InteractionOutcome.blocked(message)

        review_context = get_command_review_context(self, CommandName.SALIENCY)
        if review_context is None:
            if has_real_application_context(self):
                return blocked(CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE)
            capability = get_command_capability(self, CommandName.SALIENCY)
        else:
            capability = getattr(review_context, "capability", None)
            if capability is None:
                return blocked(CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE)
        if capability is not None and not capability.enabled:
            return blocked(
                blocked_reason(capability, "Saliency analysis is not ready yet.")
            )

        reviewed_generation = (
            review_context.publication_generation
            if review_context is not None
            else None
        )
        query_result = execute_application_command(
            self,
            SaliencyCommand(),
            expected_publication_generation=reviewed_generation,
        )
        if query_result is not None and query_result.failed:
            title = (
                "Review Saliency Settings Again"
                if is_stale_publication_result(query_result)
                else "Saliency blocked"
                if query_result.recoverable
                else "Saliency failed"
            )
            if getattr(query_result, "recoverable", False):
                return blocked(query_result.message, title)
            show_warning(self, title, query_result.message)
            return InteractionOutcome.failed(query_result.message)

        diagnostics = getattr(query_result, "diagnostics", None) or {}
        summary = (
            diagnostics if diagnostics.get("payload_type") == "saliency_summary" else {}
        )
        if summary.get("configure_available") is False:
            return blocked(self._saliency_configuration_block_reason(summary))

        dialog_params = self.panel.pending_saliency_params
        if not isinstance(dialog_params, dict):
            if query_result is None:
                return blocked(CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE)
            defaults = summary.get("params")
            dialog_params = defaults if isinstance(defaults, dict) else None

        if (
            reviewed_generation is not None
            and self.panel.saliency_settings_generation() != reviewed_generation
        ):
            message = (
                "Visualization results or the selected run changed. "
                "Refresh Visualization, then review Saliency Settings again."
            )
            return blocked(message, "Review Saliency Settings Again")

        win = SaliencySettingDialog(
            self,
            dialog_params,
        )
        if not win.exec():
            return InteractionOutcome.cancelled("Saliency settings were cancelled.")
        params = win.get_result()
        if not params:
            return InteractionOutcome.accepted(
                "The saliency dialog was accepted without an applicable change."
            )
        staged = self.panel.stage_saliency_params(
            params, reviewed_generation=reviewed_generation
        )
        if staged is False:
            message = (
                "Visualization results or the selected run changed while settings "
                "were open. Review Saliency Settings again."
            )
            return blocked(message, "Review Saliency Settings Again")
        self._show_status("Saliency settings ready")
        return InteractionOutcome.accepted(
            "Saliency settings are ready for an explicit compute action."
        )

    @staticmethod
    def _saliency_configuration_block_reason(summary: dict) -> str:
        reasons = summary.get("configure_reasons")
        if isinstance(reasons, list):
            for reason in reasons:
                text = str(reason).strip()
                if text:
                    return text
        return "Select a model and training settings before configuring saliency."
