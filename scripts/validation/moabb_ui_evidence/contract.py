"""Fail-closed manifest contract for MOABB Qt journey captures."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from scripts.dev.evidence_io import source_file_digests, write_json_atomic
from scripts.validation.moabb_user_journeys.registry import (
    REPO_ROOT,
    SUPPORTED_CHECKSUMS,
)

SCHEMA_VERSION = "1.0.0"
ARTIFACT_TYPE = "xbrainlab.moabb_qt_user_journey_capture"
GENERATOR = "python -m scripts.validation.moabb_ui_evidence"
MANIFEST_NAME = "qt-capture-manifest.json"
REQUIRED_DATASET_IDS = (
    "ofner2017-mi-gdf",
    "physionetmi-edf-run-semantics",
    "lee2021mobile-erp-brainvision",
)
REQUIRED_STAGES = ("import_review", "evaluation", "saliency")
PROMOTED_STAGE_STATUSES = {"observed", "bounded"}
_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_HEX_GIT = re.compile(r"^[0-9a-f]{40,64}$")


def require_build_output_path(
    path: Path,
    *,
    repo_root: Path = REPO_ROOT,
) -> Path:
    """Return a resolved output path only when it is inside repo ``build/``."""
    root = repo_root.expanduser().resolve()
    build_root = (root / "build").resolve()
    resolved = path.expanduser()
    if not resolved.is_absolute():
        resolved = root / resolved
    resolved = resolved.resolve()
    if not resolved.is_relative_to(build_root) or resolved == build_root:
        raise ValueError(
            f"MOABB UI evidence output must be inside repo build/: {resolved}"
        )
    return resolved


def dataset_revision(dataset: Mapping[str, Any]) -> str:
    """Hash one registry dataset entry as its immutable route revision."""
    encoded = json.dumps(
        dataset,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _capture_status(
    rows: Sequence[Mapping[str, Any]], *, eligible: bool, has_failures: bool
) -> str:
    if has_failures and not any(_has_promoted_stage(item) for item in rows):
        return "failed"
    return "completed" if eligible else "partial"


def build_capture_manifest(
    *,
    run_id: str,
    registry_sha256: str,
    registry_profile: str,
    plan_id: str,
    application_source: Mapping[str, Any],
    application_source_at_start: Mapping[str, Any] | None = None,
    qt_platform: str,
    datasets: Sequence[Mapping[str, Any]],
    failures: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build a manifest whose publication ceiling is derived from stage evidence."""
    timestamp = datetime.now(UTC).isoformat()
    dataset_rows = [dict(item) for item in datasets]
    start_digest = (application_source_at_start or application_source).get(
        "source_digest"
    )
    end_digest = application_source.get("source_digest")
    source_stable = bool(start_digest and start_digest == end_digest)
    capture_session = {
        "source_digest_at_start": str(start_digest or ""),
        "source_digest_at_completion": str(end_digest or ""),
        "source_identity_stable": source_stable,
    }
    qualification = _qualification(
        dataset_rows,
        source_identity_stable=source_stable,
        application_source_clean=application_source.get("dirty") is False,
    )
    status = _capture_status(
        dataset_rows, eligible=qualification["eligible"], has_failures=bool(failures)
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "artifact_type": ARTIFACT_TYPE,
        "generator": GENERATOR,
        "run_id": str(run_id),
        "status": status,
        "started_at_utc": timestamp,
        "completed_at_utc": timestamp,
        "registry": {
            "profile_id": str(registry_profile),
            "sha256": str(registry_sha256),
        },
        "plan_id": str(plan_id),
        "application_source": dict(application_source),
        "capture_session": capture_session,
        "capture_environment": {
            "qt_platform": str(qt_platform),
            "capture_kind": "qt_product_widget",
        },
        "datasets": dataset_rows,
        "site_qualification": qualification,
        "failures": [dict(item) for item in failures],
        "claim_boundary": [
            "Bounded screenshots show automated Qt state backed by ApplicationService.",
            "Smoke-profile captures do not establish model quality.",
            "Automated Qt capture is not human Windows desktop acceptance.",
        ],
    }


def write_capture_manifest(output_dir: Path, payload: Mapping[str, Any]) -> Path:
    """Write the capture manifest atomically after referenced files exist."""
    root = require_build_output_path(output_dir)
    destination = root / MANIFEST_NAME
    write_json_atomic(destination, payload)
    return destination


class CaptureMeasurements:
    """Measurements confined to a single publication review."""

    def __init__(self) -> None:
        self.executions: dict[tuple[Path, str], dict[str, Any]] = {}
        self.screenshots: dict[Path, str] = {}
        self._sources: dict[tuple[Path, str], tuple[int, str, str]] = {}
        self._versions: dict[Path, tuple[int, ...]] = {}

    def observe(self, path: Path) -> None:
        stat = path.stat()
        version = (
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )
        if path.is_symlink():
            raise ValueError(f"file is a symlink: {path}")
        if self._versions.setdefault(path, version) != version:
            raise ValueError(f"file changed during capture validation: {path}")

    def verify_unchanged(self) -> None:
        for path in self._versions:
            self.observe(path)

    def source(self, path: Path, algorithm: str) -> tuple[int, str, str]:
        if algorithm not in SUPPORTED_CHECKSUMS:
            raise ValueError("source checksum algorithm is unsupported")
        self.observe(path)
        key = (path, algorithm)
        if key not in self._sources:
            self._sources[key] = source_file_digests(path, algorithm)
        return self._sources[key]


def validate_capture_manifest(
    payload: Mapping[str, Any],
    *,
    output_dir: Path,
) -> tuple[bool, str]:
    """Validate exact sources, Qt screenshots, and derived site qualification."""
    measured, reason = measure_capture_manifest(payload, output_dir=output_dir)
    return measured is not None, reason


def measure_capture_manifest(
    payload: Mapping[str, Any], *, output_dir: Path
) -> tuple[CaptureMeasurements | None, str]:
    """Expose only the files validated together in this invocation."""
    measurements = CaptureMeasurements()
    if reason := _manifest_header_error(payload):
        return None, reason

    rows = payload.get("datasets")
    if not isinstance(rows, list) or not all(
        isinstance(item, Mapping) for item in rows
    ):
        return None, "MOABB Qt dataset evidence list is invalid."
    observed_ids = [str(item.get("dataset_id") or "") for item in rows]
    if observed_ids != list(REQUIRED_DATASET_IDS):
        return None, "MOABB Qt evidence does not cover the exact dataset inventory."
    root = output_dir.expanduser().resolve()
    try:
        for item in rows:
            if reason := _dataset_error(item, root=root, measurements=measurements):
                return None, reason
        measurements.verify_unchanged()
    except (OSError, ValueError) as exc:
        return None, str(exc)

    app_source = _mapping(payload.get("application_source"))
    capture_session = _mapping(payload.get("capture_session"))
    source_stable = bool(
        capture_session.get("source_identity_stable") is True
        and capture_session.get("source_digest_at_start")
        == capture_session.get("source_digest_at_completion")
        == app_source.get("source_digest")
    )
    expected_qualification = _qualification(
        rows,
        source_identity_stable=source_stable,
        application_source_clean=app_source.get("dirty") is False,
    )
    if payload.get("site_qualification") != expected_qualification:
        if _contains_unverified_placeholder(rows):
            return None, "UNVERIFIED placeholders can never qualify the user site."
        return None, "MOABB Qt site qualification is inconsistent with evidence."
    failures = payload.get("failures")
    expected_status = _capture_status(
        rows,
        eligible=expected_qualification["eligible"],
        has_failures=isinstance(failures, list) and bool(failures),
    )
    if payload.get("status") != expected_status:
        return None, "MOABB Qt aggregate status is inconsistent with evidence."
    return measurements, ""


def _manifest_header_error(payload: Mapping[str, Any]) -> str | None:
    if payload.get("schema_version") != SCHEMA_VERSION:
        return "MOABB Qt evidence schema version is unsupported."
    if payload.get("artifact_type") != ARTIFACT_TYPE:
        return "Artifact is not MOABB Qt user-journey evidence."
    if payload.get("generator") != GENERATOR:
        return "MOABB Qt evidence generator identity is unsupported."
    if not str(payload.get("run_id") or "").strip():
        return "MOABB Qt evidence run id is missing."
    registry = _mapping(payload.get("registry"))
    if not str(registry.get("profile_id") or "") or not _HEX_SHA256.fullmatch(
        str(registry.get("sha256") or "")
    ):
        return "MOABB Qt evidence registry identity is invalid."
    if not str(payload.get("plan_id") or ""):
        return "MOABB Qt evidence plan identity is missing."
    app_source = _mapping(payload.get("application_source"))
    if not _HEX_GIT.fullmatch(str(app_source.get("commit_sha") or "")) or not (
        _HEX_SHA256.fullmatch(str(app_source.get("source_digest") or ""))
    ):
        return "MOABB Qt evidence application source identity is invalid."
    if not isinstance(app_source.get("dirty"), bool):
        return "MOABB Qt evidence dirty-source state is invalid."
    capture_session = _mapping(payload.get("capture_session"))
    if not all(
        _HEX_SHA256.fullmatch(str(capture_session.get(field) or ""))
        for field in ("source_digest_at_start", "source_digest_at_completion")
    ):
        return "MOABB Qt capture source binding is invalid."
    environment = _mapping(payload.get("capture_environment"))
    if environment.get("capture_kind") != "qt_product_widget" or not str(
        environment.get("qt_platform") or ""
    ):
        return "MOABB Qt capture environment is incomplete."

    return None


def _dataset_error(
    item: Mapping[str, Any],
    *,
    root: Path,
    measurements: CaptureMeasurements,
) -> str | None:
    dataset_id = str(item.get("dataset_id") or "")
    if not _HEX_SHA256.fullmatch(str(item.get("dataset_revision") or "")):
        return f"{dataset_id}: dataset revision is invalid."
    exact_source = _mapping(item.get("exact_source"))
    if exact_source.get("status") != "verified" or not str(
        exact_source.get("plan_id") or ""
    ):
        return f"{dataset_id}: exact-source evidence is not verified."
    files = exact_source.get("files")
    if not isinstance(files, list) or not files:
        return f"{dataset_id}: exact-source evidence has no files."
    for source in files:
        if reason := _source_file_error(source, measurements):
            return f"{dataset_id}: exact-source {reason}"

    execution = _mapping(item.get("execution"))
    execution_status = str(execution.get("status") or "")
    if execution_status not in {"completed", "failed", "not_run", "pending"}:
        return f"{dataset_id}: execution status is invalid."
    if execution_status in {"completed", "failed"}:
        if reason := _execution_error(execution, root=root, measurements=measurements):
            return f"{dataset_id}: {reason}"

    stages = _mapping(item.get("stages"))
    if set(stages) != set(REQUIRED_STAGES):
        return f"{dataset_id}: capture stages are incomplete."
    for name in REQUIRED_STAGES:
        if issue := _stage_error(
            dataset_id,
            name,
            _mapping(stages[name]),
            root=root,
            measurements=measurements,
        ):
            return issue
    return None


def _stage_error(
    dataset_id: str,
    name: str,
    stage: Mapping[str, Any],
    *,
    root: Path,
    measurements: CaptureMeasurements,
) -> str | None:
    status = str(stage.get("status") or "")
    if status not in {*PROMOTED_STAGE_STATUSES, "unverified"}:
        if status.upper() == "UNVERIFIED":
            return "UNVERIFIED placeholders can never qualify the user site."
        return f"{dataset_id}: {name} status is invalid."

    commands = None
    screenshot = _mapping(stage.get("screenshot"))
    if status == "unverified":
        if stage.get("placeholder"):
            if stage.get("label") != "UNVERIFIED":
                return f"{dataset_id}: placeholder is not labeled UNVERIFIED."
        elif stage.get("screenshot"):
            return f"{dataset_id}: unverified stage exposes evidence."
    else:
        commands = stage.get("application_service_commands")
        if not isinstance(commands, list) or not all(
            isinstance(command, str) and command for command in commands
        ):
            return f"{dataset_id}: {name} has no ApplicationService trace."

    if screenshot or status != "unverified":
        if issue := _screenshot_error(screenshot, root=root, measurements=measurements):
            return f"{dataset_id}: {name} {issue}"
    if commands is None:
        if not str(stage.get("reason") or ""):
            return f"{dataset_id}: unverified stage has no limitation."
    elif issue := _product_facts_error(name, stage, commands):
        return f"{dataset_id}: {issue}"
    return None


def _execution_error(
    execution: Mapping[str, Any],
    *,
    root: Path,
    measurements: CaptureMeasurements,
) -> str | None:
    relative = Path(str(execution.get("evidence_path") or ""))
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        return "journey evidence path is not canonical."
    path = (root / relative).resolve()
    digest = str(execution.get("evidence_sha256") or "")
    if not path.is_relative_to(root) or not path.is_file():
        return "journey evidence file is missing."
    measurements.observe(root / relative)
    try:
        content = path.read_bytes()
        if (
            not _HEX_SHA256.fullmatch(digest)
            or hashlib.sha256(content).hexdigest() != digest
        ):
            return "journey evidence hash does not match."
        payload = json.loads(content.decode("utf-8"))
    except (OSError, ValueError):
        return "journey evidence file is unreadable."
    if not isinstance(payload, dict):
        return "journey evidence root is invalid."
    measurements.executions[path, digest] = payload
    return None


def _product_facts_error(
    stage_name: str,
    stage: Mapping[str, Any],
    commands: Sequence[str],
) -> str | None:
    if stage_name == "import_review":
        expected = {
            "scan_source",
            "preview_interpretation",
            "validate_interpretation",
        }
        if not expected.issubset(commands):
            return "import/review command trace is incomplete."
        if not _mapping(stage.get("application_state")):
            return "import/review ApplicationService state is missing."
        return None
    if stage_name == "evaluation":
        if "evaluate" not in commands:
            return "evaluation command trace is incomplete."
        expected_labels = _string_list(stage.get("expected_class_labels"))
        observed_labels = _string_list(stage.get("observed_class_labels"))
        if (
            stage.get("split") != "test"
            or not _positive_int(stage.get("sample_count"))
            or not _positive_int(stage.get("class_count"))
            or not expected_labels
            or not observed_labels
            or not isinstance(stage.get("route_semantics_match"), bool)
        ):
            return "evaluation held-out render facts are incomplete."
        if stage["route_semantics_match"] != (
            set(expected_labels) == set(observed_labels)
        ):
            return "evaluation route semantics contradict recorded class labels."
        return None
    if "saliency" not in commands:
        return "saliency command trace is incomplete."
    render = _mapping(stage.get("render_evidence"))
    if (
        not str(stage.get("method") or "")
        or not str(stage.get("source_split") or "")
        or not isinstance(stage.get("route_semantics_match"), bool)
        or not _positive_int(render.get("axes_count"))
        or not _positive_int(render.get("image_count"))
        or render.get("canvas_visible") is not True
        or not str(render.get("explanation_context") or "")
    ):
        return "saliency product render facts are incomplete."
    return None


def _source_file_error(value: object, measurements: CaptureMeasurements) -> str | None:
    source = _mapping(value)
    path = Path(str(source.get("path") or "")).expanduser()
    if not path.is_absolute() or not path.is_file():
        return "file is missing."
    expected_size = source.get("size_bytes")
    expected_sha = str(source.get("sha256") or "")
    if isinstance(expected_size, bool) or not isinstance(expected_size, int):
        return "size is invalid."
    if path.stat().st_size != expected_size:
        return "size no longer matches."
    checksum = _mapping(source.get("expected_checksum"))
    if not str(checksum.get("algorithm") or "") or not str(checksum.get("value") or ""):
        return "declared checksum is missing."
    if not str(source.get("url") or "").startswith("https://"):
        return "source URL is invalid."
    _, digest, _ = measurements.source(path, str(checksum["algorithm"]).casefold())
    if not _HEX_SHA256.fullmatch(expected_sha) or digest != expected_sha:
        return "hash no longer matches."
    return None


def _screenshot_error(
    value: Mapping[str, Any],
    *,
    root: Path,
    measurements: CaptureMeasurements,
) -> str | None:
    from PIL import Image

    relative = Path(str(value.get("path") or ""))
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        return "screenshot path is not canonical."
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return "screenshot is missing."
    measurements.observe(root / relative)
    content = path.read_bytes()
    if int(value.get("size_bytes") or 0) != len(content):
        return "screenshot size does not match."
    digest = str(value.get("sha256") or "")
    if (
        not _HEX_SHA256.fullmatch(digest)
        or hashlib.sha256(content).hexdigest() != digest
    ):
        return "screenshot hash does not match."
    try:
        with Image.open(BytesIO(content)) as image:
            dimensions = [int(image.width), int(image.height)]
            image_format = str(image.format or "")
            image.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return "screenshot is unreadable."
    if value.get("dimensions") != dimensions or value.get("format") != image_format:
        return "screenshot decode metadata does not match."
    measurements.screenshots[path] = digest
    return None


def _qualification(
    datasets: Sequence[Mapping[str, Any]],
    *,
    source_identity_stable: bool = True,
    application_source_clean: bool = True,
) -> dict[str, Any]:
    reasons: list[str] = []
    if not source_identity_stable:
        reasons.append("application_source_changed_during_capture")
    if not application_source_clean:
        reasons.append("application_source_dirty")
    expected_ids = list(REQUIRED_DATASET_IDS)
    observed_ids = [str(item.get("dataset_id") or "") for item in datasets]
    if observed_ids != expected_ids:
        reasons.append("dataset_inventory_incomplete")
    for item in datasets:
        dataset_id = str(item.get("dataset_id") or "unknown")
        exact_source = _mapping(item.get("exact_source"))
        if exact_source.get("status") != "verified" or not exact_source.get("files"):
            reasons.append(f"{dataset_id}:exact_source_unverified")
        stages = _mapping(item.get("stages"))
        for stage_name in REQUIRED_STAGES:
            stage = _mapping(stages.get(stage_name))
            if (
                stage.get("status") not in PROMOTED_STAGE_STATUSES
                or not stage.get("screenshot")
                or stage.get("placeholder")
            ):
                reasons.append(f"{dataset_id}:{stage_name}_unverified")
            elif (
                stage_name in {"evaluation", "saliency"}
                and stage.get("route_semantics_match") is not True
            ):
                reasons.append(f"{dataset_id}:{stage_name}_route_semantics_mismatch")
        execution = _mapping(item.get("execution"))
        if execution.get("status") != "completed":
            reasons.append(f"{dataset_id}:execution_incomplete")
    reasons = list(dict.fromkeys(reasons))
    return {
        "eligible": not reasons,
        "publication_status_ceiling": "bounded" if not reasons else "unverified",
        "reason_codes": reasons,
    }


def _has_promoted_stage(item: Mapping[str, Any]) -> bool:
    return any(
        _mapping(stage).get("status") in PROMOTED_STAGE_STATUSES
        for stage in _mapping(item.get("stages")).values()
    )


def _contains_unverified_placeholder(
    datasets: Sequence[Mapping[str, Any]],
) -> bool:
    return any(
        bool(_mapping(stage).get("placeholder"))
        for item in datasets
        for stage in _mapping(item.get("stages")).values()
    )


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        return []
    return list(value)


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}
