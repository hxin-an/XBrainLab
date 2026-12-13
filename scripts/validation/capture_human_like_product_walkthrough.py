#!/usr/bin/env python3
"""Capture an automated human-like product walkthrough artifact.

The standalone command runs the synthetic training and Assistant probes on CPU.
This replay uses the real Qt MainWindow, Data Interpretation dialog, ChatPanel,
and ApplicationService command spine. It is UI-observable automation evidence,
not human Windows desktop acceptance.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from math import ceil
from pathlib import Path
from typing import Any, TypeGuard, TypeVar, cast

# Set process-local limits before importing NumPy, PyTorch or the product.
# The CI evidence reader imports this module and must keep its own environment.
if __name__ == "__main__":
    os.environ.update(
        CUDA_VISIBLE_DEVICES="-1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1"
    )

ROOT = Path(__file__).resolve().parents[2]
while str(ROOT) in sys.path:
    sys.path.remove(str(ROOT))
sys.path.insert(0, str(ROOT))

from scripts.validation.active_checkout import assert_active_checkout_import

assert_active_checkout_import(ROOT)

import numpy as np
from PIL import Image
from PIL.ImageFile import ImageFile
from PyQt6.QtCore import (
    QEventLoop,
    QPoint,
    QRect,
    Qt,
    QTimer,
)
from PyQt6.QtGui import QPixmap, QTextLayout, QTextOption
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QDockWidget,
    QLabel,
    QLineEdit,
    QMainWindow,
    QTextBrowser,
    QToolButton,
    QWidget,
)
from scipy import ndimage

from scripts.validation.capture_artifacts import (
    collect_source_identity,
    inspect_screenshot_artifact,
    publication_io_path,
    qt_control_bounds,
    qt_reference_image,
    replace_capture_directory,
    write_capture_manifest,
)
from scripts.validation.capture_config import isolated_capture_config
from scripts.validation.capture_manifest import (
    build_source_bound_capture_session,
    validate_capture_source_binding,
)
from scripts.validation.data_import_capture_contract import (
    DATA_IMPORT_STEP_TITLES,
    WIZARD_COMPACT_STEP_TEXT,
    WIZARD_STEP_TEXT,
    next_step_action,
)
from scripts.validation.human_like_walkthrough.capture import (
    NARROW_WINDOW_SIZE,
    command_summary,
    run_assistant_walkthrough,
    settle_widget_for_capture,
)
from scripts.validation.human_like_walkthrough.contract import (
    ASSISTANT_PHASE_SCREENSHOTS,
    ASSISTANT_RECOVERY_REQUEST,
    ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS,
    ASSISTANT_SCREENSHOT_NAMES,
    build_artifact_contract,
)
from scripts.validation.human_like_walkthrough.data_interpretation import (
    apply_review_choices,
    pairing_rows,
    review_summary_rows,
    show_dialog_step,
    table_state,
    tree_rows,
    wizard_tables,
    write_synthetic_raw_fif,
)
from scripts.validation.human_like_walkthrough.driver import (
    append_chat_transcript,
    drive_assistant_request,
)
from scripts.validation.human_like_walkthrough.evidence import (
    has_manual_mode_selector,
    icon_only_control_contrast_evidence,
)
from scripts.validation.human_like_walkthrough.readiness import (
    MAX_CHANGED_PIXEL_RATIO,
    capture_stable_pair,
    frame_readiness_payload,
    is_nearly_black,
    open_frame,
    png_frame_is_nonblank,
)
from scripts.validation.human_like_walkthrough.readiness import (
    assert_region_has_no_unpainted_block as _assert_region_has_no_unpainted_block,
)
from scripts.validation.human_like_walkthrough.readiness import (
    assert_region_matches_reference as _assert_region_matches_reference,
)
from scripts.validation.human_like_walkthrough.resources import (
    build_resource_smoke_summary,
    resource_snapshot,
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
from scripts.validation.ui_navigation import (
    observe_window_close,
    open_workflow_panel,
    set_window_geometry,
    settle_window_geometry_for_capture,
)
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    Command,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    DatasetSplitPreviewRequest,
    DatasetSplitSpecification,
    EvaluateCommand,
    NewSessionCommand,
    PreprocessCommand,
    PreprocessOperation,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    SaliencyCommand,
    SaveDatasetSplitCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    TrainCommand,
    ValidateInterpretationCommand,
    VisualizeCommand,
    get_application_service,
)
from XBrainLab.backend.application.results import CommandResult
from XBrainLab.backend.application.state import ApplicationStateSnapshot
from XBrainLab.backend.study import Study
from XBrainLab.ui.chat.message_bubble import MessageBubble
from XBrainLab.ui.chat.presentation import (
    ChatTurnCancelability,
    ChatTurnPresentationPhase,
)
from XBrainLab.ui.chat.suggestion_card import AssistantSuggestionCard
from XBrainLab.ui.dialogs.dataset import DataInterpretationPreviewDialog
from XBrainLab.ui.main_window import MainWindow

GENERATOR = "scripts/validation/capture_human_like_product_walkthrough.py"
DEFAULT_OUTPUT_DIR = ROOT / "build" / "dev-artifacts" / "human-like-product"
JSON_ARTIFACT = "human-like-walkthrough.json"
MD_ARTIFACT = "human-like-walkthrough.md"
RECIPE_ARTIFACT = "walkthrough-import.recipe.json"

SCREENSHOT_NAMES: dict[str, str] = {
    "main_initial": "01-main-initial.png",
    "dataset_page": "02-dataset-page.png",
    "source_selection": "03-source-selection.png",
    "wizard_preview": "04-interpretation-preview.png",
    "wizard_metadata": "05-interpretation-metadata.png",
    "wizard_confirm": "05-interpretation-match-labels.png",
    "wizard_review": "05-interpretation-review-import.png",
    "applied": "06-interpretation-applied.png",
    "recipe_reloaded": "07-recipe-reloaded.png",
    "recipe_reapplied": "07-recipe-reapplied.png",
    "preprocess_loaded": "08a-preprocessing-loaded.png",
    "preprocess": "08-preprocessing.png",
    "preprocess_locked": "08b-preprocessing-locked.png",
    "dataset_ready": "09-dataset-ready.png",
    "training_readiness": "10-training-readiness.png",
    "analysis_readiness": "11-analysis-readiness.png",
    "visualization_readiness": "11b-visualization-readiness.png",
    **ASSISTANT_SCREENSHOT_NAMES,
    "reset_boundary": "18-reset-boundary.png",
    "error_recovery": "19-error-recovery.png",
}

DATA_IMPORT_PHASE_SCREENSHOTS = {
    "data_source_selection": "source_selection",
    "data_interpretation_scan_result": "wizard_preview",
    "data_interpretation_preview": "wizard_metadata",
    "data_interpretation_confirm_metadata_labels": "wizard_confirm",
    "data_interpretation_review_and_import": "wizard_review",
}

PHASE_SCREENSHOTS = {
    "app_startup": "main_initial",
    "main_window_initial_state": "dataset_page",
    **DATA_IMPORT_PHASE_SCREENSHOTS,
    "data_interpretation_apply": "applied",
    "data_interpretation_reload_recipe": "recipe_reloaded",
    "data_interpretation_reapply_recipe": "recipe_reapplied",
    "preprocessing_loaded": "preprocess_loaded",
    "preprocessing": "preprocess",
    "preprocessing_locked": "preprocess_locked",
    "epoch_creation": "dataset_ready",
    "training_readiness": "training_readiness",
    "evaluation_visualization_saliency_readiness": "analysis_readiness",
    "visualization_readiness": "visualization_readiness",
    **ASSISTANT_PHASE_SCREENSHOTS,
    "reset_new_session_boundary": "reset_boundary",
    "error_recovery": "error_recovery",
}
REQUIRED_PHASES = tuple(PHASE_SCREENSHOTS)


ARTIFACT_CLAIMS = (
    "Automated Qt evidence covers the declared product workflow phases and visible state contracts.",
    "Every retained screenshot is content-hashed and bound to one source identity.",
)
ARTIFACT_LIMITATIONS = (
    "This automated replay is not human Windows desktop acceptance.",
    "It does not establish native Windows DPI, multi-monitor, long-session, local-model, or scientific-quality claims.",
)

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

MAIN_NAVIGATION_TITLES = (
    "Dataset",
    "Preprocess",
    "Training",
    "Evaluation",
    "Visualization",
)

GEOMETRY_WIDTH_TOLERANCE_PX = 8
WALKTHROUGH_EVENT_ROWS = tuple(
    f"{0.1 + index * 0.55:.2f}\t0.2\t{'left' if index % 2 == 0 else 'right'}"
    for index in range(10)
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=(
            "Directory for screenshots and reports. Each saved recipe retains "
            "its synthetic inputs in a sibling walkthrough-recipe-* bundle."
        ),
    )
    args = parser.parse_args()

    with isolated_capture_config():
        output_dir = Path(args.output_dir)
        run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
        staging_dir = output_dir.parent / f".{output_dir.name}-staging-{run_id}"
        staging_dir.mkdir(parents=True, exist_ok=False)
        capture_started_at = datetime.now(UTC)
        source_identity_at_start = collect_source_identity(ROOT, refresh=True)
        app = QApplication(sys.argv)
        app.setStyle("Fusion")
        payload = capture_walkthrough(app, staging_dir)
        source_identity_at_completion = collect_source_identity(ROOT, refresh=True)
        published_dir = publish_artifact_run(
            staging_dir=staging_dir,
            output_dir=output_dir,
            payload=payload,
            run_id=run_id,
            source_identity_at_start=source_identity_at_start,
            source_identity_at_completion=source_identity_at_completion,
            capture_started_at=capture_started_at,
        )
        print(f"Wrote {published_dir / JSON_ARTIFACT}")
        print(f"Wrote {published_dir / MD_ARTIFACT}")
        return 0 if payload["status"] == "passed" else 1


def publish_artifact_run(
    *,
    staging_dir: Path,
    output_dir: Path,
    payload: dict[str, Any],
    run_id: str,
    source_identity_at_start: Mapping[str, Any],
    source_identity_at_completion: Mapping[str, Any],
    capture_started_at: datetime,
) -> Path:
    """Publish one internally consistent walkthrough run.

    Failed runs are retained separately and never overwrite the last successful
    product evidence. A successful run replaces the whole latest directory, so
    screenshots and reports cannot come from different executions.
    """
    parent = publication_io_path(output_dir.parent)
    parent.mkdir(parents=True, exist_ok=True)
    # Windows can retain read handles on the live capture. Publish a detached copy.
    with tempfile.TemporaryDirectory(prefix=".walkthrough-", dir=parent) as detached:
        publication_dir = Path(detached)
        shutil.copytree(
            publication_io_path(staging_dir), publication_dir, dirs_exist_ok=True
        )
        candidate = _relocate_artifact_payload(payload, staging_dir, publication_dir)
        candidate["artifact_run"] = _build_artifact_run_manifest(
            candidate,
            staging_dir=publication_dir,
            run_id=run_id,
            source_identity_at_start=source_identity_at_start,
            source_identity_at_completion=source_identity_at_completion,
            capture_started_at=capture_started_at,
        )
        if candidate.get("status") == "passed":
            verified, reason = validate_walkthrough_payload(
                candidate, artifact_dir=publication_dir
            )
            if not verified:
                candidate["status"] = candidate["artifact_run"]["status"] = "failed"
                candidate["failure_reason"] = reason
                summary = candidate.setdefault("pass_fail_summary", {})
                summary["passed"] = False
                summary.setdefault("failed_checks", []).append(reason)
        destination = (
            output_dir
            if candidate.get("status") == "passed"
            else _failed_artifact_run_dir(output_dir, run_id)
        )
        destination_io = publication_io_path(destination)
        destination_io.parent.mkdir(parents=True, exist_ok=True)
        published = _relocate_artifact_payload(candidate, publication_dir, destination)
        write_artifacts(publication_dir, published)
        replace_capture_directory(
            publication_dir, destination_io, manifest=JSON_ARTIFACT, variable_files=True
        )
    payload.clear()
    payload.update(published)
    shutil.rmtree(publication_io_path(staging_dir), ignore_errors=True)
    return destination


def _failed_artifact_run_dir(output_dir: Path, run_id: str) -> Path:
    if output_dir.name == "current" and output_dir.parent.name.endswith("-runs"):
        return output_dir.parent / run_id
    return output_dir.parent / f"{output_dir.name}-runs" / run_id


def _relocate_artifact_payload(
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


def _phase_digest(payload: Mapping[str, Any]) -> str:
    """Bind the original observations once, independently of publication location."""
    screenshots = payload.get("screenshots") or {}
    rows = {"phases": payload.get("phases", [])}
    if screenshots:
        directory = Path(next(iter(screenshots.values()))).parent
        rows = _relocate_artifact_payload(rows, directory, Path("<capture>"))
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def _build_artifact_run_manifest(
    payload: dict[str, Any],
    *,
    staging_dir: Path,
    run_id: str,
    source_identity_at_start: Mapping[str, Any],
    source_identity_at_completion: Mapping[str, Any],
    capture_started_at: datetime,
) -> dict[str, Any]:
    screenshots: dict[str, dict[str, Any]] = {}
    for key, path_value in payload.get("screenshots", {}).items():
        candidate = staging_dir / Path(str(path_value)).name
        metadata = inspect_screenshot_artifact(candidate)
        metadata["path"] = candidate.name
        screenshots[str(key)] = metadata
    hashes = {
        key: str(metadata.get("sha256") or "") for key, metadata in screenshots.items()
    }
    completed_at = datetime.now(UTC)
    return {
        "schema_version": 2,
        "run_id": run_id,
        "generated_at_utc": completed_at.isoformat(),
        "status": payload.get("status"),
        "generator": GENERATOR,
        "source_identity": dict(source_identity_at_completion),
        "capture_session": build_source_bound_capture_session(
            source_identity=source_identity_at_completion,
            source_identity_at_start=source_identity_at_start,
            capture_started_at=capture_started_at,
            completed_at=completed_at,
            session_id=run_id,
        ),
        "capture_environment": {
            "platform": sys.platform,
            "qt_platform": (
                QApplication.platformName()
                or os.environ.get("QT_QPA_PLATFORM")
                or "unavailable"
            ),
            "qt_style": "Fusion",
            "scale_factor": os.environ.get("QT_SCALE_FACTOR", "1"),
            "standard_viewport": [WINDOW_SIZE.width(), WINDOW_SIZE.height()],
            "narrow_viewport": [
                NARROW_WINDOW_SIZE.width(),
                NARROW_WINDOW_SIZE.height(),
            ],
        },
        "screenshots": screenshots,
        "claims": list(ARTIFACT_CLAIMS),
        "limitations": list(ARTIFACT_LIMITATIONS),
        "screenshot_sha256": hashes,
    }


@contextmanager
def walkthrough_recipe_source(output_dir: Path) -> Iterator[Path]:
    """Retain each saved recipe and its exact inputs together at their original paths."""
    bundle = Path(
        tempfile.mkdtemp(prefix="walkthrough-recipe-", dir=output_dir.parent)
    ).resolve()
    try:
        yield bundle / "source"
    finally:
        if not (bundle / RECIPE_ARTIFACT).is_file():
            shutil.rmtree(bundle)


def capture_walkthrough(app: QApplication, output_dir: Path) -> dict[str, Any]:
    """Run the walkthrough and return the artifact payload."""
    started_at = time.monotonic()
    frame_readiness: dict[Path, dict[str, object]] = {}
    payload: dict[str, Any] | None = None
    capture_loop = QEventLoop()
    existing_windows = set(app.topLevelWidgets())

    def run() -> None:
        nonlocal payload
        try:
            payload = _run_walkthrough_steps(
                app, output_dir, source_dir, frame_readiness
            )
        except Exception as exc:  # pragma: no cover - artifact failure path
            payload = {
                "status": "failed",
                "failure_reason": "\n".join([str(exc), *getattr(exc, "__notes__", ())]),
                "claim_boundary": claim_boundary(),
                "phases": [],
                "screenshots": {},
            }
        finally:
            try:
                for widget in tuple(app.topLevelWidgets()):
                    if widget in existing_windows:
                        continue
                    try:
                        # MainWindow teardown closes owned PyQtGraph widgets.
                        # Qt may retain those wrappers in this snapshot briefly;
                        # PlotWidget.close() is not idempotent after plotItem=None.
                        if (
                            hasattr(widget, "plotItem")
                            and getattr(widget, "plotItem", None) is None
                        ):
                            continue
                        widget.close()
                    except RuntimeError:
                        # A parent window may already have deleted the wrapper.
                        continue
            finally:
                capture_loop.quit()

    with walkthrough_recipe_source(output_dir) as source_dir:
        QTimer.singleShot(1000, run)
        capture_loop.exec()
        payload = _redact_capture_source(payload, source_dir)
    if not isinstance(payload, dict):
        return {
            "status": "failed",
            "failure_reason": "Walkthrough did not produce a payload.",
            "claim_boundary": claim_boundary(),
            "phases": [],
            "screenshots": {},
            "pass_fail_summary": {
                "passed": False,
                "failed_checks": ["payload missing"],
            },
        }
    return finalize_walkthrough_after_close(
        app, payload, frame_readiness=frame_readiness, started_at=started_at
    )


def _after_close_sample(notes: list[dict[str, Any]]) -> dict[str, Any]:
    """Allow Windows Qt raster workers to exit after their 30 s idle timeout."""
    sample = resource_snapshot("after_close")
    if sample.get("platform_name") != "win32":
        return sample

    deadline = time.monotonic() + 35
    while True:
        summary = build_resource_smoke_summary([*notes, sample])
        remaining = deadline - time.monotonic()
        if (
            remaining <= 0
            or not summary.get("unexpected_extra_os_thread_ids")
            or summary["extra_live_python_thread_native_ids"]
            or summary["after_close_qt_active_threads"]
            or summary["rss_growth_kb"] > summary["rss_limit_kb"]
            or not sample.get("live_python_thread_native_ids")
        ):
            return sample
        time.sleep(min(remaining, 0.25))
        sample = resource_snapshot("after_close")


def finalize_walkthrough_after_close(
    app: QApplication,
    payload: dict[str, Any],
    *,
    frame_readiness: Mapping[Path, dict[str, object]],
    started_at: float,
) -> dict[str, Any]:
    """Finalize resource evidence after walkthrough-owned Qt objects are released."""
    root_failure = (
        str(payload.get("failure_reason") or "").strip()
        if payload.get("status") == "failed"
        else ""
    )
    for _ in range(3):
        app.sendPostedEvents()
        app.processEvents()
        gc.collect()
    resource_notes = list(payload.get("resource_notes", []))
    if shutdown_snapshot_is_clean(payload.get("shutdown_snapshot")):
        resource_notes.append(
            {
                **_after_close_sample(resource_notes),
                "measurement_boundary": "after_walkthrough_return_and_qt_cleanup",
            }
        )
    phases = list(payload.get("phases", []))
    screenshots = dict(payload.get("screenshots", {}))
    ui_quality_review = build_ui_quality_review(phases, screenshots, frame_readiness)
    pass_fail_summary = build_pass_fail_summary(
        phases, screenshots, ui_quality_review, resource_notes=resource_notes
    )
    if root_failure:
        failed_checks = list(pass_fail_summary.get("failed_checks", []))
        pass_fail_summary["failed_checks"] = [
            root_failure,
            *(item for item in failed_checks if item != root_failure),
        ]
        pass_fail_summary["passed"] = False
    status = "passed" if pass_fail_summary["passed"] else "failed"
    return {
        **payload,
        "status": status,
        "failure_reason": (
            ""
            if status == "passed"
            else root_failure or "; ".join(pass_fail_summary["failed_checks"])
        ),
        "resource_notes": resource_notes,
        "phase_sha256": _phase_digest(payload),
        "ui_quality_review": ui_quality_review,
        "pass_fail_summary": pass_fail_summary,
        "elapsed_seconds": round(time.monotonic() - started_at, 3),
    }


_SKIPPED_PROBE = {"executed": False, "status": "not_applicable"}


def _preview_candidate(
    result: CommandResult, stage: str, *, reload: bool = False
) -> tuple[dict[str, Any], str]:
    fields: tuple[str, ...] = ("candidate", "preview")
    if reload:
        fields = ("scan_result", *fields, "validation_decision")
    payload = _required_command_payload(
        result,
        expected_payload_type="recipe_reload_preview"
        if reload
        else "interpretation_preview",
        required_fields=fields,
    )
    candidate_id = _required_payload_id(
        payload["candidate"], "candidate_id", context=f"{stage} interpretation preview"
    )
    return payload, candidate_id


def _show_workflow_panel(app: QApplication, window: Any, index: int) -> None:
    open_workflow_panel(window, index)
    if index == 1:
        window.preprocess_panel.update_panel()
    app.processEvents()


def _run_walkthrough_steps(
    app: QApplication,
    output_dir: Path,
    source_dir: Path,
    frame_readiness: dict[Path, dict[str, object]],
) -> dict[str, Any]:
    resource_notes = [resource_snapshot("start")]
    source_path = write_synthetic_raw_fif(source_dir, WALKTHROUGH_EVENT_ROWS)
    study = Study()
    service = get_application_service(study)
    window = cast(Any, MainWindow(study))
    capture = _Walkthrough(
        app,
        window,
        service,
        source_path,
        output_dir,
        frame_readiness,
    )
    try:
        set_window_geometry(window, WINDOW_SIZE)
        window.show()
        settle_window_geometry_for_capture(app, window, WINDOW_SIZE)
        capture.review_import()
        capture.replay_recipe()
        capture.preprocess()
        capture.epoch_and_split()
        capture.train_and_evaluate()
        resource_notes.append(resource_snapshot("after_analysis"))
        run_assistant_walkthrough(
            app,
            window,
            service,
            capture.user_transcript,
            capture.tool_transcript,
            capture_screenshot=capture.capture_screenshot,
            record_phase=capture.record_phase,
        )
        resource_notes.append(resource_snapshot("after_assistant"))
        capture.reset_and_recover()
        resource_notes.append(resource_snapshot("before_close"))
    finally:
        # Closing the main window is asynchronous even after a failed capture.
        primary = sys.exception()
        try:
            shutdown = observe_window_close(app, window, timeout_ms=12_000)
        except Exception as error:
            if primary is None:
                raise
            primary.add_note(f"MainWindow shutdown failed: {error}")
            raise primary from error
        if not shutdown["ok"]:
            message = "MainWindow did not complete its fenced shutdown before the walkthrough resource snapshot."
            if primary is None:
                raise RuntimeError(message)
            primary.add_note(message)

    return {
        "shutdown_snapshot": shutdown["snapshot"],
        # The after-close resource sample is collected by
        # ``finalize_walkthrough_after_close`` before a pass/fail claim is made.
        "status": "captured",
        "failure_reason": "",
        "claim_boundary": claim_boundary(),
        "artifact_contract": build_artifact_contract(),
        "source_path": sanitize_path(str(source_path.parent)),
        "recipe_path": str(capture.recipe_path),
        "phases": capture.phases,
        "screenshots": capture.screenshots,
        "tool_transcript": capture.tool_transcript,
        "user_facing_message_transcript": capture.user_transcript,
        "resource_notes": resource_notes,
    }


class _Walkthrough:
    """Record commands and screenshots for one window. Study owns all product state."""

    def __init__(
        self,
        app: QApplication,
        window: Any,
        service: ApplicationService,
        source_path: Path,
        output_dir: Path,
        frame_readiness: dict[Path, dict[str, object]],
    ) -> None:
        self.app = app
        self.window = window
        self.service = service
        self.source_path = source_path
        self.output_dir = output_dir
        self.recipe_path = output_dir / RECIPE_ARTIFACT
        self.frame_readiness = frame_readiness
        self.screenshots: dict[str, str] = {}
        self.phases: list[dict[str, Any]] = []
        self.tool_transcript: list[dict[str, Any]] = []
        self.user_transcript: list[dict[str, str]] = []

    def execute(
        self,
        command: Command,
        *,
        expected_publication_generation: int | None = None,
    ) -> tuple[CommandResult, dict[str, Any]]:
        """Keep one ordered command summary. Each phase records its own visible state."""
        result = self.service.execute(
            command,
            expected_publication_generation=expected_publication_generation,
        )
        summary = command_summary(result)
        self.tool_transcript.append(summary)
        return result, summary

    def execute_current(
        self, command: Command
    ) -> tuple[CommandResult, dict[str, Any], int]:
        generation = self.service.get_view_publication().generation
        result, summary = self.execute(
            command, expected_publication_generation=generation
        )
        return result, summary, generation

    def capture_screenshot(self, target: QWidget, key: str) -> str:
        path = capture_named(
            target, self.output_dir, key, frame_readiness=self.frame_readiness
        )
        self.screenshots[key] = path
        return path

    def record_phase(
        self, phase: str, target: QWidget, notes: dict[str, Any]
    ) -> dict[str, Any]:
        row = {
            "phase": phase,
            "screenshot": self.screenshots[PHASE_SCREENSHOTS[phase]],
            **visible_widget_snapshot(target),
            "workflow_state": compact_state(self.service.get_state()),
            "notes": notes,
        }
        self.phases.append(row)
        return row

    def capture_step(
        self,
        phase: str,
        *,
        widget: QWidget | None = None,
        panel: int | None = None,
        notes: dict[str, Any] | Callable[[], dict[str, Any]],
    ) -> None:
        if panel is not None:
            _show_workflow_panel(self.app, self.window, panel)
        target = widget or self.window
        self.capture_screenshot(target, PHASE_SCREENSHOTS[phase])
        self.record_phase(phase, target, notes() if callable(notes) else notes)

    def _checked_candidate(
        self,
        command: ValidateInterpretationCommand | ApplyInterpretationCommand,
    ) -> tuple[dict[str, Any], dict[str, Any], int]:
        """Observe one generation and verify the candidate before the next command."""
        result, summary, generation = self.execute_current(command)
        payload_type = (
            "validation_decision"
            if isinstance(command, ValidateInterpretationCommand)
            else "applied_interpretation"
        )
        payload = _required_command_payload(
            result, expected_payload_type=payload_type, required_fields=(payload_type,)
        )
        detail = payload[payload_type]
        identity = _required_payload_id(detail, "candidate_id", context=payload_type)
        if identity != command.candidate_id:
            raise RuntimeError(
                f"{payload_type} returned candidate_id={identity!r}; expected {command.candidate_id!r}."
            )
        return summary, detail, generation

    def _apply_candidate(
        self,
        candidate_id: str,
        *,
        replay: bool,
    ) -> dict[str, Any]:
        """Validate and apply one generation-bound candidate, probing consent only on first review."""
        validation, detail, validation_generation = self._checked_candidate(
            ValidateInterpretationCommand(candidate_id=candidate_id)
        )
        notes: dict[str, Any] = {"validation": validation}
        if not replay:
            decision = str(detail.get("decision") or "")
            if decision == "blocked":
                raise RuntimeError(
                    "Reviewed interpretation validation is blocked; do not apply the candidate."
                )
            if decision == "needs_confirmation":
                probe, summary, _ = self.execute_current(
                    ApplyInterpretationCommand(candidate_id=candidate_id)
                )
                if probe.ok or probe.error_type.value != "confirmation_required":
                    raise RuntimeError(
                        "Unconfirmed Apply did not preserve the confirmation_required boundary."
                    )
                notes["unconfirmed_apply"] = {"executed": True, **summary}
            elif decision == "safe":
                notes["unconfirmed_apply"] = _SKIPPED_PROBE.copy()
            else:
                raise RuntimeError(
                    "Reviewed interpretation validation returned an unsupported decision: "
                    f"{decision or 'missing'}."
                )
            notes["reviewed_validation"] = detail
        applied, applied_detail, apply_generation = self._checked_candidate(
            ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True),
        )
        notes["reapply" if replay else "applied"] = applied
        notes["strict_review_handoff"] = {
            "candidate_id": candidate_id,
            "validation_candidate_id": detail["candidate_id"],
            "applied_candidate_id": applied_detail["candidate_id"],
            "validation_publication_generation": validation_generation,
            "apply_publication_generation": apply_generation,
        }
        return notes

    def _review_import_choices(
        self,
        dialog: DataInterpretationPreviewDialog,
        scan_result: dict[str, Any],
        validation: dict[str, Any],
    ) -> dict[str, Any]:
        """Observe each import page before explicitly opting in to save its recipe."""
        dialog.show()
        self.app.processEvents()

        def capture_wizard(phase: str, details: Callable[[], dict[str, Any]]) -> None:
            self.capture_step(
                phase,
                widget=dialog,
                notes=lambda: {
                    "active_step": active_dialog_step(dialog),
                    **details(),
                    "ui_geometry": sanitize(wizard_tables(dialog)),
                },
            )

        counts = {key: len(scan_result[key]) for key in ("eeg_files", "label_carriers")}
        capture_wizard(
            "data_source_selection",
            lambda: {
                "selected_source": sanitize_path(str(self.source_path)),
                "input_mode": "file",
                **counts,
            },
        )
        show_dialog_step(dialog, "Load Labels")
        capture_wizard(
            "data_interpretation_scan_result",
            lambda: {
                "decision": validation["decision"],
                **counts,
            },
        )

        apply_review_choices(dialog)
        self.app.processEvents()
        review_choices = dialog.get_result().get("choices", {})
        show_dialog_step(dialog, "Review Metadata")
        capture_wizard(
            "data_interpretation_preview",
            lambda: {
                "review_choices": sanitize(review_choices),
                "metadata_rows": tree_rows(dialog.file_tree),
            },
        )
        show_dialog_step(dialog, "Match Labels")
        capture_wizard(
            "data_interpretation_confirm_metadata_labels",
            lambda: {"file_pairing_rows": pairing_rows(dialog)},
        )
        show_dialog_step(dialog, "Review and Import")
        capture_wizard(
            "data_interpretation_review_and_import",
            lambda: {
                "apply_enabled": dialog.apply_button.isEnabled(),
                "save_recipe_selected": dialog.save_recipe_check.isChecked(),
                "review_summary_rows": review_summary_rows(dialog),
            },
        )
        if dialog.save_recipe_check.isChecked():
            raise RuntimeError("Save recipe must remain optional by default.")
        dialog.save_recipe_check.click()
        if not dialog.get_result().get("save_recipe"):
            raise RuntimeError(
                "Step 5 did not preserve the explicit Save recipe choice."
            )
        dialog.close()
        return review_choices if isinstance(review_choices, dict) else {}

    def review_import(self) -> None:
        self.capture_step(
            "app_startup",
            notes={
                "window_title": self.window.windowTitle(),
                "startup": "MainWindow shown",
            },
        )
        self.capture_step(
            "main_window_initial_state",
            panel=0,
            notes=lambda: {
                "current_panel": "Dataset",
                "ui_geometry": dataset_page_geometry(self.window),
            },
        )
        scan, _ = self.execute(
            ScanSourceCommand(source_path=str(self.source_path), source_hint="file")
        )
        preview, _, _ = self.execute_current(PreviewInterpretationCommand())
        scan_payload = _required_command_payload(
            scan,
            expected_payload_type="scan_result",
            required_fields=("scan_result",),
        )
        preview_payload, preview_candidate_id = _preview_candidate(preview, "initial")
        _, validation_detail, _ = self._checked_candidate(
            ValidateInterpretationCommand(candidate_id=preview_candidate_id),
        )

        dialog = DataInterpretationPreviewDialog(
            self.window.dataset_panel,
            scan_result=scan_payload["scan_result"],
            preview=preview_payload["preview"],
            validation_decision=validation_detail,
        )
        review_choices = self._review_import_choices(
            dialog, scan_payload["scan_result"], validation_detail
        )
        reviewed_preview, _, _ = self.execute_current(
            PreviewInterpretationCommand(
                scan_id=scan_payload["scan_result"]["scan_id"],
                choices=review_choices,
            ),
        )
        _, reviewed_candidate_id = _preview_candidate(reviewed_preview, "reviewed")
        reviewed = self._apply_candidate(reviewed_candidate_id, replay=False)
        self._save_reviewed_recipe(reviewed)

    def _save_reviewed_recipe(self, reviewed: dict[str, Any]) -> None:
        save_recipe, recipe = self.execute(
            SaveInterpretationRecipeCommand(recipe_path=str(self.recipe_path))
        )
        if save_recipe.ok:
            destination = self.source_path.parent.parent / RECIPE_ARTIFACT
            temporary = destination.with_suffix(".tmp")
            shutil.copyfile(self.recipe_path, temporary)
            temporary.replace(destination)
        self.window.dataset_panel.update_panel()
        _show_workflow_panel(self.app, self.window, 0)
        self.capture_step(
            "data_interpretation_apply",
            notes={
                **reviewed,
                "recipe": recipe,
                "ui_geometry": dataset_page_geometry(self.window),
            },
        )

    def replay_recipe(self) -> None:
        recipe_replay_reset, session_reset = self.execute(
            NewSessionCommand(confirmed=True)
        )
        recipe_replay_fresh_session = _fresh_session_after_reset(recipe_replay_reset)
        reload_recipe, reload_note = self.execute(
            ReloadInterpretationRecipeCommand(recipe_path=str(self.recipe_path))
        )
        reload_payload, reload_candidate_id = _preview_candidate(
            reload_recipe, "reloaded", reload=True
        )
        replay = self._apply_candidate(reload_candidate_id, replay=True)
        reload_dialog = DataInterpretationPreviewDialog(
            self.window.dataset_panel,
            scan_result=reload_payload["scan_result"],
            preview=reload_payload["preview"],
            validation_decision=reload_payload["validation_decision"],
            initial_step="Review and Import",
        )
        reload_dialog.show()
        self.app.processEvents()
        replay_notes = {
            "session_reset": session_reset,
            "fresh_session": recipe_replay_fresh_session,
            **replay,
        }
        self.capture_step(
            "data_interpretation_reload_recipe",
            widget=reload_dialog,
            notes=lambda: {
                "reload": reload_note,
                **replay_notes,
                "review_summary_rows": review_summary_rows(reload_dialog),
                "ui_geometry": sanitize(wizard_tables(reload_dialog)),
            },
        )
        reload_dialog.close()
        self.app.processEvents()
        self.window.dataset_panel.update_panel()
        self.capture_step(
            "data_interpretation_reapply_recipe",
            notes={
                **replay_notes,
                "ui_geometry": dataset_page_geometry(self.window),
            },
        )

    def preprocess(self) -> None:
        _show_workflow_panel(self.app, self.window, 1)
        preview_widget = self.window.preprocess_panel.preview_widget
        samples = preview_widget.time_current_curve.xData
        self.capture_step(
            "preprocessing_loaded",
            notes={
                "preview_state": "loaded",
                "channel_count": preview_widget.chan_combo.count(),
                "time_curve_samples": len(samples) if samples is not None else 0,
            },
        )
        _, preprocess = self.execute(
            PreprocessCommand(
                operation=PreprocessOperation.STANDARD,
                low_freq=4.0,
                high_freq=40.0,
                method="z-score",
            ),
        )
        self.capture_step(
            "preprocessing",
            panel=1,
            notes={"preprocess": preprocess},
        )

    def epoch_and_split(self) -> None:
        epoch, epoch_note = self.execute(
            CreateEpochCommand(t_min=0.0, t_max=0.51, event_ids=None)
        )
        if not epoch.ok:
            raise RuntimeError(f"Epoch creation failed: {epoch.message}")
        dataset_note, split_handoff = self._save_split()
        self.capture_step(
            "preprocessing_locked",
            panel=1,
            notes={
                "epoch": epoch_note,
                "preview_state": "locked",
            },
        )
        self.capture_step(
            "epoch_creation",
            panel=2,
            notes={
                "epoch": epoch_note,
                "dataset": dataset_note,
                "split_handoff": split_handoff,
            },
        )

    def _save_split(self) -> tuple[dict[str, Any], dict[str, Any]]:
        split = {
            "split_type": "By Trial",
            "split_unit": "Ratio",
            "value": "0.25",
            "is_option": True,
        }
        split_specification = DatasetSplitSpecification.from_payload(
            {
                "train_type": "Individual",
                "is_cross_validation": False,
                "val_splitters": [split],
                "test_splitters": [split.copy()],
            }
        )
        split_publication_generation = self.service.get_view_publication().generation
        split_preview = self.service.get_dataset_split_preview(
            DatasetSplitPreviewRequest(
                request_id="human-like-product-split-preview",
                publication_generation=split_publication_generation,
                specification=split_specification,
            )
        )
        dataset, dataset_note = self.execute(
            SaveDatasetSplitCommand(
                split_config=split_specification.to_payload(),
                preview_receipt=split_preview.receipt,
            ),
            expected_publication_generation=split_publication_generation,
        )
        split_handoff = _require_deferred_split_handoff(
            dataset,
            specification=split_specification,
            preview_summary=split_preview.receipt.summary_payload(),
        )
        return dataset_note, split_handoff

    def train_and_evaluate(self) -> None:
        _, training = self.execute(
            ConfigureTrainingCommand(
                model_name="SCCNet",
                epoch=1,
                batch_size=2,
                learning_rate=0.001,
                device="cpu",
                output_dir=str(self.output_dir / "training-smoke-output"),
            ),
        )
        train, train_note = self.execute(
            # This is a GUI-observable walkthrough. Keep the command non-blocking and
            # let ``wait_for_training_completion`` pump Qt events until publication is
            # visible. A synchronous command here can wait on a terminal acknowledgement
            # that itself requires the GUI event loop.
            TrainCommand(confirmed=True, interactive=True),
        )
        training_wait = (
            wait_for_training_completion(self.app, self.service)
            if train.ok
            else {"completed": False, "reason": "training command failed"}
        )
        _, evaluate = self.execute(EvaluateCommand())
        _, visualize = self.execute(VisualizeCommand())
        _, saliency = self.execute(SaliencyCommand())
        self.capture_step(
            "training_readiness",
            panel=2,
            notes={
                "training": training,
                "train": train_note,
                "training_wait": training_wait,
            },
        )
        visualization = {
            "visualize": visualize,
            "saliency": saliency,
        }
        self.capture_step(
            "evaluation_visualization_saliency_readiness",
            panel=3,
            notes={"evaluate": evaluate, **visualization},
        )
        self.capture_step("visualization_readiness", panel=4, notes=visualization)

    def reset_and_recover(self) -> None:
        _, new_session_blocked = self.execute(NewSessionCommand())
        _, new_session_confirmed = self.execute(NewSessionCommand(confirmed=True))
        self.window.dataset_panel.update_panel()
        self.window.agent_manager.refresh_backend_status()
        self.capture_step(
            "reset_new_session_boundary",
            panel=0,
            notes={
                "unconfirmed": new_session_blocked,
                "confirmed": new_session_confirmed,
            },
        )

        _, preview_missing_scan = self.execute(PreviewInterpretationCommand())
        _, recovery_scan = self.execute(
            ScanSourceCommand(source_path=str(self.source_path.parent))
        )
        _, recovery_preview = self.execute(PreviewInterpretationCommand())
        self.window.agent_manager.refresh_backend_status()
        drive_assistant_request(
            self.window.agent_manager,
            ASSISTANT_RECOVERY_REQUEST,
        )
        self.app.processEvents()
        append_chat_transcript(
            self.user_transcript,
            self.window.agent_manager.chat_controller.messages,
        )
        self.capture_step(
            "error_recovery",
            notes={
                "blocked_preview": preview_missing_scan,
                "recovery_scan": recovery_scan,
                "recovery_preview": recovery_preview,
            },
        )


def active_dialog_step(dialog: DataInterpretationPreviewDialog) -> str:
    """Return the task step currently presented to the user."""
    index = dialog.step_stack.currentIndex()
    return dialog._step_titles[index] if 0 <= index < len(dialog._step_titles) else ""


def dataset_page_geometry(window: Any) -> dict[str, Any]:
    """Return geometry evidence for the Dataset page main table and sidebar summary."""
    return {
        "dataset_table": table_state(
            window.dataset_panel.table,
            panel=window.dataset_panel,
            right_boundary=window.dataset_panel.sidebar,
        ),
        "aggregate_info": table_state(
            window.dataset_panel.sidebar.info_panel.table,
            panel=window.dataset_panel.sidebar.info_panel,
        ),
    }


def _required_command_payload(
    result: CommandResult,
    *,
    expected_payload_type: str,
    required_fields: tuple[str, ...],
) -> dict[str, Any]:
    """Read and validate one command's detached serializable diagnostics."""
    payload = result.diagnostics
    command_name = result.command_name or "command"
    if not result.ok:
        error_type = result.error_type.value
        message = result.error_message or result.message
        raise RuntimeError(
            f"{command_name} failed ({error_type}) before walkthrough payload "
            f"'{expected_payload_type}' was available: {message}"
        )
    actual_payload_type = payload.get("payload_type")
    if actual_payload_type != expected_payload_type:
        raise RuntimeError(
            f"{command_name} expected payload_type '{expected_payload_type}', "
            f"received {actual_payload_type!r}; available fields: "
            f"{sorted(str(key) for key in payload)}"
        )
    missing = tuple(field for field in required_fields if field not in payload)
    if missing:
        raise RuntimeError(
            f"{command_name} payload '{expected_payload_type}' is missing required "
            f"field(s): {', '.join(missing)}; available fields: "
            f"{sorted(str(key) for key in payload)}"
        )
    return payload


def _required_payload_id(
    value: Any,
    field: str,
    *,
    context: str,
) -> str:
    """Return one non-empty identity from a detached command payload."""
    identity = value.get(field) if isinstance(value, Mapping) else None
    if not isinstance(identity, str) or not identity.strip():
        raise RuntimeError(f"{context} is missing required identity '{field}'.")
    return identity


_CLEARED_SESSION = dict.fromkeys(
    (
        "raw_loaded",
        "preprocessed_available",
        "epoch_exists",
        "dataset_available",
        "has_applied_interpretation",
        "has_recipe",
    ),
    False,
)


def _fresh_session_after_reset(reset: CommandResult) -> dict[str, bool]:
    if not reset.ok:
        raise RuntimeError(
            "The reviewed import session could not be reset before recipe replay."
        )
    state = reset.state
    observed = {
        "raw_loaded": bool(state.raw.loaded),
        "preprocessed_available": bool(state.preprocessed.available),
        "epoch_exists": bool(state.epoch.exists),
        "dataset_available": bool(state.dataset.available),
        "has_applied_interpretation": bool(
            state.interpretation.has_applied_interpretation
        ),
        "has_recipe": bool(state.interpretation.has_recipe),
    }
    if any(observed.values()):
        retained_state = ", ".join(
            name for name, present in observed.items() if present
        )
        raise RuntimeError(
            "The fresh session retained prior workflow state before recipe replay: "
            f"{retained_state}."
        )
    return observed


def _require_deferred_split_handoff(
    result: CommandResult,
    *,
    specification: DatasetSplitSpecification,
    preview_summary: Mapping[str, Any],
) -> dict[str, Any]:
    """Require split confirmation to save intent without publishing datasets."""
    if not result.ok:
        raise RuntimeError(
            "Dataset split confirmation failed before deferred handoff evidence "
            f"was available: {result.message}"
        )
    handoff = _saved_split_handoff(result.state.to_dict()["dataset"])
    if handoff is None:
        raise RuntimeError(
            "Split confirmation did not preserve a saved, unmaterialized split."
        )
    if (
        handoff["split_specification_fingerprint"] != specification.fingerprint
        or handoff["split_preview_summary"] != preview_summary
    ):
        raise RuntimeError("Saved split does not match the accepted preview.")
    return handoff


def _saved_split_handoff(dataset: dict[str, Any]) -> dict[str, Any] | None:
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


def wait_for_training_completion(
    app: QApplication,
    service: ApplicationService,
    *,
    timeout_seconds: float = 90.0,
) -> dict[str, Any]:
    """Keep the UI responsive while the tiny training smoke finishes."""
    deadline = time.monotonic() + timeout_seconds
    last_state = service.get_state()
    while time.monotonic() < deadline:
        app.processEvents()
        last_state = service.get_state()
        if (
            not last_state.training.is_running
            and last_state.training.finished_run_count > 0
        ):
            return {
                "completed": True,
                "finished_run_count": last_state.training.finished_run_count,
            }
        time.sleep(0.02)
    return {
        "completed": False,
        "reason": "training did not finish before the walkthrough timeout",
        "is_running": last_state.training.is_running,
        "finished_run_count": last_state.training.finished_run_count,
    }


def capture_named(
    window: QWidget,
    output_dir: Path,
    key: str,
    *,
    frame_readiness: dict[Path, dict[str, object]],
) -> str:
    """Capture a named screenshot and return its path."""
    path = output_dir / SCREENSHOT_NAMES[key]
    app = QApplication.instance()
    if isinstance(app, QApplication):
        settle_widget_for_capture(app, window)
    frame_readiness[path] = capture_widget(window, path)
    return str(path)


def capture_widget(widget: QWidget, output_path: Path) -> dict[str, object]:
    """Capture a stable pair of complete widget frames and publish the second."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance()

    def capture(frame: Path, attempt: int) -> None:
        if isinstance(app, QApplication):
            delay = 80 if frame == output_path else (180 if attempt else 100)
            settle_widget_for_capture(app, widget, wait_ms=delay)
        _grab_widget_to_path(widget, frame)
        _assert_capture_frame_rendered(widget, frame, logical_name=output_path.name)

    changed_ratio, _ = capture_stable_pair(output_path, capture)
    return frame_readiness_payload(
        changed_pixel_ratio=changed_ratio,
        required_regions=_required_capture_region_names(widget),
    )


def _assert_capture_frame_rendered(
    widget: QWidget, output_path: Path, *, logical_name: str | None = None
) -> None:
    """Require one complete frame before it can count toward the two-frame gate."""
    with Image.open(output_path) as frame:
        if is_nearly_black(frame):
            raise RuntimeError(f"Screenshot is nearly black: {output_path}.")
        _assert_step_navigation_rendered(widget, frame)
        _assert_main_navigation_rendered(widget, frame)
        _assert_right_panels_rendered(widget, frame)
        _assert_assistant_dock_rendered(widget, frame, logical_name=logical_name)


def _assistant_panel(widget: QWidget) -> QWidget | None:
    if widget.objectName() == "AssistantPanel":
        return widget
    return widget.findChild(QWidget, "AssistantPanel")


def _required_capture_region_names(widget: QWidget) -> list[str]:
    regions: list[str] = []
    if getattr(widget, "step_labels", None):
        regions.extend(
            ["Import Review stepper", "Import Review summary", "Import footer"]
        )
    if getattr(widget, "nav_btns", None):
        regions.append("Main navigation")
    if widget.findChildren(QWidget, "RightPanel"):
        regions.append("Workflow sidebar")
    panel = _assistant_panel(widget)
    if panel is not None:
        regions.extend(
            ["Assistant composer", "Assistant activity", "Assistant feedback"]
        )
    return regions or ["Complete widget"]


def _grab_widget_to_path(widget: QWidget, output_path: Path) -> None:
    """Write one widget frame without weakening the post-capture checks."""
    pixmap = _grab_docked_widget_from_composed_window(widget)
    if pixmap is None:
        pixmap = _grab_capture_surface(widget)
    if pixmap.isNull():
        raise RuntimeError(f"Could not grab screenshot for {output_path.name}.")
    if not pixmap.save(str(output_path)):
        raise RuntimeError(f"Could not save screenshot {output_path}.")


def _grab_docked_widget_from_composed_window(widget: QWidget) -> QPixmap | None:
    """Crop a dock from its composed main-window frame when one is available.

    On Linux and offscreen Qt platforms, ``QDockWidget.grab()`` can expose an
    incomplete native backing store even though the owning ``QMainWindow`` is
    fully composed. Floating docks and invalid crop geometry deliberately fall
    back to the regular widget capture path.
    """
    if (
        not isinstance(widget, QDockWidget)
        or widget.isFloating()
        or not widget.isVisible()
    ):
        return None
    main_window = _owning_visible_main_window(widget)
    if main_window is None:
        return None
    try:
        composed = _grab_capture_surface(main_window)
    except RuntimeError:
        return None
    if composed.isNull():
        return None
    return _crop_composed_pixmap(
        composed,
        surface=main_window,
        target=widget,
    )


def _owning_visible_main_window(dock: QDockWidget) -> QMainWindow | None:
    candidate = dock.window()
    if isinstance(candidate, QMainWindow) and candidate.isVisible():
        return candidate
    parent = dock.parentWidget()
    while parent is not None:
        if isinstance(parent, QMainWindow) and parent.isVisible():
            return parent
        parent = parent.parentWidget()
    return None


def _grab_capture_surface(widget: QWidget) -> QPixmap:
    screen = widget.screen() or QApplication.primaryScreen()
    if _use_native_window_capture(
        is_window=widget.isWindow(),
        platform_name=QApplication.platformName(),
        screen_available=screen is not None,
    ):
        if screen is None:
            return QPixmap()
        return screen.grabWindow(
            widget.winId(),
            0,
            0,
            widget.width(),
            widget.height(),
        )
    return widget.grab()


def _crop_composed_pixmap(
    pixmap: QPixmap,
    *,
    surface: QWidget,
    target: QWidget,
) -> QPixmap | None:
    """Map a logical child rect into the composed pixmap's physical pixels."""
    if (
        pixmap.isNull()
        or surface.width() <= 0
        or surface.height() <= 0
        or target.width() <= 0
        or target.height() <= 0
    ):
        return None
    top_left = target.mapTo(surface, QPoint(0, 0))
    logical_rect = QRect(top_left, target.size())
    if not surface.rect().contains(logical_rect):
        return None

    # QPixmap dimensions are physical pixels. Deriving each scale from the
    # captured surface handles both high-DPI devicePixelRatio and platform
    # plugins that return a backing store with a backend-specific pixel size.
    scale_x = pixmap.width() / surface.width()
    scale_y = pixmap.height() / surface.height()
    left, top, right, bottom = qt_control_bounds(top_left, target, scale_x, scale_y)
    physical_rect = QRect(left, top, right - left, bottom - top)
    if (
        physical_rect.width() <= 0
        or physical_rect.height() <= 0
        or not pixmap.rect().contains(physical_rect)
    ):
        return None
    cropped = pixmap.copy(physical_rect)
    return None if cropped.isNull() else cropped


def _use_native_window_capture(
    *,
    is_window: bool,
    platform_name: str,
    screen_available: bool,
) -> bool:
    """Use native capture only on desktop platforms with reliable composition."""
    if not is_window or not screen_available:
        return False
    # X11/Xvfb native grabs can let a native plotting child overpaint the
    # surrounding Qt backing store, producing a black or partially rendered
    # false-positive artifact. QWidget.grab() is deterministic for the Linux
    # product walkthrough while Windows/macOS benefit from native composition.
    return platform_name.strip().lower() in {"windows", "cocoa"}


def _frame_name(frame: Path | ImageFile) -> str:
    return frame.name if isinstance(frame, Path) else Path(str(frame.filename)).name


def _assert_step_navigation_rendered(
    widget: QWidget, screenshot: Path | ImageFile
) -> None:
    """Require the complete Import Review stepper and footer to be painted."""
    step_labels = getattr(widget, "step_labels", [])
    if not isinstance(step_labels, list) or not step_labels:
        if widget.objectName() == "DataImportWizardDialog":
            raise RuntimeError(
                "Import Review capture is missing its step navigation owner."
            )
        return
    if len(step_labels) != len(DATA_IMPORT_STEP_TITLES):
        raise RuntimeError(
            "Wizard step navigation contract requires all five Import Review labels."
        )
    for index, (label, full_title, full_text, compact_text) in enumerate(
        zip(
            step_labels,
            DATA_IMPORT_STEP_TITLES,
            WIZARD_STEP_TEXT,
            WIZARD_COMPACT_STEP_TEXT,
            strict=True,
        ),
        start=1,
    ):
        if not isinstance(label, QLabel) or not label.isVisibleTo(widget):
            raise RuntimeError(
                f"Wizard step navigation is missing visible step {index}: {full_title}."
            )
        actual_label = " ".join(label.text().split())
        if actual_label not in {full_text, compact_text}:
            raise RuntimeError(
                f"Wizard step navigation has stale label {index}: {label.text()!r}."
            )
        if actual_label != full_text and label.toolTip() != full_title:
            raise RuntimeError(
                f"Wizard compact step {index} does not preserve {full_title!r}."
            )

    _assert_text_controls_rendered(
        widget,
        screenshot,
        [*step_labels, *_wizard_footer(widget)],
        surface_name="Import Review controls",
    )


_Control = TypeVar("_Control", bound=QWidget)


def _control(owner: QWidget, name: str, kind: type[_Control]) -> _Control | None:
    value: object = getattr(owner, name, None)
    return value if isinstance(value, kind) else None


def _wizard_footer(widget: QWidget) -> tuple[QLabel, QAbstractButton, QAbstractButton]:
    cancel = _control(widget, "cancel_button", QAbstractButton)
    if cancel is None or not cancel.isVisibleTo(widget) or cancel.text() != "Cancel":
        raise RuntimeError(
            "Import Review capture is missing the visible Cancel action."
        )
    primary_actions = [
        control
        for name in ("next_button", "apply_button")
        if (control := _control(widget, name, QAbstractButton)) is not None
        and control.isVisibleTo(widget)
    ]
    if len(primary_actions) != 1:
        raise RuntimeError(
            "Import Review capture must show exactly one visible primary action."
        )
    primary = primary_actions[0]
    titles = [
        label
        for label in widget.findChildren(QLabel, "DataImportPanelTitle")
        if label.isVisibleTo(widget)
    ]
    if len(titles) != 1 or titles[0].text() not in DATA_IMPORT_STEP_TITLES:
        raise RuntimeError("Import Review capture is missing its active page title.")
    next_action = next_step_action(titles[0].text())
    if next_action is None:
        allowed_primary = primary.text() in {
            "Import EEG Data",
            "Confirm and Import",
            "Apply Remap",
        }
        expected_primary_name = "DataImportConfirmButton"
    else:
        allowed_primary = primary.text() == next_action
        expected_primary_name = "DataImportNextButton"
    if not allowed_primary or primary.objectName() != expected_primary_name:
        raise RuntimeError(
            "Import Review capture has an invalid or stale primary action."
        )
    return titles[0], cancel, primary


def _visible_compact_selector(widget: QWidget) -> QComboBox | None:
    combo = _control(widget, "compact_nav_combo", QComboBox)
    return combo if combo is not None and combo.isVisibleTo(widget) else None


def _assert_main_navigation_rendered(
    widget: QWidget, screenshot: Path | ImageFile
) -> None:
    """Require every workflow destination or the compact selector to be painted."""
    nav_buttons = getattr(widget, "nav_btns", [])
    if not isinstance(nav_buttons, list) or not nav_buttons:
        if isinstance(widget, QMainWindow):
            raise RuntimeError("Main product capture is missing navigation controls.")
        return
    observed_titles = tuple(
        " ".join(button.text().split())
        for button in nav_buttons
        if isinstance(button, QAbstractButton)
    )
    if observed_titles != MAIN_NAVIGATION_TITLES:
        raise RuntimeError(
            "Main navigation does not expose the five workflow destinations."
        )
    visible_buttons = [
        button
        for button in nav_buttons
        if isinstance(button, QAbstractButton) and button.isVisibleTo(widget)
    ]
    compact_combo = _visible_compact_selector(widget)
    if visible_buttons:
        if (
            len(visible_buttons) != len(MAIN_NAVIGATION_TITLES)
            or compact_combo is not None
        ):
            raise RuntimeError(
                "Main navigation mixes incomplete full and compact controls."
            )
        _assert_text_controls_rendered(
            widget,
            screenshot,
            visible_buttons,
            surface_name="Main navigation",
        )
        return
    if compact_combo is None:
        raise RuntimeError("Main navigation has no visible workflow selector.")
    compact_items = tuple(
        compact_combo.itemText(index) for index in range(compact_combo.count())
    )
    if compact_items != MAIN_NAVIGATION_TITLES:
        raise RuntimeError("Compact navigation has a stale workflow destination list.")
    if compact_combo.currentText() not in MAIN_NAVIGATION_TITLES:
        raise RuntimeError("Compact navigation has no current workflow destination.")
    _assert_combo_text_rendered(
        widget,
        screenshot,
        compact_combo,
        surface_name="Compact main navigation",
    )


def _foreground_mask(region: Image.Image) -> Image.Image:
    """Select pixels at least 18 levels from the modal gray background."""
    histogram = region.histogram()
    background = max(range(256), key=histogram.__getitem__)
    return region.point(
        [255 if abs(value - background) >= 18 else 0 for value in range(256)]
    )


def _painted_text_span(region: Image.Image) -> int:
    bounds = _foreground_mask(region).getbbox()
    return bounds[2] - bounds[0] if bounds else 0


def _clipped_control_bounds(
    root: QWidget,
    control: QWidget,
    image: Image.Image,
    probe: QRect | None = None,
) -> tuple[int, int, int, int]:
    local = control.rect() if probe is None else probe
    top_left = control.mapTo(root, local.topLeft())
    scale_x = image.width / max(root.width(), 1)
    scale_y = image.height / max(root.height(), 1)
    left, top, right, bottom = qt_control_bounds(top_left, local, scale_x, scale_y)
    return max(left, 0), max(top, 0), min(right, image.width), min(bottom, image.height)


def _assert_text_controls_rendered(
    root: QWidget,
    screenshot: Path | ImageFile,
    controls: Sequence[QWidget],
    *,
    surface_name: str,
) -> None:
    """Verify expected control text through geometry and glyph-pixel span."""
    if not controls:
        raise RuntimeError(f"{surface_name} has no expected visible controls.")
    with open_frame(screenshot) as captured:
        scale_x = captured.width / max(root.width(), 1)
        for control in controls:
            if not isinstance(control, (QAbstractButton, QLabel)):
                raise RuntimeError(
                    f"{surface_name} includes a non-text capture control."
                )
            if not control.isVisibleTo(root):
                name = control.objectName() or control.__class__.__name__
                raise RuntimeError(f"{surface_name} control is hidden: {name}.")
            if (
                isinstance(control, QToolButton)
                and control.toolButtonStyle() is Qt.ToolButtonStyle.ToolButtonIconOnly
            ):
                _check_icon(root, captured, control, surface_name)
                continue
            text = (
                control.text().replace("&&", "\0").replace("&", "").replace("\0", "&")
            )
            if not text:
                raise RuntimeError(f"{surface_name} includes an empty text control.")
            probes = (
                _button_text_probes(control, text)
                if isinstance(control, QAbstractButton)
                else _label_text_line_probes(control, text, surface_name=surface_name)
            )
            control_bounds = _clipped_control_bounds(root, control, captured)
            _assert_region_has_no_unpainted_block(
                captured,
                control_bounds,
                surface_name=surface_name,
            )
            for local_probe, expected_width in probes:
                bounds = _clipped_control_bounds(root, control, captured, local_probe)
                if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
                    name = control.objectName() or control.__class__.__name__
                    raise RuntimeError(
                        f"{surface_name} control is outside {_frame_name(screenshot)}: {name}."
                    )
                painted_span = _painted_text_span(captured.crop(bounds).convert("L"))
                expected_pixel_width = expected_width * scale_x
                minimum_span = max(int(expected_pixel_width * 0.55), 3)
                if painted_span < minimum_span:
                    ratio = painted_span / max(expected_pixel_width, 1)
                    name = control.objectName() or (
                        f"{control.__class__.__name__}({text!r})"
                    )
                    raise RuntimeError(
                        f"{surface_name} was not fully rendered in "
                        f"{_frame_name(screenshot)}: {name} ({ratio:.1%} text width painted)"
                    )


def _check_icon(
    root: QWidget, screenshot: ImageFile, control: QToolButton, surface_name: str
) -> None:
    name = control.objectName() or control.__class__.__name__
    if control.icon().isNull() or not control.accessibleName().strip():
        raise RuntimeError(
            f"{surface_name} icon-only control is not perceivable: {name}."
        )
    contrast = icon_only_control_contrast_evidence(root, screenshot, control)
    if not contrast["passed"]:
        raise RuntimeError(
            f"{surface_name} icon-only control is not visibly painted: {name} ({contrast})."
        )


def _button_text_probes(control: QAbstractButton, text: str) -> list[tuple[QRect, int]]:
    # Sidebar actions may be left-aligned. Measure the full interior band.
    metrics = control.fontMetrics()
    height = max(metrics.height(), 1)
    y = max((control.height() - height) // 2 - 3, 0)
    band = QRect(4, y, max(control.width() - 8, 1), height + 6)
    return [(band, max(metrics.horizontalAdvance(text), 1))]


def _label_text_line_probes(
    label: QLabel,
    text: str,
    *,
    surface_name: str,
) -> list[tuple[QRect, int]]:
    """Return one content-margin and alignment-aware probe for each label line."""
    content_rect = label.contentsRect()
    if content_rect.width() <= 0 or content_rect.height() <= 0:
        raise RuntimeError(f"{surface_name} label has no usable contents rectangle.")

    metrics = label.fontMetrics()
    horizontal_alignment = label.alignment() & Qt.AlignmentFlag.AlignHorizontal_Mask
    vertical_alignment = label.alignment() & Qt.AlignmentFlag.AlignVertical_Mask
    line_sizes: list[tuple[int, int]] = []
    if label.wordWrap():
        layout = QTextLayout(text, label.font())
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(options)
        layout.beginLayout()
        try:
            while (line := layout.createLine()).isValid():
                line.setLineWidth(float(content_rect.width()))
                line_sizes.append(
                    (
                        max(ceil(line.naturalTextWidth()), 1),
                        max(ceil(line.height()), metrics.height()),
                    )
                )
        finally:
            layout.endLayout()
        if not line_sizes:
            raise RuntimeError(f"{surface_name} label has no text layout lines.")
    else:
        text_width = max(metrics.horizontalAdvance(text), 1)
        if text_width > content_rect.width():
            name = label.objectName() or f"QLabel({text!r})"
            raise RuntimeError(
                f"{surface_name} label text is horizontally clipped: {name} "
                f"needs {text_width}px, has {content_rect.width()}px."
            )
        line_sizes.append((text_width, max(metrics.height(), 1)))

    required_height = sum(height for _, height in line_sizes)
    if required_height > content_rect.height():
        name = label.objectName() or f"QLabel({text!r})"
        raise RuntimeError(
            f"{surface_name} label text is vertically clipped: {name} "
            f"needs {required_height}px, has {content_rect.height()}px."
        )

    vertical_space = content_rect.height() - required_height
    if vertical_alignment == Qt.AlignmentFlag.AlignTop:
        vertical_space = 0
    elif vertical_alignment != Qt.AlignmentFlag.AlignBottom:
        vertical_space //= 2
    local_y = content_rect.y() + vertical_space
    probes: list[tuple[QRect, int]] = []
    for text_width, line_height in line_sizes:
        horizontal_space = content_rect.width() - text_width
        offset = {
            Qt.AlignmentFlag.AlignRight: horizontal_space,
            Qt.AlignmentFlag.AlignHCenter: horizontal_space // 2,
        }.get(horizontal_alignment, 0)
        local_x = content_rect.x() + offset
        probe = QRect(local_x - 3, local_y - 3, text_width + 6, line_height + 6)
        probes.append((probe.intersected(content_rect), text_width))
        local_y += line_height
    return probes


def _assert_combo_text_rendered(
    root: QWidget,
    screenshot: Path | ImageFile,
    control: QComboBox,
    *,
    surface_name: str,
) -> None:
    """Verify a compact selector has nonuniform pixels across its current text."""
    if not control.isVisibleTo(root) or not control.currentText():
        raise RuntimeError(f"{surface_name} is hidden or empty.")
    with open_frame(screenshot) as captured:
        scale_x = captured.width / max(root.width(), 1)
        scale_y = captured.height / max(root.height(), 1)
        metrics = control.fontMetrics()
        expected_width = metrics.horizontalAdvance(control.currentText())
        top_left = control.mapTo(root, QPoint())
        center = top_left.y() + control.height() / 2
        radius = metrics.height() / 2 + 3
        bounds = (
            max(round((top_left.x() + 8) * scale_x), 0),
            max(round((center - radius) * scale_y), 0),
            min(round((top_left.x() + 14 + expected_width) * scale_x), captured.width),
            min(round((center + radius) * scale_y), captured.height),
        )
        painted_span = _painted_text_span(captured.crop(bounds).convert("L"))
        if painted_span < max(int(expected_width * scale_x * 0.55), 3):
            raise RuntimeError(
                f"{surface_name} was not fully rendered in {_frame_name(screenshot)}."
            )


def _assert_right_panels_rendered(
    widget: QWidget, screenshot: Path | ImageFile
) -> None:
    """Require the current workflow sidebar and its visible actions to paint."""
    right_panels = [
        panel
        for panel in widget.findChildren(QWidget, "RightPanel")
        if panel.isVisibleTo(widget)
    ]
    is_main_window_capture = bool(
        getattr(widget, "nav_btns", None) and getattr(widget, "stack", None)
    )
    if (
        is_main_window_capture
        and not right_panels
        and _visible_compact_selector(widget) is None
    ):
        raise RuntimeError("Main product capture is missing its workflow sidebar.")
    if not right_panels:
        return
    visible_actions: list[QWidget] = []
    for panel in right_panels:
        declared_actions = [
            action
            for action in panel.findChildren(QAbstractButton)
            if action.text().strip() and _widget_inside_capture(widget, action)
        ]
        # Evaluation and other read-only pages reuse RightPanel for aggregate
        # information and intentionally declare no workflow actions.
        if not declared_actions:
            continue
        panel_actions = [
            action for action in declared_actions if action.isVisibleTo(widget)
        ]
        if not panel_actions:
            raise RuntimeError("Workflow sidebar has no visible action contract.")
        visible_actions.extend(panel_actions)
    for panel in right_panels:
        top_left = panel.mapTo(widget, QPoint(0, 0))
        bounds = (
            top_left.x(),
            top_left.y(),
            top_left.x() + panel.width(),
            top_left.y() + panel.height(),
        )
        _assert_region_matches_reference(
            screenshot,
            bounds,
            qt_reference_image(panel.grab()),
            surface_name="Right panel",
            minimum_edge_recall=0.70,
            maximum_changed_pixel_ratio=0.55,
            content_inset=2,
        )
    if visible_actions:
        _assert_text_controls_rendered(
            widget,
            screenshot,
            visible_actions,
            surface_name="Workflow sidebar actions",
        )


def _assert_assistant_dock_rendered(
    widget: QWidget,
    screenshot: Path | ImageFile,
    *,
    logical_name: str | None = None,
) -> None:
    """Require the current assistant composer and Send/Stop action to be painted."""
    panel = _assistant_panel(widget)
    if panel is None:
        if isinstance(widget, QDockWidget):
            raise RuntimeError("Assistant dock capture is missing AssistantPanel.")
        return
    with open_frame(screenshot) as captured:
        _check_assistant_controls(
            widget, panel, captured, logical_name or _frame_name(screenshot)
        )


def _check_assistant_controls(
    widget: QWidget, panel: QWidget, screenshot: ImageFile, logical_name: str
) -> None:
    panel_bounds = _clipped_control_bounds(widget, panel, screenshot)
    _assert_region_foreground_content(
        screenshot,
        panel_bounds,
        surface_name="Assistant content",
    )
    send_button = _control(panel, "send_btn", QAbstractButton)
    input_field = _control(panel, "input_field", QWidget)
    if send_button is None or input_field is None:
        raise RuntimeError(
            "Assistant capture is missing its composer or Send/Stop action."
        )
    if has_manual_mode_selector(panel):
        raise RuntimeError("Assistant capture still exposes the legacy mode selector.")
    expected_action = _assistant_action(panel)
    if send_button.text() != expected_action:
        raise RuntimeError(
            f"Assistant capture expected {expected_action}, got {send_button.text()!r}."
        )
    _assert_text_controls_rendered(
        widget,
        screenshot,
        [send_button, *_suggestion_labels(widget, panel, logical_name)],
        surface_name="Assistant primary controls",
    )
    for control, surface, brightness, ratio in (
        (widget.findChild(QWidget, "AssistantDockTitle"), "Assistant title", 80, 0.02),
        (panel.findChild(QWidget, "ControlPanel"), "Assistant composer", 20, 0.85),
        (send_button, "Assistant Send action", 60, 0.05),
        (input_field, "Assistant composer input", 20, 0.65),
    ):
        if control is input_field and not input_field.isVisibleTo(widget):
            raise RuntimeError(
                "Assistant capture is missing its visible composer input."
            )
        if control is not None:
            _assert_painted(widget, screenshot, control, surface, brightness, ratio)
    for feedback in _assistant_feedback(widget, panel, logical_name):
        _assert_painted(widget, screenshot, feedback, "Assistant feedback", 35, 0.015)


def _suggestion_labels(
    widget: QWidget, panel: QWidget, logical_name: str
) -> Iterator[QWidget]:
    suggestion_cards = [
        card
        for card in getattr(panel, "suggestion_prompt_buttons", ())
        if isinstance(card, AssistantSuggestionCard) and card.isVisibleTo(widget)
    ]
    if logical_name == SCREENSHOT_NAMES["assistant_empty"] and not suggestion_cards:
        raise RuntimeError(
            "Assistant empty-state capture is missing its visible suggestion cards."
        )
    for card in suggestion_cards:
        action_text = " ".join(card.text().split())
        if (
            not action_text
            or card.accessibleName() != action_text
            or not card.subtitle().strip()
        ):
            raise RuntimeError(
                "Assistant suggestion is visible without current action copy."
            )
        yield card.title_label
        yield card.subtitle_label


def _assistant_action(panel: QWidget) -> str:
    if not getattr(panel, "is_processing", False):
        return "Send"
    turn = getattr(panel, "_turn_presentation", None)
    if getattr(turn, "phase", None) is ChatTurnPresentationPhase.WAITING:
        return "Waiting"
    cancelability = getattr(turn, "cancelability", ChatTurnCancelability.NONE)
    if cancelability is ChatTurnCancelability.CANCELLABLE:
        return "Stop"
    if cancelability is ChatTurnCancelability.STOPPING:
        return "Stopping"
    return "Working"


def _assistant_feedback(
    root: QWidget, panel: QWidget, logical_name: str
) -> list[QWidget]:
    """Require the state-specific activity, runtime, error, or result feedback."""
    required_widgets: list[QWidget] = []
    if getattr(panel, "is_processing", False):
        for name in ("turn_activity_widget", "confirmation_card_widget"):
            widget = _control(panel, name, QWidget)
            if widget is not None and widget.isVisibleTo(root):
                required_widgets.append(widget)
                break
        else:
            raise RuntimeError(
                "Assistant processing capture is missing activity or decision feedback."
            )

    runtime_phase = getattr(getattr(panel, "_runtime_phase", None), "value", "")
    if runtime_phase in {"idle", "loading", "failed"}:
        runtime_state = _control(panel, "runtime_state_widget", QWidget)
        if runtime_state is None or not runtime_state.isVisibleTo(root):
            raise RuntimeError(
                f"Assistant {runtime_phase} capture is missing runtime feedback."
            )
        required_widgets.append(runtime_state)

    transcript_names = {
        SCREENSHOT_NAMES["assistant_success"],
        SCREENSHOT_NAMES["assistant_error"],
    }
    if logical_name in transcript_names:
        bubbles = [
            bubble
            for bubble in panel.findChildren(MessageBubble)
            if bubble.isVisibleTo(root) and not bubble.is_user
        ]
        if not bubbles:
            raise RuntimeError(
                "Assistant result/error capture is missing transcript feedback."
            )
        required_widgets.append(bubbles[-1])

    return required_widgets


def _widget_inside_capture(root: QWidget, control: QWidget) -> bool:
    top_left = control.mapTo(root, control.rect().topLeft())
    bottom_right = control.mapTo(root, control.rect().bottomRight())
    return root.rect().contains(top_left) and root.rect().contains(bottom_right)


def _assert_painted(
    root: QWidget,
    frame: ImageFile,
    control: QWidget,
    surface_name: str,
    brightness_threshold: int,
    minimum_ratio: float,
) -> None:
    if not control.isVisible():
        return
    bounds = _clipped_control_bounds(root, control, frame)
    _assert_region_has_no_unpainted_block(frame, bounds, surface_name=surface_name)
    histogram = frame.crop(bounds).convert("L").histogram()
    pixel_count = sum(histogram)
    painted = sum(histogram[brightness_threshold:])
    if not pixel_count or painted < pixel_count * minimum_ratio:
        name = control.objectName() or control.__class__.__name__
        ratio = painted / pixel_count if pixel_count else 0.0
        raise RuntimeError(
            f"{surface_name} was not fully rendered in "
            f"{_frame_name(frame)}: {name} ({ratio:.1%} painted)"
        )


def _assert_region_foreground_content(
    screenshot: Path | ImageFile,
    bounds: tuple[int, int, int, int],
    *,
    surface_name: str,
    minimum_foreground_ratio: float = 0.012,
    minimum_component_count: int = 3,
) -> None:
    """Reject sparse line noise that does not resemble painted UI content."""
    with open_frame(screenshot) as captured:
        _assert_region_has_no_unpainted_block(
            captured, bounds, surface_name=surface_name
        )
        left, top, right, bottom = bounds
        region = captured.crop(
            (
                max(left, 0),
                max(top, 0),
                min(right, captured.width),
                min(bottom, captured.height),
            )
        ).convert("L")

    foreground = np.asarray(_foreground_mask(region))
    foreground_ratio = np.count_nonzero(foreground) / foreground.size
    if foreground_ratio < minimum_foreground_ratio:
        raise RuntimeError(
            f"{surface_name} foreground coverage is too sparse in "
            f"{_frame_name(screenshot)}: {foreground_ratio:.2%}."
        )
    row_ratio = foreground.any(axis=1).mean()
    column_ratio = foreground.any(axis=0).mean()
    if row_ratio < 0.08 or column_ratio < 0.12:
        raise RuntimeError(
            f"{surface_name} glyph paint span is incomplete in {_frame_name(screenshot)}: "
            f"rows={row_ratio:.1%}, columns={column_ratio:.1%}."
        )

    # The default 2D structure connects edge neighbours only. Diagonally
    # touching glyphs must remain separate components.
    # Without an output buffer, SciPy returns both the label array and its count.
    labels, count = cast(tuple[np.ndarray, int], ndimage.label(foreground))
    areas = np.bincount(labels.ravel())
    meaningful = [
        areas[index]
        for index, (rows, columns) in enumerate(ndimage.find_objects(labels, count), 1)
        if areas[index] >= 4
        and rows.stop - rows.start >= 2
        and columns.stop - columns.start >= 2
    ]
    meaningful_components = len(meaningful)
    component_ratio = sum(meaningful) / foreground.size
    if meaningful_components < minimum_component_count or component_ratio < 0.004:
        raise RuntimeError(
            f"{surface_name} component paint is incomplete in {_frame_name(screenshot)}: "
            f"components={meaningful_components}, coverage={component_ratio:.2%}."
        )


def visible_widget_snapshot(widget: QWidget) -> dict[str, Any]:
    """Collect transcript text and button states from the same visible widget tree."""
    texts: dict[str, None] = {}
    buttons: list[dict[str, Any]] = []
    for child in widget.findChildren(QWidget):
        if not child.isVisible():
            continue
        if isinstance(child, QAbstractButton):
            text = child.text()
            label = " ".join((text or child.toolTip() or "").split())
            if label:
                buttons.append(
                    {
                        "text": label,
                        "enabled": child.isEnabled(),
                        "checked": child.isChecked() if child.isCheckable() else None,
                        "tooltip": " ".join(child.toolTip().split()),
                    }
                )
        elif isinstance(child, QLabel):
            text = child.text()
        elif isinstance(child, QLineEdit):
            text = child.text() or child.placeholderText()
        elif isinstance(child, QComboBox):
            text = child.currentText()
        elif isinstance(child, QTextBrowser):
            text = child.toPlainText()
        else:
            continue
        if text and (normalized := " ".join(text.split())):
            texts[normalized] = None
    return {"visible_text": list(texts)[:160], "button_state": buttons[:120]}


def compact_state(state: ApplicationStateSnapshot) -> dict[str, Any]:
    """Return a compact workflow state snapshot."""
    data = state.to_dict()
    fields = {
        "raw": ("loaded", "count", "files"),
        "preprocessed": ("available", "count", "operations"),
        "epoch": ("exists", "epoch_count", "event_names"),
        "dataset": (
            "available",
            "count",
            "generator_exists",
            "split_spec_saved",
            "split_specification_fingerprint",
            "split_epoch_revision",
            "split_preview_summary",
            "split_lifecycle",
            "split_materialized",
        ),
        "training": (
            "has_model",
            "model_name",
            "has_training_option",
            "has_trainer",
            "is_running",
            "finished_run_count",
        ),
        "interpretation": (
            "has_scan_result",
            "has_preview",
            "has_validation_decision",
            "has_applied_interpretation",
            "has_recipe",
            "validation_decision",
            "pending_confirmation",
        ),
    }
    snapshot = {
        section: {key: data[section][key] for key in keys}
        for section, keys in fields.items()
    }
    snapshot["interpretation"]["recipe_path"] = sanitize_path(
        str(data["interpretation"]["recipe_path"])
    )
    return {
        "pipeline_stage": data["pipeline_stage"],
        **snapshot,
        "evaluation": data["evaluation"],
        "visualization": data["visualization"],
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
        if (
            phase != "data_interpretation_apply"
            and row.get("fresh_session") != _CLEARED_SESSION
        ):
            yield f"{phase} did not record a cleared fresh session before recipe replay"


def _matches_reviewed_candidate(handoff: dict[str, Any]) -> bool:
    candidate = handoff.get("candidate_id")
    return (
        bool(candidate)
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
        if probe != _SKIPPED_PROBE:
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
        and not result.get("ok")
        and result.get("error_type") == error
    )


def build_workflow_contract_failures(phases: list[dict[str, Any]]) -> list[str]:
    """Validate commands, observable state transitions, and deliberate refusals in report order."""
    by_name = {str(phase.get("phase") or ""): phase for phase in phases}
    notes = {name: row.get("notes") or {} for name, row in by_name.items()}
    failures = list(_required_command_failures(notes))

    if "preprocessing" in notes and not _workflow_state(
        by_name["preprocessing"], "preprocessed"
    ).get("available"):
        failures.append("preprocessing did not produce preprocessed data")
    failures.extend(_review_handoff_failures(notes))
    epoch = by_name.get("epoch_creation")
    if epoch is not None and not _workflow_state(epoch, "epoch").get("exists"):
        failures.append("epoch_creation did not produce epochs")
    handoff = _saved_split_handoff(_workflow_state(epoch or {}, "dataset"))
    if (
        handoff is None
        or notes.get("epoch_creation", {}).get("split_handoff") != handoff
    ):
        failures.append(
            "epoch_creation did not preserve a previewed, saved, unmaterialized split"
        )
    failures.extend(_training_failures(by_name.get("training_readiness")))
    evaluation = "evaluation_visualization_saliency_readiness"
    if evaluation in notes and not _workflow_state(
        by_name[evaluation], "evaluation"
    ).get("available"):
        failures.append(f"{evaluation} did not produce evaluation results")
    failures.extend(_boundary_failures(notes))
    return failures


def _workflow_state(phase: dict[str, Any], section: str) -> dict[str, Any]:
    observed = phase.get("workflow_state")
    value = observed.get(section) if isinstance(observed, dict) else None
    return value if isinstance(value, dict) else {}


def _training_failures(phase: dict[str, Any] | None) -> Iterator[str]:
    if phase is not None:
        dataset = _workflow_state(phase, "dataset")
        if not dataset.get("available"):
            yield "training_readiness did not materialize training datasets at Start Training"
        if not dataset.get("split_materialized"):
            yield "training_readiness did not publish the materialized split after Start Training"
        if not _workflow_state(phase, "training").get("finished_run_count"):
            yield "training_readiness did not finish a training run"
    wait = ((phase or {}).get("notes") or {}).get("training_wait")
    if not isinstance(wait, dict) or not wait.get("completed"):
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
            digests.append(hashlib.sha256(Path(path).read_bytes()).hexdigest())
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
            horizontal_scrollbar_max = state.get("horizontal_scrollbar_max")
            width_gap = viewport_width - header_length
            has_right_boundary = (
                widget_name == "dataset_table"
                or "right_boundary_x" in state
                or "right_gap_to_boundary" in state
            )
            table_right_x = state.get("table_right_x")
            right_boundary_x = state.get("right_boundary_x")
            right_gap_to_boundary = state.get(
                "right_gap_to_boundary", None if has_right_boundary else 0
            )
            partial_visible_rows = state.get("partial_visible_rows")
            fits_panel = (
                header_length <= viewport_width + GEOMETRY_WIDTH_TOLERANCE_PX
                and type(horizontal_scrollbar_max) is int
                and horizontal_scrollbar_max == 0
                and (
                    widget_name != "file_pairing"
                    or state.get("overflowing_controls") == []
                )
            )
            fills_panel = width_gap <= GEOMETRY_WIDTH_TOLERANCE_PX
            fills_content_boundary = not has_right_boundary or (
                type(table_right_x) is int
                and type(right_boundary_x) is int
                and type(right_gap_to_boundary) is int
                and right_gap_to_boundary == right_boundary_x - table_right_x
                and abs(right_gap_to_boundary) <= GEOMETRY_WIDTH_TOLERANCE_PX
            )
            shows_only_complete_rows = partial_visible_rows == []
            row = {
                "phase": phase_name,
                "widget": widget_name,
                "headers": list(state.get("headers", [])),
                "row_count": len(state.get("rows", []))
                if isinstance(state.get("rows"), list)
                else 0,
                "header_length": header_length,
                "viewport_width": viewport_width,
                "width_gap": width_gap,
                "widget_width": geometry_int(state, "widget_width"),
                "panel_width": geometry_int(state, "panel_width"),
                "table_right_x": geometry_int(state, "table_right_x"),
                "right_boundary_x": geometry_int(state, "right_boundary_x"),
                "right_gap_to_boundary": right_gap_to_boundary,
                "horizontal_scrollbar_max": horizontal_scrollbar_max,
                "vertical_scrollbar_max": geometry_int(
                    state,
                    "vertical_scrollbar_max",
                ),
                "partial_visible_rows": partial_visible_rows,
                "fits_panel": fits_panel,
                "fills_panel": fills_panel,
                "fills_content_boundary": fills_content_boundary,
                "shows_only_complete_rows": shows_only_complete_rows,
                "resize_modes": list(state.get("resize_modes", [])),
                "column_widths": list(state.get("column_widths", [])),
                "text_elide_mode": state.get("text_elide_mode"),
                "alternating_row_colors": state.get("alternating_row_colors"),
            }
            rows.append(row)
            if (
                not fits_panel
                or not fills_panel
                or not fills_content_boundary
                or not shows_only_complete_rows
            ):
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
        failure = _frame_readiness_failure(
            row["screenshot"], row.get("frame_readiness")
        )
        if failure:
            return failure
    return ""


def _frame_readiness_failure(
    screenshot_key: str,
    evidence: Any,
) -> str:
    if not isinstance(evidence, dict):
        return f"frame readiness is missing: {screenshot_key}"
    if (
        evidence.get("consecutive_complete_frames") != 2
        or evidence.get("stable") is not True
    ):
        return f"frame readiness did not pass: {screenshot_key}"
    required_regions = evidence.get("required_regions")
    if (
        not isinstance(required_regions, list)
        or not required_regions
        or any(
            not isinstance(region, str) or not region.strip()
            for region in required_regions
        )
    ):
        return f"frame readiness has no required regions: {screenshot_key}"
    changed_ratio = evidence.get("max_changed_pixel_ratio")
    if type(changed_ratio) is not int and type(changed_ratio) is not float:
        return f"frame readiness has an invalid pixel ratio: {screenshot_key}"
    if not 0.0 <= changed_ratio <= MAX_CHANGED_PIXEL_RATIO:
        return f"frame readiness pixel ratio is out of bounds: {screenshot_key}"

    # Walkthrough captures compare consecutive live frames. Reference-image
    # comparisons belong to the separate app-polish capture.
    if (
        evidence.get("reference_regions") != []
        or evidence.get("reference_validated") is not False
        or evidence.get("reference_comparison_count") != 0
        or evidence.get("minimum_reference_edge_recall") != 0.0
        or evidence.get("maximum_reference_changed_pixel_ratio") != 0.0
    ):
        return f"frame claims an unobserved reference comparison: {screenshot_key}"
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
    screenshots = payload["screenshots"]
    review = payload["ui_quality_review"]
    rows = review["screenshot_review"]
    try:
        failure = _observed_review_failure(payload, screenshots, review, rows)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False, "walkthrough phase or review evidence is malformed"
    if failure:
        return False, failure
    files_ok, files_reason = _validate_published_screenshots(payload, screenshots, rows)
    if not files_ok:
        return False, files_reason
    if "not human Windows desktop acceptance" not in payload.get(
        "claim_boundary",
        "",
    ):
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


def _observed_review_failure(
    payload: dict[str, Any],
    screenshots: dict[str, str],
    review: dict[str, Any],
    rows: list[dict[str, Any]],
) -> str:
    frame_failure = _first_frame_readiness_failure(rows)
    if frame_failure:
        return frame_failure
    phases = payload["phases"]
    observed_review = _review_ui_observations(phases, rows, frame_failure)
    tables = observed_review["table_geometry_review"]
    if not tables["passed"] or review.get("table_geometry_review") != tables:
        return "table geometry review disagrees with the observed tables"
    for key, value in observed_review.items():
        if review.get(key) != value:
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
    if payload["pass_fail_summary"] != summary:
        return "walkthrough summary disagrees with the observed evidence"
    return "" if assistant_ok else assistant_reason


def _validate_published_screenshots(
    payload: dict[str, Any],
    screenshots: dict[str, str],
    rows: list[dict[str, Any]],
) -> tuple[bool, str]:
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
    run_value = payload.get("artifact_run")
    run = run_value if isinstance(run_value, Mapping) else {}
    if run.get("schema_version") != 2 or run.get("generator") != GENERATOR:
        return False, "artifact run generator/schema binding is missing"
    if payload.get("phase_sha256") != _phase_digest(payload):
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

    environment_value = run.get("capture_environment")
    environment = environment_value if isinstance(environment_value, Mapping) else {}
    if (
        environment.get("qt_style") != "Fusion"
        or environment.get("standard_viewport")
        != [WINDOW_SIZE.width(), WINDOW_SIZE.height()]
        or environment.get("narrow_viewport")
        != [NARROW_WINDOW_SIZE.width(), NARROW_WINDOW_SIZE.height()]
        or not str(environment.get("qt_platform") or "")
        or not str(environment.get("scale_factor") or "")
    ):
        return False, "artifact run environment/viewport binding is incomplete"
    if run.get("claims") != list(ARTIFACT_CLAIMS):
        return False, "artifact run claims are missing or unsupported"
    if run.get("limitations") != list(ARTIFACT_LIMITATIONS):
        return False, "artifact run limitations are missing or unsupported"

    metadata_value = run.get("screenshots")
    metadata = metadata_value if isinstance(metadata_value, Mapping) else {}
    if set(metadata) != set(file_metadata):
        return False, "artifact run screenshot metadata manifest is incomplete"
    for key, observed in file_metadata.items():
        if metadata[key] != observed:
            return False, f"artifact run screenshot metadata/hash mismatch: {key}"
    return True, ""


def _redact_capture_source(payload: Any, source_dir: Path) -> Any:
    """Mask the fixture in both direct UI text and previously projected diagnostics."""
    replacements = {
        form: token
        for root, token in (
            (source_dir, "<walkthrough_source>"),
            (source_dir.parent, "<walkthrough_recipe_bundle>"),
        )
        for path in (str(root), root.as_posix())
        for form in (path, sanitize_path(path))
    }
    return sanitize(payload, replacements=replacements)


def sanitize(value: Any, *, replacements: Mapping[str, str] | None = None) -> Any:
    """Replace machine-local paths with stable tokens."""
    if isinstance(value, dict):
        return {
            str(sanitize(key, replacements=replacements)): sanitize(
                item, replacements=replacements
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize(item, replacements=replacements) for item in value]
    if isinstance(value, str):
        return sanitize_path(value, replacements=replacements)
    return value


def sanitize_path(text: str, *, replacements: Mapping[str, str] | None = None) -> str:
    """Replace volatile local paths in a string."""
    if replacements is None:
        replacements = {str(tempfile.gettempdir()): "<tmp>", str(ROOT): "<repo>"}
    sanitized = text
    for source, replacement in replacements.items():
        sanitized = sanitized.replace(source, replacement)
    return sanitized


def claim_boundary() -> str:
    """Return the validation claim boundary."""
    return (
        "Automated UI-observable PyQt replay; not human Windows desktop "
        "acceptance. The standalone replay is CPU-only and does not verify GPU execution. "
        "Assistant states use AgentManager and Qt signals with a "
        "deterministic controller, not direct ChatController injection. This is "
        "product-surface evidence, not local-model or tool-call correctness evidence. Windows "
        "launcher click-through, dual-monitor/DPI behavior, and long real local-model "
        "desktop sessions remain human verification."
    )


def render_markdown(payload: dict[str, Any]) -> str:
    """Render a compact Markdown report."""
    run = payload.get("artifact_run", {})
    source = run.get("source_identity", {})
    lines = [
        "# Human-Like Product Walkthrough",
        "",
        f"- status: `{payload.get('status')}`",
        f"- run ID: `{run.get('run_id', '')}`",
        f"- Git revision: `{source.get('commit_sha', '')}`",
        f"- working tree dirty: `{source.get('dirty', '')}`",
        f"- source fingerprint: `{source.get('source_digest', '')}`",
        f"- failure reason: {payload.get('failure_reason') or 'none'}",
        "",
        payload.get("claim_boundary", ""),
        "",
        f"[Full report with phase, thread, memory and capture evidence]({JSON_ARTIFACT})",
    ]
    smoke = payload.get("pass_fail_summary", {}).get("resource_smoke", {})
    if smoke.get("limited_introspection_os_thread_ids"):
        lines.append(
            f"- limited-introspection OS threads: `{smoke['limited_introspection_os_thread_ids']}` "
            f"/ cap `{smoke.get('limited_introspection_os_thread_limit')}`"
        )
    for name, path in payload.get("screenshots", {}).items():
        lines.append(f"- [{name}]({Path(path).name})")
    return "\n".join(lines) + "\n"


def write_artifacts(output_dir: Path, payload: dict[str, Any]) -> None:
    """Write JSON and Markdown artifacts."""
    write_capture_manifest(output_dir / JSON_ARTIFACT, payload)
    (output_dir / MD_ARTIFACT).write_text(render_markdown(payload), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
