"""Typed workflow status projected from one atomic application publication."""

from __future__ import annotations

from dataclasses import dataclass

from XBrainLab.backend.application.commands import CommandName
from XBrainLab.backend.application.view_publication import (
    PUBLIC_VIEW_UNAVAILABLE_MESSAGE,
    ApplicationViewPublication,
)
from XBrainLab.backend.application.workflow_projection import (
    build_workflow_projection,
)
from XBrainLab.ui.chat.status_presenter import assistant_footer_hint
from XBrainLab.ui.product_language import (
    command_label,
    decision_field_labels,
    workflow_stage_label,
)


@dataclass(frozen=True)
class AssistantStatusProjection:
    """One render-ready workflow status tied to a publication generation."""

    publication_generation: int
    usable: bool
    stage: str
    blocked_reason: str | None = None
    tooltip: str = ""
    footer_hint: str = ""
    publication_revision: int = 1


_IMPORT_SURFACE = "Data Import"
_COMMAND_SURFACES: dict[str, str] = {
    CommandName.SCAN_SOURCE.value: _IMPORT_SURFACE,
    CommandName.REVIEW_INTERPRETATION.value: _IMPORT_SURFACE,
    CommandName.PREVIEW_INTERPRETATION.value: _IMPORT_SURFACE,
    CommandName.VALIDATE_INTERPRETATION.value: _IMPORT_SURFACE,
    CommandName.APPLY_INTERPRETATION.value: _IMPORT_SURFACE,
    CommandName.RELOAD_INTERPRETATION_RECIPE.value: _IMPORT_SURFACE,
    CommandName.PREPROCESS.value: "Preprocessing",
    CommandName.CREATE_EPOCH.value: "EEG epoch settings",
    CommandName.CONFIGURE_DATASET_SPLIT.value: "Dataset split",
    CommandName.CONFIGURE_TRAINING.value: "Training settings",
    CommandName.TRAIN.value: "Training",
    CommandName.EVALUATE.value: "Evaluation",
    CommandName.VISUALIZE.value: "Visualization",
    CommandName.SALIENCY.value: "Visualization",
}


def build_assistant_status_projection(
    publication: ApplicationViewPublication,
) -> AssistantStatusProjection:
    """Build UI status from one atomic state/capability publication."""
    if not isinstance(publication, ApplicationViewPublication):
        raise TypeError(
            "Assistant status requires an ApplicationViewPublication.",
        )

    if not publication.usable or not publication.state.state_reliable:
        reason = (
            publication.public_unavailable_reason or PUBLIC_VIEW_UNAVAILABLE_MESSAGE
        )
        stage = "Workflow status unavailable"
        return AssistantStatusProjection(
            publication_generation=publication.generation,
            publication_revision=publication.revision,
            usable=False,
            stage=stage,
            blocked_reason=reason,
            tooltip=reason,
            footer_hint="Workflow status unavailable · Try again",
        )

    capabilities = publication.effective_capabilities
    workflow = build_workflow_projection(publication.state, capabilities)
    recommended = workflow.recommended_command
    action_command = (
        recommended
        or workflow.blocked_command
        or next(iter(workflow.execution_controls), None)
    )
    surface = _COMMAND_SURFACES.get(action_command or "")
    blocked_reason = "; ".join(workflow.blocked_reasons) or None
    stage = workflow_stage_label(publication.state)
    recommended_label = command_label(recommended) if recommended else None

    lines = [f"Workflow stage: {stage}"]
    if recommended_label:
        lines.append(f"Suggested next action: {recommended_label}")
    elif workflow.blocked_command:
        lines.append(f"Blocked next action: {command_label(workflow.blocked_command)}")
    else:
        lines.append("Suggested next action: none")
    if surface is not None:
        lines.append(f"Continue in: {surface}")
    fields = decision_field_labels(workflow.decision_fields)
    if fields:
        lines.append("Required choices: " + ", ".join(fields))
    if blocked_reason:
        lines.append(f"Action required: {blocked_reason}")
    if workflow.evidence:
        lines.append("Workflow evidence: " + " ".join(workflow.evidence))
    return AssistantStatusProjection(
        publication_generation=publication.generation,
        publication_revision=publication.revision,
        usable=True,
        stage=stage,
        blocked_reason=blocked_reason,
        tooltip="\n".join(lines),
        footer_hint=assistant_footer_hint(stage, blocked_reason),
    )
