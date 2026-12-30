#!/usr/bin/env python3
"""Capture an automated human-like product walkthrough artifact.

The standalone command runs the synthetic training and Assistant probes on CPU.
This replay uses the real Qt MainWindow, Data Interpretation dialog, ChatPanel,
and ApplicationService command spine. It is UI-observable automation evidence,
not human Windows desktop acceptance.
"""

from __future__ import annotations

import gc
import os
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

# Set process-local limits before importing NumPy, PyTorch or the product.
if __name__ == "__main__":
    os.environ.update(
        CUDA_VISIBLE_DEVICES="-1",
        PYTORCH_NVML_BASED_CUDA_CHECK="0",
        OMP_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
    )

ROOT = Path(__file__).resolve().parents[2]
while str(ROOT) in sys.path:
    sys.path.remove(str(ROOT))
sys.path.insert(0, str(ROOT))

from scripts.validation.active_checkout import assert_active_checkout_import

assert_active_checkout_import(ROOT)

from PyQt6.QtCore import (
    QEventLoop,
    QTimer,
)
from PyQt6.QtWidgets import (
    QApplication,
    QWidget,
)

from scripts.validation.capture_artifacts import (
    capture_parser,
    collect_source_identity,
    inspect_screenshot_artifact,
    publication_io_path,
    replace_capture_directory,
    write_capture_manifest,
)
from scripts.validation.capture_config import (
    capture_application,
    isolated_capture_config,
)
from scripts.validation.capture_manifest import (
    build_source_bound_capture_session,
)
from scripts.validation.human_like_walkthrough.capture import (
    NARROW_WINDOW_SIZE,
    command_summary,
    run_assistant_walkthrough,
)
from scripts.validation.human_like_walkthrough.contract import (
    ARTIFACT_CLAIMS,
    ARTIFACT_LIMITATIONS,
    ASSISTANT_RECOVERY_REQUEST,
    GENERATOR,
    PHASE_SCREENSHOTS,
    SKIPPED_PROBE,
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
from scripts.validation.human_like_walkthrough.rendering import (
    capture_named,
    visible_widget_snapshot,
)
from scripts.validation.human_like_walkthrough.report import (
    build_pass_fail_summary,
    build_ui_quality_review,
    phase_digest,
    relocate_artifact_payload,
    saved_split_handoff,
    validate_walkthrough_payload,
)
from scripts.validation.human_like_walkthrough.resources import (
    build_resource_smoke_summary,
    resource_snapshot,
)
from scripts.validation.run_native_platform_product_smoke import (
    shutdown_snapshot_is_clean,
)
from scripts.validation.training_evidence_fixture import capture_training_command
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
from XBrainLab.ui.dialogs.dataset import DataInterpretationPreviewDialog
from XBrainLab.ui.main_window import MainWindow

DEFAULT_OUTPUT_DIR = ROOT / "build" / "dev-artifacts" / "human-like-product"
JSON_ARTIFACT = "human-like-walkthrough.json"
RECIPE_ARTIFACT = "walkthrough-import.recipe.json"

WALKTHROUGH_EVENT_ROWS = tuple(
    f"{0.1 + index * 0.55:.2f}\t0.2\t{'left' if index % 2 == 0 else 'right'}"
    for index in range(10)
)


def main(argv: list[str] | None = None) -> int:
    parser = capture_parser(
        __doc__,
        DEFAULT_OUTPUT_DIR,
        output_help="Directory for screenshots and evidence. Each saved recipe retains "
        "its synthetic inputs in a sibling walkthrough-recipe-* bundle.",
    )
    args = parser.parse_args(argv)
    if __name__ == "__main__":
        import torch

        # Check CPU isolation through the driver before sampling. On WSL its
        # idle poller can otherwise first appear during CPU backward().
        if torch.cuda.is_available():
            raise RuntimeError("The standalone walkthrough requires CPU isolation.")

    with isolated_capture_config():
        output_dir = args.output_dir
        run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
        staging_dir = output_dir.parent / f".{output_dir.name}-staging-{run_id}"
        staging_dir.mkdir(parents=True, exist_ok=False)
        capture_started_at = datetime.now(UTC)
        source_identity_at_start = collect_source_identity(ROOT, refresh=True)
        app = capture_application(argv)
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
        candidate = relocate_artifact_payload(payload, staging_dir, publication_dir)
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
        published = relocate_artifact_payload(candidate, publication_dir, destination)
        write_capture_manifest(publication_dir / JSON_ARTIFACT, published)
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
        "phase_sha256": phase_digest(payload),
        "ui_quality_review": ui_quality_review,
        "pass_fail_summary": pass_fail_summary,
        "elapsed_seconds": round(time.monotonic() - started_at, 3),
    }


def _preview_candidate(
    result: CommandResult, stage: str, *, reload: bool = False
) -> tuple[dict[str, Any], str]:
    fields: tuple[str, ...] = ("candidate", "preview")
    if reload:
        fields = ("scan_result", *fields, "validation_decision")
    payload_type = "recipe_reload_preview" if reload else "interpretation_preview"
    payload = _required_command_payload(result, payload_type, *fields)
    return payload, _candidate_id(
        payload["candidate"], f"{stage} interpretation preview"
    )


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

    def command_notes(self, **commands: Command) -> dict[str, Any]:
        """Execute in phase order and retain the same summaries as the transcript."""
        return {key: self.execute(command)[1] for key, command in commands.items()}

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
        payload = _required_command_payload(result, payload_type)
        detail = payload[payload_type]
        identity = _candidate_id(detail, payload_type)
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
                notes["unconfirmed_apply"] = SKIPPED_PROBE.copy()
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

        def capture_wizard(
            phase: str,
            details: Callable[[], dict[str, Any]],
            *,
            step: str | None = None,
        ) -> None:
            if step is not None:
                show_dialog_step(dialog, step)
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
        capture_wizard(
            "data_interpretation_scan_result",
            lambda: {"decision": validation["decision"], **counts},
            step="Load Labels",
        )

        apply_review_choices(dialog)
        self.app.processEvents()
        review_choices = dialog.get_result().get("choices", {})
        capture_wizard(
            "data_interpretation_preview",
            lambda: {
                "review_choices": sanitize(review_choices),
                "metadata_rows": tree_rows(dialog.file_tree),
            },
            step="Review Metadata",
        )
        capture_wizard(
            "data_interpretation_confirm_metadata_labels",
            lambda: {"file_pairing_rows": pairing_rows(dialog)},
            step="Match Labels",
        )
        capture_wizard(
            "data_interpretation_review_and_import",
            lambda: {
                "apply_enabled": dialog.apply_button.isEnabled(),
                "save_recipe_selected": dialog.review.save_recipe_check.isChecked(),
                "review_summary_rows": review_summary_rows(dialog),
            },
            step="Review and Import",
        )
        if dialog.review.save_recipe_check.isChecked():
            raise RuntimeError("Save recipe must remain optional by default.")
        dialog.review.save_recipe_check.click()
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
        scan_result = _required_command_payload(scan, "scan_result")["scan_result"]
        preview_payload, preview_candidate_id = _preview_candidate(preview, "initial")
        _, validation_detail, _ = self._checked_candidate(
            ValidateInterpretationCommand(candidate_id=preview_candidate_id),
        )

        dialog = DataInterpretationPreviewDialog(
            self.window.dataset_panel,
            scan_result=scan_result,
            preview=preview_payload["preview"],
            validation_decision=validation_detail,
        )
        review_choices = self._review_import_choices(
            dialog, scan_result, validation_detail
        )
        reviewed_preview, _, _ = self.execute_current(
            PreviewInterpretationCommand(
                scan_id=scan_result["scan_id"],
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
            capture_training_command(
                self.output_dir / "training-smoke-output", model_name="SCCNet"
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
        visualization = self.command_notes(
            visualize=VisualizeCommand(), saliency=SaliencyCommand()
        )
        self.capture_step(
            "training_readiness",
            panel=2,
            notes={
                "training": training,
                "train": train_note,
                "training_wait": training_wait,
            },
        )
        self.capture_step(
            "evaluation_visualization_saliency_readiness",
            panel=3,
            notes={"evaluate": evaluate, **visualization},
        )
        self.capture_step("visualization_readiness", panel=4, notes=visualization)

    def reset_and_recover(self) -> None:
        reset = self.command_notes(
            unconfirmed=NewSessionCommand(), confirmed=NewSessionCommand(confirmed=True)
        )
        self.window.dataset_panel.update_panel()
        self.window.agent_manager.refresh_backend_status()
        self.capture_step("reset_new_session_boundary", panel=0, notes=reset)

        recovery = self.command_notes(
            blocked_preview=PreviewInterpretationCommand(),
            recovery_scan=ScanSourceCommand(source_path=str(self.source_path.parent)),
            recovery_preview=PreviewInterpretationCommand(),
        )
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
        self.capture_step("error_recovery", notes=recovery)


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
    result: CommandResult, expected_payload_type: str, *required_fields: str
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
        reason = f"expected payload_type '{expected_payload_type}', received {actual_payload_type!r}"
    else:
        fields = required_fields or (expected_payload_type,)
        missing = [field for field in fields if field not in payload]
        if not missing:
            return payload
        reason = (
            f"payload '{expected_payload_type}' is missing required "
            f"field(s): {', '.join(missing)}"
        )
    available = sorted(str(key) for key in payload)
    raise RuntimeError(f"{command_name} {reason}; available fields: {available}")


def _candidate_id(value: Any, context: str) -> str:
    identity = value.get("candidate_id") if isinstance(value, Mapping) else None
    if not isinstance(identity, str) or not identity.strip():
        raise RuntimeError(f"{context} is missing required identity 'candidate_id'.")
    return identity


def _session_flags(state: ApplicationStateSnapshot) -> dict[str, bool]:
    return {
        "raw_loaded": bool(state.raw.loaded),
        "preprocessed_available": bool(state.preprocessed.available),
        "epoch_exists": bool(state.epoch.exists),
        "dataset_available": bool(state.dataset.available),
        "has_applied_interpretation": bool(
            state.interpretation.has_applied_interpretation
        ),
        "has_recipe": bool(state.interpretation.has_recipe),
    }


def _fresh_session_after_reset(reset: CommandResult) -> dict[str, bool]:
    if not reset.ok:
        raise RuntimeError(
            "The reviewed import session could not be reset before recipe replay."
        )
    observed = _session_flags(reset.state)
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
    handoff = saved_split_handoff(result.state.to_dict()["dataset"])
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


if __name__ == "__main__":
    raise SystemExit(main())
