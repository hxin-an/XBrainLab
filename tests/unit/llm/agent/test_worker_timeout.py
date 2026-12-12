"""Tests for AgentWorker timeout mechanism."""

from threading import Event, Lock
from typing import Any, cast
from unittest.mock import MagicMock, patch

from tests.qt_lifecycle import close_controller_and_wait
from XBrainLab.backend.study import Study
from XBrainLab.llm.agent.controller import LLMController
from XBrainLab.llm.agent.response_presentation import AssistantResponsePresentation
from XBrainLab.llm.agent.turn import (
    AssistantGenerationEvent,
    AssistantGenerationEventPhase,
    AssistantGenerationRequest,
    AssistantGenerationStopAcknowledgement,
    AssistantGenerationStopRequest,
    AssistantTurnCorrelation,
    AssistantTurnDeliveryPhase,
    AssistantTurnRequest,
)
from XBrainLab.llm.agent.worker import ACTIVE_GENERATION_THREADS, AgentWorker
from XBrainLab.llm.core.config import LLMConfig


def _request(
    text: str = "hi",
    *,
    generation_id: int = 1,
) -> AssistantGenerationRequest:
    request = AssistantGenerationRequest.from_messages(
        [{"role": "user", "content": text}],
    )
    return request.correlated(generation_id)


class TestAgentWorkerTimeout:
    """Test suite for Agent timeout protection."""

    def test_timeout_retry_never_overlaps_live_generation(self, qtbot):
        started = Event()
        cancellation = Event()
        release = Event()

        class BlockingEngine:
            def __init__(self) -> None:
                self.config = LLMConfig()
                self.config.timeout = 30
                self.active_backend = self
                self.restart_required = False
                self.calls = 0
                self.active = 0
                self.max_active = 0
                self.lock = Lock()

            def generate_stream(self, _messages, *, profile):
                del profile
                with self.lock:
                    self.calls += 1
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                started.set()
                release.wait(timeout=2)
                try:
                    yield "done"
                finally:
                    with self.lock:
                        self.active -= 1

            def cancel_generation(self, *, wait_timeout: float) -> bool:
                del wait_timeout
                cancellation.set()
                return release.is_set()

        worker = AgentWorker()
        engine = BlockingEngine()
        worker.engine = cast(Any, engine)
        lifecycle_errors: list[str] = []
        generation_errors: list[tuple[int, str]] = []
        finished = []
        worker.generation_finished.connect(
            lambda generation_id, result: finished.append((generation_id, result))
        )
        worker.error.connect(lifecycle_errors.append)
        worker.generation_error.connect(
            lambda generation_id, message: generation_errors.append(
                (generation_id, message)
            )
        )
        with patch(
            "XBrainLab.llm.agent.worker.LLMConfig.load_from_file",
            return_value=engine.config,
        ):
            worker.generate_from_messages(_request("run", generation_id=201))
            qtbot.waitUntil(started.is_set, timeout=1000)
            active_thread = worker.generation_thread

            assert active_thread is not None
            assert active_thread in ACTIVE_GENERATION_THREADS
            timer = worker.timeout_timer
            assert timer is not None and timer.isActive()
            assert timer.interval() == 30_000 and timer.isSingleShot()

            timer.timeout.emit()
            assert cancellation.is_set()
            assert not timer.isActive()
            assert generation_errors == []
            assert finished == []
            worker.generate_from_messages(_request("run", generation_id=202))

            assert worker.generation_thread is active_thread
            assert engine.calls == 1
            assert engine.max_active == 1
            assert lifecycle_errors == []
            assert len(generation_errors) == 1
            assert generation_errors[0][0] == 202
            assert "still stopping" in generation_errors[0][1].lower()
            release.set()
            qtbot.waitUntil(lambda: worker.generation_thread is None, timeout=2000)
            assert active_thread not in ACTIVE_GENERATION_THREADS
            assert finished == []
            assert generation_errors[1:] == [
                (201, "Error: Generation timed out (Local LLM is too slow).")
            ]

            release.clear()
            worker.generate_from_messages(_request("run", generation_id=203))
            qtbot.waitUntil(lambda: engine.calls == 2, timeout=1000)
            retry = worker.generation_thread
            assert retry is not None and retry is not active_thread
            # Qt can still deliver finished after synchronous cleanup.
            worker._release_generation_thread(active_thread)
            assert worker.generation_thread is retry
            assert timer.isActive() and finished == []
            release.set()
            qtbot.waitUntil(lambda: worker.generation_thread is None, timeout=2000)
            assert engine.max_active == 1

            assert finished == [(203, [])]
            assert not timer.isActive()
            assert len(generation_errors) == 2
            assert lifecycle_errors == []

    def test_cancel_ack_reaches_controller_only_after_thread_exit(self, qtbot):
        started = Event()
        cancellation = Event()
        release = Event()

        class BlockingEngine:
            def __init__(self) -> None:
                self.config = LLMConfig()
                self.config.timeout = 60
                self.active_backend = self
                self.restart_required = False

            def generate_stream(self, _messages, *, profile):
                del profile
                started.set()
                release.wait(timeout=2)
                yield "done"

            def cancel_generation(self, *, wait_timeout: float) -> bool:
                del wait_timeout
                cancellation.set()
                return release.is_set()

            def close(self, *, wait_timeout: float) -> bool:
                return release.is_set()

        worker = AgentWorker()
        engine = BlockingEngine()
        worker.engine = cast(Any, engine)
        controller = LLMController(
            Study(), worker_factory=lambda: worker, rag_enabled=False
        )
        statuses: list[str] = []
        completions: list[bool] = []
        presentations: list[AssistantResponsePresentation] = []
        generation_events: list[AssistantGenerationEvent] = []
        controller.status_update.connect(statuses.append)
        controller.processing_finished.connect(lambda: completions.append(True))
        controller.response_presentation_ready.connect(presentations.append)
        controller.generation_event.connect(generation_events.append)
        stop_acks: list[AssistantGenerationStopAcknowledgement] = []
        worker.generation_stop_finished.connect(stop_acks.append)
        try:
            with (
                patch(
                    "XBrainLab.llm.agent.worker.LLMConfig.load_from_file",
                    return_value=engine.config,
                ),
                patch(
                    "XBrainLab.llm.agent.worker.GENERATION_THREAD_SHUTDOWN_WAIT_MS", 20
                ),
            ):
                delivery = controller.handle_user_turn(
                    AssistantTurnRequest(
                        correlation=AssistantTurnCorrelation(generation=3, turn_id=77),
                        text="Explain alpha rhythms.",
                    )
                )
                assert delivery.phase is AssistantTurnDeliveryPhase.ACCEPTED
                qtbot.waitUntil(
                    lambda: started.is_set() and bool(generation_events), timeout=1500
                )
                assert (
                    generation_events[0].phase is AssistantGenerationEventPhase.STARTED
                )
                controller.stop_generation()
                qtbot.waitUntil(lambda: bool(stop_acks), timeout=1500)
                assert cancellation.is_set()
                assert not stop_acks[0].stopped
                assert controller.is_processing
                assert statuses[-1] == "Stopping..."
                assert completions == []
                release.set()
                qtbot.waitUntil(lambda: not controller.is_processing, timeout=2000)
                assert [ack.stopped for ack in stop_acks] == [False, True]
        finally:
            release.set()
            close_controller_and_wait(controller, qtbot)

        assert statuses[-1] == "Stopped"
        assert completions == [True]
        assert len(presentations) == 1
        assert presentations[0].text == (
            "Request cancelled. You can revise it or ask something else."
        )
        assert [event.phase for event in generation_events] == [
            AssistantGenerationEventPhase.STARTED,
            AssistantGenerationEventPhase.CANCELLED,
        ]
        assert {event.generation_id for event in generation_events} == {1}

    def test_stop_ack_reports_backend_generation_still_running(self):
        worker = AgentWorker()
        worker.engine = MagicMock()
        worker.engine.cancel_generation.return_value = False
        generation_thread = MagicMock()
        generation_thread.isRunning.return_value = True
        generation_thread.wait.return_value = True
        worker.generation_thread = generation_thread
        worker._active_generation_id = 301
        worker._generation_thread_id = 301
        acknowledgements: list[Any] = []
        worker.generation_stop_finished.connect(acknowledgements.append)

        worker.cancel_generation(
            AssistantGenerationStopRequest(generation_id=301),
        )

        assert len(acknowledgements) == 1
        acknowledgement = acknowledgements[0]
        assert acknowledgement.generation_id == 301
        assert acknowledgement.stopped is False
