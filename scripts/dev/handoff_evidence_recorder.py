"""Record and verify exact-source evidence for the handoff manifest."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts.dev import handoff_gate_spec as registry
from scripts.dev.handoff_gate_spec import (
    DASHBOARD_LATEST_PATHS,
    MODEL_CACHE_DIR_TOKEN,
    RAG_CACHE_DIR_TOKEN,
    GateSpec,
)
from scripts.dev.owned_process_group import spawn_owned_process, terminate_and_collect
from scripts.dev.pytest_completion_attestation import (
    COUNT_NAMES,
    OUTCOME_NAMES,
    required_outcome_failure,
    validate_attestation_payload,
)
from scripts.dev.sensitive_path_redaction import (
    contains_sensitive_path as _contains_sensitive_path,
)
from scripts.dev.sensitive_path_redaction import (
    redact_sensitive_text as _redact_sensitive_text,
)
from scripts.validation.capture_artifacts import (
    collect_source_identity,
)

DOSSIER_NAME = "handoff-evidence.json"
SCHEMA_VERSION = 5
DEFAULT_BRANCH = "main"
_PROTECTED_LOCAL_PATHS = frozenset({"settings.json"})
_SANITIZED_INHERITED_ENVIRONMENT = (
    "COVERAGE_PROCESS_START",
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "PYTHONBREAKPOINT",
    "PYTHONHOME",
    "PYTHONINSPECT",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "XBRAINLAB_MODEL_CACHE_DIR",
    "XBRAINLAB_RAG_CACHE_DIR",
)
_LOG_TAIL_LENGTH = 4_000


class HandoffEvidenceError(RuntimeError):
    """Raised when a command cannot enter the exact-source evidence boundary."""


def record_handoff_command(
    *,
    repo_root: Path,
    evidence_root: Path,
    check_id: str,
    expected_branch: str = DEFAULT_BRANCH,
    require_upstream: bool = True,
    model_cache_dir: Path | None = None,
    rag_cache_dir: Path | None = None,
    allow_external_evidence_root: bool = False,
    manifest_source_identity: Mapping[str, Any],
    defer_dossier_update: bool = False,
    release_profile: str,
) -> dict[str, Any]:
    """Execute one gate and atomically append its exact-source evidence."""
    root = repo_root.expanduser().resolve(strict=True)
    required = registry.handoff_profile_check_ids(release_profile)
    if check_id not in required:
        raise HandoffEvidenceError(
            f"Gate {check_id!r} is outside release profile {release_profile!r}."
        )
    spec = registry.HANDOFF_GATE_SPECS[check_id]
    checkout, output_root, evidence_root_policy = _evidence_checkout(
        root,
        evidence_root,
        expected_branch,
        require_upstream,
        allow_external_evidence_root,
    )
    # Parallel Windows lanes can observe an extended path prefix while this
    # directory is being created. Resolve it once it exists, before running a gate.
    logs_dir = output_root / "logs"
    if not logs_dir.is_symlink():
        logs_dir.mkdir(parents=True, exist_ok=True)
    _contained_output_path(output_root, "logs")

    source_before = _recording_source_identity(
        manifest_source_identity, root=root, checkout=checkout
    )
    required_environment = _resolved_required_environment(
        spec,
        model_cache_dir=model_cache_dir,
        rag_cache_dir=rag_cache_dir,
    )
    policy, redactions = _gate_policy(output_root, spec, required_environment)
    dossier = _dossier_before_gate(
        output_root,
        checkout=checkout,
        evidence_root_policy=evidence_root_policy,
        source_identity=source_before,
        check_id=check_id,
        release_profile=release_profile,
        deferred=defer_dossier_update,
    )
    _prepare_registered_artifacts(output_root, spec=spec)
    execution_environment = os.environ.copy()
    for name in _SANITIZED_INHERITED_ENVIRONMENT:
        execution_environment.pop(name, None)
    execution_environment.update(required_environment)
    started_at = datetime.now(UTC)
    started = time.monotonic()
    recorded_pass = False
    try:
        return_code, stdout, stderr, timed_out = _run_bounded_command(
            policy["command"],
            cwd=root,
            timeout_seconds=spec.timeout_seconds,
            environment=execution_environment,
        )
        if timed_out:
            stderr += f"\nCommand exceeded the recorder timeout of {spec.timeout_seconds:.3f}s.\n"
        stdout = _redact_sensitive_text(stdout, redactions)
        stderr = _redact_sensitive_text(stderr, redactions)
        duration_seconds = round(time.monotonic() - started, 3)

        logs = {}
        for stream, text in (("stdout", stdout), ("stderr", stderr)):
            path = _contained_output_path(output_root, _log_path(spec, stream))
            _atomic_write_text(path, text)
            logs[f"{stream}_log"] = _file_record(path, root=output_root)
            logs[f"{stream}_tail"] = text[-_LOG_TAIL_LENGTH:]
        if spec.stdout_artifact_path:
            artifact_path = _contained_output_path(
                output_root,
                spec.stdout_artifact_path,
            )
            artifact_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(artifact_path, stdout)
        _redact_registered_text_artifacts(
            output_root,
            spec=spec,
            redactions=redactions,
        )

        source_after = _source_after_gate(
            root,
            checkout,
            source_before,
            require_upstream=require_upstream,
        )
        artifacts, attestation, artifact_failures = _collect_registered_artifacts(
            output_root, spec=spec
        )
        record: dict[str, Any] = {
            "started_at": started_at.isoformat(),
            "duration_seconds": duration_seconds,
            **policy,
            "timed_out": timed_out,
            "return_code": return_code,
            "source_stable": source_before == source_after,
            "source_before": source_before,
            "source_after": source_after,
            "protected_dirty_paths": list(checkout["protected_dirty_paths"]),
            **artifacts,
            **logs,
        }
        record.update(_gate_outcome(spec, record, attestation, artifact_failures))
        if not defer_dossier_update:
            _append_dossier_records(output_root, dossier, [record])
        recorded_pass = not defer_dossier_update and record["passed"]
        return record
    finally:
        if check_id == required[-1] and not recorded_pass:
            withdraw_dashboard_latest(output_root)


def persist_handoff_records(
    *,
    repo_root: Path,
    evidence_root: Path,
    records: Sequence[dict[str, Any]],
    expected_branch: str = DEFAULT_BRANCH,
    require_upstream: bool = True,
    model_cache_dir: Path | None = None,
    rag_cache_dir: Path | None = None,
    allow_external_evidence_root: bool = False,
    manifest_source_identity: Mapping[str, Any],
    release_profile: str,
) -> None:
    """Validate and persist deferred gate records in canonical registry order."""
    required = registry.handoff_profile_check_ids(release_profile)
    if not records:
        return
    check_ids = [record.get("check_id") for record in records]
    if any(name not in required for name in check_ids):
        raise HandoffEvidenceError(
            f"Deferred records are outside release profile {release_profile!r}."
        )
    if check_ids != [name for name in required if name in check_ids]:
        raise HandoffEvidenceError(
            "Deferred records must be unique and in registry order."
        )
    root = repo_root.expanduser().resolve(strict=True)
    checkout, output_root, evidence_root_policy = _evidence_checkout(
        root,
        evidence_root,
        expected_branch,
        require_upstream,
        allow_external_evidence_root,
    )
    source_identity = _recording_source_identity(
        manifest_source_identity, root=root, checkout=checkout
    )
    for record in records:
        _validate_check_record(
            output_root=output_root,
            checkout=checkout,
            current_source=source_identity,
            check_id=record["check_id"],
            raw_record=record,
            model_cache_dir=model_cache_dir,
            rag_cache_dir=rag_cache_dir,
        )
    # The batch is unique, validated and in registry order. Reopen the dossier
    # once at the first superseded gate and publish the whole batch atomically.
    dossier = _dossier_before_gate(
        output_root,
        checkout=checkout,
        evidence_root_policy=evidence_root_policy,
        source_identity=source_identity,
        check_id=records[0]["check_id"],
        release_profile=release_profile,
    )
    _append_dossier_records(output_root, dossier, records)


def validate_handoff_dossier(
    *,
    repo_root: Path,
    evidence_root: Path,
    expected_branch: str = DEFAULT_BRANCH,
    require_upstream: bool = True,
    model_cache_dir: Path | None = None,
    rag_cache_dir: Path | None = None,
    allow_external_evidence_root: bool = False,
    release_profile: str,
) -> tuple[bool, str]:
    """Validate one complete dossier against the current clean checkout."""
    try:
        required = registry.handoff_profile_check_ids(release_profile)
        root = repo_root.expanduser().resolve(strict=True)
        checkout, output_root, evidence_root_policy = _evidence_checkout(
            root,
            evidence_root,
            expected_branch,
            require_upstream,
            allow_external_evidence_root,
        )
        dossier_path = _contained_output_path(output_root, DOSSIER_NAME)
        payload = json.loads(dossier_path.read_text(encoding="utf-8"))
    except (HandoffEvidenceError, OSError, ValueError) as error:
        return False, str(error)

    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return False, "Handoff dossier schema is unsupported."
    if payload.get("profile") != release_profile:
        return False, "Handoff dossier profile is invalid."
    if payload.get("evidence_root_policy") != evidence_root_policy:
        return False, "Handoff dossier evidence-root policy is stale."
    if payload.get("checkout") != checkout:
        return False, "Handoff dossier checkout is stale."
    current_source = collect_source_identity(root, refresh=True)
    try:
        _require_clean_source(current_source)
    except HandoffEvidenceError as error:
        return False, str(error)
    if payload.get("source_identity") != current_source:
        return False, "Handoff dossier source identity is stale."

    checks = payload.get("checks")
    if not isinstance(checks, dict):
        return False, "Handoff dossier contains no command checks."
    required_set = set(required)
    if checks.keys() != required_set:
        extras = sorted(checks.keys() - required_set)
        missing = sorted(required_set - checks.keys())
        return False, (
            "Handoff dossier checks do not exactly match the selected profile "
            f"(missing={missing}, extras={extras})."
        )
    if payload.get("execution_order") != list(required):
        return False, "Handoff dossier execution order is missing, stale, or edited."
    try:
        for check_id in required:
            _validate_check_record(
                output_root=output_root,
                checkout=checkout,
                current_source=current_source,
                check_id=check_id,
                raw_record=checks[check_id],
                model_cache_dir=model_cache_dir,
                rag_cache_dir=rag_cache_dir,
            )
    except HandoffEvidenceError as error:
        return False, str(error)
    return True, ""


def _validate_check_record(
    *,
    output_root: Path,
    checkout: dict[str, Any],
    current_source: dict[str, Any],
    check_id: str,
    raw_record: object,
    model_cache_dir: Path | None,
    rag_cache_dir: Path | None,
) -> None:
    if not isinstance(raw_record, dict):
        raise _invalid_check(check_id, "record is malformed")
    spec = registry.HANDOFF_GATE_SPECS[check_id]
    required = _resolved_required_environment(
        spec, model_cache_dir=model_cache_dir, rag_cache_dir=rag_cache_dir
    )
    policy, redactions = _gate_policy(output_root, spec, required)
    _check_policy(check_id, raw_record, policy)
    if redactions and _contains_sensitive_path(json.dumps(raw_record), redactions):
        raise _invalid_check(check_id, "contains a sensitive cache path")
    _check_source(spec, raw_record, checkout, current_source)
    _check_logs(output_root, spec, raw_record, redactions)
    attestation = _check_artifacts(output_root, spec, raw_record, redactions)
    outcome = _gate_outcome(spec, raw_record, attestation)
    for field, label in (
        ("pytest_completion_attestation", "pytest attestation"),
        ("pytest_outcomes", "pytest summary"),
    ):
        if raw_record.get(field) != outcome[field]:
            raise _invalid_check(check_id, f"{label} was edited")
    if raw_record.get("passed") is not outcome["passed"]:
        raise _invalid_check(check_id, "passed summary was edited")
    if raw_record.get("failure_reason") != outcome["failure_reason"]:
        raise _invalid_check(check_id, "failure summary was edited")
    if not outcome["passed"]:
        raise HandoffEvidenceError(
            f"Handoff check did not pass: {check_id}. {outcome['failure_reason']}"
        )


def _invalid_check(check_id: str, reason: str) -> HandoffEvidenceError:
    return HandoffEvidenceError(f"Handoff check {reason}: {check_id}.")


def _check_policy(
    check_id: str, record: dict[str, Any], policy: dict[str, Any]
) -> None:
    labels = {
        "check_id": "id",
        "command": "argv",
        "timeout_seconds": "timeout",
        "environment": "environment policy",
        "sanitized_environment_names": "sanitized environment",
        "pytest_attestation_enforced": "pytest policy",
    }
    for field, expected in policy.items():
        actual = record.get(field)
        if actual != expected or isinstance(actual, bool) != isinstance(expected, bool):
            label = labels.get(field, field.replace("_", " "))
            raise _invalid_check(check_id, f"{label} was edited")


def _check_source(
    spec: GateSpec,
    record: dict[str, Any],
    checkout: dict[str, Any],
    current_source: dict[str, Any],
) -> None:
    check_id = spec.check_id
    if record.get("protected_dirty_paths") != checkout.get("protected_dirty_paths"):
        raise _invalid_check(check_id, "protected paths were edited")
    before, after = record.get("source_before"), record.get("source_after")
    stable = (
        isinstance(before, dict)
        and isinstance(after, dict)
        and bool(before.get("source_digest"))
        and before == after
    )
    if record.get("source_stable") is not stable:
        raise _invalid_check(check_id, "source_stable summary was edited")
    if before != current_source or after != current_source:
        raise _invalid_check(check_id, "source is stale")


def _log_path(spec: GateSpec, stream: str) -> str:
    return f"logs/section-{spec.section}-{spec.check_id}.{stream}.log"


def _check_logs(
    root: Path, spec: GateSpec, record: dict[str, Any], redactions: dict[str, str]
) -> None:
    for stream in ("stdout", "stderr"):
        path = _contained_output_path(root, _log_path(spec, stream))
        try:
            if not path.is_file():
                raise FileNotFoundError
            content = path.read_bytes()
        except OSError as error:
            raise _invalid_check(spec.check_id, f"{stream} log is missing") from error
        if record.get(f"{stream}_log") != _file_record(
            path, root=root, content=content
        ):
            raise _invalid_check(spec.check_id, f"{stream} file identity is stale")
        log = content.decode("utf-8", errors="replace")
        if redactions and _contains_sensitive_path(log, redactions):
            raise _invalid_check(spec.check_id, "log contains a sensitive cache path")
        if record.get(f"{stream}_tail") != log[-_LOG_TAIL_LENGTH:]:
            raise _invalid_check(spec.check_id, f"{stream} tail was edited")


def _check_artifacts(
    root: Path, spec: GateSpec, record: dict[str, Any], redactions: dict[str, str]
) -> bytes | None:
    check_id = spec.check_id
    current, attestation, failures = _collect_registered_artifacts(
        root, spec=spec, redactions=redactions
    )
    if failures:
        raise HandoffEvidenceError(f"{check_id} {failures[0]}")
    if record.get("artifacts") != current["artifacts"]:
        raise _invalid_check(check_id, "registered artifact identity is stale")
    if "stdout_artifact" in current:
        if record.get("stdout_artifact") != current["stdout_artifact"]:
            raise _invalid_check(check_id, "stdout artifact identity is stale")
    elif "stdout_artifact" in record:
        raise _invalid_check(check_id, "registered an unexpected stdout artifact")
    return attestation


def _evidence_checkout(
    root: Path,
    evidence_root: Path,
    expected_branch: str,
    require_upstream: bool,
    allow_external_evidence_root: bool,
) -> tuple[dict[str, Any], Path, dict[str, str]]:
    checkout = read_checkout_identity(
        root,
        expected_branch=expected_branch,
        require_upstream=require_upstream,
    )
    output_root, evidence_root_policy = validate_evidence_root(
        evidence_root,
        repo_root=root,
        commit_sha=str(checkout["commit_sha"]),
        allow_external=allow_external_evidence_root,
    )
    return checkout, output_root, evidence_root_policy


def read_checkout_identity(
    root: Path,
    *,
    expected_branch: str,
    require_upstream: bool,
) -> dict[str, Any]:
    branch = _git(root, "branch", "--show-current")
    commit, tree = _git(root, "rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    if branch != expected_branch:
        raise HandoffEvidenceError(
            f"Expected branch {expected_branch!r}, found {branch!r}."
        )
    dirty_paths, protected_paths = _dirty_paths(root)
    if dirty_paths:
        raise HandoffEvidenceError(
            "Handoff evidence refuses dirty product source: " + ", ".join(dirty_paths)
        )
    upstream = ""
    if require_upstream:
        upstream = _git(root, "rev-parse", "--abbrev-ref", "@{upstream}")
        upstream_commit = _git(root, "rev-parse", "@{upstream}")
        divergence = _git(
            root, "rev-list", "--left-right", "--count", "HEAD...@{upstream}"
        )
        if upstream_commit != commit or divergence.split() != ["0", "0"]:
            raise HandoffEvidenceError(
                "Handoff evidence requires HEAD to equal its configured upstream."
            )
    return {
        "worktree": str(root),
        "branch": branch,
        "commit_sha": commit,
        "head_tree_sha": tree,
        "upstream": upstream,
        "protected_dirty_paths": protected_paths,
    }


def _recording_source_identity(
    identity: Mapping[str, Any],
    *,
    root: Path,
    checkout: Mapping[str, Any],
) -> dict[str, Any]:
    """Require clean source for immediate and deferred gate records."""
    candidate = dict(identity)
    _require_clean_source(candidate)
    expected = {
        "repo_root": str(root),
        "branch": checkout.get("branch"),
        "commit_sha": checkout.get("commit_sha"),
        "head_tree_sha": checkout.get("head_tree_sha"),
    }
    for key, value in expected.items():
        if candidate.get(key) != value:
            raise HandoffEvidenceError(f"Manifest source identity is stale ({key}).")
    if not candidate.get("source_digest"):
        raise HandoffEvidenceError("Manifest source identity digest is missing.")
    return candidate


def _source_after_gate(
    root: Path,
    checkout: dict[str, Any],
    manifest_source: dict[str, Any],
    *,
    require_upstream: bool,
) -> dict[str, Any]:
    """Reuse the manifest digest only if the post-command guard still matches."""
    try:
        after = read_checkout_identity(
            root, expected_branch=checkout["branch"], require_upstream=require_upstream
        )
    except HandoffEvidenceError as error:
        reason = str(error)
    else:
        if after == checkout:
            return manifest_source
        reason = "Checkout identity changed during gate."
    return {**collect_source_identity(root, refresh=True), "gate_guard_error": reason}


def _dirty_paths(root: Path) -> tuple[list[str], list[str]]:
    status = _git(root, "status", "--porcelain=v1", "--untracked-files=all")
    dirty: set[str] = set()
    protected: set[str] = set()
    for line in status.splitlines():
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", maxsplit=1)[1]
        staged = bool(line) and line[0] not in {" ", "?"}
        target = protected if path in _PROTECTED_LOCAL_PATHS and not staged else dirty
        if path:
            target.add(path)
    settings_path = root / "settings.json"
    if settings_path.exists() and not _git(root, "ls-files", "--", "settings.json"):
        protected.add("settings.json")
    return sorted(dirty), sorted(protected)


def _git(root: Path, *args: str) -> str:
    """Keep Git status column one intact when parsing porcelain output."""
    completed = _run_git(root, *args)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise HandoffEvidenceError(f"git query failed: {detail}")
    return completed.stdout.rstrip("\r\n")


def _run_git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    git = shutil.which("git")
    if git is None:
        raise HandoffEvidenceError("git executable is unavailable.")
    try:
        return subprocess.run(  # noqa: S603 - resolved git, fixed query args.
            [git, *args],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise HandoffEvidenceError(f"git query failed: {args!r}") from error


def _require_clean_source(identity: dict[str, Any]) -> None:
    if identity.get("error"):
        raise HandoffEvidenceError(str(identity["error"]))
    if identity.get("dirty") is not False:
        raise HandoffEvidenceError("Handoff evidence requires clean source identity.")


def validate_evidence_root(
    path: Path,
    *,
    repo_root: Path,
    commit_sha: str,
    allow_external: bool,
) -> tuple[Path, dict[str, str]]:
    expanded = path.expanduser()
    absolute = expanded if expanded.is_absolute() else repo_root / expanded
    resolved = absolute.resolve()
    if commit_sha not in resolved.parts:
        raise HandoffEvidenceError(
            "Evidence root must include the full candidate commit SHA as a path segment."
        )
    try:
        relative = resolved.relative_to(repo_root)
    except ValueError:
        if not expanded.is_absolute():
            raise HandoffEvidenceError(
                "External evidence root must be an absolute path."
            ) from None
        if not allow_external:
            raise HandoffEvidenceError(
                "External evidence root requires explicit opt-in."
            ) from None
        return resolved, {
            "kind": "external",
            "path_sha256": hashlib.sha256(str(resolved).encode()).hexdigest(),
        }

    if not _git_path_is_ignored(repo_root, relative / ".gitignore-probe"):
        raise HandoffEvidenceError("Repo-contained evidence root must be git-ignored.")
    return resolved, {
        "kind": "repo-ignored",
        "relative_path": relative.as_posix(),
    }


def _git_path_is_ignored(root: Path, path: Path) -> bool:
    completed = _run_git(root, "check-ignore", "--quiet", "--", path.as_posix())
    if completed.returncode not in {0, 1}:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise HandoffEvidenceError(f"git check-ignore failed: {detail}")
    return completed.returncode == 0


def _resolved_required_environment(
    spec: GateSpec,
    *,
    model_cache_dir: Path | None,
    rag_cache_dir: Path | None,
) -> dict[str, str]:
    values = spec.environment.as_dict().values()
    replacements = {
        MODEL_CACHE_DIR_TOKEN: _optional_d_cache_path(
            model_cache_dir,
            flag="--model-cache-dir",
            required=MODEL_CACHE_DIR_TOKEN in values,
        ),
        RAG_CACHE_DIR_TOKEN: _optional_d_cache_path(
            rag_cache_dir,
            flag="--rag-cache-dir",
            required=RAG_CACHE_DIR_TOKEN in values,
        ),
    }
    return {
        name: str(replacements.get(value) or value)
        for name, value in spec.environment.required
    }


def _optional_d_cache_path(
    path: Path | None,
    *,
    flag: str,
    required: bool,
) -> Path | None:
    if path is None:
        if required:
            raise HandoffEvidenceError(f"Registered gate requires {flag}.")
        return None
    expanded = path.expanduser()
    if not expanded.is_absolute():
        raise HandoffEvidenceError(f"{flag} must be an absolute D-mounted path.")
    resolved = expanded.resolve(strict=False)
    if os.name == "nt":
        on_d_drive = resolved.drive.casefold() == "d:"
    else:
        try:
            relative = resolved.relative_to(Path("/mnt/d").resolve(strict=False))
        except ValueError:
            on_d_drive = False
        else:
            on_d_drive = bool(relative.parts)
    if not on_d_drive:
        raise HandoffEvidenceError(f"{flag} must be an absolute D-mounted path.")
    return resolved


_TEXT_EVIDENCE_SUFFIXES = frozenset(
    {".csv", ".json", ".jsonl", ".log", ".md", ".txt", ".tsv", ".yaml", ".yml"}
)


def _registered_files(root: Path, path: Path) -> Iterator[Path]:
    """Apply the same containment checks before redaction and hashing."""
    candidates = (path,) if path.is_file() else path.rglob("*")
    for child in candidates:
        _contained_output_path(root, child.relative_to(root).as_posix())
        if child.is_dir():
            continue
        if not child.is_file():
            raise HandoffEvidenceError(
                "Registered artifact contains a non-regular file."
            )
        if child.stat().st_nlink > 1:
            raise HandoffEvidenceError("Registered artifact contains a hard link.")
        yield child


def _registered_text_files(root: Path, *, spec: GateSpec) -> Iterator[Path]:
    for relative_path in spec.required_artifact_paths:
        path = _contained_output_path(root, relative_path)
        for child in _registered_files(root, path):
            if child.suffix.casefold() in _TEXT_EVIDENCE_SUFFIXES:
                yield child


def _redact_registered_text_artifacts(
    root: Path,
    *,
    spec: GateSpec,
    redactions: dict[str, str],
) -> None:
    if not redactions:
        return
    for path in _registered_text_files(root, spec=spec):
        try:
            original = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise HandoffEvidenceError(
                f"Could not inspect textual evidence artifact {path.name!r}."
            ) from error
        redacted = _redact_sensitive_text(original, redactions)
        if redacted != original:
            _atomic_write_text(path, redacted)


def _contained_output_path(root: Path, relative_path: str) -> Path:
    relative = Path(relative_path)
    if relative.is_absolute():
        raise HandoffEvidenceError("Evidence artifact path must be relative.")
    cursor = root
    for part in relative.parts:
        cursor /= part
        if cursor.is_symlink():
            raise HandoffEvidenceError("Evidence artifact path contains a symlink.")
    try:
        cursor.resolve().relative_to(root)
    except (ValueError, RuntimeError, OSError) as error:
        raise HandoffEvidenceError(
            "Evidence artifact escapes its output root."
        ) from error
    return cursor


def _gate_policy(
    output_root: Path, spec: GateSpec, required: dict[str, str]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Build the public policy and keep its cache path replacements private."""
    environment: dict[str, object] = dict(required)
    redactions: dict[str, str] = {}
    for name in spec.environment.redacted_path_names:
        value = required[name]
        if value:
            redactions[value] = f"<redacted:{name}>"
        environment[name] = {
            "mount": "D:" if os.name == "nt" else "/mnt/d",
            "path_sha256": hashlib.sha256(str(Path(value)).encode()).hexdigest(),
            "redacted": True,
        }
    policy = {
        "section": spec.section,
        "check_id": spec.check_id,
        "command": list(spec.resolve_argv(output_root)),
        "timeout_seconds": float(spec.timeout_seconds),
        "environment": environment,
        "sanitized_environment_names": list(_SANITIZED_INHERITED_ENVIRONMENT),
        "outcome_policy": {
            "allowed_return_codes": list(spec.outcome.allowed_return_codes),
            "require_pytest_attestation": spec.outcome.require_pytest_attestation,
            "forbidden_pytest_outcomes": list(spec.outcome.forbidden_pytest_outcomes),
            "required_pytest_selectors": list(spec.required_pytest_selectors),
        },
        "artifact_policy": {
            "required_paths": list(spec.required_artifact_paths),
            "preserved_input_paths": list(spec.preserved_input_artifact_paths),
            "pytest_attestation_path": spec.pytest_attestation_path,
        },
        "pytest_attestation_enforced": spec.outcome.require_pytest_attestation,
    }
    return policy, redactions


def _gate_outcome(
    spec: GateSpec,
    record: dict[str, Any],
    attestation_bytes: bytes | None,
    artifact_failures: Sequence[str] = (),
) -> dict[str, Any]:
    """Derive the verdict from command status, verified artifacts and attestation."""
    check_id = spec.check_id
    timed_out, code = record.get("timed_out"), record.get("return_code")
    if not isinstance(timed_out, bool):
        raise _invalid_check(check_id, "timeout outcome is malformed")
    if isinstance(code, bool) or not isinstance(code, int):
        raise _invalid_check(check_id, "return code is malformed")
    if timed_out and code != 124:
        raise _invalid_check(check_id, "timeout outcome is inconsistent")
    attestation, failure = _validated_pytest_attestation(
        attestation_bytes, spec=spec, return_code=code
    )
    counts: dict[str, int]
    if attestation is not None:
        counts = dict(attestation["counts"])
    elif spec.outcome.require_pytest_attestation:
        counts = dict.fromkeys(COUNT_NAMES, 0)
    else:
        # Non-test gates produce no pytest outcomes, regardless of log text.
        counts = dict.fromkeys(OUTCOME_NAMES, 0)
    reasons: list[str] = []
    if timed_out:
        reasons.append("Command timed out.")
    elif code not in spec.outcome.allowed_return_codes:
        reasons.append(f"Command exited with status {code}.")
    if not record["source_stable"]:
        reasons.append("Source changed while the gate command was running.")
    if failure is not None:
        reasons.append(failure)
    reasons.extend(spec.outcome.pytest_failures(counts))
    reasons.extend(artifact_failures)
    return {
        "pytest_completion_attestation": attestation,
        "pytest_outcomes": counts,
        "passed": not reasons,
        "failure_reason": " ".join(reasons),
    }


def _validated_pytest_attestation(
    content: bytes | None,
    *,
    spec: GateSpec,
    return_code: int,
) -> tuple[dict[str, Any] | None, str | None]:
    if not spec.outcome.require_pytest_attestation:
        return None, None
    contract = spec.pytest_attestation_contract()
    if contract is None or spec.pytest_attestation_path is None:
        return None, "Registered pytest completion policy is malformed."
    runner, expected_args = contract
    if content is None:
        return None, "Pytest completion attestation was not produced."
    try:
        raw = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "Pytest completion attestation is unreadable."
    attestation, failure = validate_attestation_payload(
        raw,
        expected_runner=runner,
        expected_args=expected_args,
        expected_exit_code=return_code,
    )
    if failure is None and attestation is not None:
        failure = required_outcome_failure(
            attestation,
            spec.required_pytest_selectors,
        )
    return attestation, failure


def _file_record(
    path: Path, *, root: Path, content: bytes | None = None
) -> dict[str, Any]:
    if content is None:
        content = path.read_bytes()
    return {
        "relative_path": path.resolve().relative_to(root).as_posix(),
        "sha256": hashlib.sha256(content).hexdigest(),
        "byte_size": len(content),
    }


def _registered_artifact_record(
    root: Path, relative: str, spec: GateSpec, redactions: Mapping[str, str] | None
) -> tuple[dict[str, Any], bytes | None]:
    """Only retain file bytes for the pytest policy, never the entire bundle."""
    path = _contained_output_path(root, relative)
    if not path.exists():
        raise HandoffEvidenceError("Registered artifact does not exist.")
    files = []
    for child in _registered_files(root, path):
        content = child.read_bytes()
        if redactions is not None and (
            child.suffix.casefold() in _TEXT_EVIDENCE_SUFFIXES
            or relative == spec.stdout_artifact_path
        ):
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError as error:
                raise HandoffEvidenceError(
                    f"registered text artifact is unreadable: {child.name}."
                ) from error
            if redactions and _contains_sensitive_path(text, redactions):
                raise HandoffEvidenceError(
                    "registered artifact contains a sensitive cache path."
                )
        entry = _file_record(child, root=root, content=content)
        if child == path:
            attestation = content if relative == spec.pytest_attestation_path else None
            return {"kind": "file", **entry}, attestation
        files.append(entry)
    if relative in (spec.stdout_artifact_path, spec.pytest_attestation_path):
        raise HandoffEvidenceError("Expected a registered file.")
    files.sort(key=lambda file: file["relative_path"])
    if not files:
        raise HandoffEvidenceError("Registered artifact directory is empty.")
    encoded = json.dumps(
        files,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return {
        "kind": "directory",
        "relative_path": relative,
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "byte_size": sum(int(item["byte_size"]) for item in files),
        "files": files,
    }, None


def _collect_registered_artifacts(
    root: Path,
    *,
    spec: GateSpec,
    redactions: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], bytes | None, list[str]]:
    """Hash each file once. On readback, inspect exactly the bytes hashed."""
    records: list[dict[str, Any]] = []
    fields: dict[str, Any] = {"artifacts": records}
    attestation = None
    failures: list[str] = []
    for relative in spec.required_artifact_paths:
        try:
            entry, payload = _registered_artifact_record(
                root, relative, spec, redactions
            )
            records.append(entry)
            if relative == spec.pytest_attestation_path:
                attestation = payload
            if relative == spec.stdout_artifact_path:
                fields["stdout_artifact"] = {
                    k: v for k, v in entry.items() if k != "kind"
                }
        except (HandoffEvidenceError, OSError) as error:
            failures.append(
                f"Required registered artifact {relative!r} is invalid: {error}"
            )
    return fields, attestation, failures


def _prepare_registered_artifacts(root: Path, *, spec: GateSpec) -> None:
    """Remove only registered rebuildable outputs before one gate execution."""
    preserved = set(spec.preserved_input_artifact_paths)
    for relative_path in spec.required_artifact_paths:
        if relative_path in preserved:
            continue
        path = _contained_output_path(root, relative_path)
        try:
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
        except OSError as error:
            raise HandoffEvidenceError(
                f"Could not clear stale registered artifact {relative_path!r}."
            ) from error


def _dossier_before_gate(
    output_root: Path,
    *,
    checkout: dict[str, Any],
    evidence_root_policy: dict[str, str],
    source_identity: dict[str, Any],
    check_id: str,
    release_profile: str,
    deferred: bool = False,
) -> dict[str, Any]:
    dossier_path = _contained_output_path(output_root, DOSSIER_NAME)
    if dossier_path.exists():
        try:
            existing = json.loads(dossier_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise HandoffEvidenceError(
                "Existing handoff dossier is unreadable."
            ) from error
        if (
            not isinstance(existing, dict)
            or existing.get("schema_version") != SCHEMA_VERSION
            or existing.get("profile") != release_profile
            or not isinstance(existing.get("checkout"), dict)
            or not isinstance(existing.get("source_identity"), dict)
            or existing["checkout"].get("commit_sha") != checkout.get("commit_sha")
            or existing.get("evidence_root_policy") != evidence_root_policy
            or existing.get("source_identity", {}).get("source_digest")
            != source_identity.get("source_digest")
        ):
            raise HandoffEvidenceError(
                "Existing handoff dossier belongs to a different source identity."
            )
        payload: dict[str, Any] = existing
    else:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "profile": release_profile,
            "checkout": checkout,
            "evidence_root_policy": evidence_root_policy,
            "source_identity": source_identity,
        }
    checks = payload.setdefault("checks", {})
    if not isinstance(checks, dict):
        raise HandoffEvidenceError("Existing handoff dossier checks are malformed.")
    execution_order = payload.setdefault("execution_order", [])
    if not isinstance(execution_order, list) or not all(
        isinstance(check_id, str) for check_id in execution_order
    ):
        raise HandoffEvidenceError(
            "Existing handoff dossier execution order is malformed."
        )
    required = registry.HANDOFF_RELEASE_PROFILES[release_profile]
    final = required[-1]
    if final in checks and (check_id == final or deferred):
        raise HandoffEvidenceError(
            "Dashboard is recorded. Rerun a preceding gate first."
        )
    earlier = required[: required.index(check_id)]
    retained_order = [name for name in execution_order if name in earlier]
    retained_checks = {name: checks[name] for name in retained_order if name in checks}
    if deferred and retained_order != execution_order:
        raise HandoffEvidenceError("Reopen the dossier before starting parallel gates.")
    withdraw_dashboard_latest(output_root)
    payload["checks"] = retained_checks
    payload["execution_order"] = retained_order
    if retained_order != execution_order:
        # Invalidate superseded evidence before a command can fail or be interrupted.
        payload["generated_at"] = datetime.now(UTC).isoformat()
        _atomic_write_json(dossier_path, payload)
    return payload


def _append_dossier_records(
    root: Path, payload: dict[str, Any], records: Sequence[dict[str, Any]]
) -> None:
    for record in records:
        check_id = record["check_id"]
        payload["checks"][check_id] = record
        payload["execution_order"].append(check_id)
    payload["generated_at"] = datetime.now(UTC).isoformat()
    _atomic_write_json(root / DOSSIER_NAME, payload)


def withdraw_dashboard_latest(evidence_root: Path) -> None:
    """Remove only the two replaceable views, without traversing a directory link."""
    for relative in DASHBOARD_LATEST_PATHS:
        path = Path(relative)
        parent = _contained_output_path(evidence_root, path.parent.as_posix())
        if parent.resolve() != parent:
            raise HandoffEvidenceError(
                "Dashboard output directory must not be redirected."
            )
        (parent / path.name).unlink(missing_ok=True)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    _atomic_write_text(path, encoded, newline=None)


def _atomic_write_text(path: Path, encoded: str, *, newline: str | None = "") -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            newline=newline,
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise


def _run_bounded_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: float,
    environment: dict[str, str],
) -> tuple[int, str, str, bool]:
    """Run one command in an owned process group and reap it on timeout."""
    process, owner = spawn_owned_process(
        list(argv),
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        env=environment,
    )
    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        stdout, stderr = terminate_and_collect(process, owner)
    finally:
        owner.close()
    return (124 if timed_out else int(process.returncode)), stdout, stderr, timed_out
