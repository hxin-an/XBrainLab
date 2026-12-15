"""Local launches and worker publications shared by controller, UI and runtime integration tests."""

from XBrainLab.llm.agent.runtime_state import (
    AssistantRuntimePhase,
    AssistantRuntimeSnapshot,
)
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.runtime_selection import (
    AssistantRuntimeBackend,
    AssistantRuntimeLaunchSpec,
    AssistantRuntimeSelectionOutcome,
    AssistantRuntimeSettingsSnapshot,
)


def local_launch_spec(config: LLMConfig, detail: str) -> AssistantRuntimeLaunchSpec:
    return AssistantRuntimeLaunchSpec(
        backend=AssistantRuntimeBackend.LOCAL,
        requested_backend_id="local",
        requested_model_id=config.model_name,
        model_id=config.model_name,
        outcome=AssistantRuntimeSelectionOutcome.EXACT,
        selection_detail=detail,
        settings=AssistantRuntimeSettingsSnapshot.from_config(config),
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
