"""Deterministic retrieval and shutdown observation for real Qt controllers."""

from collections.abc import Callable
from typing import Any

from XBrainLab.llm.agent.tool_attempt_coordinator import (
    ToolAttemptAction,
    ToolAttemptDecision,
)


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


class DeferredRagLifecycle:
    """External RAG seam that leaves completion timing under the test's control."""

    retriever = object()

    def __init__(self, close_outcomes: list[bool | BaseException]) -> None:
        self._close_outcomes = close_outcomes
        self.close_calls = 0
        self.cancelled_turn_ids: list[int] = []
        self._callbacks: list[
            tuple[int, str, Callable[[int, str, str, str], None]]
        ] = []

    @property
    def pending_result_count(self) -> int:
        return len(self._callbacks)

    def retrieve(
        self,
        turn_id: int,
        query: str,
        callback: Callable[[int, str, str, str], None],
        *,
        allowed_tool_names: frozenset[str] | None = None,
    ) -> bool:
        del allowed_tool_names
        self._callbacks.append((turn_id, query, callback))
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
