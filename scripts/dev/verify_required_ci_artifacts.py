#!/usr/bin/env python3
"""Verify every declared authoritative CI artifact before upload."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from scripts.dev.ci_source_provenance import validate_ci_source_provenance
from scripts.dev.handoff_gate_spec import (
    COMPLETE_REGRESSION_OUTCOME,
    HANDOFF_GATE_SPECS,
    OutcomePolicy,
)
from scripts.dev.pytest_completion_attestation import (
    REQUIRED_PYTEST_RUNNER_ID,
    SHARDED_PYTEST_RUNNER_ID,
    required_outcome_failure,
    validate_attestation_payload,
)

ArtifactValidator = Callable[[Mapping[str, Any]], str | None]


def _pytest_failure(
    payload: Mapping[str, Any],
    *,
    expected_runner: str,
    expected_args: tuple[str, ...],
    selectors: tuple[str, ...],
) -> str | None:
    validated, failure = validate_attestation_payload(
        payload,
        expected_runner=expected_runner,
        expected_args=expected_args,
        expected_exit_code=0,
    )
    if failure is not None or validated is None:
        return failure or "pytest completion attestation is invalid"
    policy = (
        OutcomePolicy.pytest_strict()
        if expected_runner == REQUIRED_PYTEST_RUNNER_ID
        else COMPLETE_REGRESSION_OUTCOME
    )
    failures = policy.pytest_failures(validated["counts"])
    if failures:
        return " ".join(failures)
    return required_outcome_failure(
        validated,
        selectors,
        allow_skipped=expected_runner == SHARDED_PYTEST_RUNNER_ID,
        require_exact_scope=True,
    )


def _pytest_validator(
    contract: str, path: Path, *, job_key: str, github_job: str, runner_os: str
) -> ArtifactValidator | None:
    if contract == "required-pytest":
        gate_id = {
            "public-bids-visible-ui.json": "wizard-format-matrix",
            "required-public-io.json": "required-public-io",
        }.get(path.name)
        if gate_id is None or (job_key, github_job, runner_os) != (
            "public-dataset-gate",
            "public-dataset-gate",
            "Linux",
        ):
            return None
        invocation = HANDOFF_GATE_SPECS[gate_id].pytest_attestation_contract()
        if invocation is None:
            return None
        runner, args = invocation
        if gate_id == "required-public-io":
            # CI also checks the two JSONs that the public-fixture job just produced.
            args = (
                *args[:-1],
                "tests/unit/scripts/captured_public_matrices.py",
                args[-1],
            )
        selectors = tuple(arg for arg in args if arg.startswith("tests/"))
    else:
        from scripts.dev.run_tests import platform_ci_groups

        runner_label = {"Windows": "windows-latest", "macOS": "macos-latest"}.get(
            runner_os
        )
        profile = path.stem
        shards = platform_ci_groups(windows=runner_os == "Windows").get(profile)
        if (
            runner_label is None
            or github_job != "platform-test"
            or not shards
            or path.suffix != ".json"
            or job_key != f"{runner_label}-{profile}-py311"
        ):
            return None
        runner, args = SHARDED_PYTEST_RUNNER_ID, (profile,)
        selectors = tuple(selector for _, files in shards for selector in files)
    return partial(
        _pytest_failure, expected_runner=runner, expected_args=args, selectors=selectors
    )


def _dpi_gate_failure(payload: Mapping[str, Any], *, directory: Path) -> str | None:
    from scripts.validation import run_app_polish_ui_dpi_gate as dpi

    source = dpi.collect_source_identity(dpi.ROOT, refresh=True)
    valid, reason = dpi.validate_dpi_gate_manifest(
        payload, expected_source_digest=source["source_digest"]
    )
    if not valid:
        return reason
    if payload["source_identity"] != source:
        return "Windows DPI source identity does not match the checkout"
    for scale, declared in zip(
        dpi.REQUIRED_SCALE_FACTORS, payload["captures"], strict=True
    ):
        try:
            observed = dpi.read_scale_capture(
                scale=scale, output_dir=directory, source_identity=source
            )
        except (OSError, ValueError, TypeError, OverflowError) as error:
            return f"Cannot read Windows DPI evidence at {scale:g}x: {error}"
        if not observed["evidence_valid"]:
            return f"Windows DPI evidence failed at {scale:g}x: {observed['validation_reason']}"
        for key, value in observed.items():
            if key != "validation_reason" and (
                declared.get(key) != value
                or isinstance(value, bool) != isinstance(declared.get(key), bool)
            ):
                return f"Windows DPI {key} disagrees with evidence at {scale:g}x"
    return None


def _matrix_failure(payload: Mapping[str, Any], *, workflow_field: str) -> str | None:
    strict = payload.get("strict_validation")
    if not isinstance(strict, Mapping) or strict.get("ok") is not True:
        return "strict validation is missing or failed"
    workflow = payload.get(workflow_field)
    if not isinstance(workflow, Mapping) or not isinstance(workflow.get("cases"), list):
        return "real workflow evidence is missing"

    from scripts.validation.report_data_interpretation_format_matrix import (
        GENERATED_CONTRACT_CASES,
        PUBLIC_FIXTURE_FACT_CONTRACTS,
        REAL_WORKFLOW_CASES,
        WORKFLOW_STAGES,
        public_fixture_fact_mismatches,
        same_json,
        summarize_real_workflow_results,
        workflow_case_contract,
        workflow_expectation_mismatches,
    )

    cases = workflow["cases"]
    try:
        expected_cases = {
            case.case_id: case
            for case in (*REAL_WORKFLOW_CASES, *GENERATED_CONTRACT_CASES)
        }
        if (
            len(cases) != len(expected_cases)
            or {case["case_id"] for case in cases} != expected_cases.keys()
        ):
            return "real workflow case inventory is incomplete or unexpected"
        for row in cases:
            if any(row["stages"][stage]["ok"] is not True for stage in WORKFLOW_STAGES):
                return "a required real workflow stage failed"
            definition = expected_cases[row["case_id"]]
            if any(
                not same_json(row.get(key), value)
                for key, value in workflow_case_contract(definition).items()
            ):
                return "real workflow case does not match the configured source and expectations"
            manifest = row["fixture_evidence"]
            if definition.fixture_group:
                expected_status = "verified"
            elif definition.evidence_scope == "generated_contract":
                expected_status = "generated"
            else:
                expected_status = "not_applicable"
            if manifest.get("status") != expected_status or manifest.get(
                "manifest_verified"
            ) is not bool(definition.fixture_group):
                return (
                    f"fixture manifest evidence contradicts case {definition.case_id}"
                )
            facts = row["fixture_facts"]
            contract = PUBLIC_FIXTURE_FACT_CONTRACTS.get(definition.case_id)
            if (
                facts.get("case_id") != definition.case_id
                or facts.get("status") != ("passed" if contract else "not_applicable")
                or facts.get("mismatches") != []
                or (contract and public_fixture_fact_mismatches(contract, facts))
                or row["observations"].get("fixture_facts_verified") is not True
            ):
                return f"fixture facts contradict case {definition.case_id}"
            observations = row["observations"]
            if (
                row.get("failed_stage")
                or row["reviewed_choice_preserved"]
                is not observations["reviewed_choice_preserved"]
                or row["reviewed_evidence_tier"]
                != observations["reviewed_evidence_tier"]
                or workflow_expectation_mismatches(definition, observations)
            ):
                return "real workflow observations do not satisfy the case expectations"
        summary = summarize_real_workflow_results(cases)
    except (KeyError, TypeError, AttributeError, ValueError):
        return "real workflow records are malformed"
    if not summary["all_required_passed"] or not same_json(
        workflow.get("summary"), summary
    ):
        return "real workflow results do not support the recorded summary"
    return None


def _dataset_matrix_failure(payload: Mapping[str, Any]) -> str | None:
    if failure := _matrix_failure(
        payload, workflow_field="data_interpretation_workflows"
    ):
        return failure
    from scripts.validation.report_data_interpretation_format_matrix import same_json
    from scripts.validation.report_dataset_validation_matrix import (
        expected_complete_matrix,
    )

    expected = expected_complete_matrix(payload["data_interpretation_workflows"])
    if any(not same_json(payload.get(key), value) for key, value in expected.items()):
        return "dataset rows or requirements contradict the complete fixture inventory"
    return None


def _format_matrix_failure(payload: Mapping[str, Any]) -> str | None:
    if failure := _matrix_failure(payload, workflow_field="real_workflows"):
        return failure
    from scripts.validation.report_data_interpretation_format_matrix import (
        FORMAT_CASES,
        same_json,
        summarize_format_rows,
    )

    rows = payload.get("rows")
    expected = [
        (case, capability)
        for case in FORMAT_CASES
        for capability in case.expected_capabilities
    ]
    if not isinstance(rows, list) or len(rows) != len(expected):
        return "format capability row inventory is incomplete or unexpected"
    for row, (case, capability) in zip(rows, expected, strict=True):
        if not isinstance(row, Mapping) or not (
            row.get("case_id") == case.case_id
            and row.get("coverage_label") == capability.coverage_label
            and row.get("source_fixture") == capability.filename
            and row.get("validation_decision") == case.expected_validation
            and row.get("observed") is True
            and row.get("matches_expected") is True
            and capability.matches(row)
        ):
            return "format capability row does not meet its expected contract"
    summary = summarize_format_rows(rows)
    case_rows = payload.get("cases")
    if not isinstance(case_rows, list) or len(case_rows) != len(FORMAT_CASES):
        return "format case inventory is incomplete or unexpected"
    for case, row in zip(FORMAT_CASES, case_rows, strict=True):
        if not isinstance(row, Mapping) or (
            row.get("case_id") != case.case_id
            or row.get("source_entry") != case.source_entry
            or row.get("source_hint") != case.source_hint
            or row.get("validation_decision") != case.expected_validation
        ):
            return "format case does not match its observed capability rows"
    if not same_json(payload.get("summary"), summary) or not same_json(
        payload["strict_validation"],
        {
            "ok": True,
            "synthetic_capabilities_match": True,
            "real_workflows_pass": True,
        },
    ):
        return "format matrix summary contradicts the observed capabilities"
    return None


def _public_cross_source_failure(payload: Mapping[str, Any]) -> str | None:
    from scripts.validation.report_data_interpretation_format_matrix import same_json
    from scripts.validation.run_public_cross_source_training_smoke import (
        summarize_public_smoke_results,
    )

    summary = payload.get("summary")
    if (
        not isinstance(summary, Mapping)
        or summary.get("all_required_passed") is not True
    ):
        return "required public cross-source cases did not all pass"
    try:
        observed_summary = summarize_public_smoke_results(
            payload.get("results"), summary.get("configured_case_ids")
        )
    except ValueError as error:
        return str(error)
    if (
        not same_json(observed_summary, summary)
        or not observed_summary["all_required_passed"]
    ):
        return "public cross-source summary does not match the required case results"
    return None


_ARTIFACT_VALIDATORS: dict[str, ArtifactValidator] = {
    "data-interpretation-format": _format_matrix_failure,
    "dataset-validation": _dataset_matrix_failure,
    "public-cross-source": _public_cross_source_failure,
}


def _native_smoke_failure(
    payload: Mapping[str, Any], *, contract: str, platform: str, root: Path
) -> str | None:
    from scripts.validation.run_native_platform_product_smoke import isolated_paths

    if payload.get("artifact_type") != contract:
        return "Native platform smoke artifact type does not match."
    if payload.get("passed") is not True:
        return "Native platform smoke did not pass."
    if payload.get("qt_platform") != platform:
        return "Native platform smoke used the wrong Qt platform."
    if payload.get("isolated_root") != str(root.expanduser().resolve()):
        return "Native platform smoke used the wrong isolated root."
    if payload.get("isolated_environment") != isolated_paths(root):
        return "Native platform smoke used unexpected mutable paths."
    if contract == "xbrainlab.startup_smoke":
        if (
            payload.get("timed_out") is not False
            or type(payload.get("return_code")) is not int
            or payload["return_code"] != 0
            or payload.get("process_tree_quiescent") is not True
            or payload.get("saw_main_window_initialized") is not True
            or payload.get("saw_close_requested") is not True
        ):
            return "Native entrypoint startup or shutdown is incomplete."
        return None
    return _native_product_failure(payload)


def _native_product_failure(payload: Mapping[str, Any]) -> str | None:
    from scripts.validation.run_native_platform_product_smoke import (
        PANEL_NAMES,
        shutdown_snapshot_is_clean,
    )

    before = payload.get("initial_generation")
    after = payload.get("final_generation")
    if (
        payload.get("initial_query_ok") is not True
        or payload.get("empty_session_confirmation_required") is not False
        or payload.get("new_session_ok") is not True
        or type(before) is not int
        or type(after) is not int
        or not 0 < before < after
    ):
        return "Native session transition is incomplete."
    panels = payload.get("panels")
    if not isinstance(panels, list) or len(panels) != len(PANEL_NAMES):
        return "Native panel traversal is incomplete."
    for index, panel in enumerate(panels):
        if (
            not isinstance(panel, dict)
            or panel.get("index") != str(index)
            or panel.get("name") != PANEL_NAMES[index]
        ):
            return "Native panel traversal is inconsistent."
    if not shutdown_snapshot_is_clean(payload.get("shutdown")):
        return "Native window did not shut down cleanly."
    return None


def _validator_for(contract: str, directory: Path) -> ArtifactValidator | None:
    if contract == "windows-dpi":
        return partial(_dpi_gate_failure, directory=directory)
    if contract == "human-like":
        from scripts.validation.capture_human_like_product_walkthrough import (
            validate_walkthrough_payload,
        )

        def human_like(payload: Mapping[str, Any]) -> str | None:
            valid, reason = validate_walkthrough_payload(
                dict(payload), artifact_dir=directory
            )
            return None if valid else reason

        return human_like
    if contract == "ui-baseline":
        from scripts.validation.capture_ui_baseline import validate_ui_baseline_evidence

        def visual_baseline(payload: Mapping[str, Any]) -> str | None:
            valid, reason = validate_ui_baseline_evidence(payload, output_dir=directory)
            return None if valid else reason

        return visual_baseline
    return _ARTIFACT_VALIDATORS.get(contract)


def verify_required_ci_artifacts(
    *,
    required_artifacts: Sequence[tuple[str, Path]],
    provenance_path: Path,
    expected_job_key: str,
    expected_github_job: str,
    expected_runner_os: str,
    expected_platform: str | None = None,
    expected_isolated_root: Path | None = None,
) -> tuple[str, ...]:
    """Return failures for each missing/failed result and its source binding."""
    failures: list[str] = []
    for contract, path in required_artifacts:
        if expected_github_job == "native-platform-source":
            if (
                contract
                not in {
                    "xbrainlab.native_platform_product_smoke",
                    "xbrainlab.startup_smoke",
                }
                or not expected_platform
                or expected_isolated_root is None
            ):
                failures.append(
                    "Missing native platform, isolated root or smoke contract."
                )
                continue
            validator = partial(
                _native_smoke_failure,
                contract=contract,
                platform=expected_platform,
                root=expected_isolated_root,
            )
        elif contract in {"required-pytest", "sharded-pytest"}:
            validator = _pytest_validator(
                contract,
                path,
                job_key=expected_job_key,
                github_job=expected_github_job,
                runner_os=expected_runner_os,
            )
            if validator is None:
                failures.append(
                    f"Unexpected pytest artifact for {expected_job_key}: {path.name}"
                )
                continue
        else:
            validator = _validator_for(contract, path.parent)
            if validator is None:
                failures.append(f"Unknown required CI artifact contract: {contract}")
                continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except OSError:
            failures.append(f"Required CI JSON is missing: {path.as_posix()}")
            continue
        except ValueError:
            failures.append(f"Required CI JSON is malformed: {path.as_posix()}")
            continue
        if not isinstance(payload, Mapping):
            failures.append(f"Required CI JSON is not an object: {path.as_posix()}")
            continue
        semantic_failure = validator(payload)
        if semantic_failure is not None:
            failures.append(
                f"Required CI JSON failed {contract!r}: {path.as_posix()}: "
                f"{semantic_failure}"
            )

    _payload, provenance_failure = validate_ci_source_provenance(
        provenance_path,
        expected_job_key=expected_job_key,
        expected_github_job=expected_github_job,
        expected_runner_os=expected_runner_os,
    )
    if provenance_failure is not None:
        failures.append(provenance_failure)
    return tuple(failures)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--required-artifact",
        action="append",
        required=True,
        metavar="CONTRACT=PATH",
    )
    parser.add_argument("--provenance", type=Path, required=True)
    parser.add_argument("--expected-job-key", required=True)
    parser.add_argument("--expected-github-job", required=True)
    parser.add_argument("--expected-runner-os", required=True)
    parser.add_argument("--expected-platform")
    parser.add_argument("--expected-isolated-root", type=Path)
    return parser.parse_args()


def _parse_required_artifacts(values: Sequence[str]) -> tuple[tuple[str, Path], ...]:
    parsed: list[tuple[str, Path]] = []
    for value in values:
        contract, separator, raw_path = value.partition("=")
        if not separator or not contract or not raw_path:
            raise ValueError("--required-artifact must use the form CONTRACT=PATH")
        parsed.append((contract, Path(raw_path)))
    return tuple(parsed)


def main() -> int:
    args = _parse_args()
    try:
        required_artifacts = _parse_required_artifacts(args.required_artifact)
    except ValueError as error:
        print(f"ERROR: {error}")
        return 2
    failures = verify_required_ci_artifacts(
        required_artifacts=required_artifacts,
        provenance_path=args.provenance,
        expected_job_key=args.expected_job_key,
        expected_github_job=args.expected_github_job,
        expected_runner_os=args.expected_runner_os,
        expected_platform=args.expected_platform,
        expected_isolated_root=args.expected_isolated_root,
    )
    for failure in failures:
        print(f"ERROR: {failure}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
