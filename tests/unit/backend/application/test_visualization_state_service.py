"""Focused contract tests for the manager-owned Visualization product port."""

from __future__ import annotations

from contextlib import AbstractContextManager
from types import SimpleNamespace

from XBrainLab.backend.application import ApplicationService, VisualizeCommand
from XBrainLab.backend.application.saliency_state import (
    VisualizationStateService,
)
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.manager import TrainingManager


def test_visualization_state_service_delegates_only_to_training_manager() -> None:
    manager = TrainingManager()
    service = VisualizationStateService(manager)
    params = {"Gradient": {}}

    schedule = service.set_saliency_params(params)

    assert schedule is None
    assert service.get_saliency_params() == manager.saliency_params == params


def test_visualization_state_service_preserves_schedule_notification_policy(
    monkeypatch,
) -> None:
    manager = TrainingManager()
    service = VisualizationStateService(manager)
    notifications: list[str] = []
    service.subscribe("saliency_changed", lambda: notifications.append("changed"))

    outcomes = iter([SimpleNamespace(scheduled=False), SimpleNamespace(scheduled=True)])
    monkeypatch.setattr(manager, "set_saliency_params", lambda _params: next(outcomes))
    rejected = service.set_saliency_params({"Gradient": {}})
    scheduled = service.set_saliency_params({"SmoothGrad": {}})

    assert rejected is not None and rejected.scheduled is False
    assert scheduled is not None and scheduled.scheduled is True
    assert notifications == ["changed"]


def test_visualization_state_service_preserves_batched_delivery_readback() -> None:
    manager = TrainingManager()
    service = VisualizationStateService(manager)
    attempts = 0

    def reject_delivery() -> bool:
        nonlocal attempts
        attempts += 1
        return False

    service.subscribe("saliency_changed", reject_delivery)
    batch: AbstractContextManager[None] = service.batch_notifications()
    with batch:
        generation = service.notification_batch_generation
        assert generation is not None
        assert service.is_notification_batch_active(generation) is True
        service.set_saliency_params({"Gradient": {}})

    assert attempts == 1
    assert service.is_notification_batch_active(generation) is False
    assert service.consume_batched_delivery("saliency_changed", generation) is False
    assert service.consume_batched_delivery("saliency_changed", generation) is None


def test_application_visualization_uses_study_owned_service() -> None:
    study = Study()

    service = ApplicationService(study)
    result = service.execute(VisualizeCommand())

    assert result.failed is True
    assert service.visualization is study.visualization_state_service
