"""Qt lifetime of one Dataset import, including the handoff between modals."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from PyQt6.QtCore import QObject, QTimer
from PyQt6.QtWidgets import QDialog, QWidget

from XBrainLab.backend.application.commands import (
    Command,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
)
from XBrainLab.backend.application.owned_work import OwnedOperationSnapshot
from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui import application_capabilities as capabilities
from XBrainLab.ui.async_command_runner import context_is_closing, qt_object_deleted
from XBrainLab.ui.interaction_outcome import (
    InteractionContinuationLease,
    InteractionOutcome,
    InteractionStatus,
    current_interaction_completion,
    reserve_interaction_continuation,
)
from XBrainLab.ui.owned_operation_presenter import OwnedOperationPresenter
from XBrainLab.ui.status import show_status_message

if TYPE_CHECKING:
    from XBrainLab.ui.dialogs.dataset.data_interpretation_loading_dialog import (
        DataInterpretationLoadingDialog,
    )


@dataclass(slots=True, eq=False)
class LoadingSession:
    """Only the modal and its operation. The command retains its own review identity."""

    dialog: DataInterpretationLoadingDialog | None
    operation_id: str | None = None


class ImportSurface:
    """Keep Cancel operable while Dataset mutations are fenced by the runner."""

    def __init__(self, panel: Any) -> None:
        self.panel = panel
        self.loading: LoadingSession | None = None
        self._closing_review_dialogs: set[QObject] = set()
        self.presenter: OwnedOperationPresenter | None = None
        self._busy_control: tuple[Any, bool] | None = None

    def open_loading(
        self,
        *,
        initial_step: str,
        retry: Callable[[], Any],
    ) -> LoadingSession:
        self.close_loading()
        from XBrainLab.ui.dialogs.dataset.data_interpretation_loading_dialog import (  # noqa: PLC0415
            DataInterpretationLoadingDialog,
        )

        dialog = DataInterpretationLoadingDialog(
            self._loading_dialog_parent(),
            initial_step=initial_step,
        )
        session = LoadingSession(dialog=dialog)
        self.loading = session
        dialog.rejected.connect(lambda: self._cancel_loading_dialog(session))
        dialog.retry_requested.connect(
            lambda: retry() if self.active_dialog(session) is not None else None
        )
        dialog.show()
        return session

    def _loading_dialog_parent(self) -> Any | None:
        """Keep the modal surface independent from the disabled busy panel."""
        window_getter = getattr(self.panel, "window", None)
        if not callable(window_getter):
            return None
        try:
            top_level = window_getter()
        except RuntimeError:
            return None
        return top_level if top_level is not self.panel else None

    def active_dialog(
        self, session: LoadingSession | None
    ) -> DataInterpretationLoadingDialog | None:
        """Return only the uncancelled dialog owned by this command."""
        if session is None or session is not self.loading:
            return None
        dialog = session.dialog
        if dialog is None or qt_object_deleted(dialog) or dialog.cancelled_by_user:
            return None
        return dialog

    def _cancel_loading_dialog(self, session: LoadingSession) -> None:
        if session is not self.loading or session.dialog is None:
            return
        # request_cancel() refreshes the presenter synchronously. Detach first
        # so even a terminal signal delivered inside that call settles this session.
        dialog = session.dialog
        session.dialog = None
        dialog.deleteLater()
        operation_id = session.operation_id
        cancel_requested = False
        if operation_id is not None:
            presenter = self.presenter
            if presenter is not None and presenter.active_operation_id == operation_id:
                cancel_requested = presenter.request_cancel()
            else:
                cancel_requested = capabilities.cancel_application_operation(
                    self.panel,
                    operation_id,
                )
        if not cancel_requested and self.loading is session:
            self.loading = None

    @property
    def is_busy(self) -> bool:
        """Whether the shared async import lease still fences Dataset mutations."""
        return self._busy_control is not None

    def set_busy(self, busy: bool) -> None:
        """Fence table edits while leaving the operation's Cancel button enabled."""
        if self.is_busy == busy:
            return
        sidebar = getattr(self.panel, "sidebar", None)
        if busy:
            if sidebar is None:
                self._busy_control = (self.panel, True)
                self._set_panel_busy(True)
                return
            table = getattr(self.panel, "table", None)
            self._busy_control = (table, table is not None and table.isEnabled())
            if table is not None:
                table.setEnabled(False)
        elif self._busy_control is not None:
            control, was_enabled = self._busy_control
            self._busy_control = None
            if control is self.panel:
                self._set_panel_busy(False)
            elif control is not None and not qt_object_deleted(control):
                control.setEnabled(was_enabled)
        if sidebar is not None and not qt_object_deleted(sidebar):
            sidebar.update_sidebar()

    def _set_panel_busy(self, busy: bool) -> None:
        set_busy = getattr(self.panel, "set_busy", None)
        if callable(set_busy):
            set_busy(busy)

    def _ensure_presenter(self) -> OwnedOperationPresenter | None:
        if self.presenter is not None:
            return self.presenter
        sidebar = getattr(self.panel, "sidebar", None)
        cancel_button = getattr(sidebar, "import_cancel_btn", None)
        if cancel_button is None or not isinstance(self.panel, QWidget):
            return None
        self.presenter = OwnedOperationPresenter(
            self.panel,
            cancel_button=cancel_button,
        )
        self.presenter.terminal.connect(self._handle_owned_operation_terminal)
        self.presenter.snapshot_updated.connect(
            self._present_loading_operation_snapshot
        )
        return self.presenter

    def _handle_owned_operation_terminal(
        self,
        operation_id: str,
        phase: str,
    ) -> None:
        """Settle cancellation initiated from the modal import surface."""
        session = self.loading
        if (
            session is None
            or session.dialog is not None
            or operation_id != session.operation_id
        ):
            return
        self.loading = None
        if phase == "cancelled":
            self.status("Dataset import cancelled")

    def close_loading(self, expected: LoadingSession | None = None) -> None:
        session = self.loading
        if session is None or (expected is not None and session is not expected):
            return
        dialog = session.dialog
        self.loading = None
        if dialog is None or qt_object_deleted(dialog):
            return
        dialog.accept()
        dialog.deleteLater()

    def show_loading_error(self, session: LoadingSession, message: str) -> None:
        dialog = self.active_dialog(session)
        if dialog is None:
            return
        # A late terminal snapshot must not overwrite the retry state.
        session.operation_id = None
        dialog.show_error(message)

    def status(self, message: str, timeout_ms: int = 7000) -> None:
        show_status_message(self.panel, message, timeout_ms)

    def exec_review(
        self,
        dialog: QDialog,
        loading: LoadingSession | None,
    ) -> InteractionOutcome | None:
        """Show the wizard before releasing its loading surface, without a gap."""

        def available() -> bool:
            return not qt_object_deleted(dialog) and self.available(loading)

        ready = available()
        if ready and loading is not None:
            dialog.show()
            # show() may synchronously deliver cancellation or start shutdown.
            ready = available()
        if not ready and not qt_object_deleted(dialog):
            dialog.deleteLater()
        if self.active_dialog(loading) is not None:
            self.close_loading(loading)
        if not ready:
            return InteractionOutcome.cancelled(
                "Data interpretation preview was cancelled."
            )
        if dialog.exec():
            return None
        dialog.deleteLater()
        return InteractionOutcome.cancelled("Data interpretation review was cancelled.")

    def close_review(
        self,
        dialog: QObject,
        proceed: Callable[[], InteractionOutcome],
    ) -> InteractionOutcome:
        """End this modal lifecycle before another command or resource prompt."""
        # Stop can end the bound session inside exec(). A refused lease must
        # never turn that handoff into an independent desktop command.
        continuation = reserve_interaction_continuation()
        if continuation is None and current_interaction_completion() is not None:
            dialog.deleteLater()
            return InteractionOutcome.cancelled(
                "Data interpretation review was cancelled."
            )

        def _review_dialog_destroyed(*_args: object) -> None:
            if dialog not in self._closing_review_dialogs:
                return
            self._closing_review_dialogs.remove(dialog)
            self._queue_import_continuation(
                continuation,
                proceed,
                closed_message=(
                    "The dataset surface closed before the review could continue."
                ),
                failed_message="The accepted dataset review could not continue.",
            )

        # Qt parenting retains the C++ widget, but cyclic GC can collect its
        # Python wrapper and disconnect Python slots before DeferredDelete.
        # Keep the wrapper rooted until its destruction delivers the handoff.
        self._closing_review_dialogs.add(dialog)
        try:
            dialog.destroyed.connect(_review_dialog_destroyed)
            dialog.deleteLater()
        except Exception:
            self._closing_review_dialogs.discard(dialog)
            logger.exception("Could not close the accepted dataset review")
            message = "The accepted dataset review could not be closed safely."
            if continuation is not None:
                continuation.fail(message)
            self.status("Dataset import failed · Review the import settings")
            return InteractionOutcome.failed(message)
        return InteractionOutcome.accepted(
            "Dataset import will continue after the review closes."
        )

    def available(self, loading: LoadingSession | None = None) -> bool:
        """A nested modal loop may have delivered Stop or begun shutdown."""
        session = current_interaction_completion()
        if session is not None and session.is_terminal:
            return False
        if isinstance(self.panel, QObject) and context_is_closing(self.panel):
            return False
        return loading is None or self.active_dialog(loading) is not None

    def show_stage(self, command: Command, loading: LoadingSession | None) -> None:
        """Keep the panel and the loader on the same stage during retries."""
        dialog = self.active_dialog(loading)
        if isinstance(command, ReviewInterpretationCommand):
            if dialog is not None:
                dialog.set_stage(
                    "Preparing selected EEG data",
                    "Scanning the selected EEG data and nearby label files.",
                )
            self.status("Preparing selected EEG data...")
        elif (
            isinstance(command, PreviewInterpretationCommand)
            and dialog is not None
            and not command.resource_preflight_confirmed
        ):
            dialog.set_stage(
                "Checking selected EEG data",
                "Checking the selected label values and EEG events.",
            )

    def bind_operation(self, operation_id: str, loading: LoadingSession | None) -> None:
        presenter = self._ensure_presenter()
        if presenter is not None:
            presenter.bind(operation_id, stage="Preparing selected EEG data")
        session = self.loading
        if session is not None and session is loading and session.dialog is not None:
            session.operation_id = operation_id
            sidebar = getattr(self.panel, "sidebar", None)
            cancel_button = getattr(sidebar, "import_cancel_btn", None)
            if cancel_button is not None:
                cancel_button.setVisible(False)
            session.dialog.set_operation(operation_id)

    def _present_loading_operation_snapshot(
        self,
        operation_id: str,
        snapshot: OwnedOperationSnapshot,
    ) -> None:
        """Mirror the presenter's one snapshot into the active modal only."""
        session = self.loading
        if (
            session is None
            or session.operation_id != operation_id
            or session.dialog is None
        ):
            return
        session.dialog.set_operation(
            operation_id,
            kind=snapshot.kind.value,
            phase=snapshot.phase.value,
            cancelling=snapshot.cancel_requested
            or snapshot.phase.value == "cancelling",
        )

    def finish_preparation(
        self,
        outcome: InteractionOutcome,
        loading: LoadingSession | None,
        *,
        detail: str | None = None,
    ) -> InteractionOutcome:
        # The modal retains multiline detail; the interaction outcome is single-line.
        if loading is not None:
            if outcome.status is InteractionStatus.CANCELLED:
                self.close_loading(loading)
            elif outcome.status in {
                InteractionStatus.BLOCKED,
                InteractionStatus.FAILED,
            }:
                self.show_loading_error(
                    loading, detail if detail is not None else outcome.message
                )
        elif outcome.status is InteractionStatus.CANCELLED:
            self.status("Dataset import cancelled")
        elif outcome.status is InteractionStatus.BLOCKED:
            self.status("Dataset import blocked · Review the import settings")
        elif outcome.status is InteractionStatus.FAILED:
            self.status("Dataset import failed · Review the import settings")
        return outcome

    def schedule_retry(
        self,
        retry: Callable[[], InteractionOutcome],
        *,
        reopen_review: bool,
    ) -> InteractionOutcome:
        """Transfer the interaction lease before the current command settles."""
        continuation = reserve_interaction_continuation()
        if continuation is None and current_interaction_completion() is not None:
            return InteractionOutcome.cancelled("Dataset import cancelled")
        failure = self._queue_import_continuation(
            continuation,
            retry,
            closed_message=(
                "XBrainLab started closing before the preserved dataset "
                "review could reopen."
                if reopen_review
                else "The dataset surface closed before the confirmed "
                "import retry could start."
            ),
            failed_message=(
                "The preserved dataset review could not be reopened."
                if reopen_review
                else "The confirmed dataset import retry could not be started."
            ),
        )
        if failure is not None:
            return failure
        return InteractionOutcome.accepted(
            "Dataset import was cancelled and the preserved review will reopen."
            if reopen_review
            else "Confirmed dataset import was scheduled."
        )

    def _queue_import_continuation(
        self,
        continuation: InteractionContinuationLease | None,
        proceed: Callable[[], InteractionOutcome],
        *,
        closed_message: str,
        failed_message: str,
    ) -> InteractionOutcome | None:
        """Check the owning surface on delivery, after any pending Qt deletion."""

        def resume() -> None:
            if context_is_closing(self.panel):
                if continuation is not None:
                    continuation.fail(closed_message)
                return
            # The old modal is gone before a handoff is queued. Any loader now
            # belongs to a newer import, even if cancellation arrived first.
            if self.loading is not None:
                if continuation is not None:
                    continuation.start(
                        lambda: InteractionOutcome.cancelled("Dataset import cancelled")
                    )
                return
            if continuation is not None:
                continuation.start(proceed)
            else:
                proceed()

        try:
            QTimer.singleShot(0, resume)
        except Exception:
            logger.exception(failed_message)
            self.status("Dataset import failed · Review the import settings")
            if continuation is not None:
                continuation.fail(failed_message)
            return InteractionOutcome.failed(failed_message)
        return None
