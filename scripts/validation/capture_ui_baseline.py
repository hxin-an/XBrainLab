#!/usr/bin/env python3
"""Capture a minimal UI baseline screenshot set for XBrainLab.

This helper launches the real application stack, waits for the main window to
settle, and captures the rendered main-window widget across the shell and the
five primary panels into transient ``build/dev-artifacts/ui-baseline/`` PNGs. Approved references
live in ``tests/baselines/ui/``.

Expected usage in WSL/headless environments:

    xvfb-run -a /home/administrator/.local/bin/poetry run -- python \
        scripts/validation/capture_ui_baseline.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import stat
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, cast

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageChops, ImageStat

from XBrainLab.ui.qt_runtime import (
    configure_qt_platform_for_runtime,
    drain_qt_runtime_after_event_loop,
)

configure_qt_platform_for_runtime()

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from scripts.validation.app_polish_capture_contract import FILTERING_SURFACES
from scripts.validation.capture_artifacts import (
    collect_source_identity,
    image_is_nearly_black,
    is_nearly_black,
    screenshot_manifest,
    validate_source_identity,
    write_capture_manifest,
)
from scripts.validation.capture_config import isolated_capture_config
from scripts.validation.human_like_walkthrough.readiness import (
    assert_consecutive_complete_frames,
)
from scripts.validation.ui_navigation import (
    observe_window_close,
    open_workflow_panel,
    set_window_geometry,
    shutdown_evidence_is_clean,
)

if TYPE_CHECKING:
    from XBrainLab.ui.main_window import MainWindow

ARTIFACTS_DIR = ROOT / "build" / "dev-artifacts" / "ui-baseline"
OUTPUT_PATH = ARTIFACTS_DIR / "main-window-initial.png"
REFERENCE_UI_DIR = ROOT / "tests" / "baselines" / "ui"
MANIFEST_NAME = "ui-baseline-evidence.json"
SCHEMA_VERSION = 2
ARTIFACT_TYPE = "xbrainlab.ui_visual_baseline"
GENERATOR = "scripts/validation/capture_ui_baseline.py"
AI_DOCK_STEP = "ai-dock"
# Lazy panel materialization, dock resizing, and the final Qt polish/repaint each
# use queued event-loop work. Capturing earlier can record a partially repainted
# frame even though the live widget geometry is already correct.
# PyQt exposes qWait as a static function despite the instance-method stub.
_wait = cast(Callable[[int], None], QTest.qWait)
PANEL_PAINT_SETTLE_MS = 300
CONSECUTIVE_FRAME_SETTLE_MS = 80
MAX_CONSECUTIVE_FRAME_CHANGED_RATIO = 0.02
MAX_UI_MEAN_DIFF = 1.5
MAX_UI_CHANGED_RATIO = 0.02
PIXEL_DIFF_THRESHOLD = 12
SHUTDOWN_TIMEOUT_MS = 20_000
CAPTURE_STEPS = [
    ("main-window-initial.png", None),
    ("panel-dataset.png", 0),
    ("panel-preprocess.png", 1),
    ("panel-training.png", 2),
    ("panel-evaluation.png", 3),
    ("panel-visualization.png", 4),
    ("ai-assistant-open.png", AI_DOCK_STEP),
]
EXPECTED_UI_ARTIFACTS = (
    *(filename for filename, _target in CAPTURE_STEPS),
    *FILTERING_SURFACES,
)


def _read_frame(path: Path, expected: Mapping[str, object]) -> Image.Image:
    """Decode only the bytes bound to the evidence or its approved reference."""
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected["sha256"]:
        raise ValueError(f"UI baseline changed during comparison: {path.name}.")
    with Image.open(BytesIO(data)) as image:
        return image.convert("RGB")


def _compare_rgb(
    reference_rgb: Image.Image, candidate_rgb: Image.Image
) -> tuple[str, dict[str, float | str]]:
    if reference_rgb.size != candidate_rgb.size:
        return (
            "fail",
            {
                "reason": "size mismatch",
                "reference_size": str(reference_rgb.size),
                "candidate_size": str(candidate_rgb.size),
            },
        )
    diff = ImageChops.difference(reference_rgb, candidate_rgb)
    mean_diff = sum(ImageStat.Stat(diff).mean) / 3
    diff_mask = diff.convert("L").point(
        [255 if value > PIXEL_DIFF_THRESHOLD else 0 for value in range(256)]
    )
    histogram = diff_mask.histogram()
    total_pixels = sum(histogram)
    changed_pixels = total_pixels - histogram[0]
    changed_ratio = changed_pixels / total_pixels if total_pixels else 0.0
    status = (
        "pass"
        if mean_diff <= MAX_UI_MEAN_DIFF and changed_ratio <= MAX_UI_CHANGED_RATIO
        else "fail"
    )
    return status, {
        "mean_diff": round(mean_diff, 3),
        "changed_ratio": round(changed_ratio, 4),
    }


CLAIM_BOUNDARY = "Automated default-scale Qt comparison; not Windows human acceptance."


def _capture_path_error(output: Path, reference: Path) -> str:
    """Do not overwrite an approved reference or compare a frame to itself."""
    try:
        if output.resolve() in {REFERENCE_UI_DIR.resolve(), reference.resolve()}:
            return "UI baseline output must be separate from the references."
        for filename in EXPECTED_UI_ARTIFACTS:
            frame = output / filename
            for target in (frame, _first_frame_path(frame)):
                try:
                    info = target.lstat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return f"UI baseline output must be an independent file: {target}"
            approved = reference / filename
            if frame.exists() and approved.exists() and frame.samefile(approved):
                return f"UI baseline output aliases its reference: {filename}"
    except (OSError, RuntimeError) as exc:
        return f"Cannot verify independent UI capture paths: {exc}"
    return ""


def _first_frame_path(frame: Path) -> Path:
    return frame.with_name(f".{frame.stem}-frame-1.png")


def _is_default_environment(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    ratio = value.get("device_pixel_ratio")
    return (
        type(ratio) in (int, float)
        and ratio == 1.0
        and all(
            isinstance(value.get(key), str) and value[key].strip()
            for key in ("platform_system", "qt_platform", "qt_style")
        )
    )


def _compare_ui_artifacts(
    artifacts_dir: Path,
    reference_dir: Path,
    screenshots: Mapping[str, Mapping[str, object]],
    references: Mapping[str, Mapping[str, object]],
) -> tuple[dict[str, dict[str, float | str]] | None, str]:
    """Measure drift and blank pixels from one decode of each bound image."""
    if reason := _capture_path_error(artifacts_dir, reference_dir):
        return None, reason
    missing = [
        name for name in EXPECTED_UI_ARTIFACTS if not screenshots[name]["exists"]
    ]
    if missing:
        return None, f"Missing UI artifacts: {', '.join(missing)}"
    unusable = []
    missing_references = [
        name for name in EXPECTED_UI_ARTIFACTS if not references[name]["exists"]
    ]

    mismatches: list[str] = []
    max_mean = max_changed = 0.0
    comparisons = {}
    for filename in EXPECTED_UI_ARTIFACTS:
        try:
            candidate = _read_frame(artifacts_dir / filename, screenshots[filename])
            if image_is_nearly_black(candidate):
                unusable.append(filename)
                continue
            if missing_references:
                continue
            reference = _read_frame(reference_dir / filename, references[filename])
        except (OSError, ValueError) as exc:
            return None, str(exc)
        status, metrics = _compare_rgb(reference, candidate)
        comparisons[filename] = {"status": status, **metrics}
        if status != "pass":
            if metrics.get("reason") == "size mismatch":
                mismatches.append(
                    f"{filename} (size {metrics['candidate_size']} vs ref "
                    f"{metrics['reference_size']})"
                )
            else:
                mismatches.append(
                    f"{filename} (mean diff {metrics['mean_diff']}, changed "
                    f"{float(metrics['changed_ratio']):.2%})"
                )
            continue
        max_mean = max(max_mean, float(metrics["mean_diff"]))
        max_changed = max(max_changed, float(metrics["changed_ratio"]))
    if unusable:
        return None, f"Nearly black UI artifacts: {', '.join(unusable)}"
    if missing_references:
        return None, f"Missing UI references: {', '.join(missing_references)}"
    if mismatches:
        return None, f"UI baseline drift: {', '.join(mismatches[:3])}"
    return (
        comparisons,
        f"{len(EXPECTED_UI_ARTIFACTS)} UI artifacts match approved references "
        f"(max mean diff {max_mean:.3f}, max changed {max_changed:.2%}).",
    )


def build_ui_baseline_evidence(
    *,
    output_dir: Path,
    reference_dir: Path,
    source_identity: Mapping[str, object],
    qt_platform: str,
    qt_style: str,
    device_pixel_ratio: float,
    shutdown: Mapping[str, object],
) -> tuple[dict[str, object] | None, str]:
    """Bind the recorded measurements to the exact image bytes compared."""
    screenshots = screenshot_manifest(output_dir, EXPECTED_UI_ARTIFACTS)
    references = screenshot_manifest(reference_dir, EXPECTED_UI_ARTIFACTS)
    comparisons, summary = _compare_ui_artifacts(
        output_dir, reference_dir, screenshots, references
    )
    if comparisons is None:
        return None, summary
    return {
        "schema_version": SCHEMA_VERSION,
        "artifact_type": ARTIFACT_TYPE,
        "generator": GENERATOR,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "source_identity": dict(source_identity),
        "capture_environment": {
            "platform_system": platform.system(),
            "qt_platform": qt_platform,
            "qt_style": qt_style,
            "device_pixel_ratio": float(device_pixel_ratio),
        },
        "shutdown": dict(shutdown),
        "expected_artifacts": list(EXPECTED_UI_ARTIFACTS),
        "screenshots": screenshots,
        "references": references,
        "comparisons": comparisons,
        "passed": set(comparisons) == set(EXPECTED_UI_ARTIFACTS)
        and all(item.get("status") == "pass" for item in comparisons.values())
        and shutdown_evidence_is_clean(shutdown),
        "claim_boundary": CLAIM_BOUNDARY,
    }, summary


def _validate_baseline_record(
    payload: Mapping[str, object],
    *,
    output_dir: Path,
    reference_dir: Path = REFERENCE_UI_DIR,
    current_source_identity: Mapping[str, object] | None = None,
) -> tuple[bool, str]:
    """Reject stale source, changed references, tampered frames, or visual drift."""
    if payload.get("schema_version") != SCHEMA_VERSION:
        return False, "UI baseline schema version is missing or unsupported."
    if (
        payload.get("artifact_type") != ARTIFACT_TYPE
        or payload.get("generator") != GENERATOR
    ):
        return False, "Artifact is not canonical UI baseline evidence."
    ok, reason = validate_source_identity(
        payload.get("source_identity"),
        expected_repo_root=ROOT,
        refresh=current_source_identity is None,
        current_identity=current_source_identity,
        artifact_name="UI baseline",
    )
    if not ok:
        return ok, reason
    if payload.get("claim_boundary") != CLAIM_BOUNDARY or not _is_default_environment(
        payload.get("capture_environment")
    ):
        return (
            False,
            "Missing or invalid default-scale UI capture environment or claim.",
        )
    if not shutdown_evidence_is_clean(payload.get("shutdown")):
        return False, "UI baseline did not publish a clean terminal shutdown."
    if payload.get("expected_artifacts") != list(EXPECTED_UI_ARTIFACTS):
        return False, "UI baseline artifact inventory is incomplete."
    for key, root in (("screenshots", output_dir), ("references", reference_dir)):
        records = payload.get(key)
        if not isinstance(records, Mapping) or set(records) != set(
            EXPECTED_UI_ARTIFACTS
        ):
            return False, f"UI baseline {key} inventory is incomplete."
        for filename, observed in screenshot_manifest(
            root, EXPECTED_UI_ARTIFACTS
        ).items():
            if records[filename] != observed:
                return False, f"UI baseline {key} changed: {filename}."
            if not observed["readable"] or observed["format"] != "PNG":
                return False, f"UI baseline {key} requires a readable PNG: {filename}."
    if payload.get("passed") is not True:
        return False, "UI baseline evidence is not marked passed."
    if reason := _capture_path_error(output_dir, reference_dir):
        return False, reason
    return True, ""


def validate_ui_baseline_evidence(
    payload: Mapping[str, object],
    *,
    output_dir: Path,
    reference_dir: Path = REFERENCE_UI_DIR,
    current_source_identity: Mapping[str, object] | None = None,
) -> tuple[bool, str]:
    """Independently remeasure an existing artifact, even if marked passed."""
    ok, reason = _validate_baseline_record(
        payload,
        output_dir=output_dir,
        reference_dir=reference_dir,
        current_source_identity=current_source_identity,
    )
    if not ok:
        return False, reason
    screenshots, references = payload["screenshots"], payload["references"]
    if not isinstance(screenshots, Mapping) or not isinstance(references, Mapping):
        return False, "UI baseline artifact inventory is incomplete."
    measured, summary = _compare_ui_artifacts(
        output_dir, reference_dir, screenshots, references
    )
    if measured is None:
        return False, summary
    if measured != payload.get("comparisons"):
        return False, "UI baseline comparison measurements disagree with the images."
    return True, summary


def _capture_window_frame(
    window,
    output_path: Path,
    *,
    announce: bool = False,
) -> int:
    """Grab one rendered frame and reject unusable output."""
    pixmap = window.grab()
    if pixmap.isNull():
        print("Failed to grab the main window pixmap.", file=sys.stderr)
        return 3
    if not pixmap.save(str(output_path)):
        print("Failed to save the grabbed main window pixmap.", file=sys.stderr)
        return 4
    if is_nearly_black(output_path):
        print(
            f"Captured screenshot is nearly all black and unusable: {output_path.name}",
            file=sys.stderr,
        )
        return 2
    if announce:
        print(f"Saved baseline screenshot to {output_path}")
    return 0


def _validate_consecutive_frames(first_frame: Path, second_frame: Path) -> int:
    """Reject captures that still contain a visible repaint transition."""
    try:
        assert_consecutive_complete_frames(
            first_frame,
            second_frame,
            max_changed_pixel_ratio=MAX_CONSECUTIVE_FRAME_CHANGED_RATIO,
        )
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 5
    return 0


def _prepare_capture_step(window, step_target) -> None:
    """Move the UI into the state needed for the requested capture step."""
    if step_target is None:
        return

    if step_target == AI_DOCK_STEP:
        open_workflow_panel(window, 0)
        if window.agent_manager is None:
            window.init_agent()
        manager = window.agent_manager
        if manager is None:
            return
        if manager.chat_dock is not None:
            manager.chat_dock.show()
        if hasattr(manager, "update_ai_btn_state"):
            manager.update_ai_btn_state(True)
        elif hasattr(window, "ai_btn"):
            window.ai_btn.setChecked(True)
        return

    open_workflow_panel(window, step_target)


def _capture_panel_frames(app: QApplication, window: MainWindow, output: Path) -> int:
    def grab(path: Path, wait_ms: int, *, announce: bool = False) -> int:
        _wait(wait_ms)
        current = window.stack.currentWidget()
        if current is not None:
            current.repaint()
        window.repaint()
        app.processEvents()
        return _capture_window_frame(window, path, announce=announce)

    first = _first_frame_path(output)
    try:
        code = grab(first, PANEL_PAINT_SETTLE_MS)
        if code:
            return code
        code = grab(output, CONSECUTIVE_FRAME_SETTLE_MS, announce=True)
        return code or _validate_consecutive_frames(first, output)
    finally:
        first.unlink(missing_ok=True)


def _capture_panels(app: QApplication, window: MainWindow, output_dir: Path) -> int:
    _wait(2500)
    for index, (filename, target) in enumerate(CAPTURE_STEPS):
        if index:
            _wait(max(0, 500 - PANEL_PAINT_SETTLE_MS))
        _prepare_capture_step(window, target)
        set_window_geometry(window)
        app.processEvents()
        current = window.stack.currentWidget()
        if current is not None:
            current.ensurePolished()
            layout = current.layout()
            if layout is not None:
                layout.activate()
            current.updateGeometry()
            current.update()
        window.update()
        code = _capture_panel_frames(app, window, output_dir / filename)
        if code:
            return code
    return 0


def _capture_filters(app: QApplication, output_dir: Path) -> None:
    from scripts.validation.capture_ui_polish_surfaces import (
        _apply_capture_application_theme,
        _capture_factories,
        capture_surface,
    )

    _apply_capture_application_theme(app)
    factories = dict(_capture_factories())
    for filename in FILTERING_SURFACES:
        capture_surface(app, output_dir / filename, factories[filename])


def capture_window(
    app: QApplication,
    output_path: Path,
) -> tuple[int, dict[str, object]]:
    """Launch the main window and capture the shell plus all five panels."""
    from XBrainLab.backend.application.runtime import get_application_service
    from XBrainLab.backend.study import Study
    from XBrainLab.ui.main_window import MainWindow

    study = Study()
    get_application_service(study)
    window = MainWindow(study)
    stage = "UI"
    try:
        set_window_geometry(window)
        window.show()
        code = _capture_panels(app, window, output_path.parent)
        if code == 0:
            stage = "Filter"
            _capture_filters(app, output_path.parent)
    except Exception as error:
        print(f"{stage} baseline capture failed: {error}", file=sys.stderr)
        code = 5
    finally:
        shutdown = observe_window_close(app, window, timeout_ms=SHUTDOWN_TIMEOUT_MS)
        if shutdown["ok"]:
            window.deleteLater()
        drain_qt_runtime_after_event_loop(app)
        app.quit()
    return (code if shutdown["ok"] else 9), shutdown


def main(argv: list[str] | None = None) -> int:
    """Capture or validate the canonical default-scale visual baseline."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ARTIFACTS_DIR,
        help="Candidate screenshot and evidence directory.",
    )
    parser.add_argument(
        "--reference-dir",
        type=Path,
        default=REFERENCE_UI_DIR,
        help="Explicitly approved visual reference directory.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate existing exact-source evidence without capturing.",
    )
    args = parser.parse_args(argv)
    output_dir = args.output_dir.expanduser().resolve()
    reference_dir = args.reference_dir.expanduser().resolve()
    if args.validate_only:
        try:
            payload = json.loads(
                (output_dir / MANIFEST_NAME).read_text(encoding="utf-8")
            )
        except (OSError, ValueError, TypeError) as error:
            print(f"UI baseline evidence could not be read: {error}", file=sys.stderr)
            return 1
        if not isinstance(payload, Mapping):
            print("UI baseline evidence is not a JSON object.", file=sys.stderr)
            return 1
        ok, reason = validate_ui_baseline_evidence(
            payload,
            output_dir=output_dir,
            reference_dir=reference_dir,
        )
        print(reason, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

    if reason := _capture_path_error(output_dir, reference_dir):
        print(reason, file=sys.stderr)
        return 1
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / MANIFEST_NAME).unlink(missing_ok=True)
    source_at_start = collect_source_identity(ROOT, refresh=True)
    with isolated_capture_config():
        app = QApplication([sys.argv[0]])
        # Installing the window stylesheet wraps the style in an unnamed proxy.
        style = app.setStyle("Fusion")
        if style is None or not style.objectName():
            print("Qt could not select the baseline style.", file=sys.stderr)
            return 7
        style_name = style.objectName()
        code, shutdown = capture_window(app, output_dir / OUTPUT_PATH.name)
        if code != 0:
            return code
        source_at_end = collect_source_identity(ROOT, refresh=True)
        if source_at_start.get("source_digest") != source_at_end.get("source_digest"):
            print("Product source changed during UI baseline capture.", file=sys.stderr)
            return 6
        screen = app.primaryScreen()
        evidence, summary = build_ui_baseline_evidence(
            output_dir=output_dir,
            reference_dir=reference_dir,
            source_identity=source_at_end,
            qt_platform=QApplication.platformName(),
            qt_style=style_name,
            device_pixel_ratio=(
                screen.devicePixelRatio() if screen is not None else 0.0
            ),
            shutdown=shutdown,
        )
        if evidence is None:
            print(summary, file=sys.stderr)
            return 7
        write_capture_manifest(output_dir / MANIFEST_NAME, evidence)
        # Re-read the publication and both complete inventories. The hashes bind
        # the pixels already measured above, so only external readers repeat the diff.
        published = json.loads((output_dir / MANIFEST_NAME).read_bytes())
        if published != evidence:
            print("Published UI baseline evidence changed.", file=sys.stderr)
            return 8
        ok, reason = _validate_baseline_record(
            published,
            output_dir=output_dir,
            reference_dir=reference_dir,
            current_source_identity=source_at_end,
        )
        print(summary if ok else reason, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 8


if __name__ == "__main__":
    raise SystemExit(main())
