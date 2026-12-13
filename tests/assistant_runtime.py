"""Worker publications shared by controller, UI and runtime integration tests."""

from XBrainLab.llm.agent.runtime_state import (
    AssistantRuntimePhase,
    AssistantRuntimeSnapshot,
)


def ready_local_runtime(
    model_id: str, *, activation_id: int = 0
) -> AssistantRuntimeSnapshot:
    return AssistantRuntimeSnapshot(
        phase=AssistantRuntimePhase.READY,
        initialized=True,
        backend_mode="local",
        model_id=model_id,
        activation_id=activation_id,
    )
