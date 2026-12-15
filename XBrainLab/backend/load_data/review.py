"""Review and validation boundaries for Data Interpretation candidates."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from dataclasses import field as dc_field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from XBrainLab.backend.application.errors import PreconditionError

from .choices import choice_strings
from .content_identity import assert_review_content_unchanged
from .path_identity import (
    ScanPathMatch,
    normalized_path_identity,
    path_basename,
    resolve_required_paths,
)
from .public_projection import (
    project_bids_review,
    project_label_carrier_plan,
)
from .recipe import required_label_carriers_from_recipe

if TYPE_CHECKING:
    from .candidate import InterpretationCandidate
    from .recipe import ImportRecipe
    from .scan import ScanPreflightScope, ScanResult


@dataclass(frozen=True)
class InterpretationPreview:
    """Human- and agent-readable preview of an interpretation candidate."""

    preview_id: str
    candidate_id: str
    summary: str
    file_count: int
    label_carrier_count: int
    source_selection: str = "Source"
    selected_eeg_files: list[str] = dc_field(default_factory=list)
    action_items: list[dict[str, str]] = dc_field(default_factory=list)
    label_carrier_preview: list[dict[str, Any]] = dc_field(default_factory=list)
    metadata_preview: list[dict[str, Any]] = dc_field(default_factory=list)
    format_capabilities: list[dict[str, Any]] = dc_field(default_factory=list)
    warnings: list[str] = dc_field(default_factory=list)
    confirmation_items: list[str] = dc_field(default_factory=list)
    blocked_reasons: list[str] = dc_field(default_factory=list)
    downstream_impacts: list[str] = dc_field(default_factory=list)
    bids: dict[str, Any] = dc_field(default_factory=dict)
    event_roles: dict[str, str] = dc_field(default_factory=dict)
    class_map: dict[str, str] = dc_field(default_factory=dict)
    class_map_source: str = ""
    internal_event_preview: dict[str, Any] = dc_field(default_factory=dict)
    recipe_reload_summary: dict[str, Any] = dc_field(default_factory=dict)
    resource_preflight: dict[str, Any] = dc_field(default_factory=dict)
    content_identity: dict[str, Any] = dc_field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ValidationDecision:
    """Validation result for an interpretation candidate."""

    candidate_id: str
    decision: str
    reasons: list[str] = dc_field(default_factory=list)
    warnings: list[str] = dc_field(default_factory=list)
    required_confirmations: list[str] = dc_field(default_factory=list)
    blocked_reasons: list[str] = dc_field(default_factory=list)
    downstream_impacts: list[str] = dc_field(default_factory=list)
    action_items: list[dict[str, str]] = dc_field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_interpretation_preview(
    *,
    preview_id: str,
    candidate: InterpretationCandidate,
    scan: ScanResult | None = None,
    remap_scan: ScanPreflightScope | None = None,
    recipe: ImportRecipe | None = None,
    resource_preflight: dict[str, Any] | None = None,
) -> InterpretationPreview:
    """Create a UI/agent-friendly preview for a candidate interpretation."""
    file_count = len(candidate.selected_eeg_files)
    label_count = len(candidate.label_carriers)
    summary = (
        f"Found {file_count} EEG file(s) and {label_count} label/event carrier(s)."
    )
    return InterpretationPreview(
        preview_id=preview_id,
        candidate_id=candidate.candidate_id,
        summary=summary,
        file_count=file_count,
        label_carrier_count=label_count,
        source_selection=_source_selection_text(candidate),
        selected_eeg_files=list(candidate.selected_eeg_files),
        action_items=_build_action_items(candidate),
        label_carrier_preview=project_label_carrier_plan(candidate.label_carrier_plan),
        metadata_preview=[
            {**item.to_dict(), "file": Path(item.file).name}
            for item in candidate.metadata
        ],
        format_capabilities=[dict(item) for item in candidate.format_capabilities],
        warnings=list(candidate.warnings),
        confirmation_items=list(candidate.confirmation_items),
        blocked_reasons=list(candidate.blocked_reasons),
        downstream_impacts=[
            "Applying this interpretation will replace active raw data and "
            "invalidate downstream preprocessing, EEG epochs, datasets, training, "
            "and saliency for the current session.",
        ],
        bids=project_bids_review(candidate.bids),
        event_roles=dict(candidate.event_roles),
        class_map=dict(candidate.class_map),
        class_map_source=str(candidate.class_map_source),
        internal_event_preview=dict(candidate.internal_event_preview),
        recipe_reload_summary=_recipe_reload_summary(
            candidate.choices,
            scan=scan,
            remap_scan=remap_scan,
            recipe=recipe,
            candidate=candidate,
        ),
        resource_preflight=dict(resource_preflight or {}),
        content_identity=dict(candidate.content_identity),
    )


def _source_selection_text(candidate: InterpretationCandidate) -> str:
    choices = candidate.choices
    file_count = len(candidate.selected_eeg_files)
    if choices.get("selected_eeg_files") or choices.get("eeg_files"):
        return f"{file_count} selected file(s)"
    source_kind = str(candidate.source_kind).lower()
    if source_kind == "file":
        return "Single file"
    if source_kind == "bids":
        return "BIDS folder"
    if source_kind == "folder":
        return "Folder"
    return source_kind or "Source"


def validate_interpretation_candidate(
    candidate: InterpretationCandidate,
    *,
    recheck_content_identity: bool = True,
) -> ValidationDecision:
    """Validate a candidate using reviewable safe/confirm/blocked decisions."""
    identity_error = (
        _review_content_identity_error(candidate) if recheck_content_identity else None
    )
    blockers = list(candidate.blocked_reasons)
    actions = _build_action_items(candidate)
    if identity_error is not None:
        issue = str(identity_error)
        blockers.append(issue)
        actions.append(
            _action_item(
                issue=issue,
                impact=(
                    "The reviewed label/event content is no longer the content "
                    "that would be imported."
                ),
                next_action="Preview and review the label source again before import.",
                target_step="Load Labels",
                severity="blocked",
            )
        )
        actions = _dedupe_action_items(actions)

    if blockers:
        decision = "blocked"
        reason = "Interpretation cannot be applied until blockers are resolved."
        impact = (
            "Preprocessing, EEG epoch creation, dataset generation, and training "
            "remain blocked."
        )
    elif candidate.confirmation_items:
        decision = "needs_confirmation"
        reason = "Candidate has reviewable semantic choices."
        impact = (
            "Downstream workflow remains blocked until the interpretation "
            "is confirmed and applied."
        )
    else:
        decision = "safe"
        reason = "Source files and required metadata are sufficient for apply."
        impact = (
            "Applied interpretation becomes the source truth for preprocessing, "
            "EEG epoching, dataset generation, training, and saliency."
        )

    return ValidationDecision(
        candidate_id=candidate.candidate_id,
        decision=decision,
        reasons=[reason],
        warnings=list(candidate.warnings),
        required_confirmations=[] if blockers else list(candidate.confirmation_items),
        blocked_reasons=list(dict.fromkeys(blockers)),
        downstream_impacts=[impact],
        action_items=actions,
    )


def _review_content_identity_error(
    candidate: InterpretationCandidate,
) -> PreconditionError | None:
    expected = candidate.content_identity
    selected_eeg_files = list(candidate.selected_eeg_files)
    if not expected and not selected_eeg_files:
        return None
    try:
        assert_review_content_unchanged(
            expected=expected,
            label_carrier_plan=list(candidate.label_carrier_plan),
            selected_eeg_files=selected_eeg_files,
            class_map=candidate.class_map,
            event_roles=candidate.event_roles,
            run_event_mappings=candidate.run_event_mappings,
            candidate_id=str(candidate.candidate_id) or None,
        )
    except PreconditionError as exc:
        return exc
    return None


def _build_action_items(candidate: InterpretationCandidate) -> list[dict[str, str]]:
    items = _event_value_decision_action_items(candidate)
    has_unresolved_values = bool(items)
    for reason in choice_strings(candidate.blocked_reasons):
        if has_unresolved_values and _is_event_value_consequence(reason):
            continue
        items.append(
            _action_item(
                issue=reason,
                impact="This import cannot be applied until the issue is fixed.",
                next_action="Fix this item before importing.",
                target_step=target_step_for_interpretation_text(reason),
                severity="blocked",
            )
        )
    for confirmation in choice_strings(candidate.confirmation_items):
        if has_unresolved_values and _is_event_value_consequence(confirmation):
            continue
        items.append(_confirmation_action_item(confirmation))
    for warning in choice_strings(candidate.warnings):
        items.append(
            _action_item(
                issue=warning,
                impact=(
                    "Import may still be usable, but downstream labels or "
                    "metadata may need review."
                ),
                next_action=(
                    "Open the target step and resolve or confirm this item "
                    "before import."
                ),
                target_step=target_step_for_interpretation_text(warning),
                severity="warning",
            )
        )

    if not candidate.label_carriers and candidate.choices.get("skip_labels"):
        items.append(
            _action_item(
                issue="Labels skipped for now.",
                impact=(
                    "Supervised dataset generation and training remain limited "
                    "until labels or event semantics are added."
                ),
                next_action=(
                    "Continue only for inspection, or return to Load Labels "
                    "before supervised training."
                ),
                target_step="Load Labels",
                severity="limited",
            )
        )
    elif not candidate.label_carriers and not _uses_internal_event_labels(candidate):
        items.append(
            _action_item(
                issue="No external label file or folder is attached.",
                impact=(
                    "Supervised workflows may be limited unless reliable "
                    "internal events are confirmed."
                ),
                next_action=(
                    "Load a label file, load a label folder, or continue without "
                    "labels."
                ),
                target_step="Load Labels",
                severity="warning",
            )
        )
    return _dedupe_action_items(items)


def _confirmation_action_item(confirmation: str) -> dict[str, str]:
    """Describe one review choice in terms of its concrete workflow consequence."""
    target_step = target_step_for_interpretation_text(confirmation)
    impact, next_action = _confirmation_guidance(
        confirmation,
        target_step=target_step,
    )
    return _action_item(
        issue=confirmation,
        impact=impact,
        next_action=next_action,
        target_step=target_step,
        severity="needs_confirmation",
    )


def _confirmation_guidance(
    confirmation: str,
    *,
    target_step: str,
) -> tuple[str, str]:
    lowered = confirmation.casefold()
    if target_step == "Review Metadata":
        return (
            "Files may be grouped under the wrong subject, session, task, or run "
            "in the import recipe.",
            "Set or confirm the missing values in Review Metadata.",
        )
    if target_step == "Match Labels" and any(
        marker in lowered
        for marker in (
            "which events",
            "event role",
            "trial anchor",
            "artifact",
            "boundary",
        )
    ):
        return (
            "Class, timing, artifact, or system events could be mistaken for "
            "training labels or omitted from the import.",
            "Assign each event role in Match Labels.",
        )
    if target_step == "Match Labels" and any(
        marker in lowered for marker in ("align", "pair", "placement", "follows")
    ):
        return (
            "Labels could be paired with the wrong EEG recording or event sequence.",
            "Review EEG-to-label pairing and alignment in Match Labels.",
        )
    if target_step == "Match Labels":
        return (
            "XBrainLab cannot safely associate the selected labels with EEG events "
            "until this mapping is reviewed.",
            "Review the label source, placement, and class mapping in Match Labels.",
        )
    if target_step == "Load Labels":
        return (
            "A missing or ambiguous label source limits supervised EEG epoching and "
            "training.",
            "Choose the label files used by this import in Load Labels.",
        )
    if target_step == "Choose EEG Data":
        return (
            "The import scope may include the wrong recordings or omit selected EEG "
            "files.",
            "Review the selected EEG files and scan location in Choose EEG Data.",
        )
    return (
        "The import recipe is not ready to apply until this choice is reviewed.",
        "Resolve this item in Review and Import.",
    )


def _event_value_decision_action_items(
    candidate: InterpretationCandidate,
) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for plan in candidate.label_carrier_plan:
        unresolved = choice_strings(plan.get("unresolved_values", []))
        if not unresolved:
            continue
        carrier_name = str(
            plan.get("name") or Path(str(plan.get("path") or "")).name
        ).strip()
        display_name = carrier_name or "the selected label file"
        preview = ", ".join(unresolved[:5])
        if len(unresolved) > 5:
            preview += f" +{len(unresolved) - 5} more"
        items.append(
            _action_item(
                issue=f"Event value decisions are incomplete for {display_name}.",
                impact=(
                    f"{len(unresolved)} observed values cannot be placed yet: "
                    f"{preview}."
                ),
                next_action=("Choose a role and use for each value in Match Labels."),
                target_step="Match Labels",
                severity="blocked",
            )
        )
    return items


def _is_event_value_consequence(text: str) -> bool:
    lowered = str(text).casefold()
    return any(
        marker in lowered
        for marker in (
            "complete role/keep/class decisions",
            "no complete semantic decision",
            "no selected-label bids event rows are approved",
            "no usable selected-label bids events remain",
        )
    )


def _uses_internal_event_labels(candidate: InterpretationCandidate) -> bool:
    if candidate.choices.get("label_carrier") == "embedded_events":
        return True
    label_event_codes = candidate.internal_event_selection.get("label_event_codes", [])
    return any(str(item).strip() for item in label_event_codes)


def _action_item(
    *,
    issue: str,
    impact: str,
    next_action: str,
    target_step: str,
    severity: str,
) -> dict[str, str]:
    return {
        "issue": issue,
        "impact": impact,
        "next_action": next_action,
        "target_step": target_step,
        "severity": severity,
    }


def target_step_for_interpretation_text(text: str) -> str:
    """Return the wizard step that should resolve an interpretation review item."""
    lowered = text.lower()
    if any(token in lowered for token in ("label", "event", "carrier")):
        load_label_markers = (
            "no external label file",
            "no label file",
            "no events.tsv carrier",
            "events.tsv was not found",
            "label source did not contain",
            "label source is empty",
            "label carrier was not found",
            "missing label carrier",
        )
        if any(marker in lowered for marker in load_label_markers):
            return "Load Labels"
        return "Match Labels"
    if any(token in lowered for token in ("eeg file", "source", "scan")):
        return "Choose EEG Data"
    if any(
        token in lowered for token in ("subject", "session", "task", "run", "metadata")
    ):
        return "Review Metadata"
    return "Review and Import"


def _dedupe_action_items(items: list[dict[str, str]]) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in items:
        key = (
            item.get("target_step", ""),
            item.get("issue", ""),
            item.get("impact", ""),
            item.get("next_action", ""),
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _recipe_reload_summary(
    choices: dict[str, Any],
    *,
    scan: ScanResult | None = None,
    remap_scan: ScanPreflightScope | None = None,
    recipe: ImportRecipe | None = None,
    candidate: InterpretationCandidate,
) -> dict[str, Any]:
    recipe_id = str(choices.get("recipe_id") or "").strip()
    if not recipe_id:
        return {}
    choice_labels = [
        ("selected_eeg_files", "selected EEG files"),
        ("metadata_overrides", "metadata overrides"),
        ("label_carrier_choices", "label carrier choices"),
        ("event_roles", "event roles"),
        ("class_map", "class map"),
    ]
    reapplied = [label for key, label in choice_labels if choices.get(key)]
    if reapplied:
        message = (
            "Saved recipe choices were reapplied before validation: "
            + ", ".join(reapplied)
            + "."
        )
    else:
        message = "Saved recipe source was rescanned before validation."
    available = remap_scan or scan
    saved_files = _raw_paths(recipe.selected_eeg_files) if recipe else []
    saved_carriers = required_label_carriers_from_recipe(recipe)
    current_files = _raw_paths(scan.eeg_files if scan else candidate.selected_eeg_files)
    current_carriers = _raw_paths(
        scan.label_carriers if scan else candidate.label_carriers
    )

    def review_paths(saved: list[str], current: list[str], discovered: list[str]):
        # A wider discovery may offer replacements, but a deselected recording
        # must not count as a match in the active scan.
        matches = resolve_required_paths(saved, discovered)
        options = _replacement_options(matches=matches, current=discovered)
        if discovered != current:
            matches = resolve_required_paths(
                saved, discovered if scan else current, active=current
            )
        return matches, options

    files, file_options = review_paths(
        saved_files, current_files, _raw_paths(available.eeg_files) if available else []
    )
    carriers, carrier_options = review_paths(
        saved_carriers,
        current_carriers,
        _raw_paths(available.label_carriers) if available else [],
    )
    diff_rows = [
        _path_diff_row(
            item="EEG files",
            matches=files,
            current=current_files,
            saved_label="saved file",
        )
    ]
    if saved_carriers or current_carriers:
        diff_rows.append(
            _path_diff_row(
                item="Label carriers",
                matches=carriers,
                current=current_carriers,
                saved_label="saved carrier",
            )
        )
    if reapplied:
        diff_rows.append(
            {
                "item": "Saved choices",
                "status": "Reapplied",
                "detail": ", ".join(reapplied) + ".",
            }
        )
    if recipe and recipe.content_identity and candidate.content_identity:
        matched = recipe.content_identity.get(
            "scope_sha256"
        ) == candidate.content_identity.get("scope_sha256")
        diff_rows.append(
            {
                "item": "Reviewed label content",
                "status": "Matched" if matched else "Changed",
                "detail": (
                    "Label/event carrier content matches the saved recipe."
                    if matched
                    else "Label/event carrier content changed and requires review."
                ),
            }
        )
    changed = any(row.get("status") == "Changed" for row in diff_rows)
    return {
        "recipe_id": recipe_id,
        "status": "needs_review" if changed else "matched",
        "reapplied_choice_types": reapplied,
        "message": message,
        "diff_rows": diff_rows,
        "eeg_file_remap_options": file_options,
        "label_carrier_remap_options": carrier_options,
    }


def _replacement_options(
    *,
    matches: list[ScanPathMatch],
    current: list[str],
) -> list[dict[str, Any]]:
    if not current:
        return []
    options: list[dict[str, Any]] = []
    for match in matches:
        saved_path = match.requested
        if match.accepted:
            continue
        candidate_paths = (
            list(match.candidates) if match.status == "ambiguous" else list(current)
        )
        candidates = [
            {"path": item, "name": path_basename(item)} for item in candidate_paths
        ]
        options.append(
            {
                "saved": saved_path,
                "saved_name": path_basename(saved_path),
                "candidates": candidates,
            }
        )
    return options


def _raw_paths(values: list[str]) -> list[str]:
    paths = (str(value or "").strip() for value in values)
    return list(dict.fromkeys(path for path in paths if path))


def _path_diff_row(
    *,
    item: str,
    matches: list[ScanPathMatch],
    current: list[str],
    saved_label: str,
) -> dict[str, str]:
    matched = [match for match in matches if match.accepted]
    unresolved = [match for match in matches if not match.accepted]
    consumed = {
        normalized_path_identity(match.resolved) for match in matched if match.resolved
    }
    new = [path for path in current if normalized_path_identity(path) not in consumed]
    moved = [
        match
        for match in matched
        if match.status == "unique_basename"
        and normalized_path_identity(match.requested)
        != normalized_path_identity(match.resolved)
    ]
    if unresolved or new or moved:
        detail_parts = [
            f"Matched {len(matched)} {saved_label}(s).",
        ]
        missing = [match for match in unresolved if match.status == "missing"]
        ambiguous = [match for match in unresolved if match.status == "ambiguous"]
        if missing:
            detail_parts.append(
                "Missing from scan: "
                + ", ".join(path_basename(match.requested) for match in missing)
                + "."
            )
        if ambiguous:
            detail_parts.append(
                "Ambiguous in scan: "
                + "; ".join(
                    f"{match.requested} matches " + ", ".join(match.candidates)
                    for match in ambiguous
                )
                + "."
            )
        if moved:
            detail_parts.append(
                "Unique-name relocation: "
                + "; ".join(f"{match.requested} -> {match.resolved}" for match in moved)
                + "."
            )
        if new:
            detail_parts.append("New in scan: " + ", ".join(_display_paths(new)) + ".")
        return {
            "item": item,
            "status": "Changed",
            "detail": " ".join(detail_parts),
        }
    detail = (
        f"Saved recipe still matches {len(matched)} {saved_label}(s)."
        if matches
        else f"Current scan has {len(current)} item(s); recipe had no saved selection."
    )
    return {
        "item": item,
        "status": "Matched",
        "detail": detail,
    }


def _display_paths(values: list[str]) -> list[str]:
    """Use compact names unless duplicate names require full identities."""
    names = [path_basename(value) for value in values]
    counts = Counter(name.casefold() for name in names)
    return [
        value if counts[name.casefold()] > 1 else name
        for value, name in zip(values, names, strict=True)
    ]
