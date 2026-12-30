"""Data interpretation lifecycle objects for the application command layer."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, fields, is_dataclass
from dataclasses import field as dc_field
from enum import Enum
from typing import TYPE_CHECKING, Any

from .metadata import FileMetadataResolution

if TYPE_CHECKING:
    from .candidate import InterpretationCandidate
    from .review import ValidationDecision


class InterpretationDecision(str, Enum):
    """Reviewable validation decisions for a data interpretation."""

    SAFE = "safe"
    NEEDS_CONFIRMATION = "needs_confirmation"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class AppliedInterpretation:
    """Applied data interpretation that becomes downstream workflow truth."""

    interpretation_id: str
    candidate_id: str
    source_path: str
    source_kind: str
    loaded_files: list[str] = dc_field(default_factory=list)
    label_sources: list[str] = dc_field(default_factory=list)
    label_carriers: list[str] = dc_field(default_factory=list)
    bids: dict[str, Any] = dc_field(default_factory=dict)
    label_carrier_plan: list[dict[str, Any]] = dc_field(default_factory=list)
    metadata: list[FileMetadataResolution] = dc_field(default_factory=list)
    format_capabilities: list[dict[str, Any]] = dc_field(default_factory=list)
    skip_labels: bool = False
    label_carrier: str = ""
    excluded_label_carriers: list[str] = dc_field(default_factory=list)
    validation_decision: str = InterpretationDecision.SAFE.value
    confirmations: list[str] = dc_field(default_factory=list)
    event_roles: dict[str, str] = dc_field(default_factory=dict)
    class_map: dict[str, str] = dc_field(default_factory=dict)
    internal_event_selection: dict[str, Any] = dc_field(default_factory=dict)
    run_event_mappings: dict[str, dict[str, str]] = dc_field(default_factory=dict)
    label_imports: list[dict[str, Any]] = dc_field(default_factory=list)
    recipe_trace: list[str] = dc_field(default_factory=list)

    @classmethod
    def from_candidate(
        cls,
        *,
        interpretation_id: str,
        candidate: InterpretationCandidate,
        decision: ValidationDecision,
        loaded_files: list[str],
    ) -> AppliedInterpretation:
        """Freeze the reviewed choices actually used for the loaded recordings."""
        confirmations = (
            list(decision.required_confirmations)
            if decision.decision == InterpretationDecision.NEEDS_CONFIRMATION.value
            else []
        )
        skip_labels = bool(candidate.choices.get("skip_labels"))
        label_choices = {} if skip_labels else candidate.choices
        return cls(
            interpretation_id=interpretation_id,
            candidate_id=candidate.candidate_id,
            source_path=candidate.source_path,
            source_kind=candidate.source_kind,
            loaded_files=list(loaded_files),
            label_sources=[] if skip_labels else list(candidate.label_sources),
            label_carriers=list(candidate.label_carriers),
            bids=dict(candidate.bids),
            label_carrier_plan=[dict(item) for item in candidate.label_carrier_plan],
            metadata=list(candidate.metadata),
            format_capabilities=[dict(item) for item in candidate.format_capabilities],
            skip_labels=skip_labels,
            label_carrier=str(label_choices.get("label_carrier") or ""),
            excluded_label_carriers=[
                str(item)
                for item in label_choices.get("excluded_label_carriers", [])
                if str(item).strip()
            ],
            validation_decision=decision.decision,
            confirmations=confirmations,
            event_roles=dict(candidate.event_roles),
            class_map=dict(candidate.class_map),
            internal_event_selection=dict(candidate.internal_event_selection),
            run_event_mappings={
                str(key): dict(value)
                for key, value in candidate.run_event_mappings.items()
            },
            recipe_trace=[
                *candidate.recipe_trace,
                f"validation:{decision.decision}",
                f"applied:{interpretation_id}",
            ],
        )

    def to_dict(self) -> dict[str, Any]:
        return serialize_interpretation(self)


def serialize_interpretation(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {
            item.name: serialize_interpretation(getattr(value, item.name))
            for item in fields(value)
        }
    if isinstance(value, dict):
        return {str(k): serialize_interpretation(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [serialize_interpretation(v) for v in value]
    return deepcopy(value)
