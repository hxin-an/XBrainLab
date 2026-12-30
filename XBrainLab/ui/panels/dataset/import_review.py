"""Prepare and verify the immutable inputs to each Data Import review."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from XBrainLab.backend.application.commands import (
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.results import CommandResult
from XBrainLab.backend.application.view_publication import (
    ApplicationViewPublication,
    InterpretationReviewIdentity,
)
from XBrainLab.ui import application_capabilities as capabilities
from XBrainLab.ui.application_capabilities import (
    ControllerCompatibilityUnavailableError,
)
from XBrainLab.ui.panels.dataset.data_interpretation_ui_payload import (
    diagnostic_payload,
    optional_payload_id,
)

from .import_surface import ImportSurface


def review_choices(payload: dict[str, Any]) -> dict[str, Any]:
    choices = payload.get("choices")
    if not isinstance(choices, dict):
        return {}
    return {str(key): value for key, value in choices.items()}


@dataclass(frozen=True)
class _InterpretationReviewState:
    scan: dict[str, Any]
    preview: dict[str, Any]
    candidate: dict[str, Any]
    decision: dict[str, Any]
    identity: InterpretationReviewIdentity

    def __post_init__(self) -> None:
        validated_candidate = optional_payload_id(self.decision, "candidate_id")
        if (
            validated_candidate is not None
            and validated_candidate != self.identity.candidate_id
        ):
            raise PreconditionError(
                "The validation decision belongs to a different import candidate. "
                "Review the current import again.",
                diagnostics={"stale_interpretation_review": True},
            )


@dataclass(frozen=True)
class _ReviewSource:
    """Original request, which may differ from the resolved scan (e.g. nested BIDS)."""

    path: str
    hint: str
    labels: tuple[str, ...] = ()

    def edited(self, result: dict[str, Any]) -> _ReviewSource:
        from XBrainLab.backend.load_data.choices import choice_strings  # noqa: PLC0415

        labels = result.get("label_sources")
        if result.get("label_sources_changed") and isinstance(labels, list):
            return replace(self, labels=tuple(choice_strings(labels)))
        return self


@dataclass(frozen=True)
class _ReviewDraft:
    """Retain edits and the last validated review across a cancelled Validate."""

    source: _ReviewSource
    choices: dict[str, Any]
    step: str | None
    reviewed: _InterpretationReviewState | None

    def request(
        self,
        identity: InterpretationReviewIdentity | None,
        preview: _InterpretationReviewState | None,
    ) -> tuple[
        ReviewInterpretationCommand
        | PreviewInterpretationCommand
        | ValidateInterpretationCommand,
        str,
        str,
    ]:
        if preview is not None:
            return (
                ValidateInterpretationCommand(
                    candidate_id=preview.identity.candidate_id
                ),
                "Interpretation validation failed",
                "The import preview could not be validated.",
            )
        if self.reviewed is not None:
            identity = identity or self.reviewed.identity
            return (
                PreviewInterpretationCommand(
                    scan_id=identity.scan_id, choices=self.choices
                ),
                "Interpretation preview failed",
                "The import preview could not be updated.",
            )
        return (
            ReviewInterpretationCommand(
                source_path=self.source.path,
                source_hint=self.source.hint,
                label_sources=list(self.source.labels),
                choices=self.choices,
            ),
            "Interpretation review failed",
            "The import review failed.",
        )

    def next_step(self, decision: dict[str, Any], surface: ImportSurface) -> str:
        """Choose the next wizard task from the fresh typed decision only."""
        initial_step = self.step
        if self.reviewed is None:
            surface.status("Import review ready.")
            return initial_step or ""
        if initial_step is None:
            return "Review and Import"
        from XBrainLab.ui.dialogs.dataset.review_import_presenter import (  # noqa: PLC0415
            adapt_serialized_validation_decision,
        )

        step = "Review and Import"
        if initial_step == "Load Labels":
            step = initial_step
        else:
            review = adapt_serialized_validation_decision(decision)
            if review.is_valid and review.decision == "blocked":
                blocked_items = review.items_with_severity("blocked")
                if blocked_items:
                    step = blocked_items[0].target_step
        surface.status(f"Import review updated · Continue in {step}")
        return step


def read_review(
    panel: Any,
    expected_identity: InterpretationReviewIdentity | None,
) -> tuple[_ReviewSource, dict[str, Any], _InterpretationReviewState]:
    runtime = capabilities.application_ui_runtime(panel)
    if runtime is None:
        raise ControllerCompatibilityUnavailableError(
            "The Data Import review runtime is unavailable."
        )

    publication_before = runtime.get_view_publication()
    if expected_identity is None:
        expected_identity = _identity_from_publication(publication_before)
    expected_identity.require_publication(publication_before)
    review = runtime.get_interpretation_review(expected_identity=expected_identity)
    expected_identity.require_payload(review)
    expected_identity.require_publication(runtime.get_view_publication())
    source = _ReviewSource(
        str(review["source_path"]),
        str(review.get("source_hint") or "auto"),
        tuple(
            str(item) for item in review.get("label_sources", []) if str(item).strip()
        ),
    )
    state = _InterpretationReviewState(
        scan=dict(review["scan_result"]),
        preview=dict(review["preview"]),
        candidate=dict(review["candidate"]),
        decision=dict(review["validation_decision"]),
        identity=expected_identity,
    )
    return source, dict(review.get("choices") or {}), state


def _identity_from_publication(publication: object) -> InterpretationReviewIdentity:
    if isinstance(publication, ApplicationViewPublication) and publication.usable:
        interpretation = publication.state.interpretation
        if (
            isinstance(interpretation.latest_scan_id, str)
            and interpretation.latest_scan_id.strip()
            and isinstance(interpretation.latest_candidate_id, str)
            and interpretation.latest_candidate_id.strip()
        ):
            return InterpretationReviewIdentity(
                publication_generation=publication.generation,
                scan_id=interpretation.latest_scan_id,
                candidate_id=interpretation.latest_candidate_id,
            )
    raise _missing_identity()


def _missing_identity() -> PreconditionError:
    return PreconditionError(
        "The Data Import review identity could not be verified. Refresh the "
        "review and try again.",
        diagnostics={"stale_interpretation_review": True},
    )


def _published_review_identity(
    panel: Any, scan: dict[str, Any], candidate: dict[str, Any]
) -> InterpretationReviewIdentity:
    scan_id = optional_payload_id(scan, "scan_id")
    candidate_id = optional_payload_id(candidate, "candidate_id")
    if scan_id is None or candidate_id is None:
        raise _missing_identity()
    publication = capabilities.get_application_view_publication(panel)
    if publication is None:
        raise ControllerCompatibilityUnavailableError(
            "The Data Import review runtime is unavailable."
        )
    identity = InterpretationReviewIdentity(
        publication_generation=publication.generation,
        scan_id=scan_id,
        candidate_id=candidate_id,
    )
    identity.require_publication(publication)
    return identity


def choices_after_label_source_change(
    choices: dict[str, Any],
) -> dict[str, Any]:
    """Invalidate decisions derived from the previous label-carrier set."""
    result = dict(choices)
    for key in (
        "label_carrier",
        "label_sources",
        "required_label_carriers",
        "label_carrier_choices",
        "label_carrier_remap",
        "internal_event_selection",
        "run_event_mappings",
        "class_map",
        "event_roles",
    ):
        result.pop(key, None)
    return result


def verified_review(
    panel: Any,
    result: CommandResult,
    *,
    scan: dict[str, Any] | None = None,
    validated_preview: _InterpretationReviewState | None = None,
) -> _InterpretationReviewState:
    """Preview reuses the admitted scan and awaits a separate Validate."""
    if validated_preview is not None:
        return replace(
            validated_preview,
            decision=diagnostic_payload(result, "validation_decision"),
            identity=_published_review_identity(
                panel, validated_preview.scan, validated_preview.candidate
            ),
        )
    candidate = diagnostic_payload(result, "candidate")
    decision: dict[str, Any] = {}
    if scan is None:
        scan = diagnostic_payload(result, "scan_result")
        decision = diagnostic_payload(result, "validation_decision")
    return _InterpretationReviewState(
        scan=dict(scan),
        preview=diagnostic_payload(result, "preview"),
        candidate=candidate,
        decision=decision,
        identity=_published_review_identity(panel, scan, candidate),
    )
