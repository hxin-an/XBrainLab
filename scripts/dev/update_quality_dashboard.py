#!/usr/bin/env python3
"""Write the final handoff summary from the preceding registered gate results."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from scripts.dev.evidence_io import same_json
from scripts.dev.handoff_evidence_recorder import (
    DOSSIER_NAME,
    SCHEMA_VERSION,
    HandoffEvidenceError,
    read_checkout_identity,
    validate_evidence_root,
    withdraw_dashboard_latest,
)
from scripts.dev.handoff_gate_spec import (
    HANDOFF_GATE_SPECS,
    HANDOFF_RELEASE_PROFILES,
    handoff_profile_check_ids,
)
from scripts.validation.capture_artifacts import collect_source_identity
from scripts.validation.resource_calibration_contract import (
    strict_calibration_failure_reasons,
)


def _read_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise HandoffEvidenceError(f"Expected a JSON object in {path.name}.")
    return value


def _verify_prior_results(dossier: dict, profile: str, source: dict) -> tuple[str, ...]:
    prior = handoff_profile_check_ids(profile)[:-1]
    if (
        not same_json(dossier.get("schema_version"), SCHEMA_VERSION)
        or dossier.get("profile") != profile
    ):
        raise HandoffEvidenceError("Handoff dossier schema or profile is invalid.")
    if not same_json(dossier.get("source_identity"), source):
        raise HandoffEvidenceError("Handoff evidence belongs to a different source.")
    checks = dossier.get("checks")
    if (
        dossier.get("execution_order") != list(prior)
        or not isinstance(checks, dict)
        or set(checks) != set(prior)
    ):
        raise HandoffEvidenceError("Prior handoff gates are missing or out of order.")
    for key in prior:
        record = checks[key]
        if (
            not isinstance(record, dict)
            or record.get("check_id") != key
            or type(record.get("return_code")) is not int
            or record["return_code"]
            not in HANDOFF_GATE_SPECS[key].outcome.allowed_return_codes
            or record.get("timed_out") is not False
            or record.get("failure_reason") != ""
            or record.get("passed") is not True
            or record.get("source_stable") is not True
            or not same_json(record.get("source_before"), source)
            or not same_json(record.get("source_after"), source)
        ):
            raise HandoffEvidenceError(f"Prior handoff gate is not passing: {key}.")
    return prior


def write_summary(args: argparse.Namespace) -> None:
    before = collect_source_identity(ROOT, refresh=True)
    if before.get("error") or not before.get("commit_sha"):
        raise HandoffEvidenceError("Handoff requires a verified source identity.")
    output = args.output_dir.absolute()
    dossier_root, policy = validate_evidence_root(
        output.parent,
        repo_root=ROOT,
        commit_sha=before["commit_sha"],
        allow_external=True,
    )
    evidence_path = args.handoff_evidence_path.resolve()
    calibration_path = args.resource_calibration_path.resolve()
    if (
        output.name != "dashboard"
        or output.resolve() != dossier_root / "dashboard"
        or evidence_path != dossier_root / DOSSIER_NAME
        or calibration_path != dossier_root / "resource-calibration.json"
    ):
        raise HandoffEvidenceError(
            "Dashboard, calibration and dossier must share the registered evidence root."
        )
    # Once recorded, the dashboard files are hashed in the final gate. Only a
    # manifest rerun can reopen them by rebuilding the preceding gate records.
    sealed = False
    try:
        dossier = _read_object(evidence_path)
        recorded = dossier.get("checks")
        sealed = isinstance(recorded, dict) and any(
            handoff_profile_check_ids(profile)[-1] in recorded
            for profile in HANDOFF_RELEASE_PROFILES
        )
        if sealed:
            raise HandoffEvidenceError("Dashboard is recorded. Rerun the manifest.")
    finally:
        if not sealed:
            withdraw_dashboard_latest(dossier_root)
    if before.get("dirty") is not False or not before.get("source_digest"):
        raise HandoffEvidenceError("Handoff requires a verified clean source.")
    branch = args.expected_branch or before["branch"]
    checkout = read_checkout_identity(
        ROOT, expected_branch=branch, require_upstream=True
    )
    if (
        checkout["commit_sha"] != before["commit_sha"]
        or checkout["head_tree_sha"] != before["head_tree_sha"]
    ):
        raise HandoffEvidenceError(
            "Checkout changed before reading the handoff dossier."
        )
    if dossier.get("evidence_root_policy") != policy:
        raise HandoffEvidenceError("Handoff dossier evidence root is stale.")
    if dossier.get("checkout") != checkout:
        raise HandoffEvidenceError("Handoff dossier checkout is stale.")
    prior = _verify_prior_results(dossier, args.handoff_profile, before)
    failures = strict_calibration_failure_reasons(
        _read_object(calibration_path),
        repo_root=ROOT,
        validate_source=True,
        validate_freshness=True,
    )
    if failures:
        raise HandoffEvidenceError("; ".join(failures))
    if read_checkout_identity(
        ROOT, expected_branch=branch, require_upstream=True
    ) != checkout or not same_json(collect_source_identity(ROOT, refresh=True), before):
        raise HandoffEvidenceError("Checkout changed while reading handoff results.")

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "overall_status": "pass",
        "profile": args.handoff_profile,
        "checkout": checkout,
        "source_identity": before,
        "summarized_check_ids": prior,
        "certifies_full_manifest": False,
    }
    output.mkdir(parents=True, exist_ok=True)
    markdown = (
        f"# XBrainLab handoff summary\n\n{branch} at `{before['commit_sha']}`\n\n"
        f"{len(prior)} preceding gates passed. See the [handoff dossier](../{DOSSIER_NAME}) "
        "for the command logs, required artifacts and final validation.\n\n"
        + "\n".join(f"- {key}" for key in prior)
        + "\n"
    )
    # Prepare both views before publishing. Replacing a directory entry never
    # writes through an existing leaf link. History is append-only on rerun.
    with TemporaryDirectory(dir=output) as staging:
        staged = Path(staging)
        (staged / "latest.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
        (staged / "latest.md").write_text(markdown, encoding="utf-8")
        history_path = output / "history.jsonl"
        if history_path.is_symlink() or (
            history_path.exists() and not history_path.is_file()
        ):
            raise HandoffEvidenceError("Dashboard history must be a regular file.")
        with history_path.open("a", encoding="utf-8") as history:
            if os.fstat(history.fileno()).st_nlink != 1:
                raise HandoffEvidenceError(
                    "Dashboard history must not be linked to another file."
                )
            try:
                (staged / "latest.md").replace(output / "latest.md")
                (staged / "latest.json").replace(output / "latest.json")
                history.write(json.dumps(report) + "\n")
                history.flush()
            except OSError:
                withdraw_dashboard_latest(dossier_root)
                raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--handoff", action="store_true", required=True)
    parser.add_argument(
        "--handoff-profile", choices=tuple(HANDOFF_RELEASE_PROFILES), default="handoff"
    )
    parser.add_argument("--expected-branch")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--resource-calibration-path", type=Path, required=True)
    parser.add_argument("--handoff-evidence-path", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        write_summary(args)
    except (HandoffEvidenceError, OSError, ValueError) as exc:
        print(f"Handoff summary failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
