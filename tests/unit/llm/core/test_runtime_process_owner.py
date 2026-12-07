"""Deterministic contract tests for the owned local-model process."""

from __future__ import annotations

import multiprocessing
import os
import threading
import time
from collections.abc import Iterator
from functools import partial
from pathlib import Path

import pytest

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.chat_contract import LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.generation import GenerationProfile
from XBrainLab.llm.core.runtime_process import (
    LocalRuntimeLoadError,
    LocalRuntimeProcessOwner,
    LocalRuntimeRestartRequiredError,
    LocalRuntimeTurnBusyError,
    _RuntimeEvent,
)

_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS = 60.0 if os.name == "nt" else 10.0


class _CooperativeEngine:
    def __init__(self, config: LLMConfig, *, entered=None) -> None:
        self.entered = entered
        self.config = config
        self._cancelled = threading.Event()

    def load_model(self) -> None:
        return None

    def generate_stream(
        self,
        messages: list[dict[str, str]],
        *,
        profile: GenerationProfile,
    ) -> Iterator[str]:
        del messages, profile
        self._cancelled.clear()
        if self.entered is not None:
            self.entered.set()
        yield "started"
        while not self._cancelled.wait(0.01):
            yield "working"

    def cancel_generation(self, wait_timeout: float = 0.25) -> bool:
        del wait_timeout
        self._cancelled.set()
        return True

    def close(self) -> bool:
        return True


class _FiniteEngine(_CooperativeEngine):
    def generate_stream(
        self,
        messages: list[dict[str, str]],
        *,
        profile: GenerationProfile,
    ) -> Iterator[str]:
        del messages, profile
        yield "one"
        yield "two"


class _BoundaryTokenizer:
    def apply_chat_template(self, messages, *, tokenize, **_kwargs):
        text = " ".join(message["content"] for message in messages)
        return list(range(len(text))) if tokenize else text


class _OverflowEngine(_FiniteEngine):
    """Exercise the real backend input boundary, without loading any model."""

    def generate_stream(self, messages, *, profile):
        from XBrainLab.llm.core.backends.local import LocalBackend

        backend = LocalBackend(self.config)
        backend._fit_prompt_to_runtime_context(
            _BoundaryTokenizer(),
            messages,
            max_input_tokens=8,
        )
        yield from super().generate_stream(messages, profile=profile)


class _PrivateGenerationFailureEngine(_FiniteEngine):
    def generate_stream(self, messages, *, profile):
        if messages:
            error = (
                PreconditionError
                if messages[0]["content"] == "expected"
                else RuntimeError
            )
            raise error("private clinical subject detail /private/cache/model")
        yield from super().generate_stream(messages, profile=profile)


class _StubbornEngine(_CooperativeEngine):
    def generate_stream(
        self,
        messages: list[dict[str, str]],
        *,
        profile: GenerationProfile,
    ) -> Iterator[str]:
        del messages, profile
        self.entered.set()
        while True:
            time.sleep(10)
            yield "unreachable"

    def cancel_generation(self, wait_timeout: float = 0.25) -> bool:
        del wait_timeout
        return False

    def close(self) -> bool:
        time.sleep(10)
        return False


class _CloseErrorAfterRestartEngine(_FiniteEngine):
    def close(self) -> bool:
        if not Path(self.config.cache_dir, "restart").exists():
            time.sleep(10)
        return False


class _StubbornLoadEngine(_FiniteEngine):
    def load_model(self) -> None:
        self.entered.set()
        time.sleep(10)


class _RecoverableLoadFailureEngine(_FiniteEngine):
    def load_model(self) -> None:
        raise PreconditionError(
            "Local model loading ran out of GPU memory. Close other GPU "
            "applications and retry.",
            diagnostics={"code": "local_model_load_cuda_oom"},
        )


def _config() -> LLMConfig:
    config = LLMConfig()
    config.device = "cpu"
    config.timeout = 1
    return config


def _messages() -> list[dict[str, str]]:
    return [{"role": "user", "content": "bounded runtime probe"}]


def test_failed_command_send_releases_turn_and_requires_restart() -> None:
    class _LiveProcess:
        def is_alive(self) -> bool:
            return True

    class _BrokenConnection:
        def send(self, _command) -> None:
            raise BrokenPipeError("child command channel closed")

    owner = LocalRuntimeProcessOwner(LLMConfig(device="cpu"))
    owner._process = _LiveProcess()
    owner._command_connection = _BrokenConnection()
    owner._transport_ready.set()
    owner._initialized = True

    with pytest.raises(LocalRuntimeRestartRequiredError):
        list(
            owner.generate_stream(
                _messages(), profile=GenerationProfile.STRUCTURED_DECISION
            )
        )

    assert owner._active_generation_id is None
    assert owner._generation_done.is_set()
    assert owner.restart_required is True
    with pytest.raises(LocalRuntimeRestartRequiredError):
        list(
            owner.generate_stream(
                _messages(), profile=GenerationProfile.STRUCTURED_DECISION
            )
        )


def test_failed_close_retires_readiness_but_retains_process_for_retry() -> None:
    class _UnstoppedProcess:
        stopped = False

        def is_alive(self):
            return not self.stopped

        def join(self, timeout):
            raise OSError("process join failed")

    owner = LocalRuntimeProcessOwner(_config())
    process = _UnstoppedProcess()
    owner._process = process
    owner._transport_ready.set()
    owner._initialized = True
    assert owner.active_backend is owner

    with pytest.raises(OSError, match="process join failed"):
        owner.close(wait_timeout=0)

    assert owner._process is process
    assert owner.active_backend is None
    # A late load event cannot restore readiness after close admission.
    owner._initialized = True
    assert owner.active_backend is None
    with pytest.raises(LocalRuntimeRestartRequiredError):
        owner._begin_generation()
    process.stopped = True
    assert owner.close(wait_timeout=0) is True


def _start_generation(
    owner: LocalRuntimeProcessOwner,
    entered,
) -> tuple[threading.Thread, list[str], list[BaseException]]:
    chunks: list[str] = []
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            chunks.extend(
                owner.generate_stream(
                    _messages(),
                    profile=GenerationProfile.INFORMATIONAL_TEXT,
                )
            )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=_run)
    thread.start()
    assert entered.wait(timeout=2.0)
    return thread, chunks, errors


def test_process_owner_rejects_overlapping_turns() -> None:
    entered = multiprocessing.get_context("spawn").Event()
    owner = LocalRuntimeProcessOwner(
        _config(),
        engine_factory=partial(_CooperativeEngine, entered=entered),
        startup_timeout=_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS,
    )
    owner.load_model()
    thread, _, errors = _start_generation(owner, entered)

    try:
        with pytest.raises(LocalRuntimeTurnBusyError):
            list(
                owner.generate_stream(
                    _messages(),
                    profile=GenerationProfile.INFORMATIONAL_TEXT,
                )
            )
        assert owner.cancel_generation(wait_timeout=0.5) is True
        thread.join(timeout=1.0)
        assert thread.is_alive() is False
        assert errors == []
    finally:
        assert owner.close(wait_timeout=0.2) is True


def test_cooperative_cancel_keeps_process_ready_for_next_turn() -> None:
    entered = multiprocessing.get_context("spawn").Event()
    owner = LocalRuntimeProcessOwner(
        _config(),
        engine_factory=partial(_CooperativeEngine, entered=entered),
        startup_timeout=_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS,
    )
    owner.load_model()
    first_thread, first_chunks, errors = _start_generation(owner, entered)

    try:
        assert owner.cancel_generation(wait_timeout=0.5) is True
        first_thread.join(timeout=1.0)

        assert first_thread.is_alive() is False
        assert errors == []
        assert first_chunks in ([], ["started"]) or first_chunks[0] == "started"
        assert owner.restart_required is False
        assert owner.is_alive is True
    finally:
        assert owner.close(wait_timeout=0.2) is True


def test_stubborn_generation_is_terminated_and_fenced_after_grace() -> None:
    entered = multiprocessing.get_context("spawn").Event()
    owner = LocalRuntimeProcessOwner(
        _config(),
        engine_factory=partial(_StubbornEngine, entered=entered),
        startup_timeout=_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS,
        termination_timeout=0.2,
    )
    owner.load_model()
    owned_pid = owner.pid
    thread, chunks, errors = _start_generation(owner, entered)

    started = time.monotonic()
    assert owner.cancel_generation(wait_timeout=0.1) is True
    elapsed = time.monotonic() - started
    thread.join(timeout=1.0)

    assert elapsed < 0.8
    assert owned_pid is not None
    assert owned_pid not in {child.pid for child in multiprocessing.active_children()}
    assert owner.is_alive is False
    assert owner.restart_required is True
    assert thread.is_alive() is False
    assert chunks == []
    assert len(errors) == 1
    assert isinstance(errors[0], LocalRuntimeRestartRequiredError)
    with pytest.raises(LocalRuntimeRestartRequiredError):
        list(
            owner.generate_stream(
                _messages(),
                profile=GenerationProfile.INFORMATIONAL_TEXT,
            )
        )


def test_close_terminates_only_owned_stubborn_process_within_bound() -> None:
    entered = multiprocessing.get_context("spawn").Event()
    owner = LocalRuntimeProcessOwner(
        _config(),
        engine_factory=partial(_StubbornEngine, entered=entered),
        startup_timeout=_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS,
        termination_timeout=0.2,
    )
    owner.load_model()
    owned_pid = owner.pid
    thread, _, errors = _start_generation(owner, entered)

    started = time.monotonic()
    assert owner.close(wait_timeout=0.1) is True
    elapsed = time.monotonic() - started
    thread.join(timeout=1.0)

    assert elapsed < 0.8
    assert owned_pid is not None
    assert owned_pid not in {child.pid for child in multiprocessing.active_children()}
    assert owner.is_alive is False
    assert thread.is_alive() is False
    assert len(errors) == 1
    assert isinstance(errors[0], LocalRuntimeRestartRequiredError)


def test_previous_forced_shutdown_cannot_mask_next_process_close_error(
    tmp_path,
) -> None:
    config = _config()
    config.cache_dir = str(tmp_path)
    owner = LocalRuntimeProcessOwner(
        config,
        engine_factory=_CloseErrorAfterRestartEngine,
        startup_timeout=_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS,
    )
    owner.load_model()
    assert owner.close(wait_timeout=0.1)
    (tmp_path / "restart").touch()
    owner.load_model()
    assert owner.close(wait_timeout=3) is False
    assert owner.active_backend is None
    assert not owner.is_alive


def test_clean_generation_and_close_do_not_require_restart() -> None:
    owner = LocalRuntimeProcessOwner(
        _config(),
        engine_factory=_FiniteEngine,
        startup_timeout=_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS,
    )
    owner.load_model()

    assert list(
        owner.generate_stream(
            _messages(),
            profile=GenerationProfile.INFORMATIONAL_TEXT,
        )
    ) == ["one", "two"]
    assert owner.close(wait_timeout=0.5) is True
    assert owner.restart_required is False


def test_runtime_event_wait_drains_terminal_event_after_initial_empty_poll() -> None:
    terminal = _RuntimeEvent("closed")

    class _DelayedTerminalConnection:
        def __init__(self) -> None:
            self.poll_count = 0

        def poll(self, _timeout: float) -> bool:
            self.poll_count += 1
            return self.poll_count >= 2

        def recv(self) -> _RuntimeEvent:
            return terminal

    owner = LocalRuntimeProcessOwner.__new__(LocalRuntimeProcessOwner)
    owner._event_connection = _DelayedTerminalConnection()

    event = owner._wait_for_runtime_event(deadline=time.monotonic() + 0.2)

    assert event is terminal
    assert owner._event_connection.poll_count == 2


def test_close_succeeds_when_process_exits_zero_before_terminal_pipe_event() -> None:
    class _Process:
        pid = 123
        exitcode: int | None = None
        alive = True

        def is_alive(self) -> bool:
            return self.alive

        def join(self, timeout: float) -> None:
            del timeout

    class _CommandConnection:
        def __init__(self, process: _Process) -> None:
            self.process = process

        def send(self, command) -> None:
            assert command.kind == "close"
            self.process.alive = False
            self.process.exitcode = 0

        def close(self) -> None:
            return None

    class _LateEventConnection:
        def poll(self, timeout: float) -> bool:
            time.sleep(timeout)
            return False

        def close(self) -> None:
            return None

    process = _Process()
    owner = LocalRuntimeProcessOwner(_config())
    owner._process = process
    owner._command_connection = _CommandConnection(process)
    owner._event_connection = _LateEventConnection()
    owner._transport_ready.set()
    owner._initialized = True

    assert owner.close(wait_timeout=0.01) is True
    assert owner.restart_required is False


def test_explicit_close_error_is_not_masked_by_zero_process_exit() -> None:
    class _Process:
        pid = 123
        exitcode: int | None = None
        alive = True

        def is_alive(self) -> bool:
            return self.alive

        def join(self, timeout: float) -> None:
            del timeout

    class _CommandConnection:
        def __init__(self, process: _Process) -> None:
            self.process = process

        def send(self, command) -> None:
            assert command.kind == "close"
            self.process.alive = False
            self.process.exitcode = 0

        def close(self) -> None:
            return None

    class _CloseErrorConnection:
        def poll(self, timeout: float) -> bool:
            del timeout
            return True

        def recv(self) -> _RuntimeEvent:
            return _RuntimeEvent("close_error")

        def close(self) -> None:
            return None

    process = _Process()
    owner = LocalRuntimeProcessOwner(_config())
    owner._process = process
    owner._command_connection = _CommandConnection(process)
    owner._event_connection = _CloseErrorConnection()
    owner._transport_ready.set()
    owner._initialized = True

    assert owner.close(wait_timeout=0.01) is False


def test_recoverable_load_failure_crosses_process_boundary_without_traceback() -> None:
    owner = LocalRuntimeProcessOwner(
        _config(),
        engine_factory=_RecoverableLoadFailureEngine,
        startup_timeout=_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS,
    )

    with pytest.raises(LocalRuntimeLoadError) as raised:
        owner.load_model()

    assert raised.value.recoverable is True
    assert raised.value.error_code == "precondition"
    assert "GPU memory" in str(raised.value)
    assert owner.is_alive is False
    assert owner.restart_required is True
    assert owner.close(wait_timeout=0.2) is True


def test_input_overflow_crosses_real_process_and_worker_without_generating(qtbot):
    from XBrainLab.llm.agent.turn import AssistantGenerationRequest
    from XBrainLab.llm.agent.worker import GenerationThread

    owner = LocalRuntimeProcessOwner(
        _config(),
        engine_factory=_OverflowEngine,
        startup_timeout=_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS,
    )
    owner.load_model()
    try:
        with pytest.raises(PreconditionError) as raised:
            list(
                owner.generate_stream(
                    _messages(), profile=GenerationProfile.STRUCTURED_DECISION
                )
            )
        assert str(raised.value) == LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE
        assert raised.value.recoverable is True
        assert raised.value.error_type.value == "precondition"

        request = AssistantGenerationRequest.from_messages(_messages()).correlated(17)
        thread = GenerationThread(owner, request)
        errors, chunks, finished = [], [], []
        thread.error_occurred.connect(errors.append)
        thread.chunk_received.connect(chunks.append)
        thread.finished_generation.connect(lambda: finished.append(True))
        thread.start()
        qtbot.waitUntil(lambda: bool(errors), timeout=5000)
        assert thread.wait(1000)
        assert errors == [LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE]
        assert chunks == []
        assert finished == []
        assert owner.is_alive and not owner.restart_required
        assert list(
            owner.generate_stream(
                [{"role": "user", "content": "short"}],
                profile=GenerationProfile.STRUCTURED_DECISION,
            )
        ) == ["one", "two"]
    finally:
        assert owner.close(wait_timeout=0.2)


def test_other_process_generation_errors_never_expose_private_details():
    owner = LocalRuntimeProcessOwner(
        _config(),
        engine_factory=_PrivateGenerationFailureEngine,
        startup_timeout=_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS,
    )
    owner.load_model()
    try:
        for kind in ("expected", "unexpected"):
            with pytest.raises(RuntimeError) as raised:
                list(
                    owner.generate_stream(
                        [{"role": "user", "content": kind}],
                        profile=GenerationProfile.STRUCTURED_DECISION,
                    )
                )
            assert "private" not in str(raised.value)
            assert "clinical subject" not in str(raised.value)
    finally:
        assert owner.close(wait_timeout=0.2)


def test_close_during_model_load_terminates_owned_process_within_bound() -> None:
    entered = multiprocessing.get_context("spawn").Event()
    owner = LocalRuntimeProcessOwner(
        _config(),
        engine_factory=partial(_StubbornLoadEngine, entered=entered),
        startup_timeout=10.0,
        termination_timeout=0.2,
    )
    load_errors: list[BaseException] = []

    def _load() -> None:
        try:
            owner.load_model()
        except BaseException as exc:
            load_errors.append(exc)

    load_thread = threading.Thread(target=_load)
    load_thread.start()
    assert entered.wait(timeout=_SPAWN_TEST_STARTUP_TIMEOUT_SECONDS)
    owned_pid = owner.pid

    started = time.monotonic()
    assert owner.close(wait_timeout=0.1) is True
    elapsed = time.monotonic() - started
    load_thread.join(timeout=1.0)

    assert elapsed < 0.8
    assert owned_pid is not None
    assert owned_pid not in {child.pid for child in multiprocessing.active_children()}
    assert owner.is_alive is False
    assert owner.restart_required is False
    assert load_thread.is_alive() is False
    assert len(load_errors) == 1
    assert owner._command_connection is None
    assert owner._event_connection is None
    assert owner._cancel_connection is None
