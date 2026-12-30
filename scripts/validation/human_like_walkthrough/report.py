"""Recompute the workflow verdict from recorded observations and published PNGs."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, TypeGuard, cast

from scripts.dev.evidence_io import file_sha256, same_json
from scripts.validation.capture_artifacts import (
    inspect_screenshot_artifact,
)
from scripts.validation.capture_manifest import (
    manifest_mapping,
    validate_capture_source_binding,
)
from scripts.validation.data_import_capture_contract import (
    DATA_IMPORT_STEP_TITLES,
)
from scripts.validation.human_like_walkthrough.contract import (
    ARTIFACT_CLAIMS,
    ARTIFACT_LIMITATIONS,
    ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS,
    DATA_IMPORT_PHASE_SCREENSHOTS,
    GENERATOR,
    NARROW_VIEWPORT,
    PHASE_SCREENSHOTS,
    REQUIRED_PHASES,
    SCREENSHOT_NAMES,
    SKIPPED_PROBE,
)
from scripts.validation.human_like_walkthrough.readiness import (
    frame_readiness_failure,
    is_nearly_black,
    png_frame_is_nonblank,
)
from scripts.validation.human_like_walkthrough.resources import (
    build_resource_smoke_summary,
)
from scripts.validation.human_like_walkthrough.validation import (
    assistant_contract_findings,
    build_assistant_contract_reviews,
    build_chat_geometry_review,
    geometry_int,
    validate_assistant_artifact_contract,
)
from scripts.validation.run_native_platform_product_smoke import (
    shutdown_snapshot_is_clean,
)
from scripts.validation.ui_navigation import (
    BASELINE_WINDOW_SIZE as WINDOW_SIZE,
)

ROOT = Path(__file__).resolve().parents[3]

VISIBLE_FORBIDDEN = (
    "tool_name",
    "Tool Output:",
    "Tool Call:",
    "```json",
    "command_name",
    "Traceback",
    "ApplicationService",
    "BackendFacade",
    "json_schema",
    "pipeline_stage",
    "scan_source",
    "preview_interpretation",
    "validate_interpretation",
    "apply_interpretation",
    "save_interpretation_recipe",
    "reload_interpretation_recipe",
    "configure_training",
    "configure_dataset_split",
    "create_epoch",
    "reset_session",
    "new_session",
    "query_state",
    "load_data",
    "attach_labels",
    "import_labels",
)
VISIBLE_TRACE_TOKEN_PATTERN = re.compile(
    r"\b(?:scan|candidate|metadata|metadata_override|choices|label_import|"
    r"label_carrier|class_map|recipe):[A-Za-z0-9_.<>/-]+",
)

GEOMETRY_WIDTH_TOLERANCE_PX = 8


def relocate_artifact_payload(
    payload: dict[str, Any],
    source_dir: Path,
    destination_dir: Path,
) -> dict[str, Any]:
    source_prefix = str(source_dir)
    destination_prefix = str(destination_dir)

    def relocate(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: relocate(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [relocate(item) for item in value]
        if isinstance(value, str) and (
            value == source_prefix or value.startswith(source_prefix + os.sep)
        ):
            return destination_prefix + value[len(source_prefix) :]
        return value

    relocated = relocate(payload)
    return cast(dict[str, Any], relocated)


def phase_digest(payload: Mapping[str, Any]) -> str:
    """Bind the original observations once, independently of publication location."""
    screenshots = payload.get("screenshots") or {}
    rows = {"phases": payload.get("phases", [])}
    if screenshots:
        directory = Path(next(iter(screenshots.values()))).parent
        rows = relocate_artifact_payload(rows, directory, Path("<capture>"))
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


_CLEARED_SESSION = {
    "raw_loaded": False,
    "preprocessed_available": False,
    "epoch_exists": False,
    "dataset_available": False,
    "has_applied_interpretation": False,
    "has_recipe": False,
}


def saved_split_handoff(dataset: dict[str, Any]) -> dict[str, Any] | None:
    """Project a saved, unmaterialized split from the observed dataset state."""
    revision = dataset.get("split_epoch_revision")
    fingerprint = dataset.get("split_specification_fingerprint")
    preview = dataset.get("split_preview_summary")
    if (
        dataset.get("split_spec_saved") is not True
        or dataset.get("split_materialized") is not False
        or dataset.get("available") is not False
        or type(dataset.get("count")) is not int
        or dataset["count"] != 0
        or dataset.get("generator_exists") is not False
        or dataset.get("split_lifecycle") != "saved"
        or type(revision) is not int
        or revision < 1
        or not isinstance(fingerprint, str)
        or not fingerprint.strip()
        or not isinstance(preview, dict)
        or not preview.get("rows")
    ):
        return None
    return {
        "split_spec_saved": True,
        "split_materialized": False,
        "dataset_available": False,
        "generator_exists": False,
        "split_specification_fingerprint": fingerprint,
        "split_epoch_revision": revision,
        "split_preview_summary": preview,
    }


def build_pass_fail_summary(
    phases: list[dict[str, Any]],
    screenshots: dict[str, str],
    ui_quality_review: dict[str, Any],
    *,
    screenshot_hashes: dict[str, str] | None = None,
    resource_notes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate the artifact against the walkthrough acceptance checklist."""
    failed: list[str] = []
    phase_names = tuple(str(phase.get("phase") or "") for phase in phases)
    present = set(phase_names)
    failed.extend(
        f"missing phase: {required}"
        for required in REQUIRED_PHASES
        if required not in present
    )
    if phase_names != REQUIRED_PHASES:
        failed.append("phase sequence does not match the canonical ordered tuple")
    phase_screenshots = [phase.get("screenshot") for phase in phases]
    if len(phase_screenshots) != len(set(phase_screenshots)):
        failed.append("distinct walkthrough phases reused a screenshot")
    for phase, name in zip(phases, phase_names, strict=True):
        key = PHASE_SCREENSHOTS.get(name)
        if key and (
            key not in screenshots or phase.get("screenshot") != screenshots[key]
        ):
            failed.append(f"{name} screenshot does not match {key}")
    if ui_quality_review["automated_checks_passed"] is not True:
        failed.append("ui quality review did not pass")
    for row in ui_quality_review["screenshot_review"]:
        if not row["exists"]:
            failed.append(f"missing screenshot: {row['screenshot']}")
        elif not row["nonblank"]:
            failed.append(f"nearly black screenshot: {row['screenshot']}")
    failed.extend(assistant_contract_findings(ui_quality_review))
    failed.extend(
        f"missing screenshot key: {key}"
        for key in SCREENSHOT_NAMES
        if key not in screenshots
    )
    failed.extend(build_workflow_contract_failures(phases))
    failed.extend(_data_import_visual_evidence_failures(phases, screenshot_hashes))
    resource_smoke = build_resource_smoke_summary(resource_notes)
    failed.extend(resource_smoke["failed_checks"])
    return {
        "passed": not failed,
        "failed_checks": failed,
        "required_phase_count": len(REQUIRED_PHASES),
        "observed_phase_count": len(phase_names),
        "screenshot_count": len(set(screenshots.values())),
        "human_desktop_acceptance": "not performed",
        "resource_smoke": resource_smoke,
    }


_EXPECTED_COMMANDS = {
    "data_interpretation_apply": ("validation", "applied", "recipe"),
    "data_interpretation_reload_recipe": (
        "session_reset",
        "reload",
        "validation",
        "reapply",
    ),
    "data_interpretation_reapply_recipe": (
        "session_reset",
        "validation",
        "reapply",
    ),
    "preprocessing": ("preprocess",),
    "epoch_creation": ("epoch", "dataset"),
    "training_readiness": ("training", "train"),
    "evaluation_visualization_saliency_readiness": (
        "evaluate",
        "visualize",
        "saliency",
    ),
    "visualization_readiness": ("visualize", "saliency"),
    "reset_new_session_boundary": ("confirmed",),
    "error_recovery": ("recovery_scan", "recovery_preview"),
}


def _required_command_failures(notes: dict[str, dict[str, Any]]) -> Iterator[str]:
    for phase, commands in _EXPECTED_COMMANDS.items():
        if phase not in notes:
            continue
        for key in commands:
            result = notes[phase].get(key)
            result = result if isinstance(result, dict) else {}
            if result.get("ok") is not True:
                command = result.get("command") or key
                yield f"{phase} command {command} did not succeed"


def _review_handoff_failures(notes: dict[str, dict[str, Any]]) -> Iterator[str]:
    for phase in (
        "data_interpretation_apply",
        "data_interpretation_reload_recipe",
        "data_interpretation_reapply_recipe",
    ):
        if phase not in notes:
            continue
        row = notes[phase]
        if phase != "data_interpretation_reload_recipe":
            handoff = row.get("strict_review_handoff")
            if not isinstance(handoff, dict):
                yield f"{phase} is missing strict review handoff evidence"
            elif not _matches_reviewed_candidate(handoff):
                yield f"{phase} did not preserve one generation-bound reviewed candidate through validate and apply"
        if phase != "data_interpretation_apply" and not same_json(
            row.get("fresh_session"), _CLEARED_SESSION
        ):
            yield f"{phase} did not record a cleared fresh session before recipe replay"


def _matches_reviewed_candidate(handoff: dict[str, Any]) -> bool:
    candidate = handoff.get("candidate_id")
    return (
        isinstance(candidate, str)
        and bool(candidate.strip())
        and all(
            handoff.get(f"{stage}_candidate_id") == candidate
            for stage in ("validation", "applied")
        )
        and all(
            type(generation) is int and generation > 0
            for generation in (
                handoff.get("validation_publication_generation"),
                handoff.get("apply_publication_generation"),
            )
        )
    )


def _reviewed_apply_failure(notes: dict[str, Any]) -> str:
    validation = notes.get("reviewed_validation")
    decision = validation.get("decision") if isinstance(validation, dict) else None
    probe = notes.get("unconfirmed_apply")
    if decision == "safe":
        if not same_json(probe, SKIPPED_PROBE):
            return "data_interpretation_apply safe review must record an unexecuted unconfirmed Apply marker"
    elif decision == "needs_confirmation":
        if (
            not _rejected(probe, "confirmation_required")
            or probe.get("executed") is not True
        ):
            return "data_interpretation_apply needs_confirmation review did not preserve the confirmation_required Apply boundary"
    elif decision == "blocked":
        return "data_interpretation_apply recorded a blocked reviewed validation instead of stopping before Apply"
    else:
        return "data_interpretation_apply is missing a supported reviewed validation decision"
    return ""


def _rejected(result: Any, error: str) -> TypeGuard[dict[str, Any]]:
    return (
        isinstance(result, dict)
        and result.get("ok") is False
        and result.get("error_type") == error
    )


def build_workflow_contract_failures(phases: list[dict[str, Any]]) -> list[str]:
    """Validate commands, observable state transitions, and deliberate refusals in report order."""
    by_name = {str(phase.get("phase") or ""): phase for phase in phases}
    notes = {name: row.get("notes") or {} for name, row in by_name.items()}
    failures = list(_required_command_failures(notes))

    if (
        "preprocessing" in notes
        and _workflow_state(by_name["preprocessing"], "preprocessed").get("available")
        is not True
    ):
        failures.append("preprocessing did not produce preprocessed data")
    failures.extend(_review_handoff_failures(notes))
    epoch = by_name.get("epoch_creation")
    if epoch is not None and _workflow_state(epoch, "epoch").get("exists") is not True:
        failures.append("epoch_creation did not produce epochs")
    handoff = saved_split_handoff(_workflow_state(epoch or {}, "dataset"))
    saved = notes.get("epoch_creation", {}).get("split_handoff")
    if handoff is None or not same_json(saved, handoff):
        failures.append(
            "epoch_creation did not preserve a previewed, saved, unmaterialized split"
        )
    failures.extend(_training_failures(by_name.get("training_readiness")))
    evaluation = "evaluation_visualization_saliency_readiness"
    if (
        evaluation in notes
        and _workflow_state(by_name[evaluation], "evaluation").get("available")
        is not True
    ):
        failures.append(f"{evaluation} did not produce evaluation results")
    failures.extend(_boundary_failures(notes))
    return failures


def _workflow_state(phase: dict[str, Any], section: str) -> dict[str, Any]:
    observed = phase.get("workflow_state")
    value = observed.get(section) if isinstance(observed, dict) else None
    return value if isinstance(value, dict) else {}


def _training_failures(phase: dict[str, Any] | None) -> Iterator[str]:
    if phase is None:
        yield "training_readiness did not observe training completion"
        return
    dataset = _workflow_state(phase, "dataset")
    if dataset.get("available") is not True:
        yield "training_readiness did not materialize training datasets at Start Training"
    if dataset.get("split_materialized") is not True:
        yield "training_readiness did not publish the materialized split after Start Training"
    training = _workflow_state(phase, "training")
    count = training.get("finished_run_count")
    if type(count) is not int or count < 1 or training.get("is_running") is not False:
        yield "training_readiness did not finish a training run"
    wait = (phase.get("notes") or {}).get("training_wait")
    if (
        not isinstance(wait, dict)
        or wait.get("completed") is not True
        or not same_json(wait.get("finished_run_count"), count)
    ):
        yield "training_readiness did not observe training completion"


def _boundary_failures(notes: dict[str, dict[str, Any]]) -> Iterator[str]:
    if "data_interpretation_apply" in notes:
        issue = _reviewed_apply_failure(notes["data_interpretation_apply"])
        if issue:
            yield issue
    for phase, key, error in (
        ("reset_new_session_boundary", "unconfirmed", "confirmation_required"),
        ("error_recovery", "blocked_preview", "precondition"),
    ):
        if phase in notes and not _rejected(notes[phase].get(key), error):
            yield f"{phase} did not preserve the expected {error} boundary"


def _data_import_visual_evidence_failures(
    phases: list[dict[str, Any]],
    screenshot_hashes: dict[str, str] | None = None,
) -> list[str]:
    by_name = {str(phase.get("phase")): phase for phase in phases}
    failures: list[str] = []
    digests: list[str] = []
    for phase_name, expected_step in zip(
        DATA_IMPORT_PHASE_SCREENSHOTS, DATA_IMPORT_STEP_TITLES, strict=True
    ):
        phase = by_name.get(phase_name)
        if phase is None:
            continue
        active_step = str((phase.get("notes") or {}).get("active_step") or "")
        if active_step != expected_step:
            failures.append(
                f"{phase_name} captured {active_step or 'unknown step'}; "
                f"expected {expected_step}"
            )
        path = str(phase.get("screenshot") or "")
        if screenshot_hashes is not None:
            if path in screenshot_hashes:
                digests.append(screenshot_hashes[path])
        elif Path(path).is_file():
            digests.append(file_sha256(Path(path)))
    if len(digests) != len(set(digests)):
        failures.append("Data Import walkthrough step screenshots are duplicated")
    return failures


def build_ui_quality_review(
    phases: list[dict[str, Any]],
    screenshots: dict[str, str],
    frame_readiness: Mapping[Path, dict[str, object]],
) -> dict[str, Any]:
    """Return automated UI quality checks and explicit human-review boundary."""
    screenshot_rows: list[dict[str, Any]] = []
    for key, path_text in screenshots.items():
        path = Path(path_text)
        exists = path.exists()
        nonblank = exists and not is_nearly_black(path)
        screenshot_rows.append(
            {
                "screenshot": key,
                "path": path_text,
                "exists": exists,
                "nonblank": nonblank,
                "automated_review": "nonblank" if nonblank else "failed",
                "frame_readiness": frame_readiness.get(path, {}),
            }
        )
    return _review_ui_observations(
        phases, screenshot_rows, _first_frame_readiness_failure(screenshot_rows)
    )


def _review_ui_observations(
    phases: list[dict[str, Any]],
    screenshot_rows: list[dict[str, Any]],
    frame_failure: str,
) -> dict[str, Any]:
    forbidden_rows = [
        {"phase": phase.get("phase"), "offenders": offenders}
        for phase in phases
        if (offenders := forbidden_visible_text(phase.get("visible_text", [])))
    ]
    all_phases_have_snapshots = bool(phases) and all(
        isinstance(phase.get("visible_text"), list)
        and isinstance(phase.get("button_state"), list)
        and isinstance(phase.get("workflow_state"), dict)
        and phase.get("screenshot")
        for phase in phases
    )
    table_geometry_review = build_table_geometry_review(phases)
    chat_geometry_review = build_chat_geometry_review(phases)
    assistant_reviews = build_assistant_contract_reviews(phases)
    frame_readiness_coverage = not frame_failure
    return {
        "automated_checks_passed": not forbidden_rows
        and all(row["nonblank"] for row in screenshot_rows)
        and all_phases_have_snapshots
        and frame_readiness_coverage
        and table_geometry_review["passed"]
        and chat_geometry_review["passed"]
        and all(review["passed"] for review in assistant_reviews.values()),
        "screenshot_review": screenshot_rows,
        "forbidden_visible_text": forbidden_rows,
        "phase_snapshot_coverage": all_phases_have_snapshots,
        "frame_readiness_coverage": frame_readiness_coverage,
        "table_geometry_review": table_geometry_review,
        "chat_geometry_review": chat_geometry_review,
        **assistant_reviews,
        "visible_text_boundary": (
            "Checks visible widget text for raw tool syntax, schema, traceback, "
            "selected snake_case command leakage, and recipe trace tokens."
        ),
        "human_design_review_boundary": (
            "This is automated UI-observable evidence. It does not replace a "
            "human desktop review of Windows launcher, dual-monitor/DPI, or "
            "long local-model sessions."
        ),
    }


def build_table_geometry_review(phases: list[dict[str, Any]]) -> dict[str, Any]:
    """Check table/tree geometry evidence for obvious overflow or underfill."""
    rows: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    for phase in phases:
        phase_name = str(phase.get("phase", ""))
        for widget_name, observed in _phase_tables(phase).items():
            state = observed if isinstance(observed, dict) else {}
            header_length = state.get("header_length")
            viewport_width = state.get("viewport_width")
            if (
                type(header_length) is not int
                or header_length <= 0
                or type(viewport_width) is not int
                or viewport_width <= 0
            ):
                findings.append(
                    {
                        "phase": phase_name,
                        "widget": widget_name,
                        "reason": "Missing positive integer table width measurement.",
                    }
                )
                continue
            data_rows = state.get("rows")
            scroll_max = state.get("horizontal_scrollbar_max")
            width_gap = viewport_width - header_length
            has_boundary = (
                widget_name == "dataset_table"
                or "right_boundary_x" in state
                or "right_gap_to_boundary" in state
            )
            table_right = state.get("table_right_x")
            boundary = state.get("right_boundary_x")
            gap = state.get("right_gap_to_boundary", None if has_boundary else 0)
            partial_rows = state.get("partial_visible_rows")
            # Evaluate the raw measurements before normalizing values for display.
            checks = {
                "fits_panel": (
                    width_gap >= -GEOMETRY_WIDTH_TOLERANCE_PX
                    and type(scroll_max) is int
                    and scroll_max == 0
                    and (
                        widget_name != "file_pairing"
                        or state.get("overflowing_controls") == []
                    )
                ),
                "fills_panel": width_gap <= GEOMETRY_WIDTH_TOLERANCE_PX,
                "fills_content_boundary": not has_boundary
                or (
                    type(table_right) is int
                    and type(boundary) is int
                    and type(gap) is int
                    and gap == boundary - table_right
                    and abs(gap) <= GEOMETRY_WIDTH_TOLERANCE_PX
                ),
                "shows_only_complete_rows": partial_rows == [],
            }
            row = {
                "phase": phase_name,
                "widget": widget_name,
                "headers": list(state.get("headers", [])),
                "row_count": len(data_rows) if isinstance(data_rows, list) else 0,
                "header_length": header_length,
                "viewport_width": viewport_width,
                "width_gap": width_gap,
                "widget_width": geometry_int(state, "widget_width"),
                "panel_width": geometry_int(state, "panel_width"),
                "table_right_x": geometry_int(state, "table_right_x"),
                "right_boundary_x": geometry_int(state, "right_boundary_x"),
                "right_gap_to_boundary": gap,
                "horizontal_scrollbar_max": scroll_max,
                "vertical_scrollbar_max": geometry_int(state, "vertical_scrollbar_max"),
                "partial_visible_rows": partial_rows,
                **checks,
                "resize_modes": list(state.get("resize_modes", [])),
                "column_widths": list(state.get("column_widths", [])),
                "text_elide_mode": state.get("text_elide_mode"),
                "alternating_row_colors": state.get("alternating_row_colors"),
            }
            rows.append(row)
            if not all(checks.values()):
                findings.append(row)
    clipped_row_findings = [
        row for row in findings if row.get("shows_only_complete_rows") is False
    ]
    return {
        "passed": bool(rows) and not findings,
        "checked_widgets": len(rows),
        "width_tolerance_px": GEOMETRY_WIDTH_TOLERANCE_PX,
        "findings": findings,
        "clipped_row_findings": clipped_row_findings,
        "rows": rows,
        "boundary": (
            "Automated geometry smoke checks header length, viewport width, "
            "horizontal scrollbar state, table-to-content-boundary gaps, and "
            "whether visible rows are clipped at the viewport edge. Human review "
            "still decides visual polish."
        ),
    }


def _phase_tables(phase: dict[str, Any]) -> dict[str, Any]:
    """Include every table the named capture step must measure, even if absent."""
    name = phase.get("phase")
    if (
        name in DATA_IMPORT_PHASE_SCREENSHOTS
        or name == "data_interpretation_reload_recipe"
    ):
        expected: tuple[str, ...] = ("metadata", "file_pairing", "events")
    elif name in {
        "main_window_initial_state",
        "data_interpretation_apply",
        "data_interpretation_reapply_recipe",
    }:
        expected = ("dataset_table", "aggregate_info")
    else:
        expected = ()
    notes = phase.get("notes")
    tables = notes.get("ui_geometry") if isinstance(notes, dict) else None
    observed = tables if isinstance(tables, dict) else {}
    return dict.fromkeys(expected) | observed


def forbidden_visible_text(texts: list[str]) -> list[str]:
    """Return visible text entries that expose raw internal syntax."""
    offenders: list[str] = []
    for text in texts:
        normalized = str(text)
        lowered = normalized.lower()
        if (
            lowered.lstrip().startswith("request:")
            or any(marker.lower() in lowered for marker in VISIBLE_FORBIDDEN)
            or VISIBLE_TRACE_TOKEN_PATTERN.search(normalized)
            or re.search(r"\b(tool|schema|traceback)\b", lowered)
        ):
            offenders.append(normalized)
    return offenders


def _first_frame_readiness_failure(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "frame readiness is missing"
    for row in rows:
        failure = frame_readiness_failure(row.get("frame_readiness"), references=False)
        if failure:
            return f"{failure}: {row['screenshot']}"
    return ""


def _revalidate_full_window_geometry(
    payload: dict[str, Any],
    file_metadata: dict[str, dict[str, Any]],
) -> str:
    windows = {
        phase["phase"]: (phase.get("notes") or {}).get("assistant_main_window", {})
        for phase in payload.get("phases", [])
        if phase.get("phase") in ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS
    }
    for (
        phase_name,
        screenshot_key,
    ) in ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS.items():
        geometry = windows.get(phase_name, {})
        if geometry.get("screenshot") != payload["screenshots"].get(screenshot_key):
            return (
                f"full-window screenshot does not match {screenshot_key}: {phase_name}"
            )
        try:
            expected_width = int(geometry.get("window_width", 0))
            expected_height = int(geometry.get("window_height", 0))
            observed_width, observed_height = file_metadata[screenshot_key][
                "dimensions"
            ]
        except (KeyError, TypeError, ValueError):
            return f"saved full-window geometry is invalid: {phase_name}"
        if min(expected_width, expected_height, observed_width, observed_height) <= 0:
            return f"saved full-window geometry is missing: {phase_name}"
        scale_x = observed_width / expected_width
        scale_y = observed_height / expected_height
        if abs(scale_x - scale_y) > max(scale_x, scale_y) * 0.05:
            return f"saved full-window geometry does not match PNG pixels: {phase_name}"
    return ""


def validate_walkthrough_payload(
    payload: dict[str, Any], *, artifact_dir: Path | None = None
) -> tuple[bool, str]:
    """Validate the product artifact and delegate assistant contracts."""
    failure = _walkthrough_header_failure(payload) or _screenshot_manifest_failure(
        payload, artifact_dir
    )
    if failure:
        return False, failure
    try:
        failure = _observed_review_failure(payload)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False, "walkthrough phase or review evidence is malformed"
    if failure:
        return False, failure
    verified, reason = _validate_published_screenshots(payload)
    if not verified:
        return False, reason
    if "not human Windows desktop acceptance" not in payload.get("claim_boundary", ""):
        return False, "claim boundary does not distinguish human acceptance"
    return True, ""


def _walkthrough_header_failure(payload: dict[str, Any]) -> str:
    if payload.get("status") != "passed":
        return str(payload.get("failure_reason") or "status is not passed")
    if not shutdown_snapshot_is_clean(payload.get("shutdown_snapshot")):
        return "walkthrough is missing the clean terminal shutdown snapshot"
    summary = payload.get("pass_fail_summary", {})
    if not isinstance(summary, dict) or summary.get("passed") is not True:
        return "walkthrough summary did not pass"
    if summary.get("failed_checks") != []:
        return "walkthrough summary reports failed checks"
    phases = payload.get("phases")
    if not isinstance(phases, list) or not all(
        isinstance(phase, dict) for phase in phases
    ):
        return "walkthrough phase evidence is malformed"
    phase_sequence = tuple(phase.get("phase") for phase in phases)
    if phase_sequence != REQUIRED_PHASES:
        return "walkthrough phase sequence does not match the canonical order"
    return ""


def _screenshot_manifest_failure(
    payload: dict[str, Any], artifact_dir: Path | None
) -> str:
    screenshots = payload.get("screenshots")
    review = payload.get("ui_quality_review")
    if not isinstance(screenshots, dict) or not isinstance(review, dict):
        return "walkthrough screenshot manifest or ui quality review is missing"
    run = payload.get("artifact_run")
    if not isinstance(run, dict):
        return "artifact run manifest is missing"
    hashes = run.get("screenshot_sha256")
    if not isinstance(hashes, dict) or set(hashes) != set(screenshots):
        return "screenshot hash manifest is incomplete"
    if not all(isinstance(path, str) and path for path in screenshots.values()):
        return "screenshot manifest contains an invalid path"
    if artifact_dir is not None:
        published_root = artifact_dir.resolve()
        for path in screenshots.values():
            if Path(path).resolve().parent != published_root:
                return f"screenshot is outside the published run: {path}"
    rows = review.get("screenshot_review")
    if not isinstance(rows, list):
        return "saved screenshot review is missing"
    return ""


def _observed_review_failure(payload: dict[str, Any]) -> str:
    screenshots = payload["screenshots"]
    review = payload["ui_quality_review"]
    rows = review["screenshot_review"]
    frame_failure = _first_frame_readiness_failure(rows)
    if frame_failure:
        return frame_failure
    phases = payload["phases"]
    observed_review = _review_ui_observations(phases, rows, frame_failure)
    tables = observed_review["table_geometry_review"]
    if not tables["passed"] or not same_json(
        review.get("table_geometry_review"), tables
    ):
        return "table geometry review disagrees with the observed tables"
    # Tables were checked above. The input rows are verified against real PNGs below.
    for key, value in observed_review.items():
        if key in {"table_geometry_review", "screenshot_review"}:
            continue
        if not same_json(review.get(key), value):
            return f"ui quality review {key} disagrees with the observed evidence"
    hashes = payload["artifact_run"]["screenshot_sha256"]
    summary = build_pass_fail_summary(
        phases,
        screenshots,
        observed_review,
        resource_notes=payload.get("resource_notes"),
        screenshot_hashes={path: hashes[key] for key, path in screenshots.items()},
    )
    assistant_ok, assistant_reason = validate_assistant_artifact_contract(
        payload, forbidden_visible_text=forbidden_visible_text
    )
    if summary["failed_checks"]:
        return "; ".join(summary["failed_checks"])
    if not same_json(payload["pass_fail_summary"], summary):
        return "walkthrough summary disagrees with the observed evidence"
    return "" if assistant_ok else assistant_reason


def _validate_published_screenshots(payload: dict[str, Any]) -> tuple[bool, str]:
    screenshots = payload["screenshots"]
    rows = payload["ui_quality_review"]["screenshot_review"]
    file_metadata: dict[str, dict[str, Any]] = {}
    if [row["screenshot"] for row in rows] != list(screenshots):
        return False, "saved screenshot review does not match required PNG order"
    for row in rows:
        key = row["screenshot"]
        path = screenshots[key]
        screenshot_path = Path(path)
        if not screenshot_path.is_file():
            return False, f"missing screenshot file: {screenshot_path}"
        if screenshot_path.name != SCREENSHOT_NAMES.get(key):
            return False, f"screenshot filename does not match {key}: {screenshot_path}"
        metadata = inspect_screenshot_artifact(
            screenshot_path, measure_nonblank=png_frame_is_nonblank
        )
        nonblank = metadata.pop("nonblank", None)
        metadata["path"] = screenshot_path.name
        file_metadata[key] = metadata
        if payload["artifact_run"]["screenshot_sha256"][key] != metadata["sha256"]:
            return False, f"screenshot hash mismatch: {key}"
        if not metadata["readable"]:
            return False, f"invalid PNG screenshot: {key}: {metadata['error']}"
        if (
            row.get("path") != path
            or row.get("exists") is not True
            or row.get("nonblank") is not True
            or row.get("automated_review") != "nonblank"
        ):
            return False, f"saved screenshot review did not pass: {key}"
        if nonblank is not True:
            return False, f"screenshot pixel evidence did not revalidate: {key}"
    geometry_failure = _revalidate_full_window_geometry(payload, file_metadata)
    if geometry_failure:
        return False, geometry_failure
    return _validate_artifact_run_manifest(payload, file_metadata)


def _validate_artifact_run_manifest(
    payload: Mapping[str, Any],
    file_metadata: Mapping[str, dict[str, Any]],
) -> tuple[bool, str]:
    run = manifest_mapping(payload.get("artifact_run"))
    if not same_json(run.get("schema_version"), 2) or run.get("generator") != GENERATOR:
        return False, "artifact run generator/schema binding is missing"
    if payload.get("phase_sha256") != phase_digest(payload):
        return False, "walkthrough phase observations changed after capture"
    source_ok, source_reason = validate_capture_source_binding(
        run,
        repo_root=ROOT,
        refresh_source_identity=True,
        current_source_identity=None,
        artifact_name="Human-like walkthrough",
    )
    if not source_ok:
        return source_ok, source_reason

    environment = manifest_mapping(run.get("capture_environment"))
    if (
        environment.get("qt_style") != "Fusion"
        or environment.get("standard_viewport")
        != [WINDOW_SIZE.width(), WINDOW_SIZE.height()]
        or environment.get("narrow_viewport") != list(NARROW_VIEWPORT)
        or not str(environment.get("qt_platform") or "")
        or not str(environment.get("scale_factor") or "")
    ):
        return False, "artifact run environment/viewport binding is incomplete"
    if run.get("claims") != list(ARTIFACT_CLAIMS):
        return False, "artifact run claims are missing or unsupported"
    if run.get("limitations") != list(ARTIFACT_LIMITATIONS):
        return False, "artifact run limitations are missing or unsupported"

    metadata = manifest_mapping(run.get("screenshots"))
    if set(metadata) != set(file_metadata):
        return False, "artifact run screenshot metadata manifest is incomplete"
    for key, observed in file_metadata.items():
        if not same_json(metadata[key], observed):
            return False, f"artifact run screenshot metadata/hash mismatch: {key}"
    return True, ""
