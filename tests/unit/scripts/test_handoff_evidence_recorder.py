from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

import scripts.dev.handoff_evidence_recorder as recorder_module
from scripts.dev import handoff_gate_spec as registry
from scripts.dev.handoff_evidence_recorder import (
    HandoffEvidenceError,
    persist_handoff_records,
    record_handoff_command,
    validate_handoff_dossier,
)
from scripts.dev.handoff_gate_spec import (
    EVIDENCE_ROOT_TOKEN,
    MODEL_CACHE_DIR_TOKEN,
    RAG_CACHE_DIR_TOKEN,
    EnvironmentPolicy,
    GateSpec,
    OutcomePolicy,
)
from scripts.dev.pytest_completion_attestation import (
    REQUIRED_PYTEST_RUNNER_ID,
    SHARDED_PYTEST_RUNNER_ID,
    build_attestation,
)
from scripts.dev.sensitive_path_redaction import contains_sensitive_path
from scripts.validation.capture_artifacts import (
    collect_source_identity,
)
from tests.unit.scripts.handoff_checkout import git_output, make_handoff_checkout

pytestmark = pytest.mark.usefixtures("isolated_handoff_git_environment")


def _install_test_gates(
    monkeypatch: pytest.MonkeyPatch,
    *specs: GateSpec,
) -> None:
    registered = {spec.check_id: spec for spec in specs}
    monkeypatch.setattr(registry, "HANDOFF_GATE_SPECS", registered)
    monkeypatch.setattr(
        registry, "HANDOFF_RELEASE_PROFILES", {"handoff": tuple(registered)}
    )


def _context(repo, evidence_root, branch, profile="handoff"):
    return {
        "repo_root": repo,
        "evidence_root": evidence_root,
        "expected_branch": branch,
        "require_upstream": False,
        "release_profile": profile,
    }


def _record_command(repo, evidence_root, spec, branch, **options):
    if "manifest_source_identity" not in options:
        options["manifest_source_identity"] = collect_source_identity(
            repo, refresh=True
        )
    return record_handoff_command(
        **_context(repo, evidence_root, branch),
        check_id=spec.check_id,
        **options,
    )


def _verify(repo, evidence_root, branch, **options):
    return validate_handoff_dossier(**_context(repo, evidence_root, branch), **options)


def _rewrite_check(
    evidence_root: Path,
    check_id: str,
    **changes: object,
) -> None:
    dossier_path = evidence_root / "handoff-evidence.json"
    payload = json.loads(dossier_path.read_text(encoding="utf-8"))
    payload["checks"][check_id].update(changes)
    dossier_path.write_text(json.dumps(payload), encoding="utf-8")


def _wsl_cache_aliases(path: Path) -> tuple[str, ...]:
    if path.drive:
        remainder = path.as_posix().split(":/", maxsplit=1)[1]
        canonical = f"/mnt/{path.drive[0].lower()}/{remainder}"
    else:
        canonical = path.as_posix()
        remainder = canonical.removeprefix("/mnt/d/")
    windows_remainder = remainder.replace("/", "\\")
    windows = f"D:\\{windows_remainder}"
    return (
        canonical,
        f"D:/{remainder}",
        windows,
        json.dumps(windows)[1:-1],
        f"\\\\wsl.localhost\\Ubuntu\\mnt\\d\\{windows_remainder}",
        f"\\\\wsl$\\Ubuntu\\mnt\\d\\{windows_remainder}",
    )


def _d_cache_path(name: str) -> Path:
    if os.name == "nt":
        return Path(f"D:/XBrainLabCache/{name}")
    return Path(f"/mnt/d/XBrainLabCache/{name}")


def test_recorded_command_is_bound_to_clean_sha_and_hashed_logs(
    tmp_path, monkeypatch
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence = repo / "build" / "handoff-evidence" / sha
    spec = registry.HANDOFF_GATE_SPECS["git-diff-check"]
    _install_test_gates(monkeypatch, spec)
    record = _record_command(repo, evidence, spec, branch)
    assert record["passed"] and record["source_before"]["commit_sha"] == sha
    assert record["command"] == ["git", "diff", "--check"]
    assert _verify(repo, evidence, branch) == (True, "")
    (evidence / record["stdout_log"]["relative_path"]).write_text("tampered")
    ok, reason = _verify(repo, evidence, branch)
    assert not ok and "file identity is stale" in reason


def test_parallel_gate_can_share_new_logs_directory(tmp_path, monkeypatch):
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence = repo / "build" / "handoff-evidence" / sha
    logs = evidence / "logs"
    resolve = Path.resolve

    def resolve_during_creation(path, *args, **kwargs):
        if path == logs and not path.exists():
            # Windows can retain the extended prefix when another lane creates
            # the directory between non-strict path resolution and its final probe.
            logs.mkdir(parents=True)
            return Path("//?/" + logs.as_posix())
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_during_creation)
    spec = registry.HANDOFF_GATE_SPECS["git-diff-check"]
    record = _record_command(repo, evidence, spec, branch)
    assert record["passed"]
    assert (evidence / record["stdout_log"]["relative_path"]).is_file()


def test_recorder_rejects_redirected_logs_before_writing(tmp_path):
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence = repo / "build" / "handoff-evidence" / sha
    evidence.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (evidence / "logs").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symlinks requires platform privileges")
    spec = registry.HANDOFF_GATE_SPECS["git-diff-check"]
    with pytest.raises(HandoffEvidenceError, match="symlink"):
        _record_command(repo, evidence, spec, branch)
    assert not list(outside.iterdir())


@pytest.mark.parametrize(
    ("profile", "check_id"),
    [
        ("desktop-source", "stable-assistant-model-eval"),
        ("handoff", "bounded-assistant-model-eval"),
        ("handoff", "fake-pass"),
    ],
)
def test_recording_and_persistence_require_profile_membership(
    tmp_path, profile, check_id
):
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence = repo / "build" / "handoff-evidence" / sha
    context = _context(repo, evidence, branch, profile)
    context["manifest_source_identity"] = collect_source_identity(repo, refresh=True)
    with pytest.raises(HandoffEvidenceError, match="release profile"):
        record_handoff_command(**context, check_id=check_id)
    with pytest.raises(HandoffEvidenceError, match="release profile"):
        persist_handoff_records(**context, records=[{"check_id": check_id}])
    assert not evidence.exists()


@pytest.mark.parametrize("profile", ["handoff", "desktop-source"])
def test_dossier_rejects_an_injected_registered_gate_from_the_other_profile(
    tmp_path, monkeypatch, profile
):
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence = repo / "build" / "handoff-evidence" / sha
    strict, bounded = _print_gate("strict"), _print_gate("bounded")
    _install_test_gates(monkeypatch, strict, bounded)
    monkeypatch.setattr(
        registry,
        "HANDOFF_RELEASE_PROFILES",
        {"handoff": (strict.check_id,), "desktop-source": (bounded.check_id,)},
    )
    selected, extra = (strict, bounded) if profile == "handoff" else (bounded, strict)
    context = _context(repo, evidence, branch, profile)
    record_handoff_command(
        **context,
        check_id=selected.check_id,
        manifest_source_identity=collect_source_identity(repo, refresh=True),
    )
    assert validate_handoff_dossier(**context)[0]
    path = evidence / recorder_module.DOSSIER_NAME
    payload = json.loads(path.read_bytes())
    payload["checks"][extra.check_id] = {"check_id": extra.check_id}
    path.write_text(json.dumps(payload), encoding="utf-8")
    ok, reason = validate_handoff_dossier(**context)
    assert not ok and f"extras=['{extra.check_id}']" in reason


def test_manifest_source_identity_uses_lightweight_per_gate_guard(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    source_identity = collect_source_identity(repo, refresh=True)

    def reject_full_rehash(*_args, **_kwargs):
        raise AssertionError("per-gate recording must not rehash the full source tree")

    monkeypatch.setattr(
        recorder_module,
        "collect_source_identity",
        reject_full_rehash,
    )
    record = record_handoff_command(
        repo_root=repo,
        evidence_root=evidence_root,
        check_id="git-diff-check",
        release_profile="handoff",
        expected_branch=branch,
        require_upstream=False,
        manifest_source_identity=source_identity,
    )

    assert record["passed"] is True
    assert record["source_before"] == source_identity
    assert record["source_after"] == source_identity


def _print_gate(name, section="1"):
    return GateSpec(
        check_id=f"{name}-gate",
        section=section,
        argv=(sys.executable, "-c", f"print('{name}')"),
        timeout_seconds=30,
    )


@pytest.fixture
def ordered_gates(monkeypatch: pytest.MonkeyPatch) -> tuple[GateSpec, GateSpec]:
    first, second = _print_gate("first"), _print_gate("second", "2")
    _install_test_gates(monkeypatch, first, second)
    return first, second


@pytest.mark.parametrize("reverse", [False, True], ids=["registry-order", "reversed"])
def test_deferred_records_are_persisted_once_in_registry_order(
    tmp_path: Path,
    ordered_gates: tuple[GateSpec, GateSpec],
    monkeypatch,
    reverse: bool,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    source_identity = collect_source_identity(repo, refresh=True)
    records = [
        _record_command(
            repo,
            evidence_root,
            spec,
            branch,
            manifest_source_identity=source_identity,
            defer_dossier_update=True,
        )
        for spec in (reversed(ordered_gates) if reverse else ordered_gates)
    ]

    assert not (evidence_root / "handoff-evidence.json").exists()
    context = _context(repo, evidence_root, branch)
    if reverse:
        with pytest.raises(HandoffEvidenceError, match="registry order"):
            persist_handoff_records(
                **context, records=records, manifest_source_identity=source_identity
            )
        assert not (evidence_root / "handoff-evidence.json").exists()
        return

    publications = []
    publish = recorder_module.write_json_atomic

    def observe_publication(path, payload, *, sync):
        assert sync is True
        publications.append(tuple(payload["execution_order"]))
        publish(path, payload, sync=sync)

    monkeypatch.setattr(recorder_module, "write_json_atomic", observe_publication)
    persist_handoff_records(
        **context, records=records, manifest_source_identity=source_identity
    )

    dossier = json.loads(
        (evidence_root / "handoff-evidence.json").read_text(encoding="utf-8")
    )
    assert publications == [("first-gate", "second-gate")]
    assert dossier["execution_order"] == ["first-gate", "second-gate"]
    assert _verify(repo, evidence_root, branch) == (
        True,
        "",
    )


def test_rerunning_an_earlier_gate_invalidates_later_dossier_records(
    tmp_path,
    ordered_gates: tuple[GateSpec, GateSpec],
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    first, second = ordered_gates
    for spec in (first, second, first):
        _record_command(repo, evidence_root, spec, branch)

    dossier = json.loads(
        (evidence_root / "handoff-evidence.json").read_text(encoding="utf-8")
    )
    assert dossier["execution_order"] == ["first-gate"]
    assert set(dossier["checks"]) == {"first-gate"}
    assert _verify(repo, evidence_root, branch) == (
        False,
        "Handoff dossier checks do not exactly match the selected profile "
        "(missing=['second-gate'], extras=[]).",
    )


def test_dossier_validation_rejects_edited_execution_order(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    spec = _print_gate("ordered")
    _install_test_gates(monkeypatch, spec)
    _record_command(repo, evidence_root, spec, branch)
    dossier_path = evidence_root / "handoff-evidence.json"
    dossier = json.loads(dossier_path.read_text(encoding="utf-8"))
    dossier["execution_order"] = []
    dossier_path.write_text(json.dumps(dossier), encoding="utf-8")

    ok, reason = _verify(repo, evidence_root, branch)

    assert ok is False
    assert "execution order" in reason.lower()


def test_repo_evidence_root_must_be_gitignored(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "review-output" / sha
    command = (sys.executable, "-c", "print('must not run')")
    spec = GateSpec(
        check_id="unignored-evidence",
        section="1",
        argv=command,
        timeout_seconds=30,
    )
    _install_test_gates(monkeypatch, spec)

    with pytest.raises(HandoffEvidenceError, match="git-ignored"):
        _record_command(repo, evidence_root, spec, branch)


def test_external_evidence_root_requires_explicit_opt_in(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = tmp_path / "external-evidence" / sha
    command = (sys.executable, "-c", "print('external evidence')")
    spec = GateSpec(
        check_id="external-evidence",
        section="1",
        argv=command,
        timeout_seconds=30,
    )
    _install_test_gates(monkeypatch, spec)

    with pytest.raises(HandoffEvidenceError, match="explicit opt-in"):
        _record_command(repo, evidence_root, spec, branch)

    record = _record_command(
        repo, evidence_root, spec, branch, allow_external_evidence_root=True
    )

    assert record["passed"] is True
    dossier = json.loads(
        (evidence_root / "handoff-evidence.json").read_text(encoding="utf-8")
    )
    assert dossier["evidence_root_policy"]["kind"] == "external"
    assert _verify(repo, evidence_root, branch, allow_external_evidence_root=True) == (
        True,
        "",
    )


def test_local_runtime_cache_environment_is_explicit_d_mounted_and_redacted(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    model_cache = _d_cache_path("models")
    rag_cache = _d_cache_path("rag")
    details_artifact = evidence_root / "runtime-details.json"
    source = (
        "from pathlib import Path\n"
        "import json, os, sys\n"
        "def aliases(value):\n"
        "    path = Path(value)\n"
        "    if path.drive:\n"
        "        remainder = path.as_posix().split(':/', maxsplit=1)[1]\n"
        "        canonical = f'/mnt/{path.drive[0].lower()}/{remainder}'\n"
        "    else:\n"
        "        canonical = path.as_posix()\n"
        "        remainder = canonical.removeprefix('/mnt/d/')\n"
        "    windows_remainder = remainder.replace('/', '\\\\')\n"
        "    windows = f'D:\\\\{windows_remainder}'\n"
        "    return (canonical, f'D:/{remainder}', windows, "
        "json.dumps(windows)[1:-1], "
        "f'\\\\\\\\wsl.localhost\\\\Ubuntu\\\\mnt\\\\d\\\\{windows_remainder}', "
        "f'\\\\\\\\wsl$\\\\Ubuntu\\\\mnt\\\\d\\\\{windows_remainder}')\n"
        "model = os.environ['XBRAINLAB_MODEL_CACHE_DIR']\n"
        "rag = os.environ['XBRAINLAB_RAG_CACHE_DIR']\n"
        "payload = {'model_cache_aliases': aliases(model), "
        "'rag_cache_aliases': aliases(rag)}\n"
        "rendered = json.dumps(payload)\n"
        "print(rendered)\n"
        "print(rendered, file=sys.stderr)\n"
        f"Path({str(details_artifact)!r}).write_text(rendered, encoding='utf-8')\n"
    )
    command = (sys.executable, "-c", source)
    spec = GateSpec(
        check_id="local-runtime-cache",
        section="4",
        argv=command,
        timeout_seconds=30,
        environment=EnvironmentPolicy(
            required=(
                ("XBRAINLAB_MODEL_CACHE_DIR", MODEL_CACHE_DIR_TOKEN),
                ("XBRAINLAB_RAG_CACHE_DIR", RAG_CACHE_DIR_TOKEN),
            ),
            redacted_path_names=(
                "XBRAINLAB_MODEL_CACHE_DIR",
                "XBRAINLAB_RAG_CACHE_DIR",
            ),
        ),
        required_artifact_paths=("runtime.json", "runtime-details.json"),
        stdout_artifact_path="runtime.json",
    )
    _install_test_gates(monkeypatch, spec)

    with pytest.raises(HandoffEvidenceError, match="requires --model-cache-dir"):
        _record_command(repo, evidence_root, spec, branch)
    with pytest.raises(HandoffEvidenceError, match="D-mounted"):
        _record_command(
            repo,
            evidence_root,
            spec,
            branch,
            model_cache_dir=Path("C:/XBrainLabCache/models")
            if os.name == "nt"
            else Path("/home/test/models"),
            rag_cache_dir=rag_cache,
        )

    record = _record_command(
        repo,
        evidence_root,
        spec,
        branch,
        model_cache_dir=model_cache,
        rag_cache_dir=rag_cache,
    )

    assert record["passed"] is True
    assert str(model_cache) not in json.dumps(record)
    assert str(rag_cache) not in json.dumps(record)
    evidence_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in evidence_root.rglob("*")
        if path.is_file()
    )
    redactions = {
        str(model_cache): "<redacted:XBRAINLAB_MODEL_CACHE_DIR>",
        str(rag_cache): "<redacted:XBRAINLAB_RAG_CACHE_DIR>",
    }
    assert contains_sensitive_path(evidence_text, redactions) is False
    for alias in (*_wsl_cache_aliases(model_cache), *_wsl_cache_aliases(rag_cache)):
        assert alias not in evidence_text
    assert "<redacted:XBRAINLAB_MODEL_CACHE_DIR>" in evidence_text
    assert "<redacted:XBRAINLAB_RAG_CACHE_DIR>" in evidence_text
    assert record["environment"]["XBRAINLAB_MODEL_CACHE_DIR"] == {
        "mount": "D:" if os.name == "nt" else "/mnt/d",
        "path_sha256": hashlib.sha256(str(model_cache).encode()).hexdigest(),
        "redacted": True,
    }
    assert _verify(
        repo,
        evidence_root,
        branch,
        model_cache_dir=model_cache,
        rag_cache_dir=rag_cache,
    ) == (True, "")

    _rewrite_check(
        evidence_root,
        spec.check_id,
        environment={
            "XBRAINLAB_MODEL_CACHE_DIR": str(model_cache),
            "XBRAINLAB_RAG_CACHE_DIR": str(rag_cache),
        },
    )
    ok, reason = _verify(
        repo,
        evidence_root,
        branch,
        model_cache_dir=model_cache,
        rag_cache_dir=rag_cache,
    )
    assert ok is False
    assert "environment policy was edited" in reason


@pytest.mark.parametrize("invalid_utf8", [False, True])
def test_validator_inspects_the_same_registered_json_bytes_it_hashes(
    invalid_utf8,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    model_cache = _d_cache_path("models")
    artifact = evidence_root / "runtime.json"
    command = (
        sys.executable,
        "-c",
        (
            "from pathlib import Path; "
            f'Path({str(artifact)!r}).write_text(\'{{"status":"passed"}}\')'
        ),
    )
    spec = GateSpec(
        check_id="artifact-cache-redaction",
        section="4",
        argv=command,
        timeout_seconds=30,
        environment=EnvironmentPolicy(
            required=(("XBRAINLAB_MODEL_CACHE_DIR", MODEL_CACHE_DIR_TOKEN),),
            redacted_path_names=("XBRAINLAB_MODEL_CACHE_DIR",),
        ),
        required_artifact_paths=("runtime.json",),
    )
    _install_test_gates(monkeypatch, spec)

    _record_command(repo, evidence_root, spec, branch, model_cache_dir=model_cache)

    artifact.write_bytes(
        b"\xff"
        if invalid_utf8
        else json.dumps({"cache_dir": str(model_cache)}).encode()
    )
    dossier_path = evidence_root / "handoff-evidence.json"
    dossier = json.loads(dossier_path.read_text(encoding="utf-8"))
    artifact_record = dossier["checks"][spec.check_id]["artifacts"][0]
    artifact_bytes = artifact.read_bytes()
    artifact_record["sha256"] = hashlib.sha256(artifact_bytes).hexdigest()
    artifact_record["byte_size"] = len(artifact_bytes)
    dossier_path.write_text(json.dumps(dossier), encoding="utf-8")

    read_bytes = Path.read_bytes

    def replace_after_read(path):
        data = read_bytes(path)
        if path == artifact:
            path.write_bytes(b"{}")
        return data

    monkeypatch.setattr(Path, "read_bytes", replace_after_read)
    ok, reason = _verify(repo, evidence_root, branch, model_cache_dir=model_cache)

    assert ok is False
    assert ("unreadable" if invalid_utf8 else "sensitive cache path") in reason


def test_recorded_command_fails_when_source_changes_during_gate(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    command = (
        sys.executable,
        "-c",
        "from pathlib import Path; Path('module.py').write_text('VALUE = 2\\n')",
    )
    spec = GateSpec(
        check_id="mutating-command",
        section="4",
        argv=command,
        timeout_seconds=30,
    )
    _install_test_gates(monkeypatch, spec)
    record = _record_command(repo, evidence_root, spec, branch)

    assert record["return_code"] == 0
    assert record["passed"] is False
    assert record["source_stable"] is False
    assert "source changed" in record["failure_reason"].lower()


def test_recorder_refuses_dirty_product_source_but_allows_local_settings(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    (repo / "settings.json").write_text('{"local": true}\n', encoding="utf-8")
    command = (sys.executable, "-c", "print('ok')")
    spec = GateSpec(
        check_id="settings-exception", section="1", argv=command, timeout_seconds=30
    )
    _install_test_gates(monkeypatch, spec)

    record = _record_command(repo, evidence_root, spec, branch)
    assert record["passed"] is True
    assert record["protected_dirty_paths"] == ["settings.json"]

    (repo / "module.py").write_text("VALUE = 3\n", encoding="utf-8")
    with pytest.raises(HandoffEvidenceError, match="dirty product source"):
        _record_command(repo, evidence_root, spec, branch)


def test_recorder_rejects_staged_local_settings(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    (repo / "settings.json").write_text('{"local": true}\n', encoding="utf-8")
    git_output(repo, "add", "-f", "settings.json")
    command = (sys.executable, "-c", "print('must not run')")
    spec = GateSpec(
        check_id="staged-settings", section="1", argv=command, timeout_seconds=30
    )
    _install_test_gates(monkeypatch, spec)

    with pytest.raises(HandoffEvidenceError, match="dirty product source"):
        _record_command(repo, evidence_root, spec, branch)


def test_recorder_preserves_porcelain_status_columns_for_tracked_settings(
    tmp_path,
) -> None:
    repo, _sha, _branch = make_handoff_checkout(tmp_path)
    (repo / "settings.json").write_text('{"local": true}\n', encoding="utf-8")

    dirty, protected = recorder_module._dirty_paths(repo)

    assert dirty == []
    assert protected == ["settings.json"]


def test_recorder_removes_python_and_pytest_injection_environment(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    names = (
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
    for name in names:
        monkeypatch.setenv(name, "injected")
    source = (
        "import os, sys; "
        f"names = {names!r}; "
        "present = [name for name in names if name in os.environ]; "
        "print(','.join(present)); raise SystemExit(bool(present))"
    )
    command = (sys.executable, "-c", source)
    spec = GateSpec(
        check_id="sanitized-environment",
        section="1",
        argv=command,
        timeout_seconds=30,
    )
    _install_test_gates(monkeypatch, spec)

    record = _record_command(repo, evidence_root, spec, branch)

    assert record["return_code"] == 0
    assert record["passed"] is True
    assert record["sanitized_environment_names"] == list(names)


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group contract")
def test_recorder_timeout_terminates_its_owned_child_process_group(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    child_pid_path = evidence_root / "child.pid"
    source = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(30)']); "
        "pathlib.Path(sys.argv[1]).parent.mkdir(parents=True, exist_ok=True); "
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid)); "
        "print('child started', flush=True); time.sleep(30)"
    )
    command = (sys.executable, "-c", source, str(child_pid_path))
    spec = GateSpec(
        check_id="timeout-process-group",
        section="6",
        argv=command,
        timeout_seconds=0.5,
    )
    _install_test_gates(monkeypatch, spec)

    record = _record_command(repo, evidence_root, spec, branch)

    child_pid = int(child_pid_path.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 2
    while Path(f"/proc/{child_pid}").exists() and time.monotonic() < deadline:
        time.sleep(0.02)

    assert record["timed_out"] is True
    assert record["return_code"] == 124
    assert not Path(f"/proc/{child_pid}").exists()


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group contract")
def test_recorder_cleans_owned_child_after_parent_exits_normally(tmp_path) -> None:
    child_pid_path = tmp_path / "normal-exit-child.pid"
    source = (
        "import pathlib, subprocess, sys; "
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(30)'], stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))"
    )

    return_code, _stdout, _stderr, timed_out = recorder_module._run_bounded_command(
        (sys.executable, "-c", source, str(child_pid_path)),
        cwd=tmp_path,
        timeout_seconds=5,
        environment=os.environ.copy(),
    )

    child_pid = int(child_pid_path.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 2
    while Path(f"/proc/{child_pid}").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert return_code == 0
    assert timed_out is False
    assert not Path(f"/proc/{child_pid}").exists()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "loop"])
def test_redaction_rejects_linked_shard_before_writing(tmp_path, kind):
    root = tmp_path / "output"
    shard = root / "complete-regression-shards" / "nested" / "report.log"
    shard.parent.mkdir(parents=True)
    other = tmp_path / "other.log"
    value = "/path/to/local/cache"
    other.write_text(value, encoding="utf-8")
    if kind != "hardlink":
        try:
            shard.symlink_to(shard if kind == "loop" else other)
        except OSError:
            pytest.skip("Creating symlinks requires platform privileges")
    else:
        shard.hardlink_to(other)

    with pytest.raises(HandoffEvidenceError, match=r"escapes|link"):
        recorder_module._redact_registered_text_artifacts(
            root,
            spec=registry.HANDOFF_GATE_SPECS["complete-regression"],
            redactions={value: "[CACHE]"},
        )
    assert other.read_text(encoding="utf-8") == value


def test_failed_evidence_replacement_leaves_no_temporary_file(tmp_path):
    target = tmp_path / "occupied"
    target.mkdir()
    with pytest.raises(OSError):
        recorder_module.write_text_atomic(target, "report")
    assert list(tmp_path.iterdir()) == [target]


def _terminal_verdict(spec, runner, args, outcomes):
    payload = build_attestation(
        runner=runner,
        command_args=args,
        exit_code=0,
        counts=dict(
            Counter(outcomes.values()), collected=len(outcomes), executed=len(outcomes)
        ),
        outcomes=outcomes,
    )
    return recorder_module._gate_outcome(
        spec,
        {"return_code": 0, "timed_out": False, "source_stable": True},
        json.dumps(payload).encode(),
    )


@pytest.mark.parametrize(
    "check_id",
    [
        name
        for name, spec in registry.HANDOFF_GATE_SPECS.items()
        if "scripts.dev.run_required_pytest_gate" in spec.argv
    ],
)
def test_focused_handoff_requires_exact_terminal_scope(check_id):
    spec = registry.HANDOFF_GATE_SPECS[check_id]
    args = spec.argv[spec.argv.index("--capture=sys") :]
    nodes = [
        (path if "::" in path else path + "::test_example") + "[case]"
        for path in args
        if path.startswith("tests/")
    ]

    def verdict(selected):
        return _terminal_verdict(
            spec, REQUIRED_PYTEST_RUNNER_ID, args, dict.fromkeys(selected, "passed")
        )

    assert verdict(nodes)["passed"]
    unrelated = "tests/other.py::test_borrowed"
    assert "no terminal evidence" in verdict([unrelated])["failure_reason"]
    assert (
        "outside the declared scope" in verdict([*nodes, unrelated])["failure_reason"]
    )
    for i, node in enumerate(nodes):
        wrong = nodes.copy()
        wrong[i] = (
            unrelated if "::test_example" in node else node.replace("[case]", "_other")
        )
        assert "no terminal evidence" in verdict(wrong)["failure_reason"]


def test_complete_handoff_only_requires_its_mandatory_subset_to_pass():
    spec = registry.HANDOFF_GATE_SPECS["complete-regression"]
    outcomes = {
        path + "::test_example": "passed" for path in spec.required_pytest_selectors
    }
    outcomes["tests/other.py::test_optional"] = "skipped"
    assert _terminal_verdict(spec, SHARDED_PYTEST_RUNNER_ID, ("all",), outcomes)[
        "passed"
    ]
    outcomes[next(iter(outcomes))] = "skipped"
    failed = _terminal_verdict(spec, SHARDED_PYTEST_RUNNER_ID, ("all",), outcomes)
    assert "did not pass" in failed["failure_reason"]


def test_handoff_rejects_drift_between_gate_and_producer():
    spec = registry.HANDOFF_GATE_SPECS["command-spine"]
    with pytest.raises(ValueError, match="pytest entrypoint"):
        replace(spec, argv=(*spec.argv[:-2], "-q"))
    with pytest.raises(ValueError, match="pytest entrypoint"):
        replace(spec, argv=("python-other", *spec.argv[7:]))


def _pytest_gate(
    tmp_path,
    monkeypatch,
    check_id,
    source,
    *,
    filename="test_required_gate.py",
    artifacts=(),
    environment=None,
):
    repo, _sha, branch = make_handoff_checkout(tmp_path)
    (repo / filename).write_text(source, encoding="utf-8")
    git_output(repo, "add", filename)
    git_output(repo, "commit", "-qm", "add required gate")
    evidence_root = (
        repo / "build" / "handoff-evidence" / git_output(repo, "rev-parse", "HEAD")
    )
    runner = Path(recorder_module.__file__).with_name("run_required_pytest_gate.py")
    monkeypatch.setattr(registry, "_PYTEST_RUNNER", (sys.executable, str(runner)))
    spec = registry._pytest_gate(
        check_id,
        "7",
        filename,
        timeout_seconds=30,
        environment=environment or EnvironmentPolicy(),
    )
    if artifacts:
        spec = replace(
            spec, required_artifact_paths=(*artifacts, *spec.required_artifact_paths)
        )
    _install_test_gates(monkeypatch, spec)
    return repo, evidence_root, spec, branch


def _record_pytest_case(tmp_path, monkeypatch, check_id, source, **options):
    return _record_command(
        *_pytest_gate(tmp_path, monkeypatch, check_id, source, **options)
    )


def test_non_test_gate_output_cannot_supply_pytest_counts(tmp_path, monkeypatch):
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence = repo / "build" / "handoff-evidence" / sha
    spec = GateSpec(
        check_id="report",
        section="1",
        argv=(sys.executable, "-c", "print('12 passed in 0.01s')"),
        timeout_seconds=30,
    )
    _install_test_gates(monkeypatch, spec)
    record = _record_command(repo, evidence, spec, branch)
    assert record["passed"] and "12 passed" in record["stdout_tail"]
    assert record["pytest_completion_attestation"] is None
    assert record["pytest_outcomes"]["passed"] == 0
    assert _verify(repo, evidence, branch) == (True, "")


def test_pytest_outcome_policy_requires_attestation():
    with pytest.raises(ValueError, match="attestation"):
        OutcomePolicy(forbidden_pytest_outcomes=("skipped",))


def test_pytest_skip_summary_cannot_be_recorded_as_pass(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record_pytest_case(
        tmp_path,
        monkeypatch,
        "pytest-with-skip",
        "import pytest\n\n@pytest.mark.skip(reason='required fixture missing')\n"
        "def test_required_case():\n    pass\n",
    )
    assert record["return_code"] == 1
    assert record["pytest_outcomes"]["skipped"] == 1
    assert record["passed"] is False
    assert "disallowed pytest outcome" in record["failure_reason"].lower()


def test_pytest_required_selector_without_terminal_evidence_fails_closed(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record_pytest_case(
        tmp_path,
        monkeypatch,
        "pytest-required-selector",
        "def test_present(request):\n"
        "    request.node._nodeid = 'other.py::test_present'\n",
    )
    assert record["return_code"] == 0
    assert record["passed"] is False
    assert "no terminal evidence" in record["failure_reason"].lower()


def test_early_pytest_exit_with_fake_summary_cannot_be_recorded_as_pass(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record_pytest_case(
        tmp_path,
        monkeypatch,
        "early-exit",
        "import os\n\ndef test_early_exit():\n"
        "    os.write(1, b'================ 1 passed in 0.01s ================\\n')\n"
        "    os._exit(0)\n",
    )
    assert record["return_code"] == 0
    assert record["passed"] is False
    assert "1 passed in 0.01s" in record["stdout_tail"]
    assert record["pytest_outcomes"]["passed"] == 0
    assert "attestation was not produced" in record["failure_reason"].lower()


def test_verifier_fails_closed_on_non_object_dossier(tmp_path):
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    evidence_root.mkdir(parents=True)
    (evidence_root / recorder_module.DOSSIER_NAME).write_text("[]", encoding="utf-8")
    ok, reason = _verify(repo, evidence_root, branch)
    assert not ok and "schema" in reason


def _record_artifact_gate(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, str, GateSpec]:
    repo, evidence_root, spec, branch = _pytest_gate(
        tmp_path,
        monkeypatch,
        "artifact-pytest",
        "import subprocess\n"
        "from pathlib import Path\n\n"
        "def test_artifact_gate():\n"
        "    root = Path(__file__).parent\n"
        "    sha = subprocess.check_output("
        "['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()\n"
        "    output = root / 'build' / 'handoff-evidence' / sha / 'result.json'\n"
        "    output.parent.mkdir(parents=True, exist_ok=True)\n"
        "    output.write_text('{\"ok\": true}\\n', encoding='utf-8')\n",
        filename="test_artifact_gate.py",
        artifacts=("result.json",),
        environment=EnvironmentPolicy(
            required=(
                ("TEST_GATE_MODE", "strict"),
                ("PYTHONDONTWRITEBYTECODE", "1"),
            )
        ),
    )
    record = _record_command(repo, evidence_root, spec, branch)
    assert record["passed"] is True
    return repo, evidence_root, branch, spec


@pytest.mark.parametrize(
    ("changes", "reason_fragment"),
    [
        ({"timeout_seconds": 4}, "timeout was edited"),
        ({"section": "6"}, "section was edited"),
        ({"pytest_attestation_enforced": 1}, "pytest policy was edited"),
        ({"return_code": False}, "return code is malformed"),
        ({"timed_out": 0}, "timeout outcome is malformed"),
        ({"pytest_completion_attestation": None}, "pytest attestation was edited"),
        ({"stdout_tail": "changed"}, "stdout tail was edited"),
        ({"command": ["/bin/true"]}, "argv was edited"),
        (
            {"environment": {"TEST_GATE_MODE": "loose"}},
            "environment policy was edited",
        ),
        (
            {"sanitized_environment_names": []},
            "sanitized environment was edited",
        ),
        (
            {
                "artifact_policy": {
                    "required_paths": ["result.json"],
                    "preserved_input_paths": ["result.json"],
                }
            },
            "artifact policy was edited",
        ),
        (
            {
                "outcome_policy": {
                    "allowed_return_codes": [0, 7],
                    "require_pytest_attestation": True,
                    "forbidden_pytest_outcomes": [],
                }
            },
            "outcome policy was edited",
        ),
        ({"passed": False}, "passed summary was edited"),
        ({"source_stable": False}, "source_stable summary was edited"),
        (
            {
                "pytest_outcomes": {
                    "passed": 999,
                    "failed": 0,
                    "errors": 0,
                    "skipped": 0,
                    "xfailed": 0,
                    "xpassed": 0,
                    "deselected": 0,
                }
            },
            "pytest summary was edited",
        ),
    ],
)
def test_verifier_rejects_edited_command_and_derived_summaries(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, object],
    reason_fragment: str,
) -> None:
    repo, evidence_root, branch, spec = _record_artifact_gate(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )
    _rewrite_check(evidence_root, spec.check_id, **changes)

    ok, reason = _verify(repo, evidence_root, branch)

    assert ok is False
    assert reason_fragment in reason


def test_failed_exit_cannot_be_edited_into_a_pass(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    command = (sys.executable, "-c", "raise SystemExit(7)")
    spec = GateSpec(
        check_id="failed-command",
        section="2",
        argv=command,
        timeout_seconds=30,
    )
    _install_test_gates(monkeypatch, spec)
    record = _record_command(repo, evidence_root, spec, branch)
    assert record["passed"] is False
    _rewrite_check(evidence_root, spec.check_id, passed=True, failure_reason="")

    ok, reason = _verify(repo, evidence_root, branch)

    assert ok is False
    assert "passed summary was edited" in reason


def test_verifier_rejects_mutated_registered_artifact(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, evidence_root, branch, _spec = _record_artifact_gate(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )
    (evidence_root / "result.json").write_text(
        '{"ok": false}\n',
        encoding="utf-8",
    )

    ok, reason = _verify(repo, evidence_root, branch)

    assert ok is False
    assert "registered artifact identity is stale" in reason


def test_missing_registered_artifact_prevents_recorded_pass(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    command = (sys.executable, "-c", "print('command returned zero')")
    spec = GateSpec(
        check_id="missing-artifact",
        section="5",
        argv=command,
        timeout_seconds=30,
        required_artifact_paths=("required-output",),
    )
    _install_test_gates(monkeypatch, spec)

    record = _record_command(repo, evidence_root, spec, branch)

    assert record["return_code"] == 0
    assert record["passed"] is False
    assert "required registered artifact" in record["failure_reason"].lower()


def test_stale_registered_artifact_cannot_satisfy_a_new_gate_run(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    stale_path = evidence_root / "fresh-output" / "result.json"
    stale_path.parent.mkdir(parents=True)
    stale_path.write_text('{"stale": true}\n', encoding="utf-8")
    command = (sys.executable, "-c", "print('returned zero without output')")
    spec = GateSpec(
        check_id="fresh-artifact",
        section="5",
        argv=command,
        timeout_seconds=30,
        required_artifact_paths=("fresh-output",),
    )
    _install_test_gates(monkeypatch, spec)

    record = _record_command(repo, evidence_root, spec, branch)

    assert record["return_code"] == 0
    assert record["passed"] is False
    assert not stale_path.exists()
    assert "required registered artifact" in record["failure_reason"].lower()


def test_registered_input_artifact_can_be_preserved_for_validation_gate(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    input_path = evidence_root / "capture" / "result.json"
    input_path.parent.mkdir(parents=True)
    input_path.write_text('{"captured": true}\n', encoding="utf-8")
    command = (sys.executable, "-c", "print('validated existing capture')")
    spec = GateSpec(
        check_id="preserved-artifact",
        section="5",
        argv=command,
        timeout_seconds=30,
        required_artifact_paths=("capture",),
        preserved_input_artifact_paths=("capture",),
    )
    _install_test_gates(monkeypatch, spec)

    record = _record_command(repo, evidence_root, spec, branch)

    assert record["passed"] is True
    assert input_path.exists()
    assert record["artifact_policy"]["preserved_input_paths"] == ["capture"]


@pytest.mark.parametrize("filename", ["result.txt", "large.bin"])
def test_verifier_recursively_hashes_registered_artifact_directories(
    filename,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence_root = repo / "build" / "handoff-evidence" / sha
    source = (
        "from pathlib import Path; import sys; "
        "path = Path(sys.argv[1]) / 'nested' / 'result.txt'; "
        "path.parent.mkdir(parents=True); "
        "path.with_name('large.bin').write_bytes(b'x' * (2**20 + 9)); path.write_text('original\\n')"
    )
    spec = GateSpec(
        check_id="artifact-directory",
        section="5",
        argv=(sys.executable, "-c", source, f"{EVIDENCE_ROOT_TOKEN}/bundle"),
        timeout_seconds=30,
        required_artifact_paths=("bundle",),
    )
    _install_test_gates(monkeypatch, spec)
    read_bytes = Path.read_bytes

    def bounded_read(path):
        assert path.name != "large.bin", "Binary evidence must be streamed"
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", bounded_read)
    record = _record_command(repo, evidence_root, spec, branch)
    assert record["passed"] is True
    (evidence_root / "bundle" / "nested" / filename).write_text(
        "mutated\n",
        encoding="utf-8",
    )

    ok, reason = _verify(repo, evidence_root, branch)

    assert ok is False
    assert "registered artifact identity is stale" in reason
