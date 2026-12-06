"""Run an editor draft on a worker and publish its completed Study to the desktop."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

from XBrainLab.backend.application.errors import (
    ApplicationError,
    ConfirmationRequiredError,
    PreconditionError,
)
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.utils.logger import logger
from XBrainLab.scripting.execution import ScriptExecutionError, build_script_session
from XBrainLab.ui.components.modal_presentation import AlertSeverity, ask_confirmation
from XBrainLab.ui.core.worker import PythonThreadWorker

if TYPE_CHECKING:
    from XBrainLab.backend.application.service import ApplicationService
    from XBrainLab.ui.dialogs.python_script_dialog import PythonScriptDialog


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
    """Keep a single draft run attached to its originating desktop dialog."""

    applied = pyqtSignal(str)

    def __init__(
        self, dialog: PythonScriptDialog, service: ApplicationService, generation: int
    ):
        super().__init__(dialog)
        self.dialog = dialog
        self.service = service
        self.generation = generation
        self._worker: PythonThreadWorker | None = None
        dialog.run_requested.connect(self.start)

    @property
    def busy(self) -> bool:
        return self._worker is not None

    @pyqtSlot(str, str)
    def start(self, source: str, filename: str) -> None:
        if self.busy:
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
