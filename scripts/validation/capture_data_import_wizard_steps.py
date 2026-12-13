#!/usr/bin/env python3
"""Capture canonical Data Import wizard screenshots."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from PIL import Image
from PIL.ImageFile import ImageFile
from PyQt6.QtCore import (
    QCoreApplication,
    QEvent,
    QEventLoop,
    QPoint,
    QSize,
    QTimer,
)
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QLabel,
    QPushButton,
    QWidget,
)

from scripts.validation import data_import_capture_fixtures as fixtures
from scripts.validation.capture_artifacts import (
    collect_source_identity,
    inspect_screenshot_artifact,
    publish_capture_files,
    qt_control_text,
    qt_reference_image,
    replace_capture_directory,
    save_capture_png,
    write_capture_manifest,
)
from scripts.validation.data_import_capture_contract import (
    DATA_IMPORT_STEP_TITLES,
    MANIFEST_NAME,
    WIZARD_COMPACT_STEP_TEXT,
    WIZARD_STEP_TEXT,
    build_data_import_capture_manifest,
    load_data_import_capture_manifest,
    next_step_action,
    validate_data_import_capture_manifest,
)
from scripts.validation.human_like_walkthrough.readiness import (
    assert_consecutive_complete_frames,
    assert_region_has_no_unpainted_block,
    assert_region_matches_reference,
    open_frame,
)
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)

DEFAULT_OUTPUT_DIR = Path(
    os.environ.get(
        "XBRAINLAB_UI_CAPTURE_DIR",
        str(ROOT / "build" / "dev-artifacts" / "data-import-wizard-steps"),
    )
)
DEFAULT_SIZE = (1220, 1320)
REVIEW_COMPACT_SIZE = (1220, 560)
PLACEMENT_MODE_SCREENSHOTS = {
    "eeg_event": "match-label-placement-modes/eeg-event-order-full.png",
    "time_field": "match-label-placement-modes/label-time-full.png",
    "interval": "match-label-placement-modes/label-interval-full.png",
    "event_code": "match-label-placement-modes/label-event-code-full.png",
}
GENERATOR_CLAIMS = (
    "Automated xcb evidence covers the canonical Data Import wizard surfaces.",
    "Loaded-label placement modes are hashed and bound in this root manifest.",
)
GENERATOR_LIMITATIONS = (
    "This automated xcb capture is not human Windows desktop acceptance.",
    "It does not establish arbitrary BIDS compliance or scientific label-semantic approval.",
)


@dataclass(frozen=True)
class CanonicalCaptureSpec:
    filename: str
    dialog_factory: Callable[[], QWidget]
    step_title: str | None
    expanded_advanced_details: bool = False
    expected_size: tuple[int, int] = DEFAULT_SIZE
    placement_mode: str | None = None

    @property
    def title(self) -> str:
        return (
            self.step_title if self.step_title is not None else "XBrainLab label table"
        )

    @property
    def primary_action(self) -> str:
        if self.step_title is None:
            return "Close"
        return next_step_action(self.step_title) or "Confirm and Import"

    @property
    def has_wizard_chrome(self) -> bool:
        return self.step_title is not None


PLACEMENT_SPECS = tuple(
    CanonicalCaptureSpec(
        filename,
        partial(fixtures.placement_dialog, mode),
        "Match Labels",
        placement_mode=mode,
    )
    for mode, filename in PLACEMENT_MODE_SCREENSHOTS.items()
)
# Each family gets a fresh interpreter and X server. The public inventory is in
# numbered wizard order even though source and metadata use the same dialog.
CAPTURE_FAMILIES = {
    "source": (
        CanonicalCaptureSpec(
            "01-choose-eeg-data-760px.png",
            fixtures.main_dialog,
            "Choose EEG Data",
            expected_size=(760, 900),
        ),
        CanonicalCaptureSpec(
            "01-choose-eeg-data.png", fixtures.main_dialog, "Choose EEG Data"
        ),
        CanonicalCaptureSpec(
            "03-review-metadata.png", fixtures.main_dialog, "Review Metadata"
        ),
    ),
    "labels": (
        CanonicalCaptureSpec(
            "02-load-labels-many-1040px.png",
            fixtures.many_labels_dialog,
            "Load Labels",
            expected_size=(1040, 1100),
        ),
        CanonicalCaptureSpec(
            "02-load-labels-many.png", fixtures.many_labels_dialog, "Load Labels"
        ),
    ),
    "match": (
        CanonicalCaptureSpec(
            "04-match-labels-bids-events.png",
            fixtures.bids_events_dialog,
            "Match Labels",
        ),
        CanonicalCaptureSpec(
            "04-match-labels-conversion-fallback.png",
            fixtures.conversion_fallback_dialog,
            "Match Labels",
        ),
        CanonicalCaptureSpec(
            "04-match-labels-conversion-table-format-dialog.png",
            fixtures.converted_label_table_dialog,
            None,
            expected_size=(900, 720),
        ),
        CanonicalCaptureSpec(
            "04-match-labels-final-loaded-label-files.png",
            fixtures.loaded_label_files_dialog,
            "Match Labels",
        ),
        CanonicalCaptureSpec(
            "04-match-labels-internal-advanced-760px.png",
            fixtures.internal_events_dialog,
            "Match Labels",
            expanded_advanced_details=True,
            expected_size=(760, 900),
        ),
    ),
    "review": (
        CanonicalCaptureSpec(
            "05-review-and-import.png",
            fixtures.review_import_dialog,
            "Review and Import",
            expected_size=REVIEW_COMPACT_SIZE,
        ),
    ),
    "placement": PLACEMENT_SPECS,
}
CANONICAL_SPECS = tuple(
    sorted(
        (
            spec
            for family in CAPTURE_FAMILIES.values()
            for spec in family
            if not spec.placement_mode
        ),
        key=lambda spec: spec.filename,
    )
)
EXPECTED_SURFACES = tuple(spec.filename for spec in CANONICAL_SPECS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory for canonical PNG evidence.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--only",
        action="append",
        choices=EXPECTED_SURFACES,
        help="Capture only this artifact; repeat for multiple artifacts.",
    )
    mode.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate the existing complete manifest without capturing.",
    )
    mode.add_argument(
        "--capture-family",
        choices=tuple(CAPTURE_FAMILIES),
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    output_dir = args.output_dir.expanduser().absolute()
    if output_dir.exists() and not output_dir.is_dir():
        parser.error("--output-dir must name a directory")
    if args.capture_family:
        expected = os.environ.get("XBRAINLAB_WIZARD_SOURCE_DIGEST")
        if not expected:
            parser.error("capture families are reserved for isolated child capture")
        _check_family_source(expected)
        _capture_specs_in_process(CAPTURE_FAMILIES[args.capture_family], output_dir)
        _check_family_source(expected)
        return 0
    if args.validate_only:
        payload = load_data_import_capture_manifest(output_dir)
        ok, reason = _validate_generator_manifest(payload, output_dir=output_dir)
        if not ok:
            print(f"Data Import capture rejected: {reason}", file=sys.stderr)
            return 1
        print(f"Validated {output_dir / MANIFEST_NAME}")
        return 0
    if args.only and output_dir.resolve() == DEFAULT_OUTPUT_DIR.resolve():
        parser.error("--only requires an explicitly separate --output-dir")

    selected_specs = [
        spec for spec in CANONICAL_SPECS if not args.only or spec.filename in args.only
    ]
    capture_started_at = datetime.now(UTC)
    source_identity_at_start = collect_source_identity(ROOT, refresh=True)
    session_id = f"{capture_started_at:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(
        prefix=f".{output_dir.name}-capture-",
        dir=output_dir.parent,
    ) as staging_name:
        staging_dir = Path(staging_name)
        if args.only:
            _capture_specs_in_process(selected_specs, staging_dir)
        else:
            _capture_specs_in_isolated_processes(
                staging_dir, source_identity_at_start["source_digest"]
            )
        selected_surfaces = [spec.filename for spec in selected_specs]
        qt_platform = QApplication.platformName() if args.only else "xcb"
        source_identity_at_completion = collect_source_identity(ROOT, refresh=True)
        manifest = build_data_import_capture_manifest(
            staging_dir,
            expected_surfaces=EXPECTED_SURFACES,
            selected_surfaces=selected_surfaces,
            source_identity=source_identity_at_completion,
            source_identity_at_start=source_identity_at_start,
            capture_started_at=capture_started_at,
            generated_at=datetime.now(UTC),
            qt_platform=qt_platform,
            session_id=session_id,
        )
        _bind_generator_manifest(
            manifest, staging_dir, selected_specs, () if args.only else PLACEMENT_SPECS
        )
        ok, reason = _validate_generator_manifest(
            manifest,
            output_dir=staging_dir,
            require_complete=not bool(args.only),
        )
        if not ok:
            raise RuntimeError(f"Data Import capture contract failed: {reason}")
        write_capture_manifest(staging_dir / MANIFEST_NAME, manifest)
        if args.only:
            publish_capture_files(
                staging_dir, output_dir, selected_surfaces, manifest=MANIFEST_NAME
            )
        else:
            replace_capture_directory(staging_dir, output_dir, manifest=MANIFEST_NAME)
    return 0


def _bind_generator_manifest(
    manifest: dict[str, Any],
    output_dir: Path,
    canonical_specs: Sequence[CanonicalCaptureSpec],
    placement_specs: Sequence[CanonicalCaptureSpec],
) -> None:
    """Attach generator-specific viewport, claim, and placement evidence."""
    scale_factor = os.environ.get("QT_SCALE_FACTOR", "1")
    manifest["capture_environment"].update(
        {
            "platform": sys.platform,
            "virtual_screen": [1600, 1400],
            "scale_factor": scale_factor,
            "surface_viewports": {
                spec.filename: list(spec.expected_size)
                for spec in (*canonical_specs, *placement_specs)
            },
        }
    )
    manifest["claims"] = list(GENERATOR_CLAIMS)
    manifest["limitations"] = list(GENERATOR_LIMITATIONS)
    manifest["placement_mode_screenshots"] = {
        spec.placement_mode: _placement_metadata(output_dir, spec, scale_factor)
        for spec in placement_specs
    }


def _placement_metadata(
    root: Path, spec: CanonicalCaptureSpec, scale_factor: str
) -> dict[str, Any]:
    return {
        **inspect_screenshot_artifact(root / spec.filename),
        "path": spec.filename,
        "mode": spec.placement_mode,
        "viewport": list(spec.expected_size),
        "scale_factor": scale_factor,
    }


def _validate_generator_manifest(
    payload: Mapping[str, Any],
    *,
    output_dir: Path,
    require_complete: bool = True,
) -> tuple[bool, str]:
    """Validate the base integrity contract plus generator-owned evidence."""
    placement_specs = PLACEMENT_SPECS if require_complete else ()
    ok, reason = validate_data_import_capture_manifest(
        payload,
        output_dir=output_dir,
        expected_surfaces=EXPECTED_SURFACES,
        require_complete=require_complete,
    )
    if not ok:
        return ok, reason
    if payload.get("claims") != list(GENERATOR_CLAIMS):
        return False, "Data Import claims are missing or unsupported."
    if payload.get("limitations") != list(GENERATOR_LIMITATIONS):
        return False, "Data Import limitations are missing or unsupported."

    # The base contract has verified the selected paths and decoded metadata.
    environment = payload["capture_environment"]
    screenshots = dict(payload["screenshots"])
    expected_viewports = {
        spec.filename: list(spec.expected_size)
        for spec in (*CANONICAL_SPECS, *placement_specs)
        if spec.filename in screenshots or spec.placement_mode
    }
    if (
        environment.get("qt_platform") != "xcb"
        or environment.get("virtual_screen") != [1600, 1400]
        or not str(environment.get("scale_factor") or "")
        or environment.get("surface_viewports") != expected_viewports
    ):
        return False, "Data Import environment/viewport/scale binding is incomplete."
    placement_value = payload.get("placement_mode_screenshots")
    placement = placement_value if isinstance(placement_value, Mapping) else {}
    expected_modes = {
        str(spec.placement_mode): spec
        for spec in placement_specs
        if spec.placement_mode
    }
    if set(placement) != set(expected_modes):
        return False, "Data Import placement screenshot manifest is incomplete."
    root = output_dir.expanduser().resolve()
    scale_factor = str(environment.get("scale_factor") or "")
    for mode, spec in expected_modes.items():
        observed = _placement_metadata(root, spec, scale_factor)
        if placement[mode] != observed:
            return (
                False,
                f"Data Import placement screenshot metadata/hash mismatch: {mode}.",
            )
        screenshots[spec.filename] = observed

    for name, metadata in screenshots.items():
        if not metadata["readable"]:
            return False, f"Data Import screenshot is missing or unreadable: {name}."
        if (
            metadata["format"] != "PNG"
            or metadata["dimensions"] != expected_viewports[name]
        ):
            return False, f"Data Import PNG format or dimensions do not match: {name}."
    return True, ""


def _check_family_source(expected: str) -> None:
    identity = collect_source_identity(ROOT, refresh=True)
    if identity.get("error") or identity.get("source_digest") != expected:
        raise RuntimeError("Product source changed during capture; discard this run.")


def _capture_specs_in_isolated_processes(staging_dir: Path, source_digest: str) -> None:
    """Children render into private staging. Only the parent publishes a manifest."""
    xvfb = shutil.which("xvfb-run")
    if xvfb is None:
        raise RuntimeError("Complete Data Import capture requires xvfb-run.")
    for family in CAPTURE_FAMILIES:
        _capture_batch(xvfb, staging_dir, family, source_digest)


def _capture_batch(
    xvfb: str, staging_dir: Path, family: str, source_digest: str
) -> None:
    batch = CAPTURE_FAMILIES[family]
    completed = subprocess.run(  # noqa: S603 - resolved system runner and current Python.
        [
            xvfb,
            "-a",
            "-s",
            "-screen 0 1600x1400x24",
            sys.executable,
            str(Path(__file__).resolve()),
            "--output-dir",
            str(staging_dir),
            "--capture-family",
            family,
        ],
        cwd=ROOT,
        check=False,
        env={
            **os.environ,
            "QT_QPA_PLATFORM": "xcb",
            "XBRAINLAB_WIZARD_SOURCE_DIGEST": source_digest,
        },
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "Data Import scenario-family capture failed: "
            f"{', '.join(spec.filename for spec in batch)} "
            f"(exit {completed.returncode})."
        )
    for spec in batch:
        if not (staging_dir / spec.filename).is_file():
            raise RuntimeError(
                f"Data Import child capture did not publish: {spec.filename}."
            )


def _capture_specs_in_process(
    specs: Sequence[CanonicalCaptureSpec],
    staging_dir: Path,
) -> None:
    """Capture a targeted noncanonical subset in one lightweight Qt process."""
    instance = QApplication.instance()
    app = instance if isinstance(instance, QApplication) else QApplication(sys.argv)
    app.setStyle("Fusion")
    for spec in specs:
        dialog = spec.dialog_factory()
        try:
            _prepare_capture(dialog, spec, app)
            destination = staging_dir / spec.filename
            destination.parent.mkdir(parents=True, exist_ok=True)
            _capture(dialog, destination, spec)
        finally:
            dialog.close()
            dialog.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()


def _prepare_capture(
    widget: QWidget,
    spec: CanonicalCaptureSpec,
    app: QApplication,
) -> None:
    expected = QSize(*spec.expected_size)
    widget.resize(expected)
    widget.show()
    app.processEvents()
    if spec.step_title is not None:
        if not isinstance(widget, DataInterpretationPreviewDialog):
            raise RuntimeError(f"Wizard capture has an invalid dialog: {spec.filename}")
        widget._go_to_step(widget._step_titles.index(spec.step_title))
        app.processEvents()

    # Showing the native dialog and switching pages can both fit it to its content.
    # Recenter after restoring the capture size so a root-window grab includes the footer.
    widget.resize(expected)
    app.processEvents()
    if widget.size() != expected:
        raise RuntimeError(
            f"{spec.filename} needs a {expected.width()}x{expected.height()} "
            "virtual screen. Run it with QT_QPA_PLATFORM=xcb xvfb-run -a -s "
            "'-screen 0 1600x1400x24'."
        )
    screen = widget.screen() or app.primaryScreen()
    if screen is not None:
        frame = widget.frameGeometry()
        frame.moveCenter(screen.geometry().center())
        widget.move(frame.topLeft())
    widget.repaint()
    _wait_for_paint(50)
    if spec.expanded_advanced_details and isinstance(
        widget, DataInterpretationPreviewDialog
    ):
        widget.match_advanced_toggle.click()
        app.processEvents()
        _settle_window_for_capture(widget)


def _capture(
    widget: QWidget,
    output_path: Path,
    spec: CanonicalCaptureSpec,
) -> None:
    if not output_path.match(spec.filename):
        raise RuntimeError(
            f"Capture spec {spec.filename} does not match {output_path.name}."
        )
    last_error: RuntimeError | None = None
    first_frame = output_path.with_name(f".{output_path.stem}-frame-1.png")
    for _attempt in range(3):
        try:
            for frame in (first_frame, output_path):
                _settle_window_for_capture(widget)
                save_capture_png(_grab_window(widget), frame, optimize=True)
                _assert_complete_capture_frame(widget, frame, spec)
            assert_consecutive_complete_frames(first_frame, output_path)
        except RuntimeError as exc:
            last_error = exc
            widget.update()
            continue
        finally:
            first_frame.unlink(missing_ok=True)
        return
    raise RuntimeError(
        f"Window capture did not fully repaint after 3 attempts: {output_path.name}"
    ) from last_error


def _assert_complete_capture_frame(
    widget: QWidget,
    screenshot: Path,
    spec: CanonicalCaptureSpec,
) -> None:
    _assert_step_navigation_visible(widget, screenshot)
    with Image.open(screenshot) as frame:
        if spec.step_title == DATA_IMPORT_STEP_TITLES[-1]:
            _assert_review_surface_rendered(widget, frame)
        _assert_canonical_png_artifact(frame, spec)
        _assert_text_controls_rendered(
            widget,
            frame,
            _canonical_text_controls(widget, spec),
            surface_name="Canonical capture text",
        )
        if isinstance(widget, DataInterpretationPreviewDialog):
            _assert_wizard_content(widget, frame)
    _assert_no_clipped_inline_actions(widget, screenshot)
    _assert_single_vertical_scroll_owner(widget, screenshot)


def _grab_window(widget: QWidget) -> QPixmap:
    """Capture the real xcb window surface used by the canonical artifact run."""
    _require_xcb_capture(QApplication.platformName())
    screen = widget.screen() or QApplication.primaryScreen()
    if screen is None:
        raise RuntimeError("xcb window capture requires an available screen.")
    top_left = widget.mapToGlobal(widget.rect().topLeft())
    root_window = cast(Any, 0)
    return screen.grabWindow(
        root_window,
        top_left.x(),
        top_left.y(),
        widget.width(),
        widget.height(),
    )


def _require_xcb_capture(platform_name: str) -> None:
    if platform_name.strip().casefold() != "xcb":
        raise RuntimeError(
            "Canonical Data Import captures require the xcb platform under Xvfb."
        )


def _wait_for_paint(milliseconds: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(milliseconds, loop.quit)
    loop.exec()


def _settle_window_for_capture(widget: QWidget) -> None:
    """Flush layout and paint work before reading the native xcb surface."""
    widget.ensurePolished()
    widget.updateGeometry()
    layout = widget.layout()
    if layout is not None:
        layout.invalidate()
        layout.activate()
    visible_children = [
        child for child in widget.findChildren(QWidget) if child.isVisibleTo(widget)
    ]
    for child in visible_children:
        child.ensurePolished()
        child.updateGeometry()
        child.update()
    widget.update()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.UpdateRequest)
    app = QApplication.instance()
    if isinstance(app, QApplication):
        app.processEvents()
    widget.repaint()
    for child in visible_children:
        child.repaint()
    if isinstance(app, QApplication):
        app.processEvents()
    _wait_for_paint(150)


def _assert_step_navigation_visible(widget: QWidget, output_path: Path) -> None:
    for label in getattr(widget, "step_labels", []):
        rect = label.rect().translated(label.mapTo(widget, QPoint()))
        if not widget.rect().contains(rect):
            raise RuntimeError(
                "Step navigation appears clipped in "
                f"{output_path.name}: {label.text()} at "
                f"({rect.left()}, {rect.top()})-({rect.right()}, {rect.bottom()})"
            )


def _assert_review_surface_rendered(
    widget: QWidget, screenshot: Path | ImageFile
) -> None:
    """Verify all six decisions and the visible recipe action in the final frame."""
    items = widget.findChildren(QLabel, "DataImportReviewItem")
    visible_items = {label.text() for label in items if label.isVisibleTo(widget)}
    expected = {
        "EEG data",
        "Metadata",
        "Label source",
        "Label placement",
        "Resource check",
        "Recipe",
    }
    if visible_items != expected:
        raise RuntimeError(f"Import review rows changed: {sorted(visible_items)}")
    controls: list[QWidget] = [
        label
        for label in widget.findChildren(QLabel)
        if label.isVisibleTo(widget)
        and label.objectName().startswith("DataImportReview")
    ]
    for name in ("DataImportReviewSummary", "DataImportReviewStatus"):
        if sum(control.objectName().startswith(name) for control in controls) != len(
            expected
        ):
            raise RuntimeError(f"Import review must show six {name} labels.")
    controls.append(_visible_label_with_text(widget, "Import review"))
    controls.extend(
        button
        for button in widget.findChildren(QPushButton)
        if button.isVisibleTo(widget)
        and button.objectName() == "DataImportReviewAction"
    )
    _assert_text_controls_rendered(
        widget,
        screenshot,
        controls,
        surface_name="Import review",
    )


def _assert_canonical_png_artifact(
    screenshot: Path | ImageFile,
    spec: CanonicalCaptureSpec,
) -> None:
    """Validate canonical encoding and fixed text coverage without Qt geometry."""
    with open_frame(screenshot) as captured:
        filename = Path(str(captured.filename)).name
        if captured.mode != "RGB" or captured.size != spec.expected_size:
            raise RuntimeError(
                f"Canonical artifact must be a {spec.expected_size[0]}x"
                f"{spec.expected_size[1]} RGB PNG; got {captured.size[0]}x"
                f"{captured.size[1]} {captured.mode}: {filename}"
            )
        if "dpi" in captured.info:
            raise RuntimeError(
                "Canonical artifact retains Qt DPI metadata that can render "
                f"unpainted regions: {filename}"
            )
        grayscale = captured.convert("L")

    def require_text(
        bounds: tuple[int, int, int, int], minimum_bright_pixels: int, description: str
    ) -> None:
        if sum(grayscale.crop(bounds).histogram()[110:]) < minimum_bright_pixels:
            raise RuntimeError(
                f"Canonical artifact did not render {description}: {filename}"
            )

    primary = f"primary action {spec.primary_action!r}"
    if not spec.has_wizard_chrome:
        require_text((20, 24, 180, 49), 100, f"title {spec.title!r}")
        require_text((815, 670, 880, 700), 50, primary)
        return

    width, height = spec.expected_size
    step_width = max((width - 40 - 32) // 5, 1)
    for index, expected_text in enumerate(WIZARD_STEP_TEXT):
        left = 20 + index * (step_width + 8)
        require_text(
            (left + 4, 24, min(left + step_width - 4, width), 47),
            35,
            f"step label {expected_text!r}",
        )
    require_text((25, height - 45, 96, height - 14), 50, "Cancel action")
    require_text(
        (max(width - 280, 0), height - 45, width - 20, height - 12), 180, primary
    )


def _canonical_text_controls(
    widget: QWidget,
    spec: CanonicalCaptureSpec,
) -> list[QWidget]:
    title_label = _visible_label_with_text(widget, spec.title)
    if title_label.objectName() != "DataImportPanelTitle":
        raise RuntimeError(f"Missing active page title for {spec.filename}.")

    def action(attribute: str, text: str, name: str) -> QPushButton:
        button = getattr(widget, attribute, None)
        if (
            button is None
            or not isinstance(button, QPushButton)
            or button.text() != text
            or not button.isVisibleTo(widget)
        ):
            raise RuntimeError(f"{name} action contract changed for {spec.filename}.")
        return button

    if not spec.has_wizard_chrome:
        return [title_label, action("close_button", spec.primary_action, "Close")]

    step_labels = getattr(widget, "step_labels", None)
    if not isinstance(step_labels, list):
        raise RuntimeError(f"Missing wizard steps for {spec.filename}.")
    actual_steps = tuple(
        label.text() for label in step_labels if isinstance(label, QLabel)
    )
    if actual_steps not in {WIZARD_STEP_TEXT, WIZARD_COMPACT_STEP_TEXT} or len(
        actual_steps
    ) != len(step_labels):
        raise RuntimeError(f"Wizard step text contract changed for {spec.filename}.")
    if actual_steps == WIZARD_COMPACT_STEP_TEXT and any(
        label.toolTip() != title
        for label, title in zip(step_labels, DATA_IMPORT_STEP_TITLES, strict=True)
    ):
        raise RuntimeError(
            f"Compact wizard steps lose their full names in {spec.filename}."
        )
    if not all(label.isVisibleTo(widget) for label in step_labels):
        raise RuntimeError(f"Wizard steps are hidden in {spec.filename}.")
    primary, other = "next_button", "apply_button"
    if spec.step_title == DATA_IMPORT_STEP_TITLES[-1]:
        primary, other = other, primary
    inactive = getattr(widget, other, None)
    if (
        inactive is not None
        and isinstance(inactive, QWidget)
        and inactive.isVisibleTo(widget)
    ):
        raise RuntimeError(f"Primary action contract changed for {spec.filename}.")
    return [
        title_label,
        *step_labels,
        action("cancel_button", "Cancel", "Cancel"),
        action(primary, spec.primary_action, "Primary"),
    ]


def _visible_label_with_text(widget: QWidget, expected_text: str) -> QLabel:
    matches = [
        label
        for label in widget.findChildren(QLabel)
        if label.text() == expected_text and label.isVisibleTo(widget)
    ]
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected one visible title {expected_text!r}, found {len(matches)}."
        )
    return matches[0]


def _assert_text_controls_rendered(
    widget: QWidget,
    screenshot: Path | ImageFile,
    controls: list[QWidget],
    *,
    surface_name: str,
) -> None:
    with open_frame(screenshot) as captured:
        filename = Path(str(captured.filename)).name
        for control in controls:
            top_left = control.mapTo(widget, QPoint(0, 0))
            bounds = (
                max(top_left.x(), 0),
                max(top_left.y(), 0),
                min(top_left.x() + control.width(), captured.width),
                min(top_left.y() + control.height(), captured.height),
            )
            name = (
                qt_control_text(control)
                or control.objectName()
                or type(control).__name__
            )
            region = captured.crop(bounds).convert("RGB")
            assert_region_has_no_unpainted_block(
                captured,
                bounds,
                surface_name=f"{surface_name}: {name}",
            )
            assert_region_matches_reference(
                captured,
                bounds,
                qt_reference_image(control.grab()),
                surface_name=f"{surface_name}: {name}",
                minimum_edge_recall=0.70,
                maximum_changed_pixel_ratio=1.0,
            )
            border_margin = min(4, region.width // 4, region.height // 4)
            if border_margin:
                region = region.crop(
                    (
                        border_margin,
                        border_margin,
                        region.width - border_margin,
                        region.height - border_margin,
                    )
                )
            histogram = region.convert("L").histogram()
            pixel_count = sum(histogram)
            glyph_pixels = sum(histogram[110:])
            # A short summary can occupy only a fraction of its grid column.
            if (
                isinstance(control, QLabel)
                and control.objectName() == "DataImportReviewSummary"
            ):
                text_width = control.fontMetrics().horizontalAdvance(control.text())
                pixel_count = min(pixel_count, text_width * region.height)
            if not pixel_count or glyph_pixels < pixel_count * 0.01:
                raise RuntimeError(
                    f"{surface_name} was not fully rendered in {filename}: {name}"
                )


def _assert_single_vertical_scroll_owner(
    widget: QWidget,
    screenshot: Path,
) -> None:
    """Reject nested vertical scrolling inside the wizard's content scroller."""
    if not isinstance(widget, DataInterpretationPreviewDialog):
        return
    nested = []
    for area in widget.findChildren(QAbstractScrollArea):
        if area is widget.scroll_area or not area.isVisibleTo(widget):
            continue
        scrollbar = area.verticalScrollBar()
        if scrollbar is not None and scrollbar.maximum() > 0 and scrollbar.isVisible():
            nested.append(area)
    if nested:
        names = [area.objectName() or type(area).__name__ for area in nested]
        raise RuntimeError(
            f"Wizard has nested vertical scroll owners in {screenshot.name}: {names}."
        )
    horizontal = widget.scroll_area.horizontalScrollBar()
    if horizontal is not None and horizontal.maximum() > 0:
        raise RuntimeError(
            f"Wizard content requires horizontal scrolling in {screenshot.name}."
        )


def _assert_wizard_content(
    widget: DataInterpretationPreviewDialog, frame: ImageFile
) -> None:
    # Step labels, Cancel and the active action already receive the stricter
    # text-control comparison. Only the content area has separate tolerances.
    control = widget.scroll_area
    rect = control.rect().translated(control.mapTo(widget, QPoint()))
    bounds = (rect.left(), rect.top(), rect.right() + 1, rect.bottom() + 1)
    assert_region_has_no_unpainted_block(frame, bounds, surface_name="Wizard content")
    assert_region_matches_reference(
        frame,
        bounds,
        qt_reference_image(control.grab()),
        surface_name="Wizard content",
        minimum_edge_recall=0.42,
        maximum_changed_pixel_ratio=0.55,
    )


def _assert_no_clipped_inline_actions(widget: QWidget, output_path: Path) -> None:
    for button in widget.findChildren(QPushButton):
        if button.objectName() != "DataImportInlineAction" or not button.isVisible():
            continue
        text_width = button.fontMetrics().horizontalAdvance(button.text()) + 18
        if button.width() < text_width:
            raise RuntimeError(
                "Inline action appears clipped in "
                f"{output_path.name}: {button.text()} width={button.width()} "
                f"needed={text_width}"
            )


if __name__ == "__main__":
    raise SystemExit(main())
