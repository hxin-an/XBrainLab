#!/usr/bin/env python3
"""Require a clean project with the pinned Basedpyright and resolved PyQt6 types."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = ROOT / "scripts" / "dev" / "basedpyright_baseline.json"
SCHEMA_VERSION = 1
_VERSION_PATTERN = re.compile(r"\bbasedpyright\s+([0-9]+(?:\.[0-9]+){2})\b")
_DEPENDENCY_PROBE_SOURCE = "from PyQt6.QtCore import QObject\nprobe: QObject = 1\n"


class BasedpyrightRegressionError(RuntimeError):
    """Raised when analyzer output or the checked-in baseline is invalid."""


@dataclass(frozen=True, order=True)
class DiagnosticKey:
    """Stable identity for one project diagnostic; message wording is excluded."""

    path: str
    rule: str
    start_line: int
    start_character: int
    end_line: int
    end_character: int


def load_baseline(path: Path = BASELINE_PATH) -> tuple[str, str]:
    """Read the original clean revision and analyzer pin. No exemptions are allowed."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BasedpyrightRegressionError(
            "Basedpyright regression baseline could not be read."
        ) from exc
    if (
        not isinstance(raw, dict)
        or raw.keys()
        != {"schema_version", "source_sha_parts", "basedpyright_version", "diagnostics"}
        or raw["schema_version"] != SCHEMA_VERSION
    ):
        raise BasedpyrightRegressionError("Basedpyright baseline schema is invalid.")
    if raw["diagnostics"] != []:
        raise BasedpyrightRegressionError(
            "Basedpyright baseline diagnostics must be empty."
        )
    parts = raw["source_sha_parts"]
    if (
        not isinstance(parts, list)
        or len(parts) != 4
        or not all(
            isinstance(part, str) and re.fullmatch(r"[0-9a-f]{10}", part)
            for part in parts
        )
    ):
        raise BasedpyrightRegressionError(
            "Basedpyright baseline source identity is invalid."
        )
    version = raw["basedpyright_version"]
    if not isinstance(version, str) or not _VERSION_PATTERN.fullmatch(
        f"basedpyright {version}"
    ):
        raise BasedpyrightRegressionError("Basedpyright baseline version is invalid.")
    return "".join(parts), version


def _position(raw: Any, *, label: str) -> tuple[int, int]:
    if not isinstance(raw, dict) or set(raw) != {"line", "character"}:
        raise BasedpyrightRegressionError(
            f"Basedpyright diagnostic {label} position is invalid."
        )
    try:
        return int(raw["line"]), int(raw["character"])
    except (TypeError, ValueError) as exc:
        raise BasedpyrightRegressionError(
            f"Basedpyright diagnostic {label} position is invalid."
        ) from exc


def normalize_diagnostics(
    raw_diagnostics: list[dict[str, Any]],
    *,
    repo_root: Path = ROOT,
) -> tuple[DiagnosticKey, ...]:
    """Normalize analyzer JSON to immutable repo-relative diagnostic identities."""
    normalized: list[DiagnosticKey] = []
    resolved_root = repo_root.resolve()
    for raw in raw_diagnostics:
        path_value = raw.get("file")
        rule = raw.get("rule")
        range_value = raw.get("range")
        if not isinstance(path_value, str) or not isinstance(rule, str):
            raise BasedpyrightRegressionError(
                "Basedpyright diagnostic identity is invalid."
            )
        if not isinstance(range_value, dict) or set(range_value) != {"start", "end"}:
            raise BasedpyrightRegressionError(
                "Basedpyright diagnostic range is invalid."
            )
        try:
            relative = Path(path_value).resolve().relative_to(resolved_root).as_posix()
        except (OSError, ValueError) as exc:
            raise BasedpyrightRegressionError(
                "Basedpyright reported an error outside the repository."
            ) from exc
        start_line, start_character = _position(range_value["start"], label="start")
        end_line, end_character = _position(range_value["end"], label="end")
        normalized.append(
            DiagnosticKey(
                path=relative,
                rule=rule,
                start_line=start_line,
                start_character=start_character,
                end_line=end_line,
                end_character=end_character,
            )
        )
    return tuple(sorted(normalized))


def _run_command(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - resolved executable and fixed arguments.
        argv,
        cwd=ROOT,
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=3600,
    )


def _resolve_version(executable: str) -> str:
    completed = _run_command([executable, "--version"])
    text = f"{completed.stdout}\n{completed.stderr}"
    match = _VERSION_PATTERN.search(text)
    if completed.returncode != 0 or match is None:
        raise BasedpyrightRegressionError(
            "Basedpyright version could not be determined."
        )
    return match.group(1)


def _load_analyzer_payload(
    completed: subprocess.CompletedProcess[str],
) -> dict[str, Any]:
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        detail = completed.stderr.strip() or "no structured output"
        raise BasedpyrightRegressionError(
            f"Basedpyright did not return valid JSON: {detail}"
        ) from exc
    if completed.returncode not in {0, 1} or not isinstance(payload, dict):
        raise BasedpyrightRegressionError(
            f"Basedpyright failed with status {completed.returncode}."
        )
    return payload


def _analyzer_argv(
    executable: str,
    *,
    config_path: Path,
    target_path: Path | None = None,
) -> list[str]:
    argv = [
        executable,
        "--project",
        str(config_path),
        "--pythonpath",
        sys.executable,
        "--outputjson",
    ]
    if target_path is not None:
        argv.append(str(target_path))
    return argv


def _write_ephemeral_analyzer_config(directory: Path) -> Path:
    """Bind Basedpyright to this interpreter without persisting machine paths."""
    config_path = directory / "pyrightconfig.json"
    prefix = Path(sys.prefix)
    config_path.write_text(
        json.dumps(
            {
                "extends": str(ROOT / "pyproject.toml"),
                "venvPath": str(prefix.parent),
                "venv": prefix.name,
                "executionEnvironments": [{"root": str(ROOT)}],
            }
        ),
        encoding="utf-8",
    )
    return config_path


def _run_analyzer(executable: str, *, config_path: Path) -> tuple[DiagnosticKey, ...]:
    """Accept a clean result only after a successful, nonempty project scan."""
    completed = _run_command(_analyzer_argv(executable, config_path=config_path))
    payload = _load_analyzer_payload(completed)
    summary = payload.get("summary")
    if not isinstance(summary, dict):
        raise BasedpyrightRegressionError(
            "Basedpyright project summary is missing or malformed."
        )
    files = summary.get("filesAnalyzed")
    if type(files) is not int or files <= 0:
        raise BasedpyrightRegressionError(
            "Basedpyright did not confirm a nonempty analysis."
        )
    diagnostics = payload.get("generalDiagnostics")
    if not isinstance(diagnostics, list) or not all(
        isinstance(item, dict) for item in diagnostics
    ):
        raise BasedpyrightRegressionError("Basedpyright JSON diagnostics are invalid.")
    if not diagnostics:
        counts = (
            summary.get(key)
            for key in ("errorCount", "warningCount", "informationCount")
        )
        if completed.returncode or any(type(n) is not int or n != 0 for n in counts):
            raise BasedpyrightRegressionError(
                "Basedpyright status or summary does not confirm zero diagnostics."
            )
    return normalize_diagnostics(diagnostics)


def validate_dependency_probe(payload: dict[str, Any], *, probe_path: Path) -> None:
    """Require a diagnostic that only exists when Basedpyright resolves PyQt6 types."""
    diagnostics = payload.get("generalDiagnostics")
    if not isinstance(diagnostics, list) or not all(
        isinstance(item, dict) for item in diagnostics
    ):
        raise BasedpyrightRegressionError("Basedpyright JSON diagnostics are invalid.")
    target = probe_path.resolve()
    for diagnostic in diagnostics:
        if diagnostic.get("severity") != "error":
            continue
        if diagnostic.get("rule") != "reportAssignmentType":
            continue
        path_value = diagnostic.get("file")
        if isinstance(path_value, str) and Path(path_value).resolve() == target:
            return
    raise BasedpyrightRegressionError(
        "Basedpyright did not resolve the pinned PyQt6 types; refusing a false-green "
        "project result."
    )


def _run_dependency_probe(executable: str, *, config_path: Path) -> None:
    """Use the analyzer itself to prove its selected Python exposes pinned GUI types."""
    probe_path = config_path.parent / "dependency_probe.py"
    probe_path.write_text(_DEPENDENCY_PROBE_SOURCE, encoding="utf-8")
    completed = _run_command(
        _analyzer_argv(
            executable,
            config_path=config_path,
            target_path=probe_path,
        )
    )
    if completed.returncode != 1:
        raise BasedpyrightRegressionError(
            "Basedpyright did not reject the invalid PyQt6 assignment."
        )
    validate_dependency_probe(_load_analyzer_payload(completed), probe_path=probe_path)


def _evaluate() -> tuple[dict[str, Any], int]:
    source_sha, pinned_version = load_baseline()
    executable = shutil.which("basedpyright")
    if executable is None:
        raise BasedpyrightRegressionError("Basedpyright executable is unavailable.")
    observed_version = _resolve_version(executable)
    if observed_version != pinned_version:
        raise BasedpyrightRegressionError(
            "Basedpyright version does not match the checked-in baseline."
        )
    with tempfile.TemporaryDirectory(prefix="xbrainlab-basedpyright-") as directory:
        config_path = _write_ephemeral_analyzer_config(Path(directory))
        _run_dependency_probe(executable, config_path=config_path)
        observed = _run_analyzer(executable, config_path=config_path)
    summary = {
        "baseline_source_sha": source_sha,
        "basedpyright_version": observed_version,
        "baseline_diagnostic_count": 0,
        "observed_diagnostic_count": len(observed),
        "resolved_diagnostic_count": 0,
        "new_diagnostics": [asdict(item) for item in observed],
        "passed": not observed,
    }
    return summary, int(bool(observed))


def main() -> int:
    try:
        summary, return_code = _evaluate()
    except (BasedpyrightRegressionError, OSError, subprocess.SubprocessError) as exc:
        print(f"Basedpyright regression gate failed: {exc}", file=sys.stderr)
        return 2
    else:
        print(json.dumps(summary, indent=2, sort_keys=True))
        return return_code


if __name__ == "__main__":
    raise SystemExit(main())
