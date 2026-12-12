"""Strict generation-correlation guards for the desktop assistant runtime."""

from __future__ import annotations

from pathlib import Path

from XBrainLab.llm.agent.turn import (
    AssistantTurnCorrelation,
    AssistantTurnDeliveryAcknowledgement,
    AssistantTurnDeliveryPhase,
)


def test_host_turn_delivery_error_redacts_private_exception_context() -> None:
    private_path = "/srv/clinical/subject-17/events.tsv"

    failed = AssistantTurnDeliveryAcknowledgement(
        correlation=AssistantTurnCorrelation(generation=7, turn_id=13),
        phase=AssistantTurnDeliveryPhase.ERROR,
        message=f"Controller failed for {private_path}; subject_id=Alice-Smith.",
    )

    assert private_path not in failed.message
    assert "subject-17" not in failed.message
    assert "Alice-Smith" not in failed.message
    assert "events.tsv" in failed.message
    assert "[REDACTED_PATH]" in failed.message
    assert "[SUBJECT_REF:" in failed.message


def test_product_walkthrough_scripts_avoid_legacy_generation_channels() -> None:
    forbidden = (
        "agent_controller.worker",
        "controller.worker",
        "_active_generation_id",
        "generation_started = pyqtSignal",
        "generation_started.emit(",
        "generation_started.connect(",
    )
    violations: list[str] = []
    for path in Path("scripts").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        violations.extend(f"{path}: {token}" for token in forbidden if token in source)

    assert violations == []
