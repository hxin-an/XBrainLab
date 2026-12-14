"""Background worker utilities for Qt and Python-owned execution threads."""

import logging
import traceback
from threading import Thread
from typing import Any

from PyQt6.QtCore import QObject, QRunnable, pyqtSignal

from XBrainLab.backend.application.owned_work import OwnedOperationCancelledError

logger = logging.getLogger(__name__)


class WorkerSignals(QObject):
    """Signals available from a running ``Worker`` thread.

    Attributes:
        finished: Emitted when the task completes (no data).
        error: Emitted with ``(exctype, value, formatted_traceback)``
            on failure.
        result: Emitted with the return value of the callback function.

    """

    finished = pyqtSignal()
    error = pyqtSignal(tuple)
    result = pyqtSignal(object)


def worker_error_details(error: tuple) -> tuple[object, object]:
    """Return the diagnostic and traceback, including for incomplete signals."""
    return (error[1] if len(error) > 1 else error, error[2] if len(error) > 2 else "")


def _run_worker_task(worker: Any) -> None:
    """Execute one worker callback through the shared signal contract."""
    try:
        result = worker.fn(*worker.args, **worker.kwargs)
    except Exception as error:
        if isinstance(error, OwnedOperationCancelledError):
            logger.debug("Worker task cancelled")
        else:
            logger.error("Worker task failed", exc_info=True)
        _safe_emit(worker, "error", (type(error), error, traceback.format_exc()))
    else:
        _safe_emit(worker, "result", result)
    finally:
        _safe_emit(worker, "finished")


def _safe_emit(worker: Any, signal_name: str, *args: Any) -> None:
    """Emit a worker signal unless Qt already destroyed its wrapper."""
    try:
        signal = getattr(worker.signals, signal_name)
        signal.emit(*args)
    except RuntimeError:
        logger.debug(
            "Skipped worker %s signal because Qt deleted the signal wrapper.",
            signal_name,
            exc_info=True,
        )


class Worker(QRunnable):
    """Dispatch a lightweight callback through QThreadPool."""

    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()

    def run(self) -> None:
        _run_worker_task(self)


class PythonThreadWorker(Thread):
    """Run native-heavy callbacks in a Python-owned thread.

    Qt-created pooled threads enter Python through SIP. Long scientific calls can
    repeatedly release the GIL while running there, which has produced native
    crashes in the WSL/PyQt runtime. A ``threading.Thread`` owns a regular Python
    thread state while preserving the same queued Qt signal delivery contract.
    """

    def __init__(
        self,
        fn,
        *args,
        name: str,
        daemon: bool = False,
        **kwargs,
    ):
        super().__init__(name=name, daemon=daemon)
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()

    def run(self) -> None:
        _run_worker_task(self)
