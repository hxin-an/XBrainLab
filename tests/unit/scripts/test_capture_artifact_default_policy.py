from __future__ import annotations

import ast
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
VALIDATION = ROOT / "scripts" / "validation"
CAPTURE_SOURCES = (
    *sorted(VALIDATION.glob("capture_*.py")),
    *sorted(VALIDATION.glob("human_like_walkthrough/*.py")),
    *sorted(VALIDATION.glob("run_*_ui_dpi_gate.py")),
    VALIDATION / "report_data_interpretation_format_matrix.py",
    ROOT / "scripts/dev/update_quality_dashboard.py",
)
OUTPUT_OPTIONS = {"--artifact-dir", "--artifacts-dir", "--eval-dir", "--output-dir"}
FORBIDDEN_SEGMENTS = {"artifacts", "handoff-evidence"}
TRACKED_ARTIFACT_ALLOWLIST = {
    "artifacts/README.md",
    "artifacts/quality/.gitignore",
    "artifacts/ui/.gitignore",
}


def _is_output_default_name(name: str) -> bool:
    if name.startswith("HISTORICAL_"):
        return False
    return (
        name in {"ARTIFACTS_DIR", "OUTPUT_DIR"}
        or name.endswith(("_ARTIFACT_DIR", "_ARTIFACTS_DIR", "_OUTPUT_DIR"))
        or (
            name.startswith("DEFAULT_")
            and any(token in name for token in ("ARTIFACT", "OUTPUT"))
        )
    )


def _capture_defaults(tree: ast.Module) -> Iterator[tuple[str, ast.expr | ast.stmt]]:
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and _is_output_default_name(target.id):
                    yield target.id, node.value
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("_default_") and node.name.endswith("_dir"):
                yield node.name, node
    for call in ast.walk(tree):
        if isinstance(call, ast.Call):
            yield from _option_defaults(call)


def _option_defaults(call: ast.Call) -> Iterator[tuple[str, ast.expr]]:
    if isinstance(call.func, ast.Name) and call.func.id == "capture_parser":
        if len(call.args) >= 2:
            yield "--output-dir", call.args[1]
        for keyword in call.keywords:
            if keyword.arg == "default_dir":
                yield "--output-dir", keyword.value
    elif isinstance(call.func, ast.Attribute) and call.func.attr == "add_argument":
        for arg in call.args:
            if isinstance(arg, ast.Constant) and arg.value in OUTPUT_OPTIONS:
                for keyword in call.keywords:
                    if keyword.arg == "default":
                        yield arg.value, keyword.value


def _violations(source_path: Path) -> Iterator[str]:
    relative = source_path.relative_to(ROOT).as_posix()
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=relative)
    for name, default in _capture_defaults(tree):
        segments = {
            segment
            for node in ast.walk(default)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            for segment in node.value.replace("\\", "/").split("/")
        }
        if blocked := segments.intersection(FORBIDDEN_SEGMENTS):
            yield f"{relative}:{default.lineno}:{name} uses {sorted(blocked)}"


def test_active_capture_defaults_avoid_tracked_and_final_handoff_namespaces() -> None:
    violations = [
        violation
        for source_path in CAPTURE_SOURCES
        for violation in _violations(source_path)
    ]

    assert violations == [], "\n".join(violations)


def test_tracked_artifact_namespace_contains_policy_files_only() -> None:
    git_executable = shutil.which("git")
    assert git_executable is not None
    completed = subprocess.run(  # noqa: S603 - resolved Git binary with fixed argv.
        [git_executable, "ls-files", "artifacts"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    tracked = {line for line in completed.stdout.splitlines() if line}

    assert tracked == TRACKED_ARTIFACT_ALLOWLIST
