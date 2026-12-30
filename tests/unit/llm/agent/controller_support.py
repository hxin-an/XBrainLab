"""Deterministic retrieval and shutdown observation for real Qt controllers."""

from threading import Event, Lock
from typing import Any

from tests.qt_lifecycle import EmptyRagLifecycle
from XBrainLab.llm.agent.rag_process_lifecycle import RAGResultCallback
from XBrainLab.llm.agent.tool_attempt_coordinator import (
    ToolAttemptAction,
    ToolAttemptDecision,
)
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.runtime_selection import (
    AssistantRuntimeLaunchResolver,
    AssistantRuntimeLaunchSpec,
)


def runtime_launch_spec(
    model_id: str | None = None,
    *,
    fallback_reason: str | None = None,
) -> AssistantRuntimeLaunchSpec:
    requested_model = model_id or LLMConfig.default_local_model_id()

    class TestConfig(LLMConfig):
        def has_local_model_cache(self, model_name: str | None = None) -> bool:
            return model_name == requested_model

        def missing_local_runtime_packages(self) -> list[str]:
            return []

        def local_backend_cpu_fallback_reason(self) -> str | None:
            return fallback_reason

    config = TestConfig(
        model_name=requested_model,
        device="cuda" if fallback_reason else "cpu",
        load_in_4bit=bool(fallback_reason),
    )
    resolution = AssistantRuntimeLaunchResolver().resolve(config)
    assert resolution.launch_spec is not None
    return resolution.launch_spec


def confirmation_decision(name: str, params: dict[str, Any]) -> ToolAttemptDecision:
    return ToolAttemptDecision(
        action=ToolAttemptAction.CONFIRMATION_REQUIRED, command_name=name, params=params
    )


def observe_shutdown(controller):
    terminals = []
    controller.shutdown_finished.connect(
        lambda ok, message: terminals.append((ok, message))
    )
    return terminals


class _Retriever:
    """The controller may close the lifecycle but must never close its retriever."""

    def __init__(self):
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


class DeferredRagLifecycle(EmptyRagLifecycle):
    """External RAG seam that leaves completion timing under the test's control."""

    def __init__(self, close_outcomes: list[bool | BaseException]) -> None:
        super().__init__()
        self.retriever = _Retriever()
        self._close_outcomes = close_outcomes
        self.close_calls = 0
        self.cancelled_turn_ids: list[int] = []
        self._callbacks: list[tuple[int, str, RAGResultCallback]] = []

    @property
    def pending_result_count(self) -> int:
        return len(self._callbacks)

    def retrieve(
        self,
        turn_id: int,
        query_text: str,
        callback: RAGResultCallback,
        *,
        allowed_tool_names: frozenset[str] | None = None,
    ) -> bool:
        del allowed_tool_names
        self._callbacks.append((turn_id, query_text, callback))
        return True

    def cancel_retrieval(self, turn_id: int) -> bool:
        self.cancelled_turn_ids.append(turn_id)
        return True

    def close(self) -> bool:
        self.close_calls += 1
        outcome = self._close_outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def complete(self, *, features="", error="") -> None:
        turn_id, query, callback = self._callbacks[-1]
        callback(turn_id, query, features, error)

    def permit_final_cleanup(self) -> None:
        self._close_outcomes[:] = [True]


def blocking_generation(timeout, *, release_timeout=2, allow_cancel=True):
    started = Event()
    cancellation = Event()
    release = Event()

    class BlockingEngine:
        def __init__(self) -> None:
            self.config = LLMConfig()
            self.config.timeout = timeout
            self.active_backend = self
            self.restart_required = False
            self.close_calls = 0
            self.calls = 0
            self.active = 0
            self.max_active = 0
            self.lock = Lock()

        def generate_stream(self, _messages, *, profile, is_cancelled=None):
            del profile
            with self.lock:
                self.calls += 1
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            started.set()
            release.wait(timeout=release_timeout)
            try:
                yield "done"
            finally:
                with self.lock:
                    self.active -= 1

        def cancel_generation(self, *, wait_timeout: float) -> bool:
            del wait_timeout
            cancellation.set()
            return allow_cancel and release.is_set()

        def close(self, *, wait_timeout=0.0):
            self.close_calls += 1
            if not allow_cancel:
                self.active_backend = None
                return True
            return release.is_set()

    return started, cancellation, release, BlockingEngine()
