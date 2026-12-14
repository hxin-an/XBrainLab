#!/usr/bin/env python3
"""Run every registered handoff gate and verify the exact-source dossier."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from scripts.dev import handoff_gate_spec as registry
from scripts.dev.handoff_evidence_recorder import (
    DEFAULT_BRANCH,
    HandoffEvidenceError,
    persist_handoff_records,
    record_handoff_command,
    validate_handoff_dossier,
    withdraw_dashboard_latest,
)
from scripts.validation.capture_artifacts import collect_source_identity


class HandoffManifestError(RuntimeError):
    """Raised when the checked-in required-gate registry is inconsistent."""


def _schedule(profile: str) -> tuple[tuple[str, ...], dict[str, list[str]]]:
    """The registry fixes both dossier order and order inside each worker."""
    try:
        required_check_ids = registry.handoff_profile_check_ids(profile)
    except ValueError as error:
        raise HandoffManifestError(str(error)) from error
    groups: dict[str, list[str]] = {name: [] for name in registry.EXECUTION_LANES}
    selected = []
    for key, gate in registry.HANDOFF_GATE_SPECS.items():
        if gate.profile in (None, profile):
            groups[gate.lane].append(key)
            selected.append(key)
    if tuple(selected) != required_check_ids or not required_check_ids:
        raise HandoffManifestError("Handoff release profile drifted from its registry.")
    if (
        groups["serial"] != selected[: len(groups["serial"])]
        or groups["final"] != selected[-1:]
    ):
        raise HandoffManifestError(
            "Handoff requires a serial prefix and one final dashboard."
        )
    return required_check_ids, groups


def _deferred_records(
    run_lane: Callable[[str], list[dict[str, Any]]],
    lanes: list[str],
    required_check_ids: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Run prerequisites first, returning all records in dossier order."""
    deferred = run_lane("prepare")
    if lanes and all(record["passed"] for record in deferred):
        with ThreadPoolExecutor(
            max_workers=len(lanes), thread_name_prefix="handoff-lane"
        ) as pool:
            for records in pool.map(run_lane, lanes):
                deferred.extend(records)

    order = {key: index for index, key in enumerate(required_check_ids)}
    return sorted(deferred, key=lambda record: order[record["check_id"]])


def run_handoff_manifest(
    *,
    repo_root: Path,
    evidence_root: Path,
    model_cache_dir: Path,
    rag_cache_dir: Path,
    expected_branch: str = DEFAULT_BRANCH,
    require_upstream: bool = True,
    allow_external_evidence_root: bool = False,
    release_profile: str = "handoff",
) -> dict[str, Any]:
    """Record all required gates in order, then verify the complete dossier."""
    required_check_ids, groups = _schedule(release_profile)
    root = repo_root.expanduser().resolve()
    output_root = (root / evidence_root.expanduser()).resolve()
    source = collect_source_identity(root, refresh=True)
    if source.get("error"):
        raise HandoffManifestError(str(source["error"]))
    if source.get("dirty") is not False:
        raise HandoffManifestError(
            "Handoff manifest requires a clean full-source identity."
        )
    completed: list[str] = []

    context: dict[str, Any] = {
        "repo_root": root,
        "evidence_root": output_root,
        "release_profile": release_profile,
        "expected_branch": expected_branch,
        "require_upstream": require_upstream,
        "model_cache_dir": model_cache_dir,
        "rag_cache_dir": rag_cache_dir,
        "allow_external_evidence_root": allow_external_evidence_root,
    }

    recording = {**context, "manifest_source_identity": source}

    def run_lane(lane: str) -> list[dict[str, Any]]:
        records = []
        for key in groups[lane]:
            print(
                f"[handoff] section {registry.HANDOFF_GATE_SPECS[key].section}: {key}",
                file=sys.stderr,
                flush=True,
            )
            record = record_handoff_command(
                **recording,
                check_id=key,
                defer_dossier_update=lane not in ("serial", "final"),
            )
            records.append(record)
            if not record["passed"]:
                break
        return records

    def result(ok: bool, reason: str) -> dict[str, Any]:
        return {
            "ok": ok,
            "reason": reason,
            "completed_check_ids": completed,
            "required_check_ids": list(required_check_ids),
            "release_profile": release_profile,
            "dossier_verified": ok,
        }

    def track_results(records: list[dict[str, Any]]) -> str:
        completed.extend(record["check_id"] for record in records)
        for record in records:
            if not record["passed"]:
                reason = record.get("failure_reason") or "gate did not pass"
                return f"{record['check_id']}: {reason}"
        return ""

    if reason := track_results(run_lane("serial")):
        return result(False, reason)

    lanes = [lane for lane in registry.PARALLEL_LANES if groups[lane]]
    deferred = _deferred_records(run_lane, lanes, required_check_ids)
    if reason := track_results(deferred):
        return result(False, reason)
    if deferred:
        persist_handoff_records(**recording, records=deferred)
    if reason := track_results(run_lane("final")):
        return result(False, reason)

    ok, reason = validate_handoff_dossier(**context)
    if not ok:
        withdraw_dashboard_latest(output_root)
    return result(ok, reason)


def _git_head(repo_root: Path) -> str:
    git = shutil.which("git")
    if git is None:
        raise HandoffManifestError("git executable is unavailable.")
    completed = subprocess.run(  # noqa: S603 - fixed git identity query.
        [git, "rev-parse", "HEAD"],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise HandoffManifestError(f"Could not resolve candidate commit: {detail}")
    return completed.stdout.strip()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--evidence-root", type=Path)
    parser.add_argument("--model-cache-dir", type=Path, required=True)
    parser.add_argument("--rag-cache-dir", type=Path, required=True)
    parser.add_argument("--expected-branch", default=DEFAULT_BRANCH)
    parser.add_argument("--no-upstream-check", action="store_true")
    parser.add_argument("--allow-external-evidence-root", action="store_true")
    parser.add_argument(
        "--release-profile",
        choices=tuple(registry.HANDOFF_RELEASE_PROFILES),
        default="handoff",
    )
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    try:
        root = args.repo_root.expanduser().resolve(strict=True)
        evidence_root = args.evidence_root
        if evidence_root is None:
            evidence_root = root / "build" / "handoff-evidence" / _git_head(root)
        result = run_handoff_manifest(
            repo_root=root,
            evidence_root=evidence_root,
            model_cache_dir=args.model_cache_dir,
            rag_cache_dir=args.rag_cache_dir,
            expected_branch=args.expected_branch,
            require_upstream=not args.no_upstream_check,
            allow_external_evidence_root=args.allow_external_evidence_root,
            release_profile=args.release_profile,
        )
    except (HandoffEvidenceError, HandoffManifestError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
