"""Command-line orchestration for resource-bounded MOABB user journeys."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .product import review_dataset
from .registry import (
    DEFAULT_REGISTRY_PATH,
    REPO_ROOT,
    load_registry,
    materialize_dataset,
    select_datasets,
)
from .storage import (
    build_plan,
    default_plan_path,
    load_validated_plan,
    validate_plan_cache,
    write_json_atomic,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.validation.moabb_user_journeys",
        description="Plan and validate MOABB-backed journeys with existing data.",
    )
    parser.add_argument(
        "--registry",
        type=Path,
        default=DEFAULT_REGISTRY_PATH,
        help="Tracked registry path.",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    plan = subparsers.add_parser("plan", help="Write a no-download resource plan.")
    _add_dataset_selection(plan)
    plan.add_argument("--output", type=Path)

    validate = subparsers.add_parser(
        "validate", help="Verify cache integrity and optionally review product import."
    )
    _add_dataset_selection(validate)
    validate.add_argument("--plan", type=Path)
    validate.add_argument("--files-only", action="store_true")
    validate.add_argument("--confirm-resource-plan", action="store_true")
    validate.add_argument("--output", type=Path)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    registry_path = args.registry.resolve()
    registry = load_registry(registry_path)
    if args.action == "plan":
        return _plan(args, registry, registry_path)
    if args.action == "validate":
        return _validate(args, registry, registry_path)
    raise AssertionError(f"Unhandled action: {args.action}")


def _add_dataset_selection(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dataset",
        action="append",
        dest="dataset_ids",
        help="Registry dataset id; repeat to select multiple. Defaults to all.",
    )


def _plan(
    args: argparse.Namespace,
    registry: dict[str, Any],
    registry_path: Path,
) -> int:
    payload = build_plan(
        registry,
        dataset_ids=args.dataset_ids,
        registry_path=registry_path,
    )
    output = (args.output or default_plan_path(registry)).resolve()
    write_json_atomic(output, payload)
    _print_summary(
        {
            "action": "plan",
            "path": str(output),
            "plan_id": payload["plan_id"],
            "datasets": payload["dataset_ids"],
            "expected_download_bytes": payload["expected_download_bytes"],
            "max_download_bytes": payload["max_download_bytes"],
            "serial_downloads": payload["serial_downloads"],
        }
    )
    return 0


def _validate(
    args: argparse.Namespace,
    registry: dict[str, Any],
    registry_path: Path,
) -> int:
    plan = load_validated_plan(
        (args.plan or default_plan_path(registry)).resolve(),
        registry=registry,
        registry_path=registry_path,
        dataset_ids=args.dataset_ids,
    )
    cache = validate_plan_cache(plan)
    reviews: list[dict[str, Any]] = []
    if not args.files_only:
        data_root = Path(plan["data_root"])
        reviews = [
            review_dataset(
                materialize_dataset(dataset, data_root=data_root),
                confirm_resource_plan=args.confirm_resource_plan,
            )
            for dataset in select_datasets(registry, args.dataset_ids)
        ]
    payload = {
        **cache,
        "product_review": reviews,
        "status": (
            "failed" if any(review["failures"] for review in reviews) else "validated"
        ),
    }
    root = REPO_ROOT / registry["resource_policy"]["evidence_root"]
    output = (args.output or root / "validation-receipt.json").resolve()
    write_json_atomic(output, payload)
    _print_summary(
        {
            "action": "validate",
            "path": str(output),
            "status": payload["status"],
            "file_count": len(cache["files"]),
            "product_reviews": len(reviews),
        }
    )
    return 1 if payload["status"] == "failed" else 0


def _print_summary(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))
