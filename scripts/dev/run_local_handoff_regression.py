#!/usr/bin/env python3
"""Run the authoritative Linux test partition in two fixed local phases."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from scripts.dev.owned_process_group import spawn_owned_process, terminate_and_collect
from scripts.dev.run_tests import (
    LINUX_CI_COMMANDS,
    LINUX_CI_UNCOVERED_COMMANDS,
    verify_linux_ci_evidence,
)
from scripts.dev.test_runtime_paths import select_test_temp_root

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
    with TemporaryDirectory(prefix=f"handoff-{command}-", dir=temp_base) as temp_name:
        temp_root = Path(temp_name)
        cache_root = temp_root / "matplotlib"
        cache_root.mkdir(parents=True, exist_ok=True)
        environment = os.environ.copy()
        environment.update(
            {
                "XBRAINLAB_TEST_TMPDIR": str(temp_root),
                "MPLCONFIGDIR": str(cache_root),
                "XBL_SHARED_CI_RUNNER": "1",
            }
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
    for phase_index, commands in enumerate(FIXED_PHASES, start=1):
        print(
            f"[complete-regression] phase {phase_index}: {', '.join(commands)}",
            flush=True,
        )
        outcomes = _run_phase(_PHASE_LANES[phase_index - 1], evidence_dir=evidence_root)
        failures = {
            command: return_code
            for command, return_code in outcomes.items()
            if return_code != 0
        }
        if failures:
            for command, return_code in failures.items():
                print(
                    f"{command} failed with exit {return_code}; see its registered log.",
                    file=sys.stderr,
                )
            verify_linux_ci_evidence(
                evidence_root,
                result,
            )
            return 1
    return verify_linux_ci_evidence(
        evidence_root,
        result,
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--result-json", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    return run_local_handoff_regression(
        evidence_dir=args.evidence_dir,
        result_path=args.result_json,
    )


if __name__ == "__main__":
    raise SystemExit(main())
