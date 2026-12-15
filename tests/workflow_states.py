"""Committed state inputs shared by workflow policy and Assistant presentation tests."""

from dataclasses import replace

from XBrainLab.backend.application.state import (
    ActiveDatasetSnapshot,
    ActiveTrainingSnapshot,
    ApplicationStateSnapshot,
    EpochStateSnapshot,
    InterpretationStateSnapshot,
)


def pending_import(*actions: dict[str, str]):
    """A reviewed candidate still waiting on a human import decision."""
    return replace(
        ApplicationStateSnapshot.empty(),
        interpretation=InterpretationStateSnapshot(
            source_path="/datasets/demo",
            has_scan_result=True,
            has_candidate=True,
            has_validation_decision=True,
            validation_decision="needs_confirmation",
            pending_confirmation=True,
            action_items=list(actions),
        ),
    )


def epoch_ready_state(
    *, epoch_count: int, n_channels=None, n_times=None, blocker: str | None = None
):
    """Epochs following import, optionally awaiting a supervised label mapping."""
    return replace(
        ApplicationStateSnapshot.empty(),
        pipeline_stage="epoch_ready",
        epoch=EpochStateSnapshot(
            available=True,
            exists=True,
            epoch_count=epoch_count,
            n_channels=n_channels,
            n_times=n_times,
            event_names=[] if blocker else ["left", "right"],
            event_ids=None if blocker else {"left": 0, "right": 1},
        ),
        active_dataset=ActiveDatasetSnapshot(
            has_raw_data=True, has_preprocessed_data=True, has_epoch_data=True
        ),
        interpretation=InterpretationStateSnapshot(
            has_applied_interpretation=True,
            epoch_handoff={"supervised_ready": False, "supervised_blockers": [blocker]}
            if blocker
            else {},
        ),
    )


def running_training() -> ApplicationStateSnapshot:
    return replace(
        ApplicationStateSnapshot.empty(),
        pipeline_stage="training",
        active_dataset=ActiveDatasetSnapshot(
            has_raw_data=True,
            has_preprocessed_data=True,
            has_epoch_data=True,
            has_datasets=True,
        ),
        active_training=ActiveTrainingSnapshot(
            has_model=True,
            has_training_option=True,
            has_trainer=True,
            is_running=True,
        ),
    )
