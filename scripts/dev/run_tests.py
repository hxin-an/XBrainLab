#!/usr/bin/env python3
"""
Test runner script for XBrainLab.
Provides functions referenced in pyproject.toml for running specific subsets of tests.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from scripts.dev.ci_source_provenance import verify_linux_source_provenance
from scripts.dev.handoff_gate_spec import (
    COMPLETE_REGRESSION_OUTCOME,
    required_pytest_args,
)
from scripts.dev.owned_process_group import spawn_owned_process, terminate_and_collect
from scripts.dev.pytest_completion_attestation import (
    REQUIRED_PYTEST_RUNNER_ID,
    SHARDED_PYTEST_RUNNER_ID,
    aggregate_counts,
    aggregate_outcomes,
    build_attestation,
    required_outcome_failure,
    validate_attestation,
    write_attestation,
)
from scripts.dev.run_required_pytest_gate import OPTIONAL_PUBLIC_FIXTURE_SKIP_MARKER
from scripts.dev.test_runtime_paths import (
    configure_test_temp_root,
    create_owned_pytest_temp_root,
    explicit_basetemp,
    matplotlib_cache_root,
    remove_owned_pytest_temp_root,
    select_test_temp_root,
)

_Shard = tuple[str, tuple[str, ...]]


def _test_files(directory: str, pattern: str = "test_*.py") -> tuple[str, ...]:
    # Discovery must use the same checkout as the pytest subprocess.
    return tuple(
        path.relative_to(ROOT).as_posix()
        for path in sorted((ROOT / directory).glob(pattern))
    )


def _domains(parent: str, *names: str) -> tuple[_Shard, ...]:
    return tuple((name.replace("_", "-"), (f"{parent}/{name}",)) for name in names)


LINE_COVERAGE_FLOOR = 85.0
# tests/conftest.py excludes the native CMD launcher from non-Windows collection.
WINDOWS_ONLY_TEST = "tests/unit/scripts/test_windows_daily_launcher.py"
_UNIT_ROOT = ("root-contracts", _test_files("tests/unit"))
_INTEGRATION_ROOT = ("root-contracts", _test_files("tests/integration"))
INTEGRATION_AGENT_TIMING_TESTS = (
    "tests/integration/agent/test_long_session_product_flow.py",
)
INTEGRATION_AGENT_COVERED_TESTS = tuple(
    path
    for path in _test_files("tests/integration/agent")
    if path not in INTEGRATION_AGENT_TIMING_TESTS
)

_BACKEND = ("backend", ("tests/unit/backend",))
_SCRIPTS = ("developer-scripts", ("tests/unit/scripts",))
LLM_UNIT_SHARDS = (
    ("root-contracts", _test_files("tests/unit/llm")),
    *_domains("tests/unit/llm", "agent", "core", "rag", "tools"),
)
UI_UNIT_SHARDS = (
    ("root-contracts", _test_files("tests/unit/ui")),
    *_domains(
        "tests/unit/ui",
        "chat",
        "components",
        "core",
        "dataset",
        "dialogs",
        "preprocess",
        "styles",
        "training",
        "visualization",
    ),
)
_LLM = tuple((f"llm-{label}", paths) for label, paths in LLM_UNIT_SHARDS)
UNIT_SHARDS = (
    _BACKEND,
    *_LLM,
    _SCRIPTS,
    *((f"ui-{label}", paths) for label, paths in UI_UNIT_SHARDS),
)
_ASSISTANT_RUNTIME = ("assistant-runtime", ("tests/integration/assistant_runtime",))
_INTEGRATION_SHARED = _domains(
    "tests/integration", "backend", "debug", "io", "llm", "pipeline"
)
_INTEGRATION_UI = ("ui", ("tests/integration/ui",))
INTEGRATION_SHARDS = (
    ("agent", ("tests/integration/agent",)),
    _ASSISTANT_RUNTIME,
    *_INTEGRATION_SHARED,
    _INTEGRATION_UI,
)
REGRESSION_SHARDS = (("regression", ("tests/regression",)),)
_PLATFORM_COMMON_SHARDS: tuple[_Shard, ...] = (
    (
        "portability-contracts",
        (
            "tests/regression/test_test_temp_location.py",
            "tests/unit/test_config.py",
            "tests/unit/backend/application/test_application_interpretation_preparation.py",
            "tests/unit/backend/application/test_import_boundaries.py",
            "tests/unit/backend/application/test_label_resource_admission.py",
            "tests/unit/backend/load_data/test_parsed_cache.py",
            "tests/unit/backend/load_data/test_resource_reader.py",
            "tests/unit/backend/training/record/test_output_path_policy.py",
            "tests/unit/backend/training/record/test_safe_artifact_store.py",
            "tests/unit/backend/utils/test_filesystem_identity.py",
            "tests/unit/backend/utils/test_logger.py",
        ),
    ),
    (
        "local-runtime-contracts",
        (
            "tests/unit/llm/core/test_config.py",
            "tests/unit/llm/core/test_model_catalog.py",
            "tests/unit/llm/core/test_model_download_lifecycle.py",
            "tests/unit/llm/core/test_runtime_process_owner.py",
            "tests/unit/llm/rag/test_security_policy.py",
        ),
    ),
    (
        "process-and-launcher-contracts",
        (
            "tests/unit/scripts/test_active_checkout.py",
            "tests/unit/scripts/test_handoff_evidence_recorder.py",
            "tests/unit/scripts/test_native_process_safety.py",
            "tests/unit/scripts/test_owned_process_group.py",
            "tests/unit/scripts/test_process_termination_safety.py",
            "tests/unit/scripts/test_manual_environment.py",
            "tests/unit/scripts/test_run_required_pytest_gate.py",
            "tests/unit/scripts/test_run_tests.py",
            "tests/unit/scripts/test_run_ui_native_render_stress.py",
            "tests/unit/scripts/test_test_runtime_paths.py",
            "tests/unit/scripts/test_wsl_launcher_privacy.py",
        ),
    ),
    (
        "qt-layout-contracts",
        (
            "tests/unit/ui/chat/test_chat_panel.py",
            "tests/unit/ui/chat/test_message_bubble.py",
            "tests/unit/ui/components/test_info_panel.py",
            "tests/unit/ui/dataset/test_data_interpretation_ui_payload.py",
            "tests/unit/ui/dataset/test_interpretation_async_flow.py",
            "tests/unit/ui/dataset/test_interpretation_loading.py",
            "tests/unit/ui/dataset/test_interpretation_recipes.py",
            "tests/unit/ui/dataset/test_interpretation_resources.py",
            "tests/unit/ui/dataset/test_interpretation_review.py",
            "tests/unit/ui/dataset/test_import_latency.py",
            "tests/unit/ui/dataset/test_panel.py",
            "tests/unit/ui/dataset/test_smart_parser.py",
            "tests/unit/ui/dialogs/dataset/import_wizard/test_bids_events.py",
            "tests/unit/ui/dialogs/dataset/import_wizard/test_events.py",
            "tests/unit/ui/dialogs/dataset/import_wizard/test_recipe.py",
            "tests/unit/ui/dialogs/dataset/import_wizard/test_review_layout.py",
            "tests/unit/ui/dialogs/dataset/import_wizard/test_source_selection.py",
            "tests/unit/ui/dialogs/dataset/import_wizard/test_navigation.py",
            "tests/unit/ui/dialogs/dataset/import_wizard/test_pairing.py",
            "tests/unit/ui/dialogs/dataset/import_wizard/test_placement.py",
            "tests/unit/ui/dialogs/dataset/import_wizard/test_review.py",
            "tests/unit/ui/dialogs/dataset/import_wizard/test_sources.py",
            "tests/unit/ui/preprocess/test_preview_presentation.py",
            "tests/unit/ui/test_data_splitting.py",
            "tests/unit/ui/test_evaluation_panel_redesign.py",
            "tests/unit/ui/test_qt_runtime.py",
            "tests/unit/ui/test_visualization.py",
            "tests/unit/ui/training/test_history_table.py",
        ),
    ),
    (
        "agent-platform-runtime",
        ("tests/integration/agent/test_long_session_product_flow.py",),
    ),
    (
        "ui-platform-runtime",
        (
            "tests/integration/ui/test_main_window_training_refresh_runtime.py",
            "tests/integration/ui/test_product_walkthrough.py",
            "tests/integration/ui/test_sidebar_geometry.py",
            "tests/integration/ui/test_window_geometry.py",
        ),
    ),
    (
        "native-render-lifecycle",
        ("tests/integration/ui/test_native_render_lifecycle.py",),
    ),
    (
        "preprocess-async-lifecycle",
        ("tests/integration/ui/test_preprocess_async_filter_lifecycle.py",),
    ),
    (
        "preprocess-native-lifecycle",
        ("tests/integration/ui/test_preprocess_native_lifecycle.py",),
    ),
    (
        "braindecode-catalog-runtime",
        ("tests/integration/pipeline/test_braindecode_catalog_matrix.py",),
    ),
)


def platform_ci_groups(*, windows: bool) -> dict[str, tuple[_Shard, ...]]:
    """Return the producer's declared shard selector sets for the target runner."""
    shards = tuple(
        (name, (*paths, WINDOWS_ONLY_TEST))
        if windows and name == "process-and-launcher-contracts"
        else (name, paths)
        for name, paths in _PLATFORM_COMMON_SHARDS
    )
    return {
        "platform-core-contracts": shards[:2],
        "platform-product-lifecycle": shards[2:],
    }


PLATFORM_CI_GROUPS = tuple(platform_ci_groups(windows=sys.platform == "win32").items())
PLATFORM_SHARDS = tuple(shard for _, shards in PLATFORM_CI_GROUPS for shard in shards)
PLATFORM_CI_COMMANDS = tuple(command for command, _shards in PLATFORM_CI_GROUPS)
LINUX_CI_GROUPS: tuple[tuple[str, tuple[_Shard, ...]], ...] = (
    ("linux-unit-backend", (_BACKEND,)),
    ("linux-unit-llm-agent", tuple(shard for shard in _LLM if shard[0] == "llm-agent")),
    ("linux-unit-scripts", (_SCRIPTS,)),
    ("linux-unit-ui", UI_UNIT_SHARDS),
    (
        "linux-unit-rest",
        (*(shard for shard in _LLM if shard[0] != "llm-agent"), _UNIT_ROOT),
    ),
    (
        "linux-integration-agent-timing",
        (("agent-wall-clock", INTEGRATION_AGENT_TIMING_TESTS),),
    ),
    ("linux-integration-ui", (_INTEGRATION_UI,)),
    (
        "linux-integration-rest",
        (
            _ASSISTANT_RUNTIME,
            ("agent-contracts", INTEGRATION_AGENT_COVERED_TESTS),
            *_INTEGRATION_SHARED,
            _INTEGRATION_ROOT,
            *REGRESSION_SHARDS,
        ),
    ),
)
LINUX_CI_COMMANDS = tuple(command for command, _shards in LINUX_CI_GROUPS)
LINUX_CI_UNCOVERED_COMMANDS = frozenset({"linux-integration-agent-timing"})
DEFAULT_SHARD_TIMEOUT_SECONDS = 1200
PRE_TIMEOUT_STACK_RESERVE_SECONDS = 30.0
LOCAL_COVERAGE_SUMMARY_PATH = (
    ROOT / "build" / "dev-artifacts" / "coverage" / "coverage.json"
)


@dataclass(frozen=True)
class AttestedPytestRun:
    """One isolated shard process and its verified completion artifact."""

    return_code: int
    attestation: dict[str, Any] | None


def configure_headless_ui_env() -> None:
    """Set deterministic env vars for unattended/headless Qt test runs."""
    test_temp_root = configure_test_temp_root(ROOT)
    matplotlib_cache_dir = matplotlib_cache_root(test_temp_root)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("MPLBACKEND", "Agg")
    os.environ["MPLCONFIGDIR"] = str(matplotlib_cache_dir)
    matplotlib_cache_dir.mkdir(parents=True, exist_ok=True)


def _required_pytest_command(
    result_path: Path,
    args: Sequence[str],
    *,
    timeout_seconds: int,
) -> list[str]:
    """Request a Python stack dump before the runner terminates a stalled shard."""
    reserve = min(PRE_TIMEOUT_STACK_RESERVE_SECONDS, timeout_seconds / 2)
    return [
        sys.executable,
        "-m",
        "scripts.dev.run_required_pytest_gate",
        "--result-json",
        str(result_path),
        "--allow-skip-marker",
        OPTIONAL_PUBLIC_FIXTURE_SKIP_MARKER,
        "--faulthandler-timeout",
        str(max(timeout_seconds - reserve, 0.1)),
        "--",
        *args,
    ]


def _process_exit_diagnostic(return_code: int) -> str | None:
    """Describe abnormal child termination without replacing fail-closed evidence."""
    if return_code >= 0:
        return None
    signal_number = -return_code
    try:
        signal_name = signal.Signals(signal_number).name
    except ValueError:
        signal_name = f"signal {signal_number}"
    return f"Test shard exited from {signal_name} before completion evidence."


def run_pytest_attested(args: Sequence[str]) -> AttestedPytestRun:
    """Run one shard and fail closed unless its wrapper returns evidence."""
    attestation_dir = ROOT / "build" / "tmp" / "pytest-attestations"
    attestation_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=attestation_dir,
        prefix="shard-",
        suffix=".json",
        delete=True,
    ) as handle:
        result_path = Path(handle.name)
    timeout_seconds = int(
        os.environ.get(
            "XBL_TEST_SHARD_TIMEOUT_SECONDS",
            str(DEFAULT_SHARD_TIMEOUT_SECONDS),
        )
    )
    python_cmd = _required_pytest_command(
        result_path, args, timeout_seconds=timeout_seconds
    )
    prlimit = shutil.which("prlimit") if os.name == "posix" else None
    cmd = [prlimit, "--core=0", "--", *python_cmd] if prlimit else python_cmd
    print(f"Running: {' '.join(cmd)}")
    test_temp_root = configure_test_temp_root(ROOT)
    owned_temp_root = (
        None
        if explicit_basetemp(args)
        else create_owned_pytest_temp_root(test_temp_root)
    )
    environment = dict(os.environ, PYTHONFAULTHANDLER="1")
    if owned_temp_root is not None:
        for variable in ("XBRAINLAB_TEST_TMPDIR", "TMPDIR", "TEMP", "TMP"):
            environment[variable] = str(owned_temp_root)
        environment["MPLCONFIGDIR"] = str(matplotlib_cache_root(owned_temp_root))
    process, owner = spawn_owned_process(
        cmd,
        nested=True,
        cwd=ROOT,
        env=environment,
    )
    timed_out = False
    try:
        process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        terminate_and_collect(process, owner)
    finally:
        owner.close()
    if timed_out:
        print(
            f"Test shard exceeded {timeout_seconds} seconds.",
            file=sys.stderr,
        )
        return AttestedPytestRun(return_code=124, attestation=None)
    return_code = int(process.returncode)
    exit_diagnostic = _process_exit_diagnostic(return_code)
    if exit_diagnostic is not None:
        print(exit_diagnostic, file=sys.stderr)
    attestation, failure = validate_attestation(
        result_path,
        expected_runner=REQUIRED_PYTEST_RUNNER_ID,
        expected_args=args,
        expected_exit_code=return_code,
    )
    result_path.unlink(missing_ok=True)
    if failure is not None:
        print(f"Test shard evidence failed: {failure}", file=sys.stderr)
        return AttestedPytestRun(return_code=2, attestation=None)
    execution = AttestedPytestRun(return_code=return_code, attestation=attestation)
    if execution.return_code == 0 and owned_temp_root is not None:
        remove_owned_pytest_temp_root(test_temp_root, owned_temp_root)
    return execution


# Local suites declare their process boundaries and, where applicable, the
# directories that must be fully covered. CI groups reuse the same executor.
_SUITES = {
    "backend": ("Backend", (_BACKEND,)),
    "ui": ("UI unit", UI_UNIT_SHARDS),
    "llm": ("LLM unit", LLM_UNIT_SHARDS),
    "unit": ("Unit", (*UNIT_SHARDS, _UNIT_ROOT)),
    "integration": (
        "Integration",
        (*INTEGRATION_SHARDS, _INTEGRATION_ROOT),
    ),
    "regression": ("Regression", REGRESSION_SHARDS),
    "platform": ("Platform", PLATFORM_SHARDS),
    **{name: (f"Linux CI {name}", shards) for name, shards in LINUX_CI_GROUPS},
    **{name: (f"Platform CI {name}", shards) for name, shards in PLATFORM_CI_GROUPS},
}
_SUITE_ROOTS = {
    "unit": "tests/unit",
    "ui": "tests/unit/ui",
    "llm": "tests/unit/llm",
    "integration": "tests/integration",
}


def _suite_files(shards: Sequence[_Shard]) -> list[str]:
    """Expand declared selectors against this checkout without importing tests."""
    selected = []
    for _, paths in shards:
        for path in paths:
            if (ROOT / path).is_dir():
                files = _test_files(path, "**/test_*.py")
                if not files:
                    raise ValueError(
                        f"Declared test directory contains no test files: {path}"
                    )
                selected.extend(files)
            else:
                selected.append(path)
    return selected


def _group_outcome_failure(
    attestation: dict[str, Any],
    shards: Sequence[_Shard],
    *,
    windows: bool,
) -> str | None:
    failures = COMPLETE_REGRESSION_OUTCOME.pytest_failures(attestation["counts"])
    if failures:
        return " ".join(failures)
    try:
        selectors = _suite_files(shards)
    except ValueError as error:
        return str(error)
    if not windows:
        selectors = [path for path in selectors if path != WINDOWS_ONLY_TEST]
    return required_outcome_failure(
        attestation, selectors, allow_skipped=True, require_exact_scope=True
    )


def _write_group_attestation(
    result_path: Path, command: str, exit_code: int, attestations: list[dict[str, Any]]
) -> None:
    write_attestation(
        result_path,
        build_attestation(
            runner=SHARDED_PYTEST_RUNNER_ID,
            command_args=(command,),
            exit_code=exit_code,
            counts=aggregate_counts(attestations),
            outcomes=aggregate_outcomes(attestations),
        ),
    )


def verify_linux_ci_evidence(
    evidence_dir: Path,
    result_path: Path,
    *,
    provenance_dir: Path | None = None,
    expected_provenance_path: Path | None = None,
) -> int:
    """Fail closed unless every Linux group and coverage file is present."""
    evidence_root = evidence_dir.expanduser().resolve()
    expected_results = {f"{command}.json" for command in LINUX_CI_COMMANDS}
    actual_results = {path.name for path in evidence_root.glob("linux-*.json")}
    expected_coverage = {
        f".coverage.{command}"
        for command in LINUX_CI_COMMANDS
        if command not in LINUX_CI_UNCOVERED_COMMANDS
    }
    actual_coverage = {path.name for path in evidence_root.glob(".coverage.linux-*")}
    missing_coverage = expected_coverage - actual_coverage
    unknown_coverage = {
        name
        for name in actual_coverage
        if not any(
            name == base_name or name.startswith(f"{base_name}.")
            for base_name in expected_coverage
        )
    }
    failures: list[str] = []
    attestations: list[dict[str, Any]] = []

    if provenance_dir is not None or expected_provenance_path is not None:
        if provenance_dir is None or expected_provenance_path is None:
            failures.append("Linux CI provenance inputs are incomplete.")
        else:
            _aggregate_provenance, provenance_failures = verify_linux_source_provenance(
                provenance_dir,
                expected_job_keys=LINUX_CI_COMMANDS,
                expected_provenance_path=expected_provenance_path,
                aggregate_path=evidence_root / "all-linux-source-provenance.json",
            )
            failures.extend(provenance_failures)

    if actual_results != expected_results:
        failures.append(
            "Linux CI result set mismatch "
            f"(expected {sorted(expected_results)}, got {sorted(actual_results)})."
        )
    if missing_coverage or unknown_coverage:
        failures.append(
            "Linux CI coverage set mismatch "
            f"(missing {sorted(missing_coverage)}, "
            f"unknown {sorted(unknown_coverage)})."
        )

    # The same partition runs locally. Only a local Windows run collects the
    # native CMD test. Downloaded Linux artifacts always use Linux selectors.
    windows = sys.platform == "win32" and provenance_dir is None
    for command, shards in LINUX_CI_GROUPS:
        attestation, failure = validate_attestation(
            evidence_root / f"{command}.json",
            expected_runner=SHARDED_PYTEST_RUNNER_ID,
            expected_args=(command,),
            expected_exit_code=0,
        )
        if attestation is None or failure is not None:
            failures.append(f"{command}: {failure or 'missing attestation'}")
        elif problem := _group_outcome_failure(attestation, shards, windows=windows):
            failures.append(f"{command}: {problem}")
        else:
            attestations.append(attestation)

    exit_code = 1 if failures else 0
    _write_group_attestation(result_path, "all", exit_code, attestations)
    for failure in failures:
        print(f"Linux CI evidence failed: {failure}", file=sys.stderr)
    if not failures:
        print(f"Verified {len(attestations)} authoritative Linux CI groups.")
    return exit_code


def _coverage_pair(
    totals: dict[str, Any], covered: str, total: str
) -> tuple[int, int] | None:
    hits, count = totals.get(covered), totals.get(total)
    if type(hits) is int and type(count) is int and 0 <= hits <= count:
        return hits, count
    return None


def verify_coverage_summary(coverage_json: Path) -> int:
    """Enforce the approved line floor while recording branch coverage separately."""
    try:
        payload = json.loads(coverage_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        print(f"Coverage summary is unreadable: {error}", file=sys.stderr)
        return 1

    totals = payload.get("totals") if isinstance(payload, dict) else None
    meta = payload.get("meta") if isinstance(payload, dict) else None
    if not isinstance(totals, dict) or not isinstance(meta, dict):
        print(
            "Coverage summary has no aggregate totals and branch metadata.",
            file=sys.stderr,
        )
        return 1
    if meta.get("branch_coverage") is not True:
        print(
            "Coverage summary was not collected with branch coverage enabled.",
            file=sys.stderr,
        )
        return 1

    lines = _coverage_pair(totals, "covered_lines", "num_statements")
    branches = _coverage_pair(totals, "covered_branches", "num_branches")
    if lines is None or branches is None or lines[1] == 0:
        print(
            "Coverage summary is missing usable line or branch aggregate evidence.",
            file=sys.stderr,
        )
        return 1

    covered_lines, statements = lines
    covered_branches, branch_count = branches
    line_coverage = covered_lines / statements * 100
    branch_coverage = (
        100.0 if branch_count == 0 else covered_branches / branch_count * 100
    )
    print(
        f"Line coverage: {line_coverage:.2f}% ({covered_lines}/{statements}); "
        f"branch baseline: {branch_coverage:.2f}% ({covered_branches}/{branch_count})."
    )
    if line_coverage < LINE_COVERAGE_FLOOR:
        print(
            f"Line coverage {line_coverage:.2f}% is below the required "
            f"{LINE_COVERAGE_FLOOR:.0f}%.",
            file=sys.stderr,
        )
        return 1
    return 0


def _check_partition(root: str, shards: Sequence[_Shard]) -> None:
    """Reject stale, missed or repeated test files, including nested Qt domains."""
    expected = Counter(_test_files(root, "**/test_*.py"))
    selected = Counter(_suite_files(shards))
    if expected != selected:
        raise RuntimeError(
            f"{root} shard mismatch: missing {sorted(expected - selected)}, "
            f"stale or repeated {sorted(selected - expected)}"
        )


def _shard_runtime_args(*, gate_name: str, label: str) -> tuple[str, ...]:
    """Build optional CI evidence arguments without coupling tests together."""
    args: list[str] = []
    junit_dir_value = os.environ.get("XBL_TEST_JUNIT_DIR", "").strip()
    if junit_dir_value:
        junit_dir = Path(junit_dir_value)
        junit_dir.mkdir(parents=True, exist_ok=True)
        safe_gate = gate_name.lower().replace(" ", "-")
        safe_label = label.lower().replace(" ", "-")
        args.append(f"--junitxml={junit_dir / f'{safe_gate}-{safe_label}.xml'}")

    if os.environ.get("XBL_TEST_COVERAGE") == "1":
        args.extend(
            (
                # A subprocess can run in a temporary checkout with its own XBrainLab.
                f"--cov={ROOT / 'XBrainLab'}",
                "--cov-append",
                "--cov-report=",
                "--cov-fail-under=0",
            )
        )
    return tuple(args)


def _run_coverage_command(command: str, *args: str) -> int:
    """Run one coverage lifecycle command and fail closed on tool errors."""
    command_args = [sys.executable, "-m", "coverage", command, *args]
    try:
        completed = subprocess.run(  # noqa: S603 - current Python, internal command.
            command_args,
            cwd=ROOT,
            check=False,
        )
    except OSError as error:
        print(f"Coverage {command} failed to start: {error}", file=sys.stderr)
        return 1
    if completed.returncode:
        print(
            f"Coverage {command} failed with exit {completed.returncode}.",
            file=sys.stderr,
        )
        return 1
    return 0


def _verify_local_coverage_summary() -> int:
    """Write and verify the full local aggregate with the CI's line-only policy."""
    LOCAL_COVERAGE_SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOCAL_COVERAGE_SUMMARY_PATH.unlink(missing_ok=True)
    if _run_coverage_command("json", "-o", str(LOCAL_COVERAGE_SUMMARY_PATH)):
        return 1
    return verify_coverage_summary(LOCAL_COVERAGE_SUMMARY_PATH)


def _run_shards(
    *,
    gate_name: str,
    shards: Sequence[_Shard],
    attestation_sink: list[dict[str, Any]] | None = None,
) -> None:
    """Run all declared test paths without sharing native-library state."""
    failures: list[tuple[str, int]] = []

    for label, paths in shards:
        if not paths:
            continue
        print(f"\n=== {gate_name} shard: {label} ===", flush=True)
        inner_plugin_args = ("-p", "no:forked") if label == "assistant-runtime" else ()
        args = (
            *required_pytest_args(paths),
            *inner_plugin_args,
            *_shard_runtime_args(gate_name=gate_name, label=label),
        )
        execution = run_pytest_attested(args)
        if attestation_sink is not None and execution.attestation is not None:
            attestation_sink.append(execution.attestation)
        if execution.return_code:
            failures.append((label, execution.return_code))

    if failures:
        formatted = ", ".join(
            f"{label} (exit {return_code})" for label, return_code in failures
        )
        print(f"\n{gate_name} gate failed: {formatted}", file=sys.stderr)
        # The standalone backend command exposes pytest's status to its caller.
        raise SystemExit(failures[0][1] if gate_name == _SUITES["backend"][0] else 1)

    print(f"\n{gate_name} gate passed in isolated domain processes.")


def _configure_linux_ci_coverage(command: str) -> bool:
    """Apply the reviewed coverage policy for one authoritative Linux group."""
    if command in LINUX_CI_UNCOVERED_COMMANDS:
        os.environ.pop("XBL_TEST_COVERAGE", None)
        return False
    os.environ["XBL_TEST_COVERAGE"] = "1"
    return True


MAX_PARALLEL_GROUPS = 3
GROUP_TIMEOUT_SECONDS = 2400
TERMINATION_GRACE_SECONDS = 5
FIXED_PHASES = (LINUX_CI_COMMANDS[:5], LINUX_CI_COMMANDS[5:])
# Queue longer tasks first. Serializing backend and the spawn-sensitive
# unit-rest probes on one worker avoids child startup starvation.
_PHASE_LANES = (
    (
        ("linux-unit-scripts",),
        ("linux-unit-ui",),
        ("linux-unit-backend", "linux-unit-rest"),
        ("linux-unit-llm-agent",),
    ),
    (
        ("linux-integration-ui",),
        ("linux-integration-rest",),
        ("linux-integration-agent-timing",),
    ),
)
for phase, lanes in zip(FIXED_PHASES, _PHASE_LANES, strict=True):
    if sorted(command for lane in lanes for command in lane) != sorted(phase):
        raise RuntimeError(
            "Local handoff phases drifted from the Linux test partition."
        )


def _execute_group(command: str, *, evidence_dir: Path) -> int:
    """Run one canonical test group with process-owned temp and log paths."""
    evidence_dir.mkdir(parents=True, exist_ok=True)
    result_path = evidence_dir / f"{command}.json"
    log_path = evidence_dir / f"{command}.log"
    temp_base = select_test_temp_root(ROOT)
    temp_base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f"handoff-{command}-", dir=temp_base
    ) as temp_name:
        temp_root = Path(temp_name)
        cache_root = temp_root / "matplotlib"
        cache_root.mkdir(parents=True, exist_ok=True)
        environment = dict(
            os.environ,
            XBRAINLAB_TEST_TMPDIR=str(temp_root),
            MPLCONFIGDIR=str(cache_root),
            XBL_SHARED_CI_RUNNER="1",
        )
        for name in ("COVERAGE_PROCESS_START", "XBL_TEST_COVERAGE"):
            environment.pop(name, None)
        if command in LINUX_CI_UNCOVERED_COMMANDS:
            environment.pop("COVERAGE_FILE", None)
        else:
            environment["COVERAGE_FILE"] = str(evidence_dir / f".coverage.{command}")
        argv = (
            sys.executable,
            "-m",
            "scripts.dev.run_tests",
            command,
            "--result-json",
            str(result_path),
        )
        deadline = monotonic() + GROUP_TIMEOUT_SECONDS
        with log_path.open("w", encoding="utf-8") as log:
            process, owner = spawn_owned_process(
                argv,
                nested=True,
                cwd=ROOT,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                remaining = deadline - monotonic()
                if remaining > 0:
                    with suppress(subprocess.TimeoutExpired):
                        return process.wait(timeout=remaining)
                terminate_and_collect(
                    process, owner, grace_seconds=TERMINATION_GRACE_SECONDS
                )
                log.write(f"\nGroup exceeded {GROUP_TIMEOUT_SECONDS} seconds.\n")
                return 124
            finally:
                owner.close(grace_seconds=TERMINATION_GRACE_SECONDS)


def _run_phase(
    lanes: tuple[tuple[str, ...], ...], *, evidence_dir: Path
) -> dict[str, int]:
    def run_lane(commands: tuple[str, ...]) -> dict[str, int]:
        return {
            command: _execute_group(command, evidence_dir=evidence_dir)
            for command in commands
        }

    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_GROUPS) as executor:
        return {
            name: code
            for result in executor.map(run_lane, lanes)
            for name, code in result.items()
        }


def run_local_handoff_regression(
    *,
    evidence_dir: Path,
    result_path: Path,
) -> int:
    """Execute both fixed phases and aggregate canonical pytest attestations."""
    evidence_root = evidence_dir.expanduser().resolve()
    evidence_root.mkdir(parents=True, exist_ok=False)
    result = result_path.expanduser().resolve()
    result.parent.mkdir(parents=True, exist_ok=True)
    failed = False
    for phase_index, (commands, lanes) in enumerate(
        zip(FIXED_PHASES, _PHASE_LANES, strict=True), start=1
    ):
        print(
            f"[complete-regression] phase {phase_index}: {', '.join(commands)}",
            flush=True,
        )
        outcomes = _run_phase(lanes, evidence_dir=evidence_root)
        for command, code in outcomes.items():
            if code:
                failed = True
                print(
                    f"{command} failed with exit {code}; see its registered log.",
                    file=sys.stderr,
                )
        if failed:
            break
    # Always publish the aggregate. A failed process cannot be rescued by JSON.
    verified = verify_linux_ci_evidence(evidence_root, result)
    return 1 if failed else verified


def _parse_cli(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        nargs="?",
        default="all",
        choices=(
            *_SUITES,
            "all",
            "verify-linux-ci",
            "verify-coverage",
        ),
    )
    parser.add_argument("--result-json", type=Path)
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        help="Run all as phased handoff groups here, or verify downloaded Linux groups.",
    )
    parser.add_argument("--provenance-dir", type=Path)
    parser.add_argument("--expected-provenance", type=Path)
    parser.add_argument("--coverage-json", type=Path)
    parsed = parser.parse_args(list(argv))
    if parsed.result_json is None:
        configured = os.environ.get("XBL_PYTEST_RESULT_JSON", "").strip()
        parsed.result_json = Path(configured) if configured else None
    return parsed


def _dispatch(
    command: str,
    attestation_sink: list[dict[str, Any]] | None,
) -> None:
    if command == "all":
        print("Running All Tests...")
        covered = os.environ.get("XBL_TEST_COVERAGE") == "1"
        commands = (
            LINUX_CI_COMMANDS if covered else ("unit", "integration", "regression")
        )
        try:
            for group in commands:
                if covered:
                    _configure_linux_ci_coverage(group)
                _dispatch(group, attestation_sink)
        finally:
            if covered:
                os.environ["XBL_TEST_COVERAGE"] = "1"
        return

    configure_headless_ui_env()
    gate_name, shards = _SUITES[command]
    if command in _SUITE_ROOTS:
        _check_partition(_SUITE_ROOTS[command], shards)
    _run_shards(gate_name=gate_name, shards=shards, attestation_sink=attestation_sink)


def _run_suite(command: str, attestations: list[dict[str, Any]] | None) -> int:
    """Report coverage locally only after every selected domain completed."""
    linux_group = command in LINUX_CI_COMMANDS
    covered = (
        _configure_linux_ci_coverage(command)
        if linux_group
        else os.environ.get("XBL_TEST_COVERAGE") == "1"
    )
    if covered and (failure := _run_coverage_command("erase")):
        return failure
    try:
        _dispatch(command, attestations)
    except SystemExit as error:
        if error.code:
            return int(error.code)
    if covered and not linux_group:
        return (
            _run_coverage_command("report", "--fail-under=0")
            or _verify_local_coverage_summary()
        )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run one isolated suite and optionally attest aggregate completion."""
    parsed = _parse_cli(sys.argv[1:] if argv is None else argv)
    result_path: Path | None = parsed.result_json
    if parsed.command == "all" and parsed.evidence_dir is not None:
        if result_path is None:
            print("Local handoff requires --result-json.", file=sys.stderr)
            return 2
        return run_local_handoff_regression(
            evidence_dir=parsed.evidence_dir, result_path=result_path
        )
    if parsed.command == "verify-linux-ci":
        if (
            result_path is None
            or parsed.evidence_dir is None
            or parsed.provenance_dir is None
            or parsed.expected_provenance is None
        ):
            print(
                "verify-linux-ci requires --evidence-dir, --provenance-dir, "
                "--expected-provenance, and --result-json.",
                file=sys.stderr,
            )
            return 2
        result_path.unlink(missing_ok=True)
        return verify_linux_ci_evidence(
            parsed.evidence_dir,
            result_path,
            provenance_dir=parsed.provenance_dir,
            expected_provenance_path=parsed.expected_provenance,
        )
    if parsed.command == "verify-coverage":
        if parsed.coverage_json is None:
            print("verify-coverage requires --coverage-json.", file=sys.stderr)
            return 2
        return verify_coverage_summary(parsed.coverage_json)
    if result_path is not None:
        result_path.unlink(missing_ok=True)
    attestations: list[dict[str, Any]] | None = [] if result_path else None
    exit_code = _run_suite(parsed.command, attestations)
    if result_path is not None and attestations is not None:
        _write_group_attestation(result_path, parsed.command, exit_code, attestations)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
