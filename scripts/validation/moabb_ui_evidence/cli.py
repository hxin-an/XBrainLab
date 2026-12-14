"""CLI for source-bound MOABB Qt evidence capture."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from scripts.dev.evidence_io import write_json_atomic
from scripts.validation.capture_config import isolated_capture_config
from scripts.validation.moabb_user_journeys.registry import (
    DEFAULT_REGISTRY_PATH,
    REPO_ROOT,
    load_registry,
)
from scripts.validation.moabb_user_journeys.storage import (
    RUN_ID_PATTERN,
    build_plan,
    default_plan_path,
    load_validated_plan,
    validate_plan_cache,
)

from .contract import MANIFEST_NAME, require_build_output_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.validation.moabb_ui_evidence",
        description=(
            "Capture exact-source MOABB journeys through real Qt and "
            "ApplicationService state."
        ),
    )
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    parser.add_argument(
        "--plan", type=Path, help="Resource plan path to write or verify."
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--run-id", help="Capture all datasets using a verified plan.")
    action.add_argument(
        "--write-plan",
        action="store_true",
        help="Write the full no-download resource plan and exit before Qt startup.",
    )
    action.add_argument(
        "--files-only",
        action="store_true",
        help="Verify every planned cache file without starting Qt or writing a capture.",
    )
    parser.add_argument("--profile", choices=("smoke", "showcase"), default="smoke")
    parser.add_argument(
        "--mode",
        choices=("complete", "import-review"),
        default="complete",
        help="Import-only mode remains unverified for site publication.",
    )
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--confirm-resource-plan", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.run_id is None and (args.output_dir or args.confirm_resource_plan):
        parser.error("--output-dir and --confirm-resource-plan require --run-id")
    if args.run_id is not None and not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError(
            "run-id must contain only letters, numbers, dot, dash, underscore"
        )
    registry_path = args.registry.resolve()
    registry = load_registry(registry_path)
    if args.write_plan:
        plan = build_plan(registry)
        path = (args.plan or default_plan_path(registry.payload)).resolve()
        write_json_atomic(path, plan)
        summary = {
            "action": "plan",
            "path": str(path),
            "plan_id": plan["plan_id"],
            "datasets": plan["dataset_ids"],
            "expected_download_bytes": plan["expected_download_bytes"],
            "max_download_bytes": plan["max_download_bytes"],
            "serial_downloads": plan["serial_downloads"],
        }
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    plan = load_validated_plan(args.plan, registry=registry)

    # This is the exact-source fail-closed boundary. Qt is not imported until
    # every declared source file has passed size and checksum verification.
    cache = validate_plan_cache(plan)
    if args.files_only:
        summary = {
            "action": "validate",
            "status": "validated",
            "plan_id": plan["plan_id"],
            "registry_sha256": plan["registry_sha256"],
            "file_count": sum(len(files) for files in cache.values()),
            "product_reviews": 0,
        }
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    if args.run_id is None:
        parser.error("Capture requires --run-id.")
    default_output = (
        REPO_ROOT
        / registry.payload["resource_policy"]["evidence_root"]
        / "qt-captures"
        / args.run_id
    )
    output_dir = require_build_output_path(args.output_dir or default_output)
    if output_dir.exists():
        raise FileExistsError(
            f"Capture output already exists; choose a new run-id: {output_dir}"
        )
    output_dir.mkdir(parents=True)

    _configure_qt_environment()
    with isolated_capture_config():
        from PyQt6.QtCore import QThreadPool
        from PyQt6.QtWidgets import QApplication

        from XBrainLab.ui.qt_runtime import (
            configure_qt_platform_for_runtime,
            drain_qt_runtime_after_event_loop,
        )

        configure_qt_platform_for_runtime()
        app = QApplication.instance() or QApplication(sys.argv[:1])
        if not isinstance(app, QApplication):
            raise RuntimeError("MOABB widget capture requires a QApplication.")
        app.setStyle("Fusion")
        from .capture import capture_all_datasets

        payload = capture_all_datasets(
            app=app,
            registry=registry.payload,
            registry_path=registry_path,
            plan=plan,
            cache=cache,
            output_dir=output_dir,
            run_id=args.run_id,
            profile=args.profile,
            mode=args.mode,
            confirm_resource_plan=args.confirm_resource_plan,
        )
        thread_pool = QThreadPool.globalInstance()
        if thread_pool is not None:
            thread_pool.waitForDone(30_000)
        drain_qt_runtime_after_event_loop(app)
        summary = {
            "manifest": str(output_dir / MANIFEST_NAME),
            "status": payload["status"],
            "site_qualification": payload["site_qualification"],
            "datasets": [item["dataset_id"] for item in payload["datasets"]],
        }
        print(json.dumps(summary, indent=2, sort_keys=True))
        return capture_exit_code(payload, mode=args.mode)


def capture_exit_code(payload: dict[str, Any], *, mode: str) -> int:
    """Import-only captures are partial even when every import review succeeds."""
    from scripts.validation.moabb_user_journeys.product import APPROVED_IMPORT_DECISIONS

    if payload["status"] == "failed":
        return 1
    if mode == "import-review":
        if payload["failures"] or not payload["datasets"]:
            return 1
        for item in payload["datasets"]:
            review = item["stages"]["import_review"]
            if (
                review.get("status") != "observed"
                or review.get("decision") not in APPROVED_IMPORT_DECISIONS
            ):
                return 1
    return 0


def _configure_qt_environment() -> None:
    if os.environ.get("QT_QPA_PLATFORM", "").strip():
        return
    if (
        not os.environ.get("DISPLAY", "").strip()
        and not os.environ.get("WAYLAND_DISPLAY", "").strip()
    ):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"


if __name__ == "__main__":
    raise SystemExit(main())
