"""Coverage tests for AgentWorker & GenerationThread."""

from __future__ import annotations

import logging
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.unit.llm.examples import generation_request
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.chat_contract import LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE
from XBrainLab.llm.agent.runtime_state import (
    AssistantRuntimePhase,
    AssistantRuntimeSnapshot,
)
from XBrainLab.llm.agent.turn import (
    AssistantGenerationDispatchAcknowledgement,
    AssistantGenerationDispatchPhase,
    AssistantGenerationRequest,
    AssistantGenerationStopAcknowledgement,
    AssistantGenerationStopRequest,
)
from XBrainLab.llm.agent.worker import AgentWorker
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.model_catalog import LOWER_MEMORY_LOCAL_MODEL_ID
from XBrainLab.llm.core.runtime_process import LocalRuntimeLoadError
from XBrainLab.llm.core.runtime_selection import (
    AssistantRuntimeSelectionOutcome,
)
from XBrainLab.llm.tools.result_contract import SAFE_UNEXPECTED_FAILURE_MESSAGE

from .controller_support import runtime_launch_spec


class _MessageCaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class _StreamingEngine:
    def __init__(
        self,
        chunks: tuple[str, ...] = (),
        *,
        error: Exception | None = None,
    ) -> None:
        self._chunks = chunks
        self.reached_terminal = False
        self._error = error
        self.config = LLMConfig(timeout=1, device="cpu")
        self.active_backend = self
        self.close_calls = 0
        self.restart_required = False
        self.requests: list[tuple[list[dict[str, object]], object]] = []

    def close(self, *, wait_timeout: float = 5.0) -> bool:
        del wait_timeout
        self.close_calls += 1
        return True

    def generate_stream(self, messages, *, profile, is_cancelled=None):
        self.requests.append((messages, profile))
        if self._error is not None:
            raise self._error
        yield from self._chunks
        self.reached_terminal = True


class _OwnedProcessEngine:
    """Small process-owner seam for real RuntimeLoadThread delivery."""

    def __init__(self, config, error: Exception | None = None) -> None:
        self.config = config
        self.error = error
        self.load_calls = 0
        self.close_calls = 0
        self.active_backend: _OwnedProcessEngine | None = None

    def load_model(self) -> None:
        self.load_calls += 1
        if self.error is not None:
            raise self.error
        self.active_backend = self

    def close(self, *, wait_timeout: float = 5.0) -> bool:
        del wait_timeout
        self.close_calls += 1
        self.active_backend = None
        return True


class TestGenerationThread:
    @pytest.mark.parametrize(
        ("generation", "interrupted", "error"),
        [
            (17, False, None),
            (20, True, None),
            (18, False, RuntimeError("private generation detail")),
            (18, False, PreconditionError("private generation detail")),
            (18, False, RuntimeError(LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE)),
        ],
        ids=[
            "stream",
            "interruption",
            "runtime",
            "precondition",
            "untrusted-length-error",
        ],
    )
    def test_stream_publishes_only_one_terminal_signal(
        self, generation, interrupted, error
    ):
        from XBrainLab.llm.agent.worker import GenerationThread

        engine = _StreamingEngine(("first", "second"), error=error)
        request = generation_request("summarize the workflow", generation_id=generation)
        thread = GenerationThread(engine, request)
        chunks: list[str] = []
        finished: list[bool] = []
        errors: list[str] = []
        thread.chunk_received.connect(chunks.append)
        thread.finished_generation.connect(lambda: finished.append(True))
        thread.error_occurred.connect(errors.append)

        if interrupted:
            with patch.object(thread, "isInterruptionRequested", return_value=True):
                thread.run()
        else:
            thread.run()

        assert engine.requests == [
            (request.to_model_messages(), request.generation_profile)
        ]
        assert engine.reached_terminal is (error is None)
        assert chunks == ([] if interrupted or error else ["first", "second"])
        assert finished == ([] if error else [True])
        assert errors == ([SAFE_UNEXPECTED_FAILURE_MESSAGE] if error else [])
        assert "private generation detail" not in repr(errors)


class _ObservedWorker(AgentWorker):
    observed: SimpleNamespace


@pytest.fixture
def worker(qtbot, launches):
    """Observe real signals, leaving the worker's Qt wiring intact."""
    w = _ObservedWorker()
    w.observed = SimpleNamespace()
    for name in (
        "error",
        "generation_finished",
        "generation_chunk_received",
        "generation_error",
        "generation_dispatch_acknowledged",
        "generation_stop_finished",
        "log",
        "runtime_snapshot_changed",
    ):
        events = []
        getattr(w, name).connect(lambda *args, events=events: events.append(args))
        setattr(w.observed, name, events)
    yield w

    if w.generation_thread is not None:
        w._release_generation_thread(w.generation_thread)
    if w.runtime_load_thread is not None:
        _wait_for_load(w, qtbot)
    if w.engine is not None:
        w._close_engine(w.engine)
        w.engine = None
    w.deleteLater()
    qtbot.wait(0)


@pytest.fixture
def running_thread(worker):
    """Keep Qt's thread exit pending even after an interruption request."""
    from XBrainLab.llm.agent.worker import GenerationThread

    class PendingThread(GenerationThread):
        running = True
        interrupts = 0
        waits = 0

        def isRunning(self):
            return self.running

        def requestInterruption(self):
            self.interrupts += 1

        def wait(self, *args):
            self.waits += 1
            return False

    thread = PendingThread(_StreamingEngine(), generation_request())
    worker.generation_thread = thread
    return thread


@pytest.fixture
def timed_worker(worker):
    from PyQt6.QtCore import QTimer

    worker.timeout_timer = QTimer(worker)
    worker.timeout_timer.start(60000)
    assert worker.timeout_timer.isActive()
    return worker


def _wait_for_load(worker, qtbot):
    qtbot.waitUntil(lambda: worker.runtime_load_thread is None, timeout=2_000)


@pytest.fixture
def launches(monkeypatch):
    """Only the external process boundary is scripted. Keep each actual launch config."""
    pending = []

    def create(config):
        if not pending:
            pytest.fail("Unexpected process launch")
        next_engine = pending.pop(0)
        if isinstance(next_engine, Exception):
            raise next_engine
        next_engine.config = config
        return next_engine

    monkeypatch.setattr("XBrainLab.llm.agent.worker.LocalRuntimeProcessOwner", create)
    yield pending
    assert not pending


@pytest.fixture
def frozen_settings(monkeypatch):
    def reject_reload():
        pytest.fail("Unexpected settings read")

    monkeypatch.setattr(LLMConfig, "load_from_file", reject_reload)


class TestInitializeAgent:
    def test_noop_if_already_initialized(self, worker):
        spec = runtime_launch_spec()
        engine = _OwnedProcessEngine(spec.build_config())
        engine.load_model()
        worker.engine = engine
        worker.initialize_agent(spec)
        assert worker.engine is engine
        assert engine.load_calls == 1
        assert engine.close_calls == 0
        assert not worker.observed.log

    @pytest.mark.parametrize("fallback", [None, "CUDA is unavailable"])
    def test_initialize_agent_uses_frozen_spec_settings(
        self, worker, qtbot, launches, frozen_settings, fallback
    ):
        spec = runtime_launch_spec(
            None if fallback else LOWER_MEMORY_LOCAL_MODEL_ID, fallback_reason=fallback
        )
        spec = replace(spec, activation_id=37)
        engine = _OwnedProcessEngine(spec.build_config())
        snapshots: list[AssistantRuntimeSnapshot] = []
        worker.runtime_snapshot_changed.connect(snapshots.append)
        launches.append(engine)
        worker.initialize_agent(spec)
        _wait_for_load(worker, qtbot)
        launch_config = engine.config
        assert launch_config is not spec.settings
        assert launch_config.model_name == spec.model_id
        assert launch_config.inference_mode == spec.backend_mode
        assert launch_config.temperature == spec.settings.temperature
        assert engine.load_calls == 1
        assert worker.engine is engine
        assert snapshots[0].phase is AssistantRuntimePhase.LOADING
        ready = snapshots[-1]
        assert snapshots[0].activation_id == ready.activation_id == 37
        assert ready.phase is AssistantRuntimePhase.READY
        assert ready.initialized is True
        assert ready.model_id == spec.model_id
        assert ready.requested_model_id == spec.requested_model_id
        assert ready.selection_outcome is spec.outcome
        assert ready.selection_detail == spec.selection_detail
        assert ready.execution_device == spec.execution_device
        assert ready.device_fallback_reason == spec.device_fallback_reason
        if fallback:
            assert worker.observed.log[0][0].startswith(
                "Local runtime ready. GPU execution is unavailable"
            )

    def test_runtime_snapshot_redacts_model_selection_details(self, worker):
        private_path = "/home/alice/private/models/local"
        private_token = "Authorization: Bearer hf_super_secret"  # noqa: S105
        spec = replace(
            runtime_launch_spec(),
            model_id=private_path,
            requested_model_id=private_path,
            selection_detail=f"Using {private_path}; {private_token}",
        )

        worker._publish_runtime(AssistantRuntimePhase.LOADING, launch_spec=spec)

        snapshot = worker.observed.runtime_snapshot_changed[-1][0]
        public_output = repr(snapshot)
        assert private_path not in public_output
        assert private_token not in public_output
        assert "hf_super_secret" not in public_output
        assert "[REDACTED_PATH]" in public_output
        assert "[REDACTED_SECRET]" in public_output

    def test_untyped_runtime_selection_fails_closed(self, worker, launches):
        worker.initialize_agent("invalid")
        assert worker.engine is None
        snapshot = worker.observed.runtime_snapshot_changed[-1][0]
        assert snapshot.phase is AssistantRuntimePhase.FAILED
        assert "launch spec" in snapshot.error
        assert len(worker.observed.error) == 1

    def test_error_on_failure(self, worker, launches):
        launches.append(RuntimeError("boom"))
        worker.initialize_agent(runtime_launch_spec())
        assert worker.engine is None
        assert worker.runtime_load_thread is None
        snapshot = worker.observed.runtime_snapshot_changed[-1][0]
        assert snapshot.phase is AssistantRuntimePhase.FAILED
        assert "boom" not in snapshot.error
        assert len(worker.observed.error) == 1

    @pytest.mark.parametrize(
        "error",
        [
            RuntimeError("load failed"),
            LocalRuntimeLoadError(
                "Local model loading ran out of GPU memory. Close other GPU applications and retry.",
                error_code="precondition",
                recoverable=True,
            ),
        ],
        ids=["load-error", "recoverable-oom"],
    )
    def test_load_failure_releases_engine_and_retry_can_succeed(
        self, worker, qtbot, error, launches
    ):
        spec = runtime_launch_spec()
        failed = _OwnedProcessEngine(spec.build_config(), error)
        working = _OwnedProcessEngine(spec.build_config())
        snapshots = []
        worker.runtime_snapshot_changed.connect(snapshots.append)
        launches.extend([failed, working])
        worker.initialize_agent(spec)
        _wait_for_load(worker, qtbot)
        assert worker.engine is None
        assert failed.close_calls == 1
        assert snapshots[-1].phase is AssistantRuntimePhase.FAILED
        assert snapshots[-1].initialized is False
        if isinstance(error, LocalRuntimeLoadError):
            assert "GPU memory" in snapshots[-1].error
            assert "retry" in snapshots[-1].error.lower()

        worker.initialize_agent(spec)
        _wait_for_load(worker, qtbot)

        assert worker.engine is working
        assert working.load_calls == 1
        assert snapshots[-1].phase is AssistantRuntimePhase.READY


def _unexpected_generation(*args, **kwargs):
    pytest.fail("A generation was constructed after failed admission")


class TestGenerateFromMessages:
    def test_initializes_if_needed(self, worker):
        spec = runtime_launch_spec()
        worker._runtime_launch_spec = spec
        with patch(
            "XBrainLab.llm.agent.worker.LocalRuntimeProcessOwner",
            side_effect=RuntimeError("engine unavailable"),
        ) as factory:
            worker.generate_from_messages(generation_request())
        factory.assert_called_once()
        assert factory.call_args.args[0].model_name == spec.model_id
        assert worker._runtime_launch_spec is spec
        assert len(worker.observed.generation_error) == 1
        assert worker.observed.generation_error[-1][0] == 1
        assert worker.generation_thread is None

    def test_dispatch_and_stream_keep_request_id_without_logging_prompt(
        self, worker, qtbot
    ):
        from XBrainLab.backend.utils.logger import logger

        engine = _StreamingEngine(("first", "second"))
        worker.engine = engine
        events = worker.observed
        private_prompt = "SECRET_EEG_SUBJECT_42_" + "x" * 100
        capture = _MessageCaptureHandler()
        logger.addHandler(capture)

        try:
            with patch.object(LLMConfig, "load_from_file", return_value=None):
                request = generation_request(private_prompt, generation_id=19)
                worker.generate_from_messages(request)
                qtbot.waitUntil(lambda: bool(events.generation_finished), timeout=2_000)
                qtbot.waitUntil(
                    lambda: worker.generation_thread is None,
                    timeout=2_000,
                )
        finally:
            logger.removeHandler(capture)

        assert engine.requests == [
            (request.to_model_messages(), request.generation_profile)
        ]
        assert events.generation_dispatch_acknowledged == [
            (AssistantGenerationDispatchAcknowledgement(generation_id=19, phase=phase),)
            for phase in (
                AssistantGenerationDispatchPhase.ACCEPTED,
                AssistantGenerationDispatchPhase.STARTED,
            )
        ]
        assert events.generation_chunk_received == [(19, "first"), (19, "second")]
        assert events.generation_finished == [(19, [])]
        assert worker.timeout_timer is not None and not worker.timeout_timer.isActive()
        log_text = "\n".join(capture.messages)
        assert f"message_chars={len(private_prompt)}" in log_text
        assert private_prompt not in log_text
        assert "SECRET_EEG_SUBJECT_42" not in log_text

    @pytest.mark.parametrize(
        ("request_id", "fault", "detail"),
        [
            (24, "normalization", "normalization failed"),
            (25, "setup", "thread setup failed"),
            (26, "start", "thread start failed"),
        ],
    )
    def test_generation_setup_error_is_correlated_redacted_and_released(
        self, worker, request_id, fault, detail
    ):
        worker.engine = _StreamingEngine()
        worker.engine.config.timeout = 30
        worker._generation_config_loader = lambda: None
        request = generation_request(f"{fault} fault", generation_id=request_id)
        error = RuntimeError(f"fault injection: {detail}")
        target = {
            "normalization": "AssistantGenerationRequest.to_model_messages",
            "setup": "GenerationThread",
            "start": "GenerationThread.start",
        }[fault]
        with patch(
            f"XBrainLab.llm.agent.worker.{target}", side_effect=error
        ) as failing_step:
            worker.generate_from_messages(request)
        failing_step.assert_called_once()

        assert worker.observed.generation_dispatch_acknowledged == [
            (
                AssistantGenerationDispatchAcknowledgement(
                    generation_id=request_id,
                    phase=AssistantGenerationDispatchPhase.ACCEPTED,
                ),
            )
        ]
        assert worker.observed.generation_error == [
            (request_id, SAFE_UNEXPECTED_FAILURE_MESSAGE)
        ]
        assert detail not in worker.observed.generation_error[-1][1]
        assert worker._active_generation_id is None
        assert worker._generation_thread_id is None
        assert worker.generation_thread is None
        if fault == "start":
            assert (
                worker.timeout_timer is not None and not worker.timeout_timer.isActive()
            )

    @pytest.mark.parametrize(
        ("typed", "reason"),
        [(False, "a typed request"), (True, "a positive correlation ID")],
    )
    def test_rejects_invalid_generation_request(self, worker, typed, reason):
        worker.engine = _StreamingEngine()
        messages = [{"role": "user", "content": "test"}]
        payload = (
            AssistantGenerationRequest.from_messages(messages) if typed else messages
        )

        worker.generate_from_messages(payload)

        assert worker.observed.error == [(f"Assistant generation requires {reason}.",)]
        assert not worker.observed.generation_finished
        assert not worker.engine.requests
        assert not worker.observed.generation_chunk_received
        assert not worker.observed.generation_error

    def test_does_not_overlap_generation_that_is_still_stopping(
        self, timed_worker, running_thread, frozen_settings, monkeypatch
    ):
        worker = timed_worker
        worker._active_generation_id = worker._generation_thread_id = 28

        class StoppingEngine(_StreamingEngine):
            def cancel_generation(self, *, wait_timeout):
                return True

        engine = StoppingEngine()
        worker.engine = engine
        monkeypatch.setattr(
            "XBrainLab.llm.agent.worker.GenerationThread", _unexpected_generation
        )
        worker.generate_from_messages(generation_request("retry", generation_id=29))
        assert not engine.requests
        assert running_thread.interrupts == running_thread.waits == 1
        assert engine.close_calls == 0
        assert worker.generation_thread is running_thread
        assert not worker.observed.error
        assert len(worker.observed.generation_error) == 1
        generation_id, message = worker.observed.generation_error[-1]
        assert generation_id == 29
        assert "still stopping" in message.lower()
        assert worker.timeout_timer.isActive()
        assert not worker.observed.generation_finished

    @pytest.mark.parametrize(
        ("saved_mode", "saved_model"),
        [
            ("gemini", LLMConfig.default_local_model_id()),
            ("local", LOWER_MEMORY_LOCAL_MODEL_ID),
            ("local", "microsoft/Phi-3.5-mini-instruct"),
            ("gemini", "microsoft/Phi-3.5-mini-instruct"),
        ],
    )
    def test_syncs_generation_settings_without_runtime_switch(
        self, qtbot, monkeypatch, saved_mode, saved_model
    ):
        from XBrainLab.llm.agent.worker import AgentWorker

        engine = _StreamingEngine(("reply",))
        fresh = LLMConfig(
            device="cpu", model_name=saved_model, temperature=1.25, timeout=17
        )
        # Simulate legacy settings after the constructor normalizes the mode.
        fresh.inference_mode = fresh.active_mode = saved_mode
        if saved_model == LOWER_MEMORY_LOCAL_MODEL_ID:
            monkeypatch.setattr(LLMConfig, "load_from_file", lambda: fresh)
            worker = AgentWorker()
            active_spec = runtime_launch_spec()
            engine.config = active_spec.build_config()
            worker._runtime_launch_spec = active_spec
        else:
            worker = AgentWorker(generation_config_loader=lambda: fresh)
            engine.config.model_name = "microsoft/Phi-4-mini-instruct"
        active_model = engine.config.model_name
        original_timeout = engine.config.timeout
        engine.config.temperature = 0.5
        worker.engine = engine  # type: ignore[assignment]
        completed = []
        worker.generation_finished.connect(
            lambda uid, tools: completed.append((uid, tools))
        )
        request = generation_request("test", generation_id=31)

        worker.generate_from_messages(request)
        qtbot.waitUntil(lambda: worker.generation_thread is None, timeout=2_000)

        assert completed == [(31, [])]
        assert engine.requests == [
            (request.to_model_messages(), request.generation_profile)
        ]
        assert engine.close_calls == 0
        assert worker.engine is engine
        assert engine.active_backend is engine
        assert engine.config.inference_mode == "local"
        assert engine.config.active_mode == "local"
        assert engine.config.model_name == active_model
        assert engine.config.timeout == original_timeout
        assert engine.config.temperature == 1.25

    def test_fails_closed_when_generation_settings_reload_fails(
        self, worker, monkeypatch
    ):
        engine = _StreamingEngine()
        config = engine.config
        worker.engine = engine

        monkeypatch.setattr(
            "XBrainLab.llm.agent.worker.GenerationThread", _unexpected_generation
        )
        with patch.object(
            LLMConfig, "load_from_file", side_effect=RuntimeError("boom")
        ) as load:
            worker.generate_from_messages(generation_request("test", generation_id=31))
        load.assert_called_once_with()
        assert worker.timeout_timer is None

        assert worker.engine is engine
        assert engine.config is config
        assert not worker.observed.error
        assert worker.observed.generation_error == [
            (31, SAFE_UNEXPECTED_FAILURE_MESSAGE)
        ]
        assert not worker.observed.generation_finished
        assert worker.generation_thread is None and not engine.requests


@pytest.mark.parametrize(
    ("stop", "forced"),
    [(True, True), (True, False), (False, False)],
    ids=["forced-stop", "crash-during-stop", "process-loss"],
)
def test_only_forced_generation_stop_skips_incident(worker, qtbot, stop, forced):
    from XBrainLab.backend.utils.logger import logger
    from XBrainLab.llm.core.runtime_process import LocalRuntimeRestartRequiredError

    entered = threading.Event()
    release = threading.Event()

    class ProcessLoss(_StreamingEngine):
        def generate_stream(self, messages, *, profile, is_cancelled=None):
            entered.set()
            assert release.wait(timeout=5)
            self.restart_required = True
            raise LocalRuntimeRestartRequiredError(
                "process unavailable", forced_cancel=forced
            )

        def cancel_generation(self, *, wait_timeout):
            release.set()
            return True

    capture = _MessageCaptureHandler()
    worker.engine = ProcessLoss()
    logger.addHandler(capture)
    try:
        worker.generate_from_messages(generation_request(generation_id=41))
        qtbot.waitUntil(entered.is_set, timeout=3000)
        if stop:
            worker.cancel_generation(AssistantGenerationStopRequest(generation_id=41))
        else:
            release.set()
        qtbot.waitUntil(lambda: worker.generation_thread is None, timeout=3000)
    finally:
        release.set()
        logger.removeHandler(capture)

    assert worker.engine is None
    assert not worker.observed.generation_finished
    assert any("Unexpected tool failure" in m for m in capture.messages) is not forced
    if stop:
        assert worker.observed.generation_stop_finished == [
            (AssistantGenerationStopAcknowledgement(generation_id=41, stopped=True),)
        ]
        assert not worker.observed.generation_error
    else:
        assert worker.observed.generation_error == [
            (41, SAFE_UNEXPECTED_FAILURE_MESSAGE)
        ]


@pytest.mark.parametrize("active", [42, None], ids=["stale", "unknown-owner"])
def test_unmatched_stop_preserves_generation(timed_worker, active):
    from XBrainLab.llm.agent.worker import GenerationThread

    worker = timed_worker
    worker._active_generation_id = active
    worker._generation_thread_id = None

    thread = GenerationThread(_StreamingEngine(), generation_request())
    worker.generation_thread = thread
    worker.cancel_generation(AssistantGenerationStopRequest(generation_id=41))
    assert worker.generation_thread is thread
    assert worker._pending_stop_request is None
    assert worker.observed.generation_stop_finished == [
        (AssistantGenerationStopAcknowledgement(generation_id=41, stopped=False),)
    ]
    assert worker._active_generation_id == active
    assert worker.timeout_timer.isActive()


class TestOnTimeout:
    def test_emits_correlated_error_only_after_generation_thread_exits(
        self, worker, running_thread
    ):
        worker._active_generation_id = 41

        worker._on_timeout()

        assert running_thread.interrupts == 1
        assert not worker.observed.error
        assert not worker.observed.generation_error
        assert not worker.observed.generation_finished

        running_thread.running = False
        worker._release_generation_thread(running_thread)

        assert not worker.observed.error
        assert worker.observed.generation_error == [
            (41, "Error: Generation timed out (Local LLM is too slow).")
        ]
        assert not worker.observed.generation_finished

    def test_already_stopped_noop(self, worker):
        from XBrainLab.llm.agent.worker import GenerationThread

        worker.generation_thread = GenerationThread(
            _StreamingEngine(), generation_request()
        )
        worker._active_generation_id = 41
        worker._on_timeout()
        worker._on_generation_finished(41)
        assert worker.observed.generation_finished == [(41, [])]
        assert not worker.observed.generation_error


@pytest.mark.parametrize("generation,success", [(51, True), (61, False)])
def test_current_terminal_stops_timer_and_clears_generation(
    timed_worker, generation, success
):
    worker = timed_worker
    worker._active_generation_id = generation
    if success:
        worker._on_generation_finished(generation)
    else:
        worker._on_generation_error(generation, "oops")
    assert not worker.timeout_timer.isActive()
    assert worker.observed.generation_finished == (
        [(generation, [])] if success else []
    )
    assert worker.observed.generation_error == (
        [] if success else [(generation, "oops")]
    )
    assert not worker.observed.error
    assert worker._active_generation_id is None


@pytest.mark.parametrize("outcome", ["success", "error"])
@pytest.mark.parametrize("timed_out", [True, False], ids=["timeout", "stale_id"])
def test_late_generation_terminal_preserves_active_request(
    timed_worker, running_thread, outcome, timed_out
):
    worker = timed_worker
    worker._active_generation_id = 62
    if timed_out:
        worker._on_timeout()
    terminal_id = 62 if timed_out else 61

    if outcome == "success":
        worker._on_generation_finished(terminal_id)
    else:
        worker._on_generation_error(terminal_id, "oops")

    assert worker._active_generation_id == 62
    assert worker.timeout_timer.isActive() is not timed_out
    assert not worker.observed.generation_finished
    assert not worker.observed.generation_error
    assert not worker.observed.error


@pytest.mark.parametrize("device", ["cpu", "cuda"])
def test_only_first_cpu_progress_can_renew_generation_timeout(
    worker, monkeypatch, device
):
    from XBrainLab.llm.agent.worker import GenerationThread

    engine = _StreamingEngine()
    engine.config.device = device
    worker.engine = engine
    # Hold at dispatch and deliver each callback on the worker's actual Qt timer.
    monkeypatch.setattr(GenerationThread, "start", lambda self: None)
    with patch.object(LLMConfig, "load_from_file", return_value=None):
        worker.generate_from_messages(generation_request(generation_id=32))
    timer = worker.timeout_timer
    assert timer is not None and timer.isActive()
    original = timer.timerId()
    worker._on_generation_chunk(31, "stale")
    worker._on_generation_chunk(32, "   ")
    assert timer.timerId() == original

    worker._on_generation_chunk(32, "hello")
    renewed = timer.timerId()
    assert (renewed != original) == (device == "cpu")
    assert timer.interval() == engine.config.timeout * 1000
    worker._on_generation_chunk(32, "world")
    assert timer.timerId() == renewed
    timer.stop()
    worker._on_generation_chunk(32, "late")
    assert not timer.isActive()


class TestReinitializeAgent:
    def test_uninitialized_switch_starts_loading_without_saving_on_failure(
        self, worker, launches
    ):
        spec = runtime_launch_spec()
        launches.append(RuntimeError("load failed"))
        with patch.object(LLMConfig, "save_to_file") as save_config:
            worker.reinitialize_agent(spec)
        save_config.assert_not_called()
        assert worker._runtime_launch_spec is spec
        assert [
            event.phase for (event,) in worker.observed.runtime_snapshot_changed
        ] == [AssistantRuntimePhase.LOADING, AssistantRuntimePhase.FAILED]

    def test_model_switch_is_rejected_while_generation_is_running(
        self, worker, running_thread
    ):
        engine = _StreamingEngine()
        worker.engine = engine
        request = replace(
            runtime_launch_spec(),
            activation_id=31,
        )
        worker.reinitialize_agent(request)

        assert engine.close_calls == 0
        assert running_thread.interrupts == 0
        assert len(worker.observed.error) == 1
        assert "generation" in worker.observed.error[-1][0].lower()
        snapshot = worker.observed.runtime_snapshot_changed[-1][0]
        assert snapshot.phase is AssistantRuntimePhase.FAILED
        assert snapshot.activation_id == 31
        assert "generation" in snapshot.error.lower()

    @pytest.mark.parametrize("activation_id", [0, 32])
    def test_successful_switch_publishes_terminal_for_same_activation(
        self, worker, qtbot, activation_id, launches, frozen_settings
    ):
        initial_spec = runtime_launch_spec()
        request = replace(
            runtime_launch_spec(LOWER_MEMORY_LOCAL_MODEL_ID),
            activation_id=activation_id,
        )
        engine = _OwnedProcessEngine(initial_spec.build_config())
        replacement = _OwnedProcessEngine(request.build_config())
        worker.engine = engine
        worker._runtime_launch_spec = initial_spec
        snapshots: list[AssistantRuntimeSnapshot] = []
        worker.runtime_snapshot_changed.connect(snapshots.append)

        launches.append(replacement)
        with patch.object(LLMConfig, "save_to_file", return_value=True):
            worker.reinitialize_agent(request)
            _wait_for_load(worker, qtbot)
        assert replacement.config.model_name == LOWER_MEMORY_LOCAL_MODEL_ID
        assert engine.close_calls == 1
        assert worker.engine is replacement
        assert [snapshot.phase for snapshot in snapshots] == [
            AssistantRuntimePhase.LOADING,
            AssistantRuntimePhase.READY,
        ]
        assert snapshots[-1].model_id == LOWER_MEMORY_LOCAL_MODEL_ID
        assert snapshots[-1].selection_outcome is AssistantRuntimeSelectionOutcome.EXACT
        assert {snapshot.activation_id for snapshot in snapshots} == {activation_id}

    @pytest.mark.parametrize("activation_id", [0, 33])
    def test_failed_switch_publishes_terminal_for_same_activation(
        self, worker, activation_id
    ):
        initial_spec = runtime_launch_spec(LLMConfig.default_local_model_id())
        request = replace(
            runtime_launch_spec(),
            activation_id=activation_id,
        )
        engine = _OwnedProcessEngine(initial_spec.build_config())
        engine.load_model()
        worker.engine = engine
        worker._runtime_launch_spec = initial_spec

        with patch.object(
            engine, "close", side_effect=RuntimeError("model close failed")
        ):
            worker.reinitialize_agent(request)

        assert len(worker.observed.error) == 1
        assert engine.config.model_name == initial_spec.model_id
        terminal = worker.observed.runtime_snapshot_changed[-1][0]
        assert terminal.phase is AssistantRuntimePhase.FAILED
        assert terminal.activation_id == activation_id
        assert terminal.error == SAFE_UNEXPECTED_FAILURE_MESSAGE
        assert "model close failed" not in terminal.error
        assert worker.engine is engine

    def test_replacement_load_failure_marks_runtime_uninitialized(
        self, worker, qtbot, launches
    ):
        old_spec = runtime_launch_spec()
        target_spec = replace(
            old_spec,
            requested_model_id="test/local-replacement",
            model_id="test/local-replacement",
        )
        engine = _OwnedProcessEngine(old_spec.build_config())
        replacement = _OwnedProcessEngine(
            target_spec.build_config(), RuntimeError("replacement load failed")
        )
        worker.engine = engine
        worker._runtime_launch_spec = old_spec
        snapshots: list[AssistantRuntimeSnapshot] = []
        errors: list[str] = []
        worker.runtime_snapshot_changed.connect(snapshots.append)
        worker.error.connect(errors.append)

        launches.append(replacement)
        worker.reinitialize_agent(target_spec)
        _wait_for_load(worker, qtbot)

        assert worker.engine is None
        assert engine.close_calls == 1
        assert replacement.close_calls == 1
        snapshot = snapshots[-1]
        assert snapshot.phase is AssistantRuntimePhase.FAILED
        assert snapshot.initialized is False
        assert snapshot.model_id == target_spec.model_id
        assert snapshot.error == SAFE_UNEXPECTED_FAILURE_MESSAGE
        assert "previous model" not in snapshot.error
        assert len(errors) == 1

    @pytest.mark.parametrize(
        ("selection", "active_mode"),
        [
            ("Gemini", "local"),
            ("Local", "gemini"),
            ("gpt-4o", "local"),
            ("unknown/model", "local"),
        ],
    )
    def test_untyped_switch_preserves_loaded_model(
        self, worker, selection, active_mode
    ):
        engine = _OwnedProcessEngine(runtime_launch_spec().build_config())
        engine.load_model()
        engine.config.active_mode = active_mode
        worker.engine = engine
        errors = []
        worker.error.connect(errors.append)
        with patch.object(LLMConfig, "save_to_file") as save:
            worker.reinitialize_agent(selection)
        assert worker.engine is engine
        assert engine.close_calls == 0
        save.assert_not_called()
        assert len(errors) == 1
        assert "launch spec" in errors[0].lower()
        assert engine.config.active_mode == active_mode
        assert engine.config.inference_mode == "local"

    def test_uninitialized_runtime_rejects_non_catalog_model(self, worker):
        worker.engine = None
        worker.reinitialize_agent("Gemini")
        assert len(worker.observed.error) == 1
        assert "launch spec" in worker.observed.error[-1][0]
