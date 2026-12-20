"""Exception-safe Qt thread-pool ownership for application commands."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from threading import Lock
from typing import Any, TypeVar

from PyQt6 import sip
from PyQt6.QtCore import QObject, QThreadPool, pyqtSlot

from XBrainLab.backend.application.commands import Command
from XBrainLab.backend.application.results import CommandResult
from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui.core.worker import PythonThreadWorker, Worker, worker_error_details

_Outcome = TypeVar("_Outcome")


class AsyncCommandRegistry:
    """Own active command handles independently from transient Qt widgets."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._handles: list[AsyncCommandHandle] = []

    def register(self, handle: AsyncCommandHandle) -> None:
        with self._lock:
            self._handles.append(handle)

    def release(self, handle: AsyncCommandHandle) -> None:
        with self._lock, suppress(ValueError):
            self._handles.remove(handle)

    def active_count(self, context: Any | None = None) -> int:
        """Return active command count, optionally scoped to one UI context."""
        with self._lock:
            if context is None:
                return len(self._handles)
            return sum(handle.context is context for handle in self._handles)


class AsyncBusyStateCoordinator:
    """Reference-count busy state across chained commands sharing one target."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._counts: dict[int, int] = {}

    def acquire(self, target: Any) -> bool:
        """Acquire one busy lease and notify the target on the first lease."""
        set_busy = getattr(target, "set_busy", None)
        if not callable(set_busy):
            return False
        target_id = id(target)
        with self._lock:
            current = self._counts.get(target_id, 0)
            if current == 0:
                set_busy(True)
            self._counts[target_id] = current + 1
        return True

    def release(self, target: Any) -> None:
        """Release one lease and clear the target only after the final command."""
        target_id = id(target)
        should_clear = False
        with self._lock:
            current = self._counts.get(target_id, 0)
            if current <= 1:
                self._counts.pop(target_id, None)
                should_clear = current == 1
            else:
                self._counts[target_id] = current - 1
        if not should_clear or qt_object_deleted(target):
            return
        set_busy = getattr(target, "set_busy", None)
        if callable(set_busy):
            set_busy(False)

    def active_count(self, target: Any) -> int:
        """Return current busy lease count for lifecycle tests and diagnostics."""
        with self._lock:
            return self._counts.get(id(target), 0)


class AsyncCommandHandle(QObject):
    """Receive worker signals on the GUI thread even after the screen closes.

    The registry retains this parentless receiver until finished. Only screen
    callbacks depend on the lifetime of the context. A nested event loop may
    deliver finished while the result callback is still preparing a retry.
    """

    def __init__(
        self,
        runner: QtApplicationCommandRunner,
        worker: Worker | PythonThreadWorker,
        busy_acquired: bool,
    ) -> None:
        super().__init__()
        self.context = runner.context
        self.worker = worker
        self._busy_acquired = busy_acquired
        self._runner = runner
        self._outcome_received = False
        self._delivering = False
        self._finished = False

    @pyqtSlot(object)
    def handle_result(self, result: CommandResult) -> None:
        self._deliver(self._runner.on_result, result)

    @pyqtSlot(tuple)
    def handle_error(self, error: tuple) -> None:
        message, formatted_traceback = worker_error_details(error)
        logger.error(
            "Async application command failed: %s: %s",
            self._runner.command.name,
            message,
        )
        if formatted_traceback:
            logger.debug(
                "Async application command traceback:\n%s", formatted_traceback
            )
        self._deliver(self._runner.on_error, error)

    def _deliver(
        self, callback: Callable[[_Outcome], None] | None, outcome: _Outcome
    ) -> None:
        if self._finished or self._outcome_received:
            return
        self._outcome_received = True
        if (
            callback is None
            or qt_object_deleted(self.context)
            or (
                not self._runner.allow_during_shutdown
                and context_is_closing(self.context)
            )
        ):
            return
        self._delivering = True
        try:
            callback(outcome)
        except Exception:
            logger.exception("Async command outcome callback failed")
        finally:
            self._delivering = False
            if self._finished:
                self._complete()

    @pyqtSlot()
    def handle_finished(self) -> None:
        if self._finished:
            return
        self._finished = True
        if not self._delivering:
            self._complete()

    def _complete(self) -> None:
        try:
            if self._runner.on_finished is not None:
                self._runner.on_finished()
        except Exception:
            logger.exception("Async command finished callback failed")
        finally:
            self.release()

    def release(self) -> None:
        """Roll back partial registration or release the completed command."""
        self._finished = True
        if self._busy_acquired:
            self._runner.release_busy()
            self._busy_acquired = False
        self._runner.registry.release(self)
        self.deleteLater()


_APPLICATION_COMMAND_REGISTRY = AsyncCommandRegistry()
_ASYNC_BUSY_STATE = AsyncBusyStateCoordinator()


def application_command_registry() -> AsyncCommandRegistry:
    """Return the process registry used for async command lifetime ownership."""
    return _APPLICATION_COMMAND_REGISTRY


class QtApplicationCommandRunner:
    """Own async command setup and roll back every partial setup state."""

    def __init__(
        self,
        *,
        context: Any,
        command: Command,
        execute: Callable[[], CommandResult],
        on_result: Callable[[CommandResult], None],
        on_error: Callable[[tuple], None] | None,
        on_finished: Callable[[], None] | None = None,
        busy_target: Any | None,
        allow_during_shutdown: bool,
        thread_pool_factory: Callable[[], QThreadPool | None] | None = None,
        worker_factory: Callable[[Callable[[], CommandResult]], Worker] | None = None,
        python_thread_name: str | None = None,
        registry: AsyncCommandRegistry | None = None,
    ) -> None:
        self.context = context
        self.command = command
        self.execute = execute
        self.on_result = on_result
        self.on_error = on_error
        self.on_finished = on_finished
        self.busy_target = busy_target if busy_target is not None else context
        self.allow_during_shutdown = allow_during_shutdown
        self.thread_pool_factory = thread_pool_factory or QThreadPool.globalInstance
        self.worker_factory = worker_factory or Worker
        self.python_thread_name = python_thread_name
        self.registry = registry or application_command_registry()

    def start(self) -> bool:
        """Prepare and start one worker, rolling back all partial ownership."""
        handle: AsyncCommandHandle | None = None
        busy_acquired = False
        try:
            busy_acquired = _ASYNC_BUSY_STATE.acquire(self.busy_target)
            worker = (
                PythonThreadWorker(self.execute, name=self.python_thread_name)
                if self.python_thread_name is not None
                else self.worker_factory(self.execute)
            )
            handle = AsyncCommandHandle(self, worker, busy_acquired)
            self.registry.register(handle)
            worker.signals.result.connect(handle.handle_result)
            worker.signals.error.connect(handle.handle_error)
            worker.signals.finished.connect(handle.handle_finished)
            if isinstance(worker, PythonThreadWorker):
                worker.start()
            else:
                thread_pool = _require_thread_pool(self.thread_pool_factory)
                thread_pool.start(worker)
        except Exception as exc:
            if handle is not None:
                handle.release()
            elif busy_acquired:
                self.release_busy()
            logger.warning(
                "Could not prepare async application command %s: %s",
                self.command.name,
                exc,
            )
            return False
        return True

    def release_busy(self) -> None:
        try:
            _ASYNC_BUSY_STATE.release(self.busy_target)
        except Exception:
            logger.warning("Could not clear async command busy state.", exc_info=True)


def qt_object_deleted(obj: Any) -> bool:
    """Return whether a Qt wrapper was deleted before an async callback."""
    if obj is None:
        return False
    try:
        return bool(sip.isdeleted(obj))
    except (AttributeError, TypeError, RuntimeError):
        return False


def context_is_closing(context: Any) -> bool:
    """Return whether the owning window has entered its close lifecycle."""
    current = context
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if qt_object_deleted(current):
            return True
        try:
            if bool(getattr(current, "_closing_in_progress", False)):
                return True
            main_window = getattr(current, "main_window", None)
            if main_window is not None and main_window is not current:
                current = main_window
                continue
            parent = getattr(current, "parent", None)
            current = parent() if callable(parent) else None
        except RuntimeError:
            return True
    return False


def _require_thread_pool(
    factory: Callable[[], QThreadPool | None],
) -> QThreadPool:
    thread_pool = factory()
    if thread_pool is None:
        raise RuntimeError("Qt thread pool is unavailable")
    return thread_pool
