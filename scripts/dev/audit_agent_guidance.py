"""Run static checks for XBrainLab's repo-local agent guidance."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tomllib
from collections.abc import Sequence
from itertools import islice
from pathlib import Path
from typing import Any

import yaml

RETIRED_SKILLS = (
    "clean-code-reviewer",
    "mcp-adapter-reviewer",
    "pr-branch-governance",
    "software-design-reviewer",
)
RETIRED_EVAL_FILES = (
    "skill-routing-cases.yaml",
    "authority-cases.yaml",
)
FORBIDDEN_GUIDANCE_TOKENS = (
    "docs/agent_goals/product_quality_closure_goal.md",
    "stabilize/product-quality-closure",
    "Handoff Command Manifest",
    "human-like-walkthrough-runs/current",
)
UNBOUNDED_DELIVERY_TOKENS = (
    "Milestone 是最低門檻",
    "milestone 是最低門檻",
)
REQUIRED_ROOT_TOKENS = (
    "scope ceiling",
    "Plan-first",
    "XBrainLab/ui/",
    "實作前必須先取得使用者明確確認",
    "唯讀診斷",
    "300",
    "800",
    "1,500",
)
AGENTS_MAX_BYTES = 7_500
OPERATIONS_MAX_BYTES = 4_000
MAX_SKILL_LINES = 45
MAX_TOTAL_SKILL_LINES = 500
MAX_WORKFLOW_LINES = 70
MAX_TOTAL_WORKFLOW_LINES = 200
MAX_DESCRIPTION_CHARS = 220
MAX_TOTAL_DESCRIPTION_CHARS = 2_920
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
# Simple relative Markdown links in guidance. Ignore URLs and same-page anchors.
LOCAL_LINK_RE = re.compile(r"\]\((?!/)([^:\\\s?#)]+)(?:[?#][^\s)]*)?\)")


def _repo_root_from_script() -> Path:
    return Path(__file__).resolve().parents[2]


def _frontmatter(path: Path, text: str) -> dict[str, Any]:
    if not text.startswith("---\n"):
        raise ValueError(f"{path}: missing YAML frontmatter")
    try:
        raw, _ = text[4:].split("\n---\n", 1)
    except ValueError as exc:
        raise ValueError(f"{path}: unterminated YAML frontmatter") from exc
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: invalid YAML frontmatter: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: frontmatter must be a mapping")
    return data


def _audit_size(path: Path, *, label: str, maximum: int) -> list[str]:
    if not path.is_file():
        return [f"missing {label}"]
    size = path.stat().st_size
    if size > maximum:
        return [f"{label} is {size} bytes; maximum is {maximum}"]
    return []


def _audit_skills(root: Path) -> list[str]:
    errors: list[str] = []
    skill_root = root / ".agents" / "skills"
    if not skill_root.is_dir():
        return ["missing .agents/skills"]

    actual_skills = {
        path.parent.name for path in skill_root.glob("*/SKILL.md") if path.is_file()
    }
    if not actual_skills:
        return ["no SKILL.md found in .agents/skills"]
    for retired in RETIRED_SKILLS:
        if retired in actual_skills:
            errors.append(f"retired skill still active: {retired}")

    total_lines = 0
    total_description_chars = 0
    for name in sorted(actual_skills):
        path = skill_root / name / "SKILL.md"
        text = path.read_text(encoding="utf-8")
        try:
            metadata = _frontmatter(path, text)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        unexpected = set(metadata) - {
            "name",
            "description",
            "license",
            "allowed-tools",
            "metadata",
        }
        if unexpected:
            errors.append(f"{path}: unsupported frontmatter keys: {sorted(unexpected)}")
        if metadata.get("name") != name:
            errors.append(f"{path}: name must match its directory")
        description = metadata.get("description")
        if not isinstance(description, str) or not description.strip():
            errors.append(f"{path}: description must be a non-empty string")
            continue
        if "metadata" in metadata and not isinstance(metadata["metadata"], dict):
            errors.append(f"{path}: metadata must be a mapping")
        if len(description) > MAX_DESCRIPTION_CHARS:
            errors.append(
                f"{path}: description is {len(description)} chars; "
                f"maximum is {MAX_DESCRIPTION_CHARS}"
            )
        total_description_chars += len(description)
        lines = len(text.splitlines())
        total_lines += lines
        if lines > MAX_SKILL_LINES:
            errors.append(f"{path}: {lines} lines; maximum is {MAX_SKILL_LINES}")

    if total_lines > MAX_TOTAL_SKILL_LINES:
        errors.append(
            f"skill bodies total {total_lines} lines; maximum is {MAX_TOTAL_SKILL_LINES}"
        )
    if total_description_chars > MAX_TOTAL_DESCRIPTION_CHARS:
        errors.append(
            "skill descriptions total "
            f"{total_description_chars} chars; maximum is {MAX_TOTAL_DESCRIPTION_CHARS}"
        )
    return errors


def _audit_workflows(root: Path) -> list[str]:
    errors: list[str] = []
    workflow_root = root / ".agents" / "workflows"
    if not workflow_root.is_dir():
        return ["missing .agents/workflows"]

    total_lines = 0
    for path in sorted(workflow_root.glob("*.md")):
        lines = len(path.read_text(encoding="utf-8").splitlines())
        total_lines += lines
        if lines > MAX_WORKFLOW_LINES:
            errors.append(f"{path}: {lines} lines; maximum is {MAX_WORKFLOW_LINES}")
    if total_lines > MAX_TOTAL_WORKFLOW_LINES:
        errors.append(
            "workflow bodies total "
            f"{total_lines} lines; maximum is {MAX_TOTAL_WORKFLOW_LINES}"
        )
    return errors


def _audit_references(root: Path, guidance_files: Sequence[Path]) -> list[str]:
    errors: list[str] = []
    operations = root / ".agents" / "README.md"
    for path in guidance_files:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_GUIDANCE_TOKENS:
            if token in text:
                errors.append(f"{path.relative_to(root)} contains stale token: {token}")
        for target in LOCAL_LINK_RE.findall(text):
            referenced = (path.parent / target).resolve()
            if not referenced.is_relative_to(root) or not referenced.exists():
                errors.append(
                    f"{path.relative_to(root)} references missing path: {target}"
                )
        for token in INLINE_CODE_RE.findall(text):
            if any(marker in token for marker in ("*", "{", "}", "$", " ")):
                continue
            cleaned = token.rstrip("/").rstrip(".,:;")
            if token.startswith(("docs/", ".agents/", "scripts/", "tests/")):
                referenced = root / cleaned
            elif path == operations and token.startswith("workflows/"):
                referenced = path.parent / cleaned
            elif token in {"AGENTS.md", "mkdocs.yml", "settings.json"}:
                referenced = root / cleaned
            else:
                continue
            if not referenced.exists():
                errors.append(
                    f"{path.relative_to(root)} references missing path: {token}"
                )
    return errors


def _audit_model_dispatch_config(root: Path) -> list[str]:
    path = root / ".codex" / "config.toml"
    if not path.is_file():
        return ["missing .codex/config.toml model-dispatch defaults"]
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        return [f".codex/config.toml contains invalid TOML: {exc}"]

    errors: list[str] = []
    expected_root = {
        "model": "gpt-6-astra",
    }
    for key, expected in expected_root.items():
        if config.get(key) != expected:
            errors.append(f".codex/config.toml must set {key}={expected!r}")
    if "model_reasoning_effort" in config:
        errors.append(
            ".codex/config.toml must inherit session reasoning; omit model_reasoning_effort"
        )
    if "service_tier" in config:
        errors.append(
            ".codex/config.toml must not persist service_tier; Fast is foreground-only"
        )

    agents = config.get("agents", {})
    if not isinstance(agents, dict):
        return [*errors, ".codex/config.toml agents must be a table when present"]
    for key in ("default_subagent_model", "default_subagent_reasoning_effort"):
        if key in agents:
            errors.append(
                f".codex/config.toml [agents] must inherit parent settings; omit {key}"
            )
    return errors


def audit_guidance(root: Path) -> list[str]:
    """Return static contract violations for the guidance tree."""
    errors: list[str] = []
    root = root.resolve()
    agents_path = root / "AGENTS.md"
    operations_path = root / ".agents" / "README.md"
    errors.extend(_audit_size(agents_path, label="AGENTS.md", maximum=AGENTS_MAX_BYTES))
    errors.extend(
        _audit_size(
            operations_path,
            label=".agents/README.md",
            maximum=OPERATIONS_MAX_BYTES,
        )
    )
    errors.extend(_audit_skills(root))
    errors.extend(_audit_workflows(root))
    errors.extend(_audit_model_dispatch_config(root))

    if agents_path.is_file():
        agents_text = agents_path.read_text(encoding="utf-8")
        for token in UNBOUNDED_DELIVERY_TOKENS:
            if token in agents_text:
                errors.append(f"AGENTS.md contains unbounded delivery token: {token}")
        for token in REQUIRED_ROOT_TOKENS:
            if token not in agents_text:
                errors.append(f"AGENTS.md is missing required restraint token: {token}")
    retired_files = (
        root / ".agents" / "stack.md",
        root / ".agents" / "skills" / "README.md",
        root / ".agents" / "workflows" / "README.md",
        root / "docs" / "agent_goals" / "product_quality_closure_goal.md",
    )
    errors.extend(
        f"retired guidance file still exists: {path.relative_to(root)}"
        for path in retired_files
        if path.exists()
    )
    runbook_root = root / ".agents" / "runbooks"
    if runbook_root.is_dir():
        runbooks = sorted(path.name for path in runbook_root.glob("*.md"))
        if runbooks:
            errors.append(f"retired runbooks remain: {runbooks}")

    eval_root = root / ".agents" / "evals"
    for filename in RETIRED_EVAL_FILES:
        if (eval_root / filename).exists():
            errors.append(f"retired external eval remains: {filename}")

    guidance_files = [agents_path]
    guidance_files.extend(sorted((root / ".agents").rglob("*.md")))
    errors.extend(_audit_references(root, guidance_files))
    return errors


def _valid_reference(root: Path, tracked: set[str], evidence: str) -> bool:
    match = re.fullmatch(r"([^:\s]+):([1-9]\d{0,7}) \S.*", evidence)
    if not match or match[1] not in tracked or match[1] == "docs/planning/now.md":
        return False
    path = root / match[1]
    if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        return False
    number = int(match[2])
    with path.open(encoding="utf-8") as stream:
        return bool(next(islice(stream, number - 1, number), "").strip())


def audit_cleanup(root: Path, plan: str, source: str, tracked: set[str]) -> list[str]:
    """Check records for the phased cleanup review, not the truth of the findings."""
    sections = re.split(r"^## 清理結案核對$", plan, flags=re.MULTILINE)
    if len(sections) != 2:
        return ["Missing or ambiguous cleanup review in docs/planning/now.md"]
    section = sections[1].split("\n## ", 1)[0]
    rows = [
        [cell.strip() for cell in line.strip()[1:].removesuffix("|").split("|")]
        for line in section.splitlines()
        if line.strip().startswith("|")
    ]
    if any(len(row) != 7 for row in rows) or [row[0] for row in rows] != [
        "階段",
        "---",
        *map(str, range(11)),
    ]:
        return ["Expected cleanup phases 0 through 10 in order"]
    errors = []
    if re.findall(r"^目前為 \*\*(.*?)\*\*", section, re.MULTILINE) != ["已核對"]:
        errors.append("Cleanup still in progress")
    seen: set[str] = set()
    for key, scope, count, decision, check, author, review in rows[2:]:
        if count != "0" or not scope:
            errors.append(f"Open phase {key} ({count}): {scope}")
            continue
        for label, record in (("implementation", decision), ("test", check)):
            anchor = record.partition(" ")[0]
            if (
                not _valid_reference(root, tracked, record)
                or record.startswith("tests/") != (label == "test")
                or anchor in seen
            ):
                errors.append(
                    f"Phase {key}: cite distinct tracked {label} file:line and finding"
                )
            seen.add(anchor)
        reviewer = review.removeprefix("通過 ")
        if (
            reviewer == review
            or reviewer.casefold() == author.casefold()
            or not all(
                re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
                for name in (author, reviewer)
            )
        ):
            errors.append(f"Phase {key}: missing independent review")
    versions = re.findall(r"^覆核版本 (.*)$", section, flags=re.MULTILINE)
    if not re.fullmatch("[0-9a-f]{40}", source) or versions != [source]:
        errors.append(f"Missing or stale review for source {source}")
    return errors


def _cleanup_errors(root: Path) -> list[str]:
    # Exclude the plan so recording the reviewed revision cannot invalidate itself.
    plan = "docs/planning/now.md"
    git = shutil.which("git")
    if not git:
        return ["Cannot establish cleanup scope without Git"]

    def query(*args: str) -> str:
        return subprocess.run(  # noqa: S603 - fixed read-only arguments
            [git, *args],
            cwd=root,
            check=True,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        ).stdout

    try:
        source = query(
            "log", "-1", "--format=%H", "--", ".", f":(exclude){plan}"
        ).strip()
        tracked = set(query("ls-tree", "-rz", "--name-only", "HEAD").split("\0"))
        errors = audit_cleanup(
            root, (root / plan).read_text(encoding="utf-8"), source, tracked
        )
        if not errors and (
            plan not in tracked
            or query("status", "--porcelain", "--untracked-files=all")
        ):
            errors.append("Review requires a clean checkout with the recorded plan")
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return [f"Cannot establish cleanup scope: {exc}"]
    return errors


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command")
    check = subparsers.add_parser("check", help="run static guidance checks")
    check.add_argument("--root", type=Path, default=_repo_root_from_script())
    check.add_argument(
        "--cleanup",
        action="store_true",
        help="also check the active phased cleanup review",
    )
    check.add_argument("--format", choices=("text", "json"), default="text")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in {None, "check"}:
        root = getattr(args, "root", _repo_root_from_script())
        output_format = getattr(args, "format", "text")
        errors = audit_guidance(root)
        cleanup = getattr(args, "cleanup", False)
        if cleanup:
            errors.extend(_cleanup_errors(root))
        if output_format == "json":
            print(json.dumps({"ok": not errors, "errors": errors}, indent=2))
        elif errors:
            print("\n".join(f"ERROR: {error}" for error in errors))
        elif cleanup:
            print(
                "Review records present. Verify findings and same-version delivery evidence."
            )
        else:
            print(
                "Agent guidance audit: PASS (instructions only, cleanup not evaluated)"
            )
        return 1 if errors else 0
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
