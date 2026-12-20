"""Behavioral lifecycle tests for the Qt application command runner."""

from __future__ import annotations

import sys
import threading
from functools import partial
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QObject, QThread
from PyQt6.QtWidgets import QWidget

from XBrainLab.backend.application import ChangedState, CommandResult, QueryStateCommand
from XBrainLab.ui import async_command_runner
from XBrainLab.ui.async_command_runner import (
    AsyncCommandRegistry,
    QtApplicationCommandRunner,
)
from XBrainLab.ui.core.worker import Worker
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionEvent,
    InteractionCompletionSession,
    InteractionCompletionStatus,
)


class _Signal:
    def __init__(self, name: str, fail_stage: str) -> None:
        self.name = name
        self.fail_stage = fail_stage

    def connect(self, _slot) -> None:
        if self.name == self.fail_stage:
            raise RuntimeError(f"{self.name} connect failed")


class _FakeWorker:
    def __init__(self, fail_stage: str) -> None:
        self.signals = SimpleNamespace(
            result=_Signal("result_connect", fail_stage),
            error=_Signal("error_connect", fail_stage),
            finished=_Signal("finished_connect", fail_stage),
        )


class _FinishedOnlyWorker(Worker):
    """Malformed worker used to prove finished-without-outcome is terminal."""

    def run(self) -> None:
        self.signals.finished.emit()


class _TrackingRegistry(AsyncCommandRegistry):
    def __init__(self, *, reject=False):
        super().__init__()
        self.reject = reject
        self.receivers: list[QObject] = []

    def register(self, handle) -> None:
        super().register(handle)
        self.receivers.append(handle)
        if self.reject:
            raise RuntimeError("registry rejected command handle after append")


def _is_gui_thread() -> bool:
    application = QCoreApplication.instance()
    return application is not None and QThread.currentThread() == application.thread()


@pytest.mark.parametrize(
    "failure_stage",
    [
        "worker",
        "active_append",
        "result_connect",
        "error_connect",
        "finished_connect",
        "pool_lookup",
        "pool_start",
    ],
)
def test_partial_setup_failure_rolls_back_every_acquired_resource(
    qtbot,
    failure_stage,
) -> None:
    context = QWidget()
    main_window = SimpleNamespace()
    cast(Any, context).main_window = main_window
    qtbot.addWidget(context)
    busy_states: list[bool] = []
    cast(Any, context).set_busy = lambda busy: busy_states.append(bool(busy))
    registry = _TrackingRegistry(reject=failure_stage == "active_append")

    def worker_factory(_execute):
        if failure_stage == "worker":
            raise RuntimeError("worker construction failed")
        return _FakeWorker(failure_stage)

    class _Pool:
        def start(self, _worker) -> None:
            if failure_stage == "pool_start":
                raise RuntimeError("thread pool start failed")

    def thread_pool_factory():
        if failure_stage == "pool_lookup":
            raise RuntimeError("thread pool lookup failed")
        return _Pool()

    started = QtApplicationCommandRunner(
        context=context,
        command=QueryStateCommand(),
        execute=lambda: _result(),
        on_result=lambda _result: None,
        on_error=None,
        busy_target=None,
        allow_during_shutdown=False,
        thread_pool_factory=cast(Any, thread_pool_factory),
        worker_factory=cast(Any, worker_factory),
        registry=registry,
    ).start()

    assert started is False
    assert busy_states == [True, False]
    assert registry.active_count(context) == 0
    if registry.receivers:
        qtbot.waitUntil(
            lambda: all(sip.isdeleted(receiver) for receiver in registry.receivers),
            timeout=1_000,
        )


@pytest.mark.parametrize("failure_stage", ["result", "error"])
def test_real_threadpool_contains_callback_exceptions_and_cleans_up(
    qtbot,
    monkeypatch,
    failure_stage,
) -> None:
    context = QWidget()
    main_window = SimpleNamespace()
    cast(Any, context).main_window = main_window
    qtbot.addWidget(context)
    busy_states: list[bool] = []
    busy_threads: list[bool] = []

    def set_busy(busy: bool) -> None:
        busy_states.append(bool(busy))
        busy_threads.append(_is_gui_thread())

    cast(Any, context).set_busy = set_busy
    registry = _TrackingRegistry()
    worker_started = threading.Event()
    worker_release = threading.Event()
    uncaught: list[tuple[Any, ...]] = []
    callback_threads: list[bool] = []
    result_attempts: list[CommandResult] = []
    error_attempts: list[tuple] = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: uncaught.append(args))

    def execute() -> CommandResult:
        worker_started.set()
        assert worker_release.wait(timeout=2.0)
        if failure_stage == "error":
            raise RuntimeError("worker failed")
        return _result()

    def on_result(result: CommandResult) -> None:
        result_attempts.append(result)
        callback_threads.append(_is_gui_thread())
        if failure_stage == "result":
            raise RuntimeError("result callback failed")

    def on_error(error: tuple) -> None:
        error_attempts.append(error)
        callback_threads.append(_is_gui_thread())
        if failure_stage == "error":
            raise RuntimeError("error callback failed")

    runner = QtApplicationCommandRunner(
        context=context,
        command=QueryStateCommand(),
        execute=execute,
        on_result=on_result,
        on_error=on_error,
        busy_target=None,
        allow_during_shutdown=False,
        registry=registry,
    )

    assert runner.start() is True
    assert worker_started.wait(timeout=1.0)
    assert registry.active_count(context) == 1
    worker_release.set()
    qtbot.waitUntil(lambda: registry.active_count(context) == 0, timeout=2_000)
    qtbot.waitUntil(
        lambda: all(sip.isdeleted(receiver) for receiver in registry.receivers),
        timeout=2_000,
    )

    assert busy_states == [True, False]
    assert busy_threads == [True, True]
    assert uncaught == []
    assert callback_threads and all(callback_threads)
    assert result_attempts == ([] if failure_stage == "error" else [_result()])
    assert len(error_attempts) == (1 if failure_stage == "error" else 0)


def _result() -> CommandResult:
    return CommandResult.success_result(
        command_name="query_state",
        message="ok",
        state=None,
        changed_state=ChangedState(),
    )


@pytest.mark.parametrize(
    "error_first", [False, True], ids=["nested-result", "unhandled-error"]
)
def test_only_first_outcome_precedes_reentrant_cleanup(qtbot, error_first) -> None:
    context = QWidget()
    qtbot.addWidget(context)
    events: list[str] = []
    registry = AsyncCommandRegistry()
    worker = Worker(_result)

    def on_result(_result: CommandResult) -> None:
        events.append("result-start")
        if len(events) == 1:
            # A nested event loop can deliver another outcome and finished
            # before the original callback returns.
            worker.signals.result.emit(_result)
            worker.signals.error.emit((ValueError, ValueError("late error"), ""))
            worker.signals.finished.emit()
            events.append(f"active={registry.active_count(context)}")
        events.append("result-end")

    class InlinePool:
        def start(self, task):
            if error_first:
                task.signals.error.emit((ValueError, ValueError("unhandled"), ""))
            task.run()

    runner = QtApplicationCommandRunner(
        context=context,
        command=QueryStateCommand(),
        execute=_result,
        on_result=on_result,
        on_error=None if error_first else lambda _error: events.append("error"),
        on_finished=lambda: events.append("finished"),
        busy_target=context,
        allow_during_shutdown=False,
        worker_factory=lambda _execute: worker,
        thread_pool_factory=cast(Any, InlinePool),
        registry=registry,
    )
    assert runner.start()
    worker.signals.result.emit(_result())
    if error_first:
        assert events == ["finished"]
    else:
        assert events == ["result-start", "active=1", "result-end", "finished"]
    assert registry.active_count(context) == 0


def test_finished_only_worker_fails_interaction_session_and_releases_ownership(
    qtbot,
) -> None:
    context = QWidget()
    cast(Any, context).main_window = SimpleNamespace()
    qtbot.addWidget(context)
    cast(Any, context).set_busy = lambda _busy: None
    terminal: list[InteractionCompletionEvent] = []
    session = InteractionCompletionSession(
        request_id="request-finished-only",
        command_name="query_state",
        on_terminal=terminal.append,
    )
    callbacks = session.prepare_command(
        context=context,
        on_result=lambda _result: None,
        on_error=None,
    )
    registry = AsyncCommandRegistry()
    runner = QtApplicationCommandRunner(
        context=context,
        command=QueryStateCommand(),
        execute=_result,
        on_result=callbacks.on_result,
        on_error=callbacks.on_error,
        on_finished=callbacks.on_finished,
        busy_target=context,
        allow_during_shutdown=False,
        worker_factory=_FinishedOnlyWorker,
        registry=registry,
    )

    assert runner.start() is True
    callbacks.mark_started(True)
    qtbot.waitUntil(lambda: bool(terminal), timeout=2_000)
    qtbot.waitUntil(lambda: registry.active_count(context) == 0, timeout=2_000)

    assert len(terminal) == 1
    assert terminal[0].status is InteractionCompletionStatus.FAILED
    assert terminal[0].message == (
        "The asynchronous UI command finished without returning a result."
    )


def test_chained_commands_keep_shared_busy_target_disabled_until_both_finish(
    qtbot,
) -> None:
    target = QWidget()
    cast(Any, target).main_window = SimpleNamespace()
    qtbot.addWidget(target)
    busy_states: list[bool] = []
    cast(Any, target).set_busy = lambda busy: busy_states.append(bool(busy))
    registry = AsyncCommandRegistry()
    started = [threading.Event(), threading.Event()]
    releases = [threading.Event(), threading.Event()]

    def execute(index: int) -> CommandResult:
        started[index].set()
        assert releases[index].wait(timeout=2.0)
        return _result()

    runners = [
        QtApplicationCommandRunner(
            context=target,
            command=QueryStateCommand(),
            execute=partial(execute, index),
            on_result=lambda _result: None,
            on_error=None,
            busy_target=target,
            allow_during_shutdown=False,
            registry=registry,
        )
        for index in range(2)
    ]

    assert all(runner.start() for runner in runners)
    assert all(event.wait(timeout=1.0) for event in started)
    assert busy_states == [True]

    releases[0].set()
    qtbot.waitUntil(lambda: registry.active_count(target) == 1, timeout=2_000)
    assert busy_states == [True]

    releases[1].set()
    qtbot.waitUntil(lambda: registry.active_count(target) == 0, timeout=2_000)
    assert busy_states == [True, False]


def _blocked_query(
    context,
    registry,
    worker_started,
    worker_release,
    *,
    on_result,
    on_error,
    on_finished=None,
):
    def execute() -> CommandResult:
        worker_started.set()
        assert worker_release.wait(timeout=2.0)
        return _result()

    return QtApplicationCommandRunner(
        context=context,
        command=QueryStateCommand(),
        execute=execute,
        on_result=on_result,
        on_error=on_error,
        on_finished=on_finished,
        busy_target=context,
        allow_during_shutdown=False,
        registry=registry,
    )


@pytest.mark.parametrize("teardown", ["deleted-owner", "shutdown"])
def test_teardown_drops_screen_callback_and_settles_interaction_session(
    qtbot, teardown
) -> None:
    context = QWidget()
    main_window = SimpleNamespace(_closing_in_progress=False)
    cast(Any, context).main_window = main_window
    qtbot.addWidget(context)
    cast(Any, context).set_busy = lambda _busy: None
    registry = AsyncCommandRegistry()
    worker_started = threading.Event()
    worker_release = threading.Event()
    delivered: list[CommandResult] = []
    terminal: list[InteractionCompletionEvent] = []
    session = InteractionCompletionSession(
        request_id=f"request-{teardown}",
        command_name="query_state",
        on_terminal=terminal.append,
    )
    callbacks = session.prepare_command(
        context=context,
        on_result=delivered.append,
        on_error=None,
    )

    runner = _blocked_query(
        context,
        registry,
        worker_started,
        worker_release,
        on_result=callbacks.on_result,
        on_error=callbacks.on_error,
        on_finished=callbacks.on_finished,
    )

    assert runner.start() is True
    callbacks.mark_started(True)
    assert worker_started.wait(timeout=1.0)
    if teardown == "deleted-owner":
        context.deleteLater()
        qtbot.waitUntil(lambda: sip.isdeleted(context), timeout=1_000)
    else:
        main_window._closing_in_progress = True
    worker_release.set()
    qtbot.waitUntil(lambda: bool(terminal), timeout=2_000)
    qtbot.waitUntil(lambda: registry.active_count(context) == 0, timeout=2_000)

    assert delivered == []
    assert len(terminal) == 1
    assert terminal[0].status is InteractionCompletionStatus.FAILED
    assert async_command_runner._ASYNC_BUSY_STATE.active_count(context) == 0


def test_shutdown_drops_result_and_still_clears_busy_state(qtbot) -> None:
    context = QWidget()
    main_window = SimpleNamespace(_closing_in_progress=False)
    cast(Any, context).main_window = main_window
    qtbot.addWidget(context)
    busy_states: list[bool] = []
    cast(Any, context).set_busy = lambda busy: busy_states.append(bool(busy))
    registry = AsyncCommandRegistry()
    worker_started = threading.Event()
    worker_release = threading.Event()
    delivered: list[CommandResult] = []

    runner = _blocked_query(
        context,
        registry,
        worker_started,
        worker_release,
        on_result=delivered.append,
        on_error=None,
    )

    assert runner.start() is True
    assert worker_started.wait(timeout=1.0)
    main_window._closing_in_progress = True
    worker_release.set()
    qtbot.waitUntil(lambda: registry.active_count(context) == 0, timeout=2_000)

    assert delivered == []
    assert busy_states == [True, False]
