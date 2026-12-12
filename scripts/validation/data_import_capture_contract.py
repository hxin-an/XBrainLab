"""Source-bound manifest contract for canonical Data Import wizard captures."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from scripts.validation.app_polish_capture_contract import (
    SCHEMA_VERSION,
    build_source_bound_capture_session,
    selected_capture_surfaces,
    validate_capture_provenance,
    validate_source_bound_screenshot,
)
from scripts.validation.capture_artifacts import (
    inspect_screenshot_artifact,
)

ARTIFACT_TYPE = "xbrainlab.data_import_wizard_steps"
MANIFEST_NAME = "data-import-wizard-steps-evidence.json"
GENERATOR = "scripts/validation/capture_data_import_wizard_steps.py"
DEFAULT_MAX_AGE = timedelta(hours=24)

# Independent of the live wizard so a changed label fails both capture paths.
DATA_IMPORT_STEP_TITLES = (
    "Choose EEG Data",
    "Load Labels",
    "Review Metadata",
    "Match Labels",
    "Review and Import",
)
_COMPACT_STEP_TITLES = (
    "EEG",
    "Labels",
    "Details",
    "Match",
    "Review",
)
WIZARD_STEP_TEXT = tuple(
    f"{index}. {title}" for index, title in enumerate(DATA_IMPORT_STEP_TITLES, 1)
)
WIZARD_COMPACT_STEP_TEXT = tuple(
    f"{index}. {title}" for index, title in enumerate(_COMPACT_STEP_TITLES, 1)
)


def next_step_action(step_title: str) -> str | None:
    """Return the expected Next label, or None on the final review page."""
    next_index = DATA_IMPORT_STEP_TITLES.index(step_title) + 1
    if next_index == len(DATA_IMPORT_STEP_TITLES):
        return None
    return f"Next: {DATA_IMPORT_STEP_TITLES[next_index]}"


def build_data_import_capture_manifest(
    output_dir: Path,
    *,
    expected_surfaces: Sequence[str],
    selected_surfaces: Sequence[str],
    source_identity: Mapping[str, Any],
    source_identity_at_start: Mapping[str, Any] | None,
    capture_started_at: datetime,
    generated_at: datetime,
    qt_platform: str,
    session_id: str,
) -> dict[str, Any]:
    """Build one complete-or-explicitly-partial Data Import capture manifest."""
    root = output_dir.expanduser().resolve()
    expected = list(dict.fromkeys(map(str, expected_surfaces)))
    selected = list(dict.fromkeys(map(str, selected_surfaces)))
    completed_at = generated_at.astimezone(UTC)
    return {
        "schema_version": SCHEMA_VERSION,
        "artifact_type": ARTIFACT_TYPE,
        "generator": GENERATOR,
        "generated_at_utc": completed_at.isoformat(),
        "capture_environment": {
            "qt_platform": str(qt_platform),
            "capture_kind": "xcb_native_window",
            "qt_style": "Fusion",
        },
        "capture_scope": {
            "expected_surfaces": expected,
            "selected_surfaces": selected,
            "complete": selected == expected,
        },
        "capture_session": build_source_bound_capture_session(
            source_identity=source_identity,
            source_identity_at_start=source_identity_at_start,
            capture_started_at=capture_started_at,
            completed_at=completed_at,
            session_id=session_id,
        ),
        "source_identity": dict(source_identity),
        "screenshots": {
            filename: _screenshot_metadata(root, filename) for filename in selected
        },
        "claim_boundary": (
            "Automated xcb Data Import capture evidence; not human Windows desktop "
            "acceptance."
        ),
    }


def load_data_import_capture_manifest(output_dir: Path) -> dict[str, Any]:
    value = json.loads((output_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Data Import capture manifest root must be a JSON object.")
    return value


def validate_data_import_capture_manifest(
    payload: Mapping[str, Any],
    *,
    output_dir: Path,
    expected_surfaces: Sequence[str],
    require_complete: bool = True,
    max_age: timedelta | None = DEFAULT_MAX_AGE,
    now: datetime | None = None,
    refresh_source_identity: bool = True,
    current_source_identity: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Reject stale source, partial canonical, or tampered Data Import evidence."""
    if payload.get("schema_version") != SCHEMA_VERSION:
        return False, "Data Import capture schema version is missing or unsupported."
    if payload.get("artifact_type") != ARTIFACT_TYPE:
        return False, "Artifact is not Data Import wizard capture evidence."
    if payload.get("generator") != GENERATOR:
        return (
            False,
            "Data Import capture generator identity is missing or unsupported.",
        )
    environment = _mapping(payload.get("capture_environment"))
    if (
        environment.get("capture_kind") != "xcb_native_window"
        or environment.get("qt_style") != "Fusion"
        or not str(environment.get("qt_platform") or "")
    ):
        return False, "Data Import capture environment is incomplete."

    ok, reason = validate_capture_provenance(
        payload,
        artifact_name="Data Import capture",
        now=now,
        max_age=max_age,
        refresh_source_identity=refresh_source_identity,
        current_source_identity=current_source_identity,
    )
    if not ok:
        return ok, reason
    selected, reason = selected_capture_surfaces(
        payload.get("capture_scope"),
        expected_surfaces,
        require_complete=require_complete,
        artifact_name="Data Import",
    )
    if reason:
        return False, reason

    screenshots = _mapping(payload.get("screenshots"))
    if set(screenshots) != set(selected):
        return (
            False,
            "Data Import screenshot manifest does not match selected surfaces.",
        )
    root = output_dir.expanduser().resolve()
    for filename in selected:
        ok, reason = validate_source_bound_screenshot(
            root,
            filename,
            screenshots.get(filename),
            artifact_name="Data Import capture",
        )
        if not ok:
            return ok, reason
    if "not human Windows desktop acceptance" not in str(
        payload.get("claim_boundary") or ""
    ):
        return (
            False,
            "Data Import capture claim boundary does not exclude human acceptance.",
        )
    return True, ""


def _screenshot_metadata(root: Path, filename: str) -> dict[str, Any]:
    metadata = inspect_screenshot_artifact(root / filename)
    metadata["path"] = filename
    return metadata


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}
