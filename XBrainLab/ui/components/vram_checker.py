"""VRAM conflict checker for local LLM vs 3D visualization co-existence.

Extracted from :class:`AgentManager` to reduce responsibility count
and enable independent testing.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from XBrainLab.llm.agent.runtime_state import AssistantRuntimeSnapshot
from XBrainLab.ui.components.modal_presentation import AlertSeverity, ModalAlertDialog
from XBrainLab.ui.panel_navigation import (
    PANEL_VISUALIZATION,
    VISUALIZATION_TAB_3D_PLOT,
)
from XBrainLab.ui.qt_settings import application_settings

if TYPE_CHECKING:
    from typing import Any

logger = logging.getLogger(__name__)
_SUPPRESS_ADVISORY_KEY = "warnings/suppress_local_assistant_3d"


class VRAMConflictChecker:
    """Detect and warn about simultaneous local-LLM + 3D-viz VRAM usage.

    Attributes:
        main_window: The application main window (used to query viz state).
        runtime_snapshot_ref: Callable returning the latest immutable UI-side
            assistant runtime snapshot.

    """

    def __init__(
        self,
        main_window: Any,
        runtime_snapshot_ref: Callable[[], AssistantRuntimeSnapshot],
    ) -> None:
        self.main_window = main_window
        self._get_runtime_snapshot = runtime_snapshot_ref
        self._skip_tab_warning = False

    @contextmanager
    def assistant_navigation(self, *, skip_warning: bool) -> Iterator[None]:
        """Limit the preference to the synchronous tab change, even on failure."""
        previous = self._skip_tab_warning
        self._skip_tab_warning = skip_warning
        try:
            yield
        finally:
            self._skip_tab_warning = previous

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def on_viz_tab_changed(self, index: int) -> None:
        """React to a visualization tab switch.

        Args:
            index: Newly selected tab index.

        """
        if index == VISUALIZATION_TAB_3D_PLOT and not self._skip_tab_warning:
            self.check(switching_to_3d=True)

    def check(
        self,
        *,
        switching_to_local: bool = False,
        switching_to_3d: bool = False,
    ) -> None:
        """Warn the user if local LLM and 3D plot compete for VRAM.

        Args:
            switching_to_local: The user is switching *to* local mode.
            switching_to_3d: The user is switching *to* the 3D tab.

        """
        is_local = self._is_local_mode(switching_to_local)
        if not is_local:
            return

        is_3d_active = self._is_3d_active(switching_to_3d)
        if is_local and is_3d_active:
            settings = application_settings()
            if settings.value(_SUPPRESS_ADVISORY_KEY, False, type=bool):
                return
            dialog = ModalAlertDialog(
                parent=self.main_window,
                severity=AlertSeverity.WARNING,
                title="GPU Memory Usage",
                message=(
                    "Using the local Assistant with 3D Plot may increase "
                    "GPU memory use."
                    " If the app slows down, try using one at a time."
                ),
                opt_out_text="Don't show this again",
            )
            if (
                dialog.exec() == dialog.DialogCode.Accepted
                and dialog.opt_out_checkbox is not None
                and dialog.opt_out_checkbox.isChecked()
            ):
                settings.setValue(_SUPPRESS_ADVISORY_KEY, True)
                settings.sync()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _is_local_mode(self, switching_to_local: bool) -> bool:
        if switching_to_local:
            return True
        try:
            snapshot = self._get_runtime_snapshot()
        except Exception:
            logger.debug(
                "Assistant runtime state unavailable, skipping local mode check",
                exc_info=True,
            )
            return False
        return snapshot.initialized and snapshot.backend_mode == "local"

    def _is_3d_active(self, switching_to_3d: bool) -> bool:
        viz_panel = getattr(self.main_window, "visualization_panel", None)
        stack = getattr(self.main_window, "stack", None)
        if viz_panel is None or stack is None:
            return switching_to_3d
        tabs = getattr(viz_panel, "tabs", None)
        current_tab = getattr(tabs, "currentIndex", None)
        is_hidden = getattr(viz_panel, "isHidden", None)
        current_panel = getattr(stack, "currentIndex", None)
        if (
            not callable(current_tab)
            or not callable(is_hidden)
            or not callable(current_panel)
        ):
            return switching_to_3d
        return switching_to_3d or (
            current_tab() == VISUALIZATION_TAB_3D_PLOT
            and not is_hidden()
            and current_panel() == PANEL_VISUALIZATION
        )
