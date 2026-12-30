#!/usr/bin/env python3
"""Run public local-only training plus import/preprocess boundary evidence."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from collections import Counter
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast

os.environ.setdefault("MNE_DONTWRITE_HOME", "true")

if __package__:
    from scripts.validation.active_checkout import assert_active_checkout_import
else:
    import active_checkout

    assert_active_checkout_import = active_checkout.assert_active_checkout_import

ROOT = Path(__file__).resolve().parents[2]
assert_active_checkout_import(ROOT)

from scripts.validation.capture_artifacts import publication_io_path
from scripts.validation.fetch_public_eeg_fixtures import resolve_public_fixture_dir
from scripts.validation.report_data_interpretation_format_matrix import (
    PUBLIC_WORKFLOWS,
    reviewed_internal_events,
)
from scripts.validation.training_evidence_fixture import verify_real_training_artifacts
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    Command,
    CommandName,
    CommandResult,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    PreprocessCommand,
    PreprocessOperation,
    PreviewInterpretationCommand,
    QueryStateCommand,
    SaveDatasetSplitCommand,
    ScanSourceCommand,
    TrainCommand,
    ValidateInterpretationCommand,
    get_application_service,
)
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.record import RecordKey


class PublicTrainingFixture(TypedDict):
    name: str
    filename: str
    source_family: str
    label_event_ids: list[str]
    epoch_event_ids: list[str]
    not_label_event_ids: list[str]
    class_map: dict[str, str]
    run_event_mappings: dict[str, dict[str, str]]
    tmin: float
    tmax: float
    boundary_reason: NotRequired[str]
    expected_epoch_block: NotRequired[str]
    split_ratio: NotRequired[float]


def _fixture(
    name: str, case_id: str, *, blocked: str = "", reason: str = ""
) -> PublicTrainingFixture:
    """Use the reviewed import input, retaining the smoke-specific epoch protocol."""
    case = PUBLIC_WORKFLOWS[case_id]
    filename = Path(case.source_entry).name
    classes, excluded, mappings = reviewed_internal_events(
        case.choice_profile, filename
    )
    # The smoke protocol orders non-class codes lexically; the matrix
    # submits them in their original reviewed order.
    excluded.sort()
    fixture: PublicTrainingFixture = {
        "name": name,
        "filename": filename,
        "source_family": case.source_family,
        "label_event_ids": list(classes),
        "epoch_event_ids": list(classes or excluded),
        "not_label_event_ids": excluded,
        "class_map": classes,
        "run_event_mappings": mappings,
        "tmin": 0,
        "tmax": 1.5 if blocked else 2,
    }
    if blocked:
        fixture["expected_epoch_block"] = blocked
        fixture["boundary_reason"] = reason
    else:
        fixture["split_ratio"] = 0.2
    return fixture


PUBLIC_TRAINING_FIXTURES = (
    _fixture("physionet-edf", "public_physionet_motor_edf"),
    _fixture("bbci-gdf", "public_bbci_gdf"),
)

PUBLIC_EPOCH_ONLY_FIXTURES = (
    _fixture(
        "sccn-eeglab",
        "public_sccn_eeglab",
        blocked="does not provide event timing",
        reason="public fixture lacks protocol ground truth for supervised classes",
    ),
    _fixture(
        "mne-cnt",
        "public_mne_cnt",
        blocked="at least 2 selected class labels",
        reason="fixture is too small for class-balanced training evidence",
    ),
)

REQUIRED_PUBLIC_SMOKE_PROTOCOLS = {
    "physionet-edf": "training",
    "bbci-gdf": "training",
    "sccn-eeglab": "import-preprocess-only",
    "mne-cnt": "import-preprocess-only",
}
REQUIRED_PUBLIC_SMOKE_CASE_IDS = frozenset(REQUIRED_PUBLIC_SMOKE_PROTOCOLS)


@dataclass
class SmokeResult:
    """One row in the public cross-source training-smoke report."""

    name: str
    filename: str
    source_family: str
    status: str
    dataset_count: int
    message: str
    protocol: str = "training"
    artifacts_reloaded: bool = False


def _run(service: ApplicationService, command: Command) -> CommandResult:
    result = service.execute(command)
    if not result.ok:
        raise RuntimeError(result.message)
    return result


def _require_supervised_epoch_block(
    result: CommandResult, fixture: PublicTrainingFixture
) -> str:
    if "expected_epoch_block" not in fixture or "boundary_reason" not in fixture:
        raise ValueError("boundary fixture must define its expected block and reason")
    if not result.failed or result.state.epoch.available is not False:
        raise RuntimeError(
            "boundary fixture unexpectedly admitted supervised EEG epoch creation"
        )
    if result.state.interpretation.class_map != fixture["class_map"]:
        raise RuntimeError("boundary fixture lost its reviewed class mapping")
    if fixture["expected_epoch_block"] not in result.message:
        raise RuntimeError(
            f"boundary fixture was blocked for an unexpected reason: {result.message}"
        )
    return (
        "load/preprocess smoke passed and supervised epoch creation was "
        "blocked without inventing class semantics; "
        f"{fixture['boundary_reason']}"
    )


def apply_reviewed_internal_event_import(
    service: ApplicationService,
    filepath: Path,
    fixture: PublicTrainingFixture,
) -> None:
    """Apply one explicit internal-event interpretation through product commands."""
    source_path = str(filepath.resolve())
    label_event_ids = list(fixture["label_event_ids"])
    not_label_event_ids = list(fixture["not_label_event_ids"])
    class_map = dict(fixture["class_map"])
    choices = {
        "selected_eeg_files": [source_path],
        "label_carrier": "embedded_events",
        "class_map": class_map,
        "internal_event_selection": {
            "label_event_codes": label_event_ids,
            "not_label_event_codes": not_label_event_ids,
            "class_map": class_map,
        },
        "run_event_mappings": fixture["run_event_mappings"],
    }
    scan_result = _run(
        service, ScanSourceCommand(source_path=source_path, source_hint="file")
    )
    scan = scan_result.diagnostics.get("scan_result")
    if (
        not isinstance(scan, dict)
        or not isinstance(scan_id := scan.get("scan_id"), str)
        or not scan_id
    ):
        raise RuntimeError("reviewed import scan did not publish a scan identity")
    if scan.get("eeg_files") != [source_path]:
        raise RuntimeError("reviewed import scan changed the selected EEG file")
    preview_result = _run(
        service, PreviewInterpretationCommand(scan_id=scan_id, choices=choices)
    )
    candidate_id = _reviewed_candidate_id(preview_result, choices)
    _run(service, ValidateInterpretationCommand(candidate_id=candidate_id))
    apply_result = _run(
        service, ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    )
    if apply_result.state.raw.count != 1:
        raise RuntimeError("reviewed import did not publish exactly one EEG file")
    if apply_result.state.raw.files != [filepath.name]:
        raise RuntimeError("reviewed import published an unexpected EEG file")
    if apply_result.state.interpretation.class_map != class_map:
        raise RuntimeError("reviewed import published an unexpected class map")
    if apply_result.state.interpretation.epoch_handoff.get("label_source") != (
        "internal_events"
    ):
        raise RuntimeError("reviewed import omitted the internal-event epoch handoff")


def _reviewed_candidate_id(
    preview_result: CommandResult, choices: dict[str, Any]
) -> str:
    """Reject changed files or event roles before issuing validation or apply."""
    candidate = preview_result.diagnostics.get("candidate")
    if not isinstance(candidate, dict):
        raise RuntimeError("reviewed import preview did not publish a candidate")
    candidate_id = candidate.get("candidate_id")
    if not isinstance(candidate_id, str) or not candidate_id:
        raise RuntimeError(
            "reviewed import preview did not publish a candidate identity"
        )
    if candidate.get("selected_eeg_files") != choices["selected_eeg_files"]:
        raise RuntimeError("reviewed import preview changed the selected EEG file")
    reviewed = choices["internal_event_selection"]
    selection = candidate.get("internal_event_selection")
    if not isinstance(selection, dict):
        raise RuntimeError("reviewed import preview omitted internal event roles")
    if selection.get("label_event_codes") != reviewed["label_event_codes"]:
        raise RuntimeError("reviewed import preview changed label event roles")
    if set(selection.get("not_label_event_codes", [])) != set(
        reviewed["not_label_event_codes"]
    ):
        raise RuntimeError("reviewed import preview changed non-label event roles")
    if selection.get("class_map", {}) != choices["class_map"]:
        raise RuntimeError("reviewed import preview changed the class map")
    if candidate.get("run_event_mappings") != choices["run_event_mappings"]:
        raise RuntimeError("reviewed import preview changed run event mappings")
    return candidate_id


def _preprocess(
    service: ApplicationService,
    fixture: PublicTrainingFixture,
) -> CommandResult:
    """Normalization is deferred. The epoch command may intentionally be rejected."""
    _run(
        service,
        PreprocessCommand(
            operation=PreprocessOperation.BANDPASS, low_freq=4, high_freq=38
        ),
    )
    normalized = _run(
        service,
        PreprocessCommand(operation=PreprocessOperation.NORMALIZE, method="z score"),
    )
    diagnostics = normalized.diagnostics
    if (
        diagnostics["normalization_scope"] != "per_epoch_per_channel"
        or diagnostics["raw_requests_deferred"] != 1
    ):
        raise RuntimeError("normalization must be deferred for one recording")
    if (
        "split_ratio" in fixture
        and diagnostics["recording_statistics_used"] is not False
    ):
        raise RuntimeError("training normalization used recording statistics")
    return service.execute(
        CreateEpochCommand(
            t_min=fixture["tmin"],
            t_max=fixture["tmax"],
            event_ids=fixture["epoch_event_ids"],
        )
    )


def _train(
    service: ApplicationService,
    fixture: PublicTrainingFixture,
    epoch: CommandResult,
    output_root: Path,
) -> tuple[CommandResult, int]:
    """Validate epoch semantics before running one CPU epoch."""
    if not epoch.ok:
        raise RuntimeError(epoch.message)
    if (
        epoch.diagnostics["deferred_normalization_applied_count"] != 1
        or epoch.diagnostics["recording_statistics_used"] is not False
    ):
        raise RuntimeError(
            "expected per-epoch normalization without recording statistics"
        )
    expected = [fixture["class_map"][name] for name in fixture["epoch_event_ids"]]
    state = epoch.state.epoch
    if state.event_names != expected or state.event_ids != {
        name: index for index, name in enumerate(expected)
    }:
        raise RuntimeError("epoched labels differ from the reviewed event order")
    if state.epoch_count is None or state.epoch_count <= 0:
        raise RuntimeError("training fixture produced no epochs")
    split_ratio = fixture["split_ratio"]
    split = _run(
        service,
        SaveDatasetSplitCommand(
            test_ratio=split_ratio,
            val_ratio=split_ratio,
            split_strategy="trial",
            training_mode="individual",
        ),
    )
    if (
        split.state.dataset.split_spec_saved is not True
        or split.state.dataset.available is not False
    ):
        raise RuntimeError("expected a saved split pending materialization")
    _run(service, ConfigureTrainingCommand(model_name="EEGNet"))
    _run(
        service,
        ConfigureTrainingCommand(
            output_dir=str(output_root),
            device="cpu",
            epoch=1,
            batch_size=8,
            learning_rate=0.001,
            save_checkpoints_every=1,
            evaluation_option="val_acc",
        ),
    )
    if not service.get_capabilities().get(CommandName.TRAIN).available:
        raise RuntimeError("training unavailable after model and options configuration")
    trained = _run(service, TrainCommand(confirmed=True, interactive=False))
    return trained, state.epoch_count


def run_fixture_smoke(fixture: PublicTrainingFixture, repo_root: Path) -> SmokeResult:
    """Keep import-only fixtures out of training regardless of their label count."""
    protocol = REQUIRED_PUBLIC_SMOKE_PROTOCOLS[fixture["name"]]
    filepath = resolve_public_fixture_dir(repo_root) / fixture["filename"]
    result = SmokeResult(
        name=fixture["name"],
        filename=fixture["filename"],
        source_family=fixture["source_family"],
        status="missing",
        dataset_count=0,
        message=f"fixture not downloaded: {filepath}",
        protocol=protocol,
    )
    if not filepath.exists():
        return result

    service = get_application_service(Study())
    output_root: Path | None = None
    imported = False
    try:
        apply_reviewed_internal_event_import(service, filepath, fixture)
        imported = True
        if protocol == "training":
            validation_root = repo_root / "build" / "validation" / "public-cross-source"
            validation_root.mkdir(parents=True, exist_ok=True)
            output_root = Path(
                tempfile.mkdtemp(prefix=f"{fixture['name']}-", dir=validation_root)
            )
        epoch_result = _preprocess(service, fixture)
        if output_root is not None:
            train_result, epochs = _train(service, fixture, epoch_result, output_root)
            result.dataset_count = int(train_result.state.dataset.count or 0)
            _verify_training(service, train_result, epochs, output_root)
            result.artifacts_reloaded = True
            result.message = "one-epoch CPU smoke and safe artifact reload passed"
        else:
            result.message = _require_supervised_epoch_block(epoch_result, fixture)
        result.status = "passed"
    except Exception as exc:
        result.status = "failed"
        prefix = "" if imported else "reviewed import failed: "
        result.message = f"{prefix}{type(exc).__name__}: {exc}"
    finally:
        try:
            service.close()
            if not service.is_closed:
                raise TimeoutError(  # noqa: TRY301 - retain alongside the primary failure
                    "ApplicationService close did not complete"
                )
        except Exception as exc:
            result.status = "failed"
            result.message += f"; cleanup failed: {type(exc).__name__}: {exc}"
        finally:
            if output_root is not None:
                try:
                    shutil.rmtree(publication_io_path(output_root))
                except OSError as exc:
                    result.status = "failed"
                    result.message += (
                        f"; output cleanup failed: {type(exc).__name__}: {exc}"
                    )
    return result


def _verify_training(
    service: ApplicationService, result: CommandResult, epochs: int, output_root: Path
) -> None:
    """Require one audited partition, a finished run and readable artifacts."""
    dataset, training = result.state.dataset, result.state.training
    if dataset.available is not True or dataset.count != 1:
        raise RuntimeError("training did not materialize one dataset")
    if result.diagnostics["split_preparation"]["split_audit"] != {
        "ok": True,
        "dataset_count": 1,
        "issues": [],
        "truncated_issue_count": 0,
    }:
        raise RuntimeError("training split failed its audit")
    counts = [
        dataset.active_split_summary[k]
        for k in ("train_count", "val_count", "test_count")
    ]
    if min(counts) <= 0 or sum(counts) != epochs:
        raise RuntimeError("training split lost epochs or has an empty partition")
    if (
        not training.plan_count
        == training.run_count
        == training.finished_run_count
        == 1
    ):
        raise RuntimeError("expected one training plan with one finished run")
    history = _run(service, QueryStateCommand(query="training_history"))
    rows = history.diagnostics.get("rows")
    if (
        history.diagnostics["row_count"] != 1
        or not isinstance(rows, list)
        or len(rows) != 1
        or not isinstance(rows[0], dict)
    ):
        raise RuntimeError("training history did not include exactly one run record")
    metrics = rows[0].get("metrics")
    train_metrics = metrics.get("train") if isinstance(metrics, dict) else None
    if not isinstance(train_metrics, dict) or (
        RecordKey.LOSS not in train_metrics or RecordKey.ACC not in train_metrics
    ):
        raise RuntimeError("training record missing loss/acc metrics")
    verify_real_training_artifacts(output_root)


def build_snapshot(repo_root: Path = ROOT) -> dict[str, Any]:
    """Run the current public cross-source smoke protocol and summarize it."""
    for group, expected in (
        (PUBLIC_TRAINING_FIXTURES, "training"),
        (PUBLIC_EPOCH_ONLY_FIXTURES, "import-preprocess-only"),
    ):
        for fixture in group:
            if REQUIRED_PUBLIC_SMOKE_PROTOCOLS.get(fixture["name"]) != expected:
                raise ValueError(
                    f"unexpected public fixture group for {fixture['name']}"
                )
    fixtures = (*PUBLIC_TRAINING_FIXTURES, *PUBLIC_EPOCH_ONLY_FIXTURES)
    configured_case_ids = [fixture["name"] for fixture in fixtures]
    results = [asdict(run_fixture_smoke(fixture, repo_root)) for fixture in fixtures]
    return {
        "repo_root": str(repo_root),
        "public_data_dir": str(resolve_public_fixture_dir(repo_root)),
        "results": results,
        "summary": summarize_public_smoke_results(results, configured_case_ids),
    }


def summarize_public_smoke_results(
    results: object, configured_case_ids: object
) -> dict[str, Any]:
    """Derive the fixed public-case denominator for producers and file consumers."""
    if not isinstance(configured_case_ids, list) or any(
        not isinstance(case_id, str) for case_id in configured_case_ids
    ):
        raise ValueError("public smoke configured case IDs are malformed")
    if not isinstance(results, list) or any(
        not isinstance(row, dict)
        or not isinstance(row.get("name"), str)
        or row.get("status") not in ("passed", "failed", "missing")
        or not isinstance(row.get("protocol"), str)
        or not isinstance(row.get("artifacts_reloaded"), bool)
        or type(row.get("dataset_count")) is not int
        or row["dataset_count"] < 0
        or (
            row["status"] == "passed"
            and row["protocol"] == "training"
            and row["dataset_count"] == 0
        )
        for row in results
    ):
        raise ValueError("public smoke result rows are malformed")
    results = cast(list[dict[str, Any]], results)
    configured_case_ids = cast(list[str], configured_case_ids)
    configured_counts = Counter(configured_case_ids)
    result_case_ids = [row["name"] for row in results]
    result_counts = Counter(result_case_ids)
    statuses: Counter[str] = Counter()
    expected_sources = {
        fixture["name"]: (fixture["filename"], fixture["source_family"])
        for fixture in (*PUBLIC_TRAINING_FIXTURES, *PUBLIC_EPOCH_ONLY_FIXTURES)
    }
    wrong_protocol: set[str] = set()
    failed: set[str] = set()
    missing: set[str] = set()
    missing_reload: set[str] = set()
    passed: set[str] = set()
    for row in results:
        case_id, status = row["name"], row["status"]
        statuses[status] += 1
        protocol = REQUIRED_PUBLIC_SMOKE_PROTOCOLS.get(case_id)
        if protocol is None:
            continue
        # Duplicates cannot pass, but each row still contributes to diagnostics.
        if row["protocol"] != protocol or (
            protocol == "import-preprocess-only"
            and (row["artifacts_reloaded"] or row["dataset_count"])
        ):
            wrong_protocol.add(case_id)
        if status == "missing":
            missing.add(case_id)
        elif status == "failed":
            failed.add(case_id)
        elif protocol == "training" and not row["artifacts_reloaded"]:
            missing_reload.add(case_id)
        elif (
            result_counts[case_id] == 1
            and case_id not in wrong_protocol
            and (row.get("filename"), row.get("source_family"))
            == expected_sources.get(case_id)
        ):
            passed.add(case_id)

    required_counts = Counter(REQUIRED_PUBLIC_SMOKE_CASE_IDS)
    return {
        "passed": statuses["passed"],
        "missing": statuses["missing"],
        "failed": statuses["failed"],
        "required_case_count": len(REQUIRED_PUBLIC_SMOKE_CASE_IDS),
        "required_case_ids": sorted(REQUIRED_PUBLIC_SMOKE_CASE_IDS),
        "configured_case_ids": configured_case_ids,
        "result_case_ids": result_case_ids,
        "duplicate_configured_case_ids": sorted(
            k for k, n in configured_counts.items() if n > 1
        ),
        "duplicate_result_case_ids": sorted(
            k for k, n in result_counts.items() if n > 1
        ),
        "passed_required_case_count": len(passed),
        "passed_required_case_ids": sorted(passed),
        "missing_required_case_ids": sorted(
            REQUIRED_PUBLIC_SMOKE_CASE_IDS - result_counts.keys()
        ),
        "missing_fixture_case_ids": sorted(missing),
        "missing_artifact_reload_case_ids": sorted(missing_reload),
        "failed_required_case_ids": sorted(failed),
        "wrong_protocol_case_ids": sorted(wrong_protocol),
        "all_required_passed": configured_counts == required_counts == result_counts
        and passed == REQUIRED_PUBLIC_SMOKE_CASE_IDS,
        "message": (
            "PhysioNet EDF and BBCI GDF provide class-grounded training smoke. "
            "SCCN EEGLAB and MNE CNT provide import/preprocess evidence and prove "
            "that supervised epoch creation remains blocked without two reviewed "
            "class labels."
        ),
    }


def render_markdown(snapshot: dict[str, Any]) -> str:
    """Render the current public training-smoke snapshot in Markdown."""
    lines = [
        "# Public Cross-Source Training Smoke",
        "",
        "| Fixture | Source family | Protocol | Status | Artifacts reloaded | Datasets | Message |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for result in snapshot["results"]:
        lines.append(
            "| {filename} | {source_family} | {protocol} | {status} | {artifacts_reloaded} | {dataset_count} | {message} |".format(
                **({"artifacts_reloaded": False} | result),
            )
        )
    summary = snapshot["summary"]
    lines.extend(
        [
            "",
            "## Summary",
            "",
            f"- passed: `{summary['passed']}`",
            f"- missing: `{summary['missing']}`",
            f"- failed: `{summary['failed']}`",
            "- fixed required cases passed: "
            f"`{summary['passed_required_case_count']} / "
            f"{summary['required_case_count']}`",
            f"- strict result: `{summary['all_required_passed']}`",
            f"- {summary['message']}",
        ]
    )
    return "\n".join(lines)


def build_snapshot_for_json_output() -> dict[str, Any]:
    """Run the smoke while keeping noisy library stdout out of JSON stdout."""
    sys.stdout.flush()
    with os.fdopen(os.dup(1), "wb") as output:
        try:
            # Native libraries also write to file descriptor 1 directly.
            os.dup2(2, 1)
            with redirect_stdout(sys.stderr):
                return build_snapshot()
        finally:
            os.dup2(output.fileno(), 1)


def main() -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="markdown",
        help="Output format",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Return non-zero when any fixture is missing or failed.",
    )
    args = parser.parse_args()

    if args.format == "json":
        snapshot = build_snapshot_for_json_output()
        print(json.dumps(snapshot, indent=2, ensure_ascii=False))
    else:
        snapshot = build_snapshot()
        print(render_markdown(snapshot))

    summary = snapshot["summary"]
    if args.strict and not summary["all_required_passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
