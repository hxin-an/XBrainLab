#!/usr/bin/env python3
"""Run the ChatPanel visual gate in isolated Qt scale-factor subprocesses."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, TypeGuard

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from scripts.validation.capture_artifacts import (
    collect_source_identity,
    dpi_scale,
    dpi_scale_label,
    matches_dpi_scales,
    qt_physical_dimension,
    replace_capture_directory,
    screenshot_manifest,
    write_capture_manifest,
)
from scripts.validation.capture_manifest import (
    build_source_bound_capture_session,
    validate_capture_source_binding,
    validate_screenshots,
)
from scripts.validation.chatpanel_capture_contract import (
    DPI_CONTENT_REGIONS,
    DPI_CONTENT_SCREENSHOTS,
    DPI_CONTENT_WIDTHS,
    FIRST_PAINT_SCREEN_FILES,
    FULL_WINDOW_CHECKS,
    FULL_WINDOW_DOCK_SCREENSHOTS,
    capture_passed,
    image_content_evidence,
    render_content_passed,
)

CAPTURE_SCRIPT = ROOT / "scripts/validation/capture_chatpanel_ui_ux_walkthrough.py"
GENERATOR = "scripts/validation/run_chatpanel_ui_dpi_gate.py"
MANIFEST_NAME = "dpi-gate.json"
REQUIRED_QT_SCALE_FACTORS = (1.0, 1.25, 1.5)
NARROW_CROP_SCREENSHOTS = (
    "responsive-320-idle.png",
    "narrow-message-content-boundaries.png",
)
_DPI_WIDTHS = dict(zip(DPI_CONTENT_SCREENSHOTS, DPI_CONTENT_WIDTHS, strict=True))
_SCREEN_GROUPS = {
    "full_window_dock": FULL_WINDOW_DOCK_SCREENSHOTS,
    "narrow_crops": NARROW_CROP_SCREENSHOTS,
    "dpi_content": DPI_CONTENT_SCREENSHOTS,
}
SELECTED_SCREENSHOTS = tuple(
    filename for names in _SCREEN_GROUPS.values() for filename in names
)
CLAIMS = (
    "The configured Linux Qt subprocess observed each required 100/125/150 percent scale.",
    "Each scale includes full-window Assistant dock context, narrow ChatPanel evidence, "
    "and real widget captures containing messages, an error, and a confirmation card.",
)
LIMITATIONS = (
    "Linux Qt offscreen evidence does not replace Windows native DPI or multi-monitor acceptance.",
    "This gate does not establish compositor, remote-desktop, or long-session behavior.",
)
CLAIM_BOUNDARY = " ".join(LIMITATIONS)


DEFAULT_OUTPUT_DIR = ROOT / "build" / "dev-artifacts" / "chatpanel-dpi"


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: object) -> Sequence[object]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return value
    return ()


def _positive_dimensions(
    value: object, *, width: int | None = None
) -> TypeGuard[list[int]]:
    return bool(
        isinstance(value, list)
        and len(value) == 2
        and (width is None or value[0] == width)
        and all(type(item) is int and 0 < item <= 2**31 - 1 for item in value)
    )


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _matches_scale(
    value: str | float | None, expected: float, tolerance: float
) -> bool:
    try:
        return math.isclose(dpi_scale(value), expected, rel_tol=0, abs_tol=tolerance)
    except ValueError:
        return False


def _index_screens(values: object, key: str) -> dict[str, Mapping[str, Any]]:
    """Keep the first observation of each file, even for duplicate entries."""
    screens: dict[str, Mapping[str, Any]] = {}
    for record in map(_mapping, _sequence(values)):
        if isinstance(filename := record.get(key), str):
            screens.setdefault(filename, record)
    return screens


def _compact_surface(filename: str, record: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "source_file": filename,
        "record_name": str(record.get("name") or record.get("surface") or ""),
        "logical_size": list(_sequence(record.get("logical_size"))),
        "pixel_size": list(_sequence(record.get("pixel_size"))),
        "capture_method": record.get("capture_method"),
        "capture_device_pixel_ratio": record.get("capture_device_pixel_ratio"),
        "image_sha256": record.get("image_sha256"),
        "message_kinds": list(_sequence(record.get("message_kinds"))),
        "visible_messages": list(_sequence(record.get("visible_messages"))),
        "confirmation": dict(_mapping(record.get("confirmation"))),
        "render_content": dict(_mapping(record.get("render_content"))),
    }


def _live_window_failures(filename: str, record: Mapping[str, Any]) -> list[str]:
    """Check live Qt observations which are omitted from the compact manifest."""
    if filename == FIRST_PAINT_SCREEN_FILES[1]:
        if (
            record.get("surface") != "real_dock"
            or record.get("real_main_window") is not True
            or record.get("real_qdockwidget") is not True
            or record.get("dock_visible") is not True
            or record.get("dock_floating") is not False
            or record.get("passed") is not True
        ):
            return [f"full-window first-paint contract failed: {filename}"]
        return []
    failures = []
    if filename in FULL_WINDOW_DOCK_SCREENSHOTS:
        checks = _mapping(record.get("checks"))
        if any(checks.get(name) is not True for name in FULL_WINDOW_CHECKS):
            failures.append(f"full-window dock contract failed: {filename}")
    if record.get("failures"):
        failures.append(f"capture record has failures: {filename}")
    return failures


def _surface_failures(
    filename: str, record: Mapping[str, Any], observed_dpr: float
) -> list[str]:
    """Use the same measurements before publication and on replay."""
    if filename in _DPI_WIDTHS:
        return _validate_dpi_content_record(
            filename=filename,
            width=_DPI_WIDTHS[filename],
            record=record,
            observed_dpr=observed_dpr,
        )
    narrow = filename in NARROW_CROP_SCREENSHOTS
    kind = "narrow crop" if narrow else "full-window dock"
    if not record:
        return [f"{kind} evidence is missing: {filename}"]
    failures = []
    if not _positive_dimensions(record.get("pixel_size")):
        failures.append(f"{kind} pixel size is missing: {filename}")
    if filename != FIRST_PAINT_SCREEN_FILES[1] and not _positive_dimensions(
        record.get("logical_size"), width=320 if narrow else None
    ):
        field = "viewport" if narrow else "size"
        failures.append(f"{kind} logical {field} is invalid: {filename}")
    return failures


def _validate_dpi_content_record(
    *,
    filename: str,
    width: int,
    record: Mapping[str, Any],
    observed_dpr: float,
) -> list[str]:
    if not record:
        return [f"{width}px DPI content evidence is missing: {filename}"]
    failures: list[str] = []
    logical_size = record.get("logical_size")
    if not _positive_dimensions(logical_size, width=width):
        failures.append(f"{filename}: logical width is not {width}px")
        return failures
    expected_pixel_size = [
        qt_physical_dimension(int(value), observed_dpr) for value in logical_size
    ]
    if (
        not _positive_dimensions(record.get("pixel_size"))
        or record["pixel_size"] != expected_pixel_size
    ):
        failures.append(
            f"{filename}: physical capture size does not reflect observed DPR"
        )
    if not _matches_scale(record.get("capture_device_pixel_ratio"), observed_dpr, 0.02):
        failures.append(f"{filename}: capture DPR does not match observed Qt DPR")
    if record.get("capture_method") != "widget_grab":
        failures.append(f"{filename}: capture did not use widget.grab()")
    if not _is_sha256(record.get("image_sha256")):
        failures.append(f"{filename}: image fingerprint is missing or invalid")

    kinds = {str(kind) for kind in _sequence(record.get("message_kinds"))}
    if "user" not in kinds:
        failures.append(f"{width}px DPI evidence has no user message content")
    if not kinds.intersection({"attention", "error"}):
        failures.append(f"{width}px DPI evidence has no warning/error message")
    visible_messages = _sequence(record.get("visible_messages"))
    if len(visible_messages) < 2 or any(
        not _mapping(message).get("text") for message in visible_messages
    ):
        failures.append(f"{width}px DPI evidence message content is incomplete")
    confirmation = _mapping(record.get("confirmation"))
    if (
        confirmation.get("visible") is not True
        or not str(confirmation.get("title") or "").strip()
        or not (
            str(confirmation.get("values") or "").strip()
            or str(confirmation.get("impact") or "").strip()
        )
    ):
        failures.append(f"{width}px DPI evidence confirmation card is missing")
    regions = _mapping(_mapping(record.get("render_content")).get("regions"))
    if set(regions) != DPI_CONTENT_REGIONS or not render_content_passed(
        {"file": filename, "render_content": record.get("render_content")}
    ):
        failures.append(
            f"{width}px DPI evidence required content regions were not painted"
        )
    return failures


def _scale_failures(
    payload: Mapping[str, Any],
    screens: Mapping[str, Mapping[str, Any]],
    *,
    expected_scale: float,
) -> list[str]:
    """Check subprocess success and selected DPI surfaces.

    The subprocess validates the complete walkthrough before publishing its
    status. Only the selected surfaces are retained for cross-scale checks.
    """
    failures: list[str] = []
    if not capture_passed(payload):
        failures.append("focused ChatPanel capture failed")
    if not _matches_scale(
        payload.get("configured_qt_scale_factor"), expected_scale, 0.01
    ):
        failures.append(f"configured QT scale factor does not match {expected_scale:g}")
    observed = payload.get("observed_screen_device_pixel_ratio")
    if observed is None or not _matches_scale(observed, expected_scale, 0.02):
        return [
            *failures,
            f"observed Qt device pixel ratio does not match {expected_scale:g}",
        ]
    capture_source = _mapping(payload.get("capture_source"))
    if capture_source.get("stable") is not True:
        failures.append("capture source changed during the DPI subprocess")
    if not payload.get("source_fingerprint"):
        failures.append("capture source fingerprint is missing")
    for filename in SELECTED_SCREENSHOTS:
        record = screens.get(filename, {})
        failures.extend(_surface_failures(filename, record, float(observed)))
        if record:
            failures.extend(_live_window_failures(filename, record))
    return failures


def _scale_record(
    payload: Mapping[str, Any], scale: float, returncode: int
) -> dict[str, Any]:
    """Validate the same observations we retain, including the separate dock paint."""
    screens = _index_screens(payload.get("screens"), "file")
    first = _mapping(_mapping(payload.get("first_paint_320_contract")).get("real_dock"))
    dock_name = FIRST_PAINT_SCREEN_FILES[1]
    screens[dock_name] = first if first.get("file") == dock_name else {}
    failures = _scale_failures(payload, screens, expected_scale=scale)
    if returncode != 0:
        failures.append(f"capture subprocess exited with {returncode}")
    return {
        "scale": scale,
        "failures": failures,
        "configured_qt_scale_factor": payload.get("configured_qt_scale_factor"),
        "observed_screen_device_pixel_ratio": payload.get(
            "observed_screen_device_pixel_ratio"
        ),
        "source_fingerprint": payload.get("source_fingerprint", ""),
        **{
            role: [_compact_surface(name, screens.get(name, {})) for name in names]
            for role, names in _SCREEN_GROUPS.items()
        },
        "subprocess_returncode": returncode,
    }


def validate_cross_scale_records(
    records: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Reject content captures whose PNG identity is unchanged across DPRs."""
    failures: list[str] = []
    by_scale = [
        _index_screens(record.get("dpi_content"), "source_file") for record in records
    ]
    for filename in DPI_CONTENT_SCREENSHOTS:
        fingerprints = [
            screens.get(filename, {}).get("image_sha256") for screens in by_scale
        ]
        if not all(map(_is_sha256, fingerprints)):
            failures.append(
                f"{filename}: cross-scale fingerprint evidence is incomplete"
            )
        elif len(set(fingerprints)) != len(fingerprints):
            failures.append(
                f"{filename}: PNG fingerprint did not change across observed DPR values"
            )
    return failures


def _capture_command(output_dir: Path) -> list[str]:
    prlimit = shutil.which("prlimit")
    if not prlimit:
        raise RuntimeError("prlimit is required for the native Qt DPI gate.")
    return [
        prlimit,
        "--core=0",
        "--",
        sys.executable,
        str(CAPTURE_SCRIPT),
        "--output-dir",
        str(output_dir),
    ]


def _run_scale_capture(
    *,
    scale: float,
    output_dir: Path,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QT_SCALE_FACTOR"] = f"{scale:g}"
    completed = subprocess.run(  # noqa: S603 - fixed local interpreter/script
        _capture_command(output_dir),
        cwd=ROOT,
        env=env,
        capture_output=True,
        check=False,
        text=True,
        timeout=180,
    )
    payload_path = output_dir / "walkthrough.json"
    payload = (
        json.loads(payload_path.read_text(encoding="utf-8"))
        if payload_path.is_file()
        else {}
    )
    return completed, payload


def _scale_environment(platform: str, scales: Sequence[float]) -> dict[str, Any]:
    return {
        "platform": platform,
        "qt_platform": "offscreen",
        "required_scales": list(REQUIRED_QT_SCALE_FACTORS),
        "selected_scales": list(scales),
        "scale_variable": "QT_SCALE_FACTOR",
        "full_window_dock_surfaces": list(FULL_WINDOW_DOCK_SCREENSHOTS),
        "narrow_crop_surfaces": list(NARROW_CROP_SCREENSHOTS),
        "dpi_content_surfaces": list(DPI_CONTENT_SCREENSHOTS),
    }


def run_dpi_gate(
    output_dir: Path,
    *,
    scales: Sequence[float] = REQUIRED_QT_SCALE_FACTORS,
) -> dict[str, Any]:
    """Run all required scales and atomically publish one source-bound manifest."""
    output_dir = output_dir.expanduser().absolute()
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    capture_started_at = datetime.now(UTC)
    source_identity_at_start = collect_source_identity(ROOT, refresh=True)
    records: list[dict[str, Any]] = []
    retained_filenames: list[str] = []
    selected_scales = tuple(float(scale) for scale in scales)
    with tempfile.TemporaryDirectory(
        prefix=f".{output_dir.name}-capture-",
        dir=output_dir.parent,
    ) as temporary_root:
        root = Path(temporary_root)
        publication_dir = root / "publication"
        publication_dir.mkdir()
        for scale in selected_scales:
            scale_dir = root / f"scale-{dpi_scale_label(scale)}"
            completed, capture_payload = _run_scale_capture(
                scale=scale,
                output_dir=scale_dir,
            )
            record = _scale_record(capture_payload, scale, completed.returncode)
            retained: list[str] = []
            for filename in SELECTED_SCREENSHOTS:
                source = scale_dir / filename
                destination_name = f"scale-{dpi_scale_label(scale)}-{filename}"
                if not source.is_file():
                    record["failures"].append(
                        f"missing selected screenshot: {filename}"
                    )
                    continue
                shutil.copy2(source, publication_dir / destination_name)
                retained.append(destination_name)
            record["status"] = "failed" if record["failures"] else "passed"
            record["selected_screenshots"] = retained
            records.append(record)
            retained_filenames.extend(retained)

        failures = [
            f"scale {record['scale']:g}: {failure}"
            for record in records
            for failure in record["failures"]
        ]
        failures.extend(
            f"cross-scale: {failure}"
            for failure in validate_cross_scale_records(records)
        )
        if sys.platform != "linux":
            failures.append("ChatPanel DPI evidence requires Linux Qt offscreen.")
        if selected_scales != REQUIRED_QT_SCALE_FACTORS:
            failures.append(
                "required DPI scales must be exactly 100, 125, and 150 percent"
            )
        source_identity_at_completion = collect_source_identity(ROOT, refresh=True)
        completed_at = datetime.now(UTC)
        payload: dict[str, Any] = {
            "schema_version": 2,
            "artifact_type": "xbrainlab.chatpanel_dpi_gate",
            "generator": GENERATOR,
            "generated_at_utc": completed_at.isoformat(),
            "status": "passed" if not failures else "failed",
            "source_identity": source_identity_at_completion,
            "capture_session": build_source_bound_capture_session(
                source_identity=source_identity_at_completion,
                source_identity_at_start=source_identity_at_start,
                capture_started_at=capture_started_at,
                completed_at=completed_at,
            ),
            "capture_environment": _scale_environment(sys.platform, selected_scales),
            "capture_scope": {
                "complete": selected_scales == REQUIRED_QT_SCALE_FACTORS,
                "required_scales": list(REQUIRED_QT_SCALE_FACTORS),
                "selected_scales": list(selected_scales),
            },
            "claims": list(CLAIMS),
            "limitations": list(LIMITATIONS),
            "claim_boundary": CLAIM_BOUNDARY,
            "records": records,
            "screenshots": screenshot_manifest(publication_dir, retained_filenames),
            "failures": failures,
            "replay_command": (
                "poetry run -- python scripts/validation/run_chatpanel_ui_dpi_gate.py"
            ),
        }
        manifest_ok, manifest_reason = validate_dpi_manifest(
            payload,
            output_dir=publication_dir,
        )
        if not manifest_ok and manifest_reason not in payload["failures"]:
            payload["status"] = "failed"
            payload["failures"].append(manifest_reason)
        write_capture_manifest(publication_dir / MANIFEST_NAME, payload)
        (publication_dir / "README.md").write_text(
            _render_readme(payload),
            encoding="utf-8",
        )
        replace_capture_directory(
            publication_dir, output_dir, manifest=MANIFEST_NAME, variable_files=True
        )
    return payload


def _retained_surface_failure(
    record: Mapping[str, Any], scale: float, screenshots: Mapping[str, Any]
) -> str:
    for role, names in _SCREEN_GROUPS.items():
        entries = list(map(_mapping, _sequence(record.get(role))))
        if [entry.get("source_file") for entry in entries] != list(names):
            return f"DPI {role} evidence inventory is incomplete."
        for name, entry in zip(names, entries, strict=True):
            image = _mapping(screenshots.get(f"scale-{dpi_scale_label(scale)}-{name}"))
            if image.get("dimensions") != entry.get("pixel_size"):
                return f"DPI {name} dimensions do not match the retained image."
            if image.get("sha256") != entry.get("image_sha256"):
                return f"DPI {name} fingerprint does not match the retained image."
            if failures := _surface_failures(
                name, entry, float(record["observed_screen_device_pixel_ratio"])
            ):
                return failures[0]
    return ""


def _scale_records_failure(
    payload: Mapping[str, Any], screenshots: Mapping[str, Any]
) -> str:
    records = list(map(_mapping, _sequence(payload.get("records"))))
    if not matches_dpi_scales(
        [record.get("scale") for record in records], REQUIRED_QT_SCALE_FACTORS
    ):
        return "DPI scale records are incomplete or out of order."
    for scale, record in zip(REQUIRED_QT_SCALE_FACTORS, records, strict=True):
        if (
            not capture_passed(record)
            or type(record.get("subprocess_returncode")) is not int
            or record.get("subprocess_returncode") != 0
            or not _matches_scale(record.get("configured_qt_scale_factor"), scale, 0.01)
            or not _matches_scale(
                record.get("observed_screen_device_pixel_ratio"), scale, 0.02
            )
        ):
            return f"DPI capture status or scale observation failed at {scale:g}."
        if (
            record.get("source_fingerprint")
            != payload["source_identity"]["source_digest"]
        ):
            return f"DPI capture at {scale:g} used a different source."
        reason = _retained_surface_failure(record, scale, screenshots)
        if reason:
            return reason
    if failures := validate_cross_scale_records(records):
        return failures[0]

    return ""


def _dpi_pixels_match(content: dict[str, Any], image: Image.Image) -> bool:
    """Recompute the validated region reports on the same PNG bytes as the hash."""
    if image.mode != "RGB":
        return False
    regions = {}
    for name, region in content["regions"].items():
        # The report stores clipped edges. The capture measures x, y, width, height.
        box = region["box"]
        if not isinstance(box, list) or not all(type(n) is int for n in box):
            return False
        left, top, right, bottom = box
        regions[name] = (left, top, right - left, bottom - top)
    return image_content_evidence(image, required_regions=regions) == content


def validate_dpi_manifest(
    payload: Mapping[str, Any],
    *,
    output_dir: Path,
    refresh_source_identity: bool = True,
    current_source_identity: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Reject incomplete, stale, or tampered DPI evidence."""
    if not capture_passed(payload):
        return False, "DPI capture did not pass."
    if (
        payload.get("schema_version") != 2
        or payload.get("artifact_type") != "xbrainlab.chatpanel_dpi_gate"
        or payload.get("generator") != GENERATOR
    ):
        return False, "DPI manifest generator/schema binding is missing."
    source_ok, source_reason = validate_capture_source_binding(
        payload,
        repo_root=ROOT,
        refresh_source_identity=refresh_source_identity,
        current_source_identity=current_source_identity,
        artifact_name="ChatPanel DPI gate",
    )
    if not source_ok:
        return source_ok, source_reason

    environment = _mapping(payload.get("capture_environment"))
    scope = _mapping(payload.get("capture_scope"))
    expected = _scale_environment("linux", REQUIRED_QT_SCALE_FACTORS)
    if (
        any(environment.get(key) != value for key, value in expected.items())
        or scope.get("complete") is not True
        or not all(
            matches_dpi_scales(section.get(key), REQUIRED_QT_SCALE_FACTORS)
            for section in (scope, environment)
            for key in ("required_scales", "selected_scales")
        )
    ):
        return False, "DPI environment, scale, or viewport contract is incomplete."
    if (
        payload.get("claims") != list(CLAIMS)
        or payload.get("claim_boundary") != CLAIM_BOUNDARY
    ):
        return False, "DPI claims are missing or unsupported."
    if payload.get("limitations") != list(LIMITATIONS):
        return False, "DPI limitations are missing or unsupported."

    screenshots = _mapping(payload.get("screenshots"))
    if reason := _scale_records_failure(payload, screenshots):
        return False, reason

    filenames = [
        f"scale-{dpi_scale_label(scale)}-{filename}"
        for scale in REQUIRED_QT_SCALE_FACTORS
        for filename in SELECTED_SCREENSHOTS
    ]
    checks = {
        f"scale-{dpi_scale_label(scale)}-{entry['source_file']}": partial(
            _dpi_pixels_match, entry["render_content"]
        )
        for scale, record in zip(
            REQUIRED_QT_SCALE_FACTORS, payload["records"], strict=True
        )
        for entry in record["dpi_content"]
    }
    return validate_screenshots(
        output_dir, screenshots, filenames, "ChatPanel DPI gate", check_pixels=checks
    )


def _render_readme(payload: Mapping[str, Any]) -> str:
    lines = [
        "# ChatPanel Qt Scale Gate",
        "",
        f"- status: `{payload['status']}`",
        f"- generator: `{payload['generator']}`",
        f"- replay: `{payload['replay_command']}`",
        "",
        "| QT scale | Observed DPR | Status | Full window | Narrow | Content |",
        "| ---: | ---: | --- | ---: | ---: | ---: |",
    ]
    for value in _sequence(payload.get("records")):
        record = _mapping(value)
        lines.append(
            f"| {record['scale']:g} | "
            f"{record['observed_screen_device_pixel_ratio']} | "
            f"{record['status']} | {len(record['full_window_dock'])} | "
            f"{len(record['narrow_crops'])} | {len(record['dpi_content'])} |"
        )
    lines.extend(["", "## Limitations", ""])
    lines.extend(f"- {item}" for item in payload.get("limitations", []))
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory for compact DPI evidence.",
    )
    args = parser.parse_args()
    payload = run_dpi_gate(args.output_dir)
    print(f"ChatPanel Qt scale gate: {payload['status']}")
    for failure in payload["failures"]:
        print(f"- {failure}", file=sys.stderr)
    return 0 if payload["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
