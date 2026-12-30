"""Tests for the single assistant runtime presentation owner."""

from dataclasses import replace

import pytest

from tests.assistant_runtime import local_launch_spec, ready_local_runtime
from XBrainLab.llm.agent.runtime_state import (
    AssistantRuntimePhase,
    AssistantRuntimeSnapshot,
)
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.runtime_selection import (
    AssistantRuntimeLaunchSpec,
)
from XBrainLab.ui.components.assistant_runtime_coordinator import (
    AssistantRuntimeCoordinator,
)

TEST_ACTIVE_MODEL_ID = "test/runtime-active"
TEST_TARGET_MODEL_ID = "test/runtime-target"


def _launch_spec(model_id: str) -> AssistantRuntimeLaunchSpec:
    config = LLMConfig(model_name=model_id)
    return local_launch_spec(config, "Test runtime ready.")


@pytest.mark.parametrize("fallback", [False, True])
def test_loading_publishes_ready_with_resolved_device(fallback):
    published = []
    coordinator = AssistantRuntimeCoordinator(published.append)
    spec = _launch_spec(TEST_ACTIVE_MODEL_ID)
    if fallback:
        spec = replace(
            spec,
            activation_id=17,
            selection_detail="Local runtime ready on CPU.",
            device_fallback_reason="CUDA is not available",
        )
    coordinator.begin_loading(spec)
    coordinator.accept_worker_snapshot(
        ready_local_runtime(spec.model_id, activation_id=spec.activation_id)
    )
    assert [snapshot.phase for snapshot in published] == [
        AssistantRuntimePhase.LOADING,
        AssistantRuntimePhase.READY,
    ]
    assert coordinator.current is published[-1]
    if fallback:
        assert coordinator.current.execution_device == spec.execution_device
        assert coordinator.current.device_fallback_reason == "CUDA is not available"


def test_runtime_coordinator_owns_preflight_failure_copy():
    published: list[AssistantRuntimeSnapshot] = []
    coordinator = AssistantRuntimeCoordinator(published.append)

    coordinator.mark_unavailable("  missing   model cache ")

    assert coordinator.current.phase is AssistantRuntimePhase.FAILED
    assert coordinator.current.error == "missing model cache"
    assert coordinator.current.initialized is False


def test_runtime_coordinator_rejects_untyped_payload_without_losing_truth():
    published: list[AssistantRuntimeSnapshot] = []
    coordinator = AssistantRuntimeCoordinator(published.append)
    trusted = ready_local_runtime("trusted-model")
    assert coordinator.accept_worker_snapshot(trusted) is True

    accepted = coordinator.accept_worker_snapshot(object())

    assert accepted is False
    assert coordinator.current is trusted
    assert published == [trusted]


@pytest.mark.parametrize(
    "fields",
    [
        {"phase": "ready", "initialized": True},
        {"phase": AssistantRuntimePhase.READY, "initialized": False},
        {"phase": AssistantRuntimePhase.IDLE, "initialized": True},
        {"activation_id": False},
        {"activation_id": -1},
        {"activation_id": "7"},
    ],
)
def test_runtime_coordinator_rejects_inconsistent_typed_snapshot(fields):
    published: list[AssistantRuntimeSnapshot] = []
    coordinator = AssistantRuntimeCoordinator(published.append)
    invalid_ready = AssistantRuntimeSnapshot(
        **{
            "phase": AssistantRuntimePhase.READY,
            "initialized": True,
            "backend_mode": "local",
            "model_id": "model",
            **fields,
        }
    )

    accepted = coordinator.accept_worker_snapshot(invalid_ready)

    assert accepted is False
    assert coordinator.current.phase is AssistantRuntimePhase.IDLE
    assert published == []


@pytest.mark.parametrize(
    "stale", ["different-model", "previous-activation", "untagged"]
)
def test_only_current_activation_can_publish_ready(stale):
    published = []
    coordinator = AssistantRuntimeCoordinator(published.append)
    target = _launch_spec(TEST_TARGET_MODEL_ID)
    if stale == "different-model":
        earlier = ready_local_runtime(TEST_ACTIVE_MODEL_ID)
    else:
        target = replace(target, activation_id=42)
        if stale == "previous-activation":
            coordinator.begin_loading(replace(target, activation_id=41))
        earlier = ready_local_runtime(
            target.model_id, activation_id=41 if stale == "previous-activation" else 0
        )
    coordinator.begin_loading(target)
    count = len(published)
    assert not coordinator.accept_worker_snapshot(earlier)
    assert len(published) == count
    assert coordinator.current.phase is AssistantRuntimePhase.LOADING
    assert coordinator.current.model_id == target.model_id
    assert coordinator.current.activation_id == target.activation_id
    if target.activation_id:
        assert coordinator.expected_activation_id == target.activation_id
    assert coordinator.accept_worker_snapshot(
        ready_local_runtime(target.model_id, activation_id=target.activation_id)
    )
    assert coordinator.current.phase is AssistantRuntimePhase.READY
    assert coordinator.current.model_id == target.model_id
    assert coordinator.current.requested_model_id == target.model_id
    assert coordinator.current.selection_outcome is target.outcome
    assert coordinator.expected_activation_id is None


def test_failed_switch_retires_runtime_when_worker_reports_it_unloaded() -> None:
    published: list[AssistantRuntimeSnapshot] = []
    coordinator = AssistantRuntimeCoordinator(published.append)
    active = _launch_spec(TEST_ACTIVE_MODEL_ID)
    target = _launch_spec(TEST_TARGET_MODEL_ID)
    coordinator.accept_worker_snapshot(ready_local_runtime(active.model_id))
    coordinator.begin_loading(replace(target, activation_id=73))
    accepted = coordinator.accept_worker_snapshot(
        AssistantRuntimeSnapshot(
            phase=AssistantRuntimePhase.FAILED,
            initialized=False,
            backend_mode=target.backend_mode,
            model_id=target.model_id,
            error="model switch failed",
            activation_id=73,
        )
    )

    assert accepted is True
    assert coordinator.current.phase is AssistantRuntimePhase.FAILED
    assert coordinator.current.initialized is False
    assert coordinator.current.backend_mode == target.backend_mode
    assert coordinator.current.model_id == target.model_id
    assert coordinator.current.requested_model_id == target.requested_model_id
    assert coordinator.current.selection_outcome is target.outcome
    assert coordinator.current.selection_detail == target.selection_detail
    assert coordinator.current.activation_id == 73
    assert coordinator.current.error == "model switch failed"
    assert coordinator.expected_activation_id is None
    assert coordinator.restore_active_runtime() is False
    assert coordinator.owns_local_runtime is False


def test_runtime_coordinator_timeout_cannot_fail_a_newer_activation() -> None:
    published: list[AssistantRuntimeSnapshot] = []
    coordinator = AssistantRuntimeCoordinator(published.append)
    first = _launch_spec(TEST_ACTIVE_MODEL_ID)
    second = _launch_spec(TEST_TARGET_MODEL_ID)

    coordinator.begin_loading(replace(first, activation_id=7))
    coordinator.begin_loading(replace(second, activation_id=8))

    assert coordinator.fail_activation(7, "activation timed out") is False
    assert coordinator.current.phase is AssistantRuntimePhase.LOADING
    assert coordinator.current.model_id == second.model_id

    assert coordinator.fail_activation(8, "activation timed out") is True
    assert coordinator.current.phase is AssistantRuntimePhase.FAILED
    assert coordinator.current.error == "activation timed out"
    assert coordinator.expected_activation_id is None
