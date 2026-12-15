"""Source, inventory and PNG checks shared across independent UI captures."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from PIL import Image

from scripts.validation.capture_artifacts import (
    ROOT,
    inspect_screenshot_artifact,
    screenshot_manifest,
    validate_source_identity,
)

SCHEMA_VERSION = 5
DEFAULT_MAX_AGE = timedelta(hours=24)
_FUTURE_TOLERANCE = timedelta(minutes=5)
_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
SCREENSHOT_FIELDS = (
    "path",
    "exists",
    "readable",
    "byte_size",
    "sha256",
    "dimensions",
    "format",
)


@dataclass(frozen=True)
class SurfaceManifest:
    """The fixed properties of one capture format, shared by its writer and reader."""

    name: str
    filename: str
    artifact_type: str
    generator: str
    environment: Mapping[str, str]
    claim: str

    def load(self, output_dir: Path) -> dict[str, Any]:
        value = json.loads((output_dir / self.filename).read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError(f"{self.name} manifest root must be a JSON object.")
        return value

    def build(
        self,
        output_dir: Path,
        *,
        expected_surfaces: Sequence[str],
        selected_surfaces: Sequence[str],
        source_identity: Mapping[str, Any],
        source_identity_at_start: Mapping[str, Any] | None,
        capture_started_at: datetime,
        generated_at: datetime,
        qt_platform: str,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        expected = list(dict.fromkeys(expected_surfaces))
        selected = list(dict.fromkeys(selected_surfaces))
        completed = generated_at.astimezone(UTC)
        return {
            "schema_version": SCHEMA_VERSION,
            "artifact_type": self.artifact_type,
            "generator": self.generator,
            "generated_at_utc": completed.isoformat(),
            "capture_environment": {"qt_platform": qt_platform, **self.environment},
            "capture_scope": {
                "expected_surfaces": expected,
                "selected_surfaces": selected,
                "complete": expected == selected,
            },
            "capture_session": build_source_bound_capture_session(
                source_identity=source_identity,
                source_identity_at_start=source_identity_at_start,
                capture_started_at=capture_started_at,
                completed_at=completed,
                session_id=session_id,
            ),
            "source_identity": dict(source_identity),
            "screenshots": screenshot_manifest(
                output_dir.expanduser().resolve(), selected
            ),
            "claim_boundary": f"{self.claim}; not human Windows desktop acceptance.",
        }

    def validate(
        self,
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
        if (
            type(payload.get("schema_version")) is not int
            or payload["schema_version"] != SCHEMA_VERSION
        ):
            return False, f"{self.name} schema version is missing or unsupported."
        if (
            payload.get("artifact_type") != self.artifact_type
            or payload.get("generator") != self.generator
        ):
            return (
                False,
                f"{self.name} artifact type or generator is missing or unsupported.",
            )
        environment = manifest_mapping(payload.get("capture_environment"))
        if not environment.get("qt_platform") or any(
            environment.get(key) != value for key, value in self.environment.items()
        ):
            return False, f"{self.name} capture environment or theme is incomplete."
        ok, reason = validate_capture_provenance(
            payload,
            artifact_name=self.name,
            now=now,
            max_age=max_age,
            refresh_source_identity=refresh_source_identity,
            current_source_identity=current_source_identity,
        )
        if not ok:
            return False, reason
        selected, reason = selected_capture_surfaces(
            payload.get("capture_scope"),
            expected_surfaces,
            require_complete=require_complete,
            artifact_name=self.name,
        )
        if reason:
            return False, reason
        if "not human Windows desktop acceptance" not in str(
            payload.get("claim_boundary") or ""
        ):
            return (
                False,
                f"{self.name} claim boundary does not exclude human acceptance.",
            )
        return validate_screenshots(
            output_dir, payload.get("screenshots"), selected, self.name
        )


def validate_screenshots(
    output_dir: Path,
    value: object,
    filenames: Sequence[str],
    name: str,
    *,
    check_pixels: Mapping[str, Callable[[Image.Image], bool]] | None = None,
) -> tuple[bool, str]:
    screenshots = manifest_mapping(value)
    if screenshots.keys() != set(filenames):
        return False, f"{name} screenshot manifest does not match selected surfaces."
    root = output_dir.expanduser().resolve()
    for filename in filenames:
        ok, reason = validate_source_bound_screenshot(
            root,
            filename,
            screenshots[filename],
            artifact_name=name,
            check_pixels=check_pixels.get(filename) if check_pixels else None,
        )
        if not ok:
            return False, reason
    return True, ""


def selected_capture_surfaces(
    scope: object,
    expected_surfaces: Sequence[str],
    *,
    require_complete: bool,
    artifact_name: str,
) -> tuple[list[str], str]:
    declaration = manifest_mapping(scope)
    expected = manifest_strings(declaration.get("expected_surfaces"))
    selected = manifest_strings(declaration.get("selected_surfaces"))
    if expected != list(dict.fromkeys(map(str, expected_surfaces))):
        return (
            [],
            f"{artifact_name} expected surfaces do not match the canonical surface inventory.",
        )
    if not expected:
        return [], f"{artifact_name} expected surface list is missing."
    if not selected or len(selected) != len(set(selected)):
        return [], f"{artifact_name} selected surface list is missing or duplicated."
    if any(name not in expected for name in selected):
        return (
            [],
            f"{artifact_name} selected surfaces are outside the capture contract.",
        )
    complete = selected == expected
    if declaration.get("complete") is not complete:
        return [], f"{artifact_name} capture completeness flag is inconsistent."
    if require_complete and not complete:
        return (
            [],
            f"{artifact_name} evidence is a partial capture, not current evidence.",
        )
    return selected, ""


def validate_capture_provenance(
    payload: Mapping[str, Any],
    *,
    artifact_name: str,
    now: datetime | None,
    max_age: timedelta | None,
    refresh_source_identity: bool,
    current_source_identity: Mapping[str, Any] | None,
) -> tuple[bool, str]:
    if refresh_source_identity and current_source_identity is not None:
        return False, "Current source identity override cannot bypass refresh."
    if not refresh_source_identity and current_source_identity is None:
        return False, "Disabled source refresh requires an explicit current identity."
    timestamp = str(payload.get("generated_at_utc") or "")
    if not timestamp:
        return False, f"{artifact_name} UTC timestamp is missing."
    try:
        generated_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return False, f"{artifact_name} UTC timestamp is invalid."
    if generated_at.tzinfo is None or generated_at.utcoffset() != timedelta(0):
        return False, f"{artifact_name} timestamp is not UTC."
    current = (now or datetime.now(UTC)).astimezone(UTC)
    if generated_at > current + _FUTURE_TOLERANCE:
        return False, f"{artifact_name} timestamp is implausibly in the future."
    if max_age is not None and current - generated_at > max_age:
        return False, f"{artifact_name} evidence timestamp is stale."
    return validate_capture_source_binding(
        payload,
        repo_root=ROOT,
        artifact_name=artifact_name,
        refresh_source_identity=refresh_source_identity,
        current_source_identity=current_source_identity,
    )


def validate_capture_source_binding(
    payload: Mapping[str, Any],
    *,
    repo_root: Path,
    artifact_name: str,
    refresh_source_identity: bool,
    current_source_identity: Mapping[str, Any] | None,
) -> tuple[bool, str]:
    """Check the recorded checkout and capture interval independently of age policy."""
    ok, reason = validate_source_identity(
        payload.get("source_identity"),
        expected_repo_root=repo_root,
        refresh=refresh_source_identity,
        current_identity=current_source_identity,
        artifact_name=artifact_name,
    )
    if not ok:
        return ok, reason
    return validate_source_bound_capture_session(
        payload.get("capture_session"),
        generated_at=payload.get("generated_at_utc"),
        source_identity=payload.get("source_identity"),
        artifact_name=artifact_name,
    )


def build_source_bound_capture_session(
    *,
    source_identity: Mapping[str, Any],
    source_identity_at_start: Mapping[str, Any] | None,
    capture_started_at: datetime,
    completed_at: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Build the shared source-stability binding used by capture manifests."""
    starting_identity = dict(source_identity_at_start or source_identity)
    starting_digest = str(starting_identity.get("source_digest") or "")
    completion_digest = str(source_identity.get("source_digest") or "")
    if not starting_digest or starting_digest != completion_digest:
        raise RuntimeError("Product source changed during capture; discard this run.")
    session: dict[str, Any] = {
        "started_at_utc": capture_started_at.astimezone(UTC).isoformat(),
        "completed_at_utc": completed_at.astimezone(UTC).isoformat(),
        "source_digest_at_start": starting_digest,
        "source_digest_at_completion": completion_digest,
        "source_identity_stable": True,
    }
    if session_id:
        session["session_id"] = session_id
    return session


def validate_source_bound_capture_session(
    value: object,
    *,
    generated_at: object,
    source_identity: object,
    artifact_name: str,
) -> tuple[bool, str]:
    session = manifest_mapping(value)
    required = {
        "started_at_utc",
        "completed_at_utc",
        "source_digest_at_start",
        "source_digest_at_completion",
        "source_identity_stable",
    }
    if not required <= set(session):
        return False, f"{artifact_name} capture completion binding is incomplete."
    try:
        started = datetime.fromisoformat(
            str(session.get("started_at_utc") or "").replace("Z", "+00:00")
        )
        completed = datetime.fromisoformat(
            str(session.get("completed_at_utc") or "").replace("Z", "+00:00")
        )
        generated = datetime.fromisoformat(
            str(generated_at or "").replace("Z", "+00:00")
        )
    except ValueError:
        return False, f"{artifact_name} capture completion timestamps are invalid."
    if (
        any(
            stamp.utcoffset() != timedelta(0)
            for stamp in (started, completed, generated)
        )
        or started > completed
        or completed != generated
    ):
        return False, f"{artifact_name} capture completion timestamps are inconsistent."

    identity_digest = str(manifest_mapping(source_identity).get("source_digest") or "")
    start_digest = str(session.get("source_digest_at_start") or "")
    completion_digest = str(session.get("source_digest_at_completion") or "")
    if (
        session.get("source_identity_stable") is not True
        or not _HEX_SHA256.fullmatch(start_digest)
        or start_digest != completion_digest
        or completion_digest != identity_digest
    ):
        return (
            False,
            f"{artifact_name} capture completion is not bound to one source identity.",
        )
    return True, ""


def validate_source_bound_screenshot(
    root: Path,
    filename: str,
    value: object,
    *,
    artifact_name: str,
    check_pixels: Callable[[Image.Image], bool] | None = None,
) -> tuple[bool, str]:
    metadata = manifest_mapping(value)
    if not metadata:
        return False, f"{artifact_name} screenshot metadata is missing: {filename}."
    missing = [field for field in SCREENSHOT_FIELDS if field not in metadata]
    if missing:
        return False, f"{artifact_name} screenshot metadata is incomplete: {filename}."
    relative = Path(str(metadata.get("path") or ""))
    if (
        relative.is_absolute()
        or relative != Path(filename)
        or relative.name != filename
    ):
        return False, f"{artifact_name} screenshot path is not canonical: {filename}."
    observed = inspect_screenshot_artifact(
        root / relative, measure_nonblank=check_pixels
    )
    observed["path"] = filename
    for field in SCREENSHOT_FIELDS:
        if (
            type(metadata[field]) is not type(observed[field])
            or metadata[field] != observed[field]
        ):
            return (
                False,
                f"{artifact_name} screenshot metadata/hash mismatch: {filename} ({field}).",
            )
    if not observed["readable"] or observed["format"] != "PNG":
        return False, f"{artifact_name} screenshot must be a readable PNG: {filename}."
    if not all(type(n) is int for n in metadata["dimensions"]):
        return False, f"{artifact_name} screenshot dimensions are invalid: {filename}."
    if check_pixels and observed.get("nonblank") is not True:
        return False, f"{artifact_name} screenshot pixel evidence mismatch: {filename}."
    return True, ""


def manifest_mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def manifest_strings(value: object) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return [str(item) for item in value]
