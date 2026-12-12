"""Tests for product-safe assistant presentation copy."""

from dataclasses import replace

import pytest

from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.state import (
    ActiveDatasetSnapshot,
    ActiveTrainingSnapshot,
    ApplicationStateSnapshot,
    EpochStateSnapshot,
    InterpretationStateSnapshot,
    PreprocessedStateSnapshot,
    TrainingStateSnapshot,
)
from XBrainLab.backend.application.view_publication import (
    PUBLIC_VIEW_UNAVAILABLE_MESSAGE,
    ApplicationViewPublication,
)
from XBrainLab.backend.training.state import TrainingOutcomeState
from XBrainLab.llm.agent.response_presentation import AssistantResponseKind
from XBrainLab.ui.chat.controller import ChatMessagePresentationKind
from XBrainLab.ui.components.agent_presentation_service import (
    AgentPresentationService,
)
from XBrainLab.ui.components.assistant_status_projection import (
    AssistantStatusProjection,
    build_assistant_status_projection,
)
from XBrainLab.ui.product_language import command_label, decision_field_labels


def test_raw_status_diagnostic_normalizes_without_classifying_activity() -> None:
    diagnostic = AgentPresentationService.raw_status_diagnostic(
        "  Executing: create_epoch...\nfailed while waiting  "
    )

    assert diagnostic == "Executing: create_epoch... failed while waiting"
    assert diagnostic not in {
        "Running: Create EEG epochs",
        "Waiting for decision",
        "Needs attention",
    }


def test_runtime_unavailable_copy_points_to_settings():
    visible = AgentPresentationService.runtime_unavailable_message(
        "Local model cache is missing"
    )

    assert "Assistant unavailable" in visible
    assert "settings" in visible


@pytest.mark.parametrize(
    ("raw", "safe_reason"),
    [
        (
            "Model cache not found for microsoft/Phi-4-mini-instruct",
            "model cache",
        ),
        (
            "RuntimeError: CUDA driver initialization failed at /usr/lib/cuda.so",
            "CUDA",
        ),
    ],
)
def test_runtime_failure_copy_preserves_safe_reason_without_runtime_internals(
    raw,
    safe_reason,
):
    visible = AgentPresentationService.runtime_unavailable_message(raw)
    status = AgentPresentationService.runtime_status_message(raw)

    for rendered in (visible, status):
        assert safe_reason in rendered
        assert "RuntimeError" not in rendered
        assert "/usr/lib" not in rendered
        assert "microsoft/Phi-4-mini-instruct" not in rendered


def test_arbitrary_exception_text_is_never_reflected_to_user():
    raw = (
        "ValueError: secret-token-123 while opening /private/runtime/cache/config.json"
    )

    unavailable = AgentPresentationService.runtime_unavailable_message(raw)
    status = AgentPresentationService.runtime_status_message(raw)

    for rendered in (unavailable, status):
        assert "ValueError" not in rendered
        assert "secret-token-123" not in rendered
        assert "/private/runtime" not in rendered


@pytest.mark.parametrize(
    ("response_kind", "transcript_kind"),
    (
        (AssistantResponseKind.MESSAGE, ChatMessagePresentationKind.ASSISTANT),
        (AssistantResponseKind.TOOL_RESULT, ChatMessagePresentationKind.TOOL_RESULT),
        (
            AssistantResponseKind.CLARIFICATION,
            ChatMessagePresentationKind.CLARIFICATION,
        ),
        (AssistantResponseKind.BLOCKED, ChatMessagePresentationKind.ATTENTION),
        (AssistantResponseKind.ERROR, ChatMessagePresentationKind.ERROR),
        (AssistantResponseKind.CANCELLED, ChatMessagePresentationKind.CANCELLED),
    ),
)
def test_chat_presentation_kind_preserves_typed_response_meaning(
    response_kind,
    transcript_kind,
) -> None:
    assert (
        AgentPresentationService.chat_presentation_kind(response_kind)
        is transcript_kind
    )


@pytest.mark.parametrize(
    ("outcome", "expected"),
    (
        (
            TrainingOutcomeState.COMPLETED,
            (
                "Training completed. Results are ready in Evaluation.",
                AssistantResponseKind.TOOL_RESULT,
            ),
        ),
        (
            TrainingOutcomeState.FAILED,
            (
                "Training failed. Review the Training panel, adjust the "
                "configuration, and try again.",
                AssistantResponseKind.ERROR,
            ),
        ),
        (
            TrainingOutcomeState.CANCELLED,
            (
                "Training was cancelled.",
                AssistantResponseKind.CANCELLED,
            ),
        ),
    ),
)
def test_training_terminal_presentation_preserves_typed_copy(outcome, expected) -> None:
    assert AgentPresentationService.training_terminal_presentation(outcome) == expected


def _publication(
    state: ApplicationStateSnapshot,
    *,
    generation: int = 7,
) -> ApplicationViewPublication:
    return ApplicationViewPublication(
        generation=generation,
        state=state,
        capabilities=build_capability_policy(state),
    )


@pytest.mark.parametrize(
    ("state", "command_name", "surface", "decision_fields"),
    [
        (
            replace(
                ApplicationStateSnapshot.empty(),
                interpretation=InterpretationStateSnapshot(
                    source_path="/datasets/demo",
                    has_scan_result=True,
                    has_candidate=True,
                    has_validation_decision=True,
                    validation_decision="needs_confirmation",
                    pending_confirmation=True,
                    action_items=[
                        {
                            "target_step": "Review Metadata",
                            "severity": "needs_confirmation",
                        },
                        {
                            "target_step": "Match Labels",
                            "severity": "needs_confirmation",
                        },
                    ],
                ),
            ),
            "apply_interpretation",
            "Data Import",
            ("metadata_review", "label_matching"),
        ),
        (
            replace(
                ApplicationStateSnapshot.empty(),
                pipeline_stage="preprocessed",
                preprocessed=PreprocessedStateSnapshot(available=True, count=1),
                active_dataset=ActiveDatasetSnapshot(
                    has_raw_data=True,
                    has_preprocessed_data=True,
                ),
            ),
            "create_epoch",
            "EEG epoch settings",
            ("target_event", "epoch_window"),
        ),
        (
            replace(
                ApplicationStateSnapshot.empty(),
                pipeline_stage="epoch_ready",
                epoch=EpochStateSnapshot(
                    available=True,
                    exists=True,
                    epoch_count=12,
                    event_names=["left", "right"],
                    event_ids={"left": 0, "right": 1},
                ),
                active_dataset=ActiveDatasetSnapshot(
                    has_raw_data=True,
                    has_preprocessed_data=True,
                    has_epoch_data=True,
                ),
                interpretation=InterpretationStateSnapshot(
                    has_applied_interpretation=True,
                ),
            ),
            "configure_dataset_split",
            "Dataset split",
            ("split_strategy", "training_mode"),
        ),
        (
            replace(
                ApplicationStateSnapshot.empty(),
                pipeline_stage="dataset_ready",
                active_dataset=ActiveDatasetSnapshot(
                    has_raw_data=True,
                    has_datasets=True,
                ),
                training=TrainingStateSnapshot(),
            ),
            "configure_training",
            "Training settings",
            ("model", "training_options"),
        ),
    ],
)
def test_status_projection_preserves_atomic_backend_workflow_truth(
    state,
    command_name,
    surface,
    decision_fields,
) -> None:
    publication = _publication(state)

    projection = build_assistant_status_projection(publication)

    assert isinstance(projection, AssistantStatusProjection)
    assert projection.publication_generation == publication.generation
    assert projection.publication_revision == publication.revision
    assert f"Suggested next action: {command_label(command_name)}" in projection.tooltip
    assert f"Continue in: {surface}" in projection.tooltip
    if decision_fields:
        assert (
            "Required choices: " + ", ".join(decision_field_labels(decision_fields))
            in projection.tooltip
        )
    else:
        assert "Required choices:" not in projection.tooltip


def test_status_projection_leaves_raw_preparation_choice_open() -> None:
    state = replace(
        ApplicationStateSnapshot.empty(),
        pipeline_stage="data_loaded",
        active_dataset=ActiveDatasetSnapshot(has_raw_data=True),
    )
    publication = _publication(state)

    projection = build_assistant_status_projection(publication)

    assert "Suggested next action: none" in projection.tooltip
    assert "Required choices:" not in projection.tooltip


def test_status_projection_uses_recommended_command_blocker_not_train_blocker() -> None:
    state = replace(
        ApplicationStateSnapshot.empty(),
        pipeline_stage="epoch_ready",
        epoch=EpochStateSnapshot(available=True, exists=True, epoch_count=12),
        active_dataset=ActiveDatasetSnapshot(
            has_raw_data=True,
            has_preprocessed_data=True,
            has_epoch_data=True,
        ),
        interpretation=InterpretationStateSnapshot(
            has_applied_interpretation=True,
            epoch_handoff={
                "supervised_ready": False,
                "supervised_blockers": [
                    "Resolve label mapping before training.",
                ],
            },
        ),
    )

    projection = build_assistant_status_projection(_publication(state))

    assert (
        "Blocked next action: " + command_label("configure_dataset_split")
        in projection.tooltip
    )
    assert projection.blocked_reason == "Resolve label mapping before training."
    assert "Select a model before training." not in projection.tooltip


def test_status_projection_does_not_suggest_a_next_step_during_training() -> None:
    state = replace(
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

    projection = build_assistant_status_projection(_publication(state))

    assert "Suggested next action: none" in projection.tooltip
    assert projection.blocked_reason is None
    assert "Action required" not in projection.footer_hint


@pytest.mark.parametrize(
    ("verified", "stale"),
    [(False, False), (True, True), (False, True)],
)
def test_status_projection_fails_closed_for_unusable_publication(
    verified,
    stale,
) -> None:
    state = ApplicationStateSnapshot.empty()
    publication = ApplicationViewPublication(
        generation=11,
        state=state,
        capabilities=build_capability_policy(state),
        verified=verified,
        stale=stale,
        refresh_error="private backend diagnostic",
    )

    projection = build_assistant_status_projection(publication)

    assert projection.usable is False
    assert projection.publication_generation == 11
    assert projection.stage == "Workflow status unavailable"
    assert projection.blocked_reason == PUBLIC_VIEW_UNAVAILABLE_MESSAGE
    assert "private backend diagnostic" not in projection.tooltip


def test_status_projection_fails_closed_for_unreliable_state_payload() -> None:
    state = ApplicationStateSnapshot.empty(
        read_errors=["private state reconstruction failure"],
    )
    publication = ApplicationViewPublication(
        generation=12,
        state=state,
        capabilities=build_capability_policy(state),
        verified=True,
        stale=False,
    )

    projection = build_assistant_status_projection(publication)

    assert projection.usable is False
    assert projection.blocked_reason == PUBLIC_VIEW_UNAVAILABLE_MESSAGE
    assert "private state reconstruction failure" not in projection.tooltip
