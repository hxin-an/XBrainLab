"""Run an editor draft on a worker and publish its completed Study to the desktop."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, Qt, pyqtSignal, pyqtSlot

from XBrainLab.backend.application.errors import (
    ApplicationError,
    ConfirmationRequiredError,
    PreconditionError,
)
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.utils.logger import logger
from XBrainLab.scripting.execution import ScriptExecutionError, build_script_session
from XBrainLab.scripting.projection import EMPTY_STUDY_MESSAGE
from XBrainLab.ui.async_command_runner import context_is_closing
from XBrainLab.ui.components.modal_presentation import AlertSeverity, ask_confirmation
from XBrainLab.ui.core.worker import PythonThreadWorker
from XBrainLab.ui.dialogs.python_script_dialog import PythonScriptDialog

if TYPE_CHECKING:
    from XBrainLab.backend.application.service import ApplicationService
    from XBrainLab.ui.main_window import MainWindow


def _run_script(
    service: ApplicationService,
    source: str,
    filename: str,
    generation: int,
    confirmed: bool,
) -> tuple[str, int | None] | str:
    try:
        staged = build_script_session(
            source, None if filename == "<XBrainLab script>" else filename
        )
        applied = False
        status = "Python script applied."
        try:
            if not get_application_service(staged.study).wait_for_background_tasks(
                timeout=60
            ):
                raise PreconditionError("The script's study still has background work.")
            service.apply_python_script_study(
                staged.study,
                expected_publication_generation=generation,
                confirmed=confirmed,
            )
            applied = True
        finally:
            try:
                staged.close()
            except Exception:
                logger.exception("Could not release the script's temporary session")
                if applied:
                    status = (
                        "Script applied. Temporary session cleanup needs attention."
                    )

    except ScriptExecutionError as error:
        return error.detail, error.lineno
    except ApplicationError as error:
        return str(error), None
    return status


class PythonScriptRunController(QObject):
    """Own preview and execution for one desktop Script dialog."""

    applied = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, window: MainWindow, service: ApplicationService):
        super().__init__(window)
        self.window = window
        self.dialog: PythonScriptDialog | None = None
        self.service = service
        self.generation = service.get_view_publication().generation
        self._worker: PythonThreadWorker | None = None
        self.finished.connect(self.deleteLater)

    def raise_dialog(self) -> None:
        if self.dialog is not None:
            self.dialog.raise_()
            self.dialog.activateWindow()

    def open(self) -> None:
        self._worker = PythonThreadWorker(
            self.service.get_python_script_preview, name="XBrainLab Script Preview"
        )
        self._worker.signals.result.connect(self._open_preview)
        self._worker.signals.error.connect(self._preview_failed)
        try:
            self._worker.start()
        except RuntimeError:
            self._preview_failed()

    @pyqtSlot(tuple)
    def _preview_failed(self, _error: tuple = ()) -> None:
        self._open_preview(("", "Could not read the study. Check the application log."))

    @pyqtSlot(object)
    def _open_preview(self, preview: tuple[str, str]) -> None:
        self._worker = None
        if context_is_closing(self.window):
            self.finished.emit()
            return
        source, blocker = preview
        try:
            generation = self.service.get_view_publication().generation
        except RuntimeError:
            if not self.service.is_closed:
                raise
            self.finished.emit()
            return
        if generation != self.generation:
            source, blocker = "", "Updating study. Reopen Python Script in a moment."
        self.dialog = PythonScriptDialog(
            source, None if blocker == EMPTY_STUDY_MESSAGE else blocker, self.window
        )
        self.dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.dialog.run_requested.connect(self.start)
        self.dialog.finished.connect(self.finished)
        self.dialog.open()

    @property
    def busy(self) -> bool:
        return self._worker is not None

    @pyqtSlot(str, str)
    def start(self, source: str, filename: str) -> None:
        if self.busy or self.dialog is None:
            return
        confirmed = False
        try:
            self.service.check_python_script_run(
                expected_publication_generation=self.generation
            )
        except ConfirmationRequiredError as error:
            confirmed = ask_confirmation(
                self.dialog,
                severity=AlertSeverity.WARNING,
                title="Replace study results?",
                message=str(error),
                confirm_text="Replace and run",
                destructive=True,
                confirm_on_right=True,
            )
            if not confirmed:
                return
            try:
                self.service.check_python_script_run(
                    expected_publication_generation=self.generation, confirmed=True
                )
            except ApplicationError as changed:
                self.dialog.show_run_error(str(changed))
                return
        except ApplicationError as error:
            self.dialog.show_run_error(str(error))
            return

        self._worker = PythonThreadWorker(
            _run_script,
            self.service,
            source,
            filename,
            self.generation,
            confirmed,
            name="XBrainLab Python Script",
        )
        self._worker.signals.result.connect(self._complete)
        self._worker.signals.error.connect(self._unexpected_error)
        self.dialog.set_run_busy(True)
        try:
            self._worker.start()
        except RuntimeError as error:
            self._complete((str(error), None))

    @pyqtSlot(object)
    def _complete(self, result: tuple[str, int | None] | str) -> None:
        self._worker = None
        if self.dialog is None:
            return
        if isinstance(result, tuple):
            self.dialog.show_run_error(*result)
        else:
            self.dialog.set_run_busy(False)
            self.applied.emit(result)
            self.dialog.accept()

    @pyqtSlot(tuple)
    def _unexpected_error(self, _error: tuple) -> None:
        self._complete(
            ("Could not complete the script run. Check the application log.", None)
        )
