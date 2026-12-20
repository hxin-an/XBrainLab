from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

import scripts.dev.handoff_evidence_recorder as recorder_module
from scripts.dev import handoff_gate_spec as registry
from scripts.dev.handoff_evidence_recorder import (
    HandoffEvidenceError,
    HandoffInputs,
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


@dataclass
class _Handoff:
    repo: Path
    sha: str
    branch: str
    base: Path | None = None

    @property
    def evidence(self) -> Path:
        return (self.base or self.repo / "build" / "handoff-evidence") / self.sha

    @property
    def dossier(self) -> Path:
        return self.evidence / "handoff-evidence.json"

    def context(self, profile="handoff", **options):
        return HandoffInputs(
            repo_root=self.repo,
            evidence_root=self.evidence,
            expected_branch=self.branch,
            require_upstream=False,
            release_profile=profile,
            **options,
        )

    def record(
        self,
        spec: GateSpec,
        *,
        manifest_source_identity=None,
        defer_dossier_update=False,
        **options,
    ):
        if manifest_source_identity is None:
            manifest_source_identity = collect_source_identity(self.repo, refresh=True)
        return record_handoff_command(
            inputs=self.context(**options),
            check_id=spec.check_id,
            manifest_source_identity=manifest_source_identity,
            defer_dossier_update=defer_dossier_update,
        )

    def verify(self, **options):
        return validate_handoff_dossier(inputs=self.context(**options))


@pytest.fixture
def handoff(tmp_path: Path) -> _Handoff:
    return _Handoff(*make_handoff_checkout(tmp_path))


def _python_gate(check_id, section, source, **options):
    return GateSpec(
        check_id=check_id,
        section=section,
        argv=(sys.executable, "-c", source),
        timeout_seconds=30,
        **options,
    )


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
    handoff, monkeypatch
) -> None:
    spec = registry.HANDOFF_GATE_SPECS["git-diff-check"]
    _install_test_gates(monkeypatch, spec)
    record = handoff.record(spec)
    assert record["passed"] and record["source_before"]["commit_sha"] == handoff.sha
    assert record["command"] == ["git", "diff", "--check"]
    assert handoff.verify() == (True, "")
    (handoff.evidence / record["stdout_log"]["relative_path"]).write_text("tampered")
    ok, reason = handoff.verify()
    assert not ok and "file identity is stale" in reason


def test_parallel_gate_can_share_new_logs_directory(handoff, monkeypatch):
    logs = handoff.evidence / "logs"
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
    record = handoff.record(spec)
    assert record["passed"]
    assert (handoff.evidence / record["stdout_log"]["relative_path"]).is_file()


def test_recorder_rejects_redirected_logs_before_writing(handoff, tmp_path):
    handoff.evidence.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (handoff.evidence / "logs").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symlinks requires platform privileges")
    spec = registry.HANDOFF_GATE_SPECS["git-diff-check"]
    with pytest.raises(HandoffEvidenceError, match="symlink"):
        handoff.record(spec)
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
    handoff, profile, check_id
):
    context = handoff.context(profile)
    source = collect_source_identity(handoff.repo, refresh=True)
    with pytest.raises(HandoffEvidenceError, match="release profile"):
        record_handoff_command(
            inputs=context, manifest_source_identity=source, check_id=check_id
        )
    with pytest.raises(HandoffEvidenceError, match="release profile"):
        persist_handoff_records(
            inputs=context,
            manifest_source_identity=source,
            records=[{"check_id": check_id}],
        )
    assert not handoff.evidence.exists()


@pytest.mark.parametrize("profile", ["handoff", "desktop-source"])
def test_dossier_rejects_an_injected_registered_gate_from_the_other_profile(
    handoff, monkeypatch, profile
):
    strict, bounded = _print_gate("strict"), _print_gate("bounded")
    _install_test_gates(monkeypatch, strict, bounded)
    monkeypatch.setattr(
        registry,
        "HANDOFF_RELEASE_PROFILES",
        {"handoff": (strict.check_id,), "desktop-source": (bounded.check_id,)},
    )
    selected, extra = (strict, bounded) if profile == "handoff" else (bounded, strict)
    context = handoff.context(profile)
    record_handoff_command(
        inputs=context,
        check_id=selected.check_id,
        manifest_source_identity=collect_source_identity(handoff.repo, refresh=True),
    )
    assert validate_handoff_dossier(inputs=context)[0]
    path = handoff.evidence / recorder_module.DOSSIER_NAME
    payload = json.loads(path.read_bytes())
    payload["checks"][extra.check_id] = {"check_id": extra.check_id}
    path.write_text(json.dumps(payload), encoding="utf-8")
    ok, reason = validate_handoff_dossier(inputs=context)
    assert not ok and f"extras=['{extra.check_id}']" in reason


def test_manifest_source_identity_uses_lightweight_per_gate_guard(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_identity = collect_source_identity(handoff.repo, refresh=True)

    def reject_full_rehash(*_args, **_kwargs):
        raise AssertionError("per-gate recording must not rehash the full source tree")

    monkeypatch.setattr(
        recorder_module,
        "collect_source_identity",
        reject_full_rehash,
    )
    record = record_handoff_command(
        inputs=handoff.context(),
        check_id="git-diff-check",
        manifest_source_identity=source_identity,
    )

    assert record["passed"] is True
    assert record["source_before"] == source_identity
    assert record["source_after"] == source_identity


def _print_gate(name, section="1"):
    return _python_gate(f"{name}-gate", section, f"print('{name}')")


@pytest.fixture
def ordered_gates(monkeypatch: pytest.MonkeyPatch) -> tuple[GateSpec, GateSpec]:
    first, second = _print_gate("first"), _print_gate("second", "2")
    _install_test_gates(monkeypatch, first, second)
    return first, second


@pytest.mark.parametrize("reverse", [False, True], ids=["registry-order", "reversed"])
def test_deferred_records_are_persisted_once_in_registry_order(
    handoff,
    ordered_gates: tuple[GateSpec, GateSpec],
    monkeypatch,
    reverse: bool,
) -> None:
    source_identity = collect_source_identity(handoff.repo, refresh=True)
    records = [
        handoff.record(
            spec,
            manifest_source_identity=source_identity,
            defer_dossier_update=True,
        )
        for spec in (reversed(ordered_gates) if reverse else ordered_gates)
    ]

    assert not handoff.dossier.exists()
    context = handoff.context()
    if reverse:
        with pytest.raises(HandoffEvidenceError, match="registry order"):
            persist_handoff_records(
                inputs=context,
                records=records,
                manifest_source_identity=source_identity,
            )
        assert not handoff.dossier.exists()
        return

    publications = []
    publish = recorder_module.write_json_atomic

    def observe_publication(path, payload, *, sync):
        assert sync is True
        publications.append(tuple(payload["execution_order"]))
        publish(path, payload, sync=sync)

    monkeypatch.setattr(recorder_module, "write_json_atomic", observe_publication)
    persist_handoff_records(
        inputs=context, records=records, manifest_source_identity=source_identity
    )

    dossier = json.loads(handoff.dossier.read_text(encoding="utf-8"))
    assert publications == [("first-gate", "second-gate")]
    assert dossier["execution_order"] == ["first-gate", "second-gate"]
    assert handoff.verify() == (
        True,
        "",
    )


def test_rerunning_an_earlier_gate_invalidates_later_dossier_records(
    handoff,
    ordered_gates: tuple[GateSpec, GateSpec],
) -> None:
    first, second = ordered_gates
    for spec in (first, second, first):
        handoff.record(spec)

    dossier = json.loads(handoff.dossier.read_text(encoding="utf-8"))
    assert dossier["execution_order"] == ["first-gate"]
    assert set(dossier["checks"]) == {"first-gate"}
    assert handoff.verify() == (
        False,
        "Handoff dossier checks do not exactly match the selected profile "
        "(missing=['second-gate'], extras=[]).",
    )


def test_dossier_validation_rejects_edited_execution_order(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _print_gate("ordered")
    _install_test_gates(monkeypatch, spec)
    handoff.record(spec)
    dossier_path = handoff.dossier
    dossier = json.loads(dossier_path.read_text(encoding="utf-8"))
    dossier["execution_order"] = []
    dossier_path.write_text(json.dumps(dossier), encoding="utf-8")

    ok, reason = handoff.verify()

    assert ok is False
    assert "execution order" in reason.lower()


def test_repo_evidence_root_must_be_gitignored(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handoff.base = handoff.repo / "review-output"
    spec = _python_gate(
        "unignored-evidence",
        "1",
        "print('must not run')",
    )
    _install_test_gates(monkeypatch, spec)

    with pytest.raises(HandoffEvidenceError, match="git-ignored"):
        handoff.record(spec)


def test_external_evidence_root_requires_explicit_opt_in(
    handoff,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handoff.base = tmp_path / "external-evidence"
    spec = _python_gate(
        "external-evidence",
        "1",
        "print('external evidence')",
    )
    _install_test_gates(monkeypatch, spec)

    with pytest.raises(HandoffEvidenceError, match="explicit opt-in"):
        handoff.record(spec)

    record = handoff.record(spec, allow_external_evidence_root=True)

    assert record["passed"] is True
    dossier = json.loads(handoff.dossier.read_text(encoding="utf-8"))
    assert dossier["evidence_root_policy"]["kind"] == "external"
    assert handoff.verify(allow_external_evidence_root=True) == (
        True,
        "",
    )


def test_local_runtime_cache_environment_is_explicit_d_mounted_and_redacted(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_cache = _d_cache_path("models")
    rag_cache = _d_cache_path("rag")
    details_artifact = handoff.evidence / "runtime-details.json"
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
    spec = _python_gate(
        "local-runtime-cache",
        "4",
        source,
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
        handoff.record(spec)
    with pytest.raises(HandoffEvidenceError, match="D-mounted"):
        handoff.record(
            spec,
            model_cache_dir=Path("C:/XBrainLabCache/models")
            if os.name == "nt"
            else Path("/home/test/models"),
            rag_cache_dir=rag_cache,
        )

    record = handoff.record(
        spec,
        model_cache_dir=model_cache,
        rag_cache_dir=rag_cache,
    )

    assert record["passed"] is True
    assert str(model_cache) not in json.dumps(record)
    assert str(rag_cache) not in json.dumps(record)
    evidence_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in handoff.evidence.rglob("*")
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
    assert handoff.verify(
        model_cache_dir=model_cache,
        rag_cache_dir=rag_cache,
    ) == (True, "")

    _rewrite_check(
        handoff.evidence,
        spec.check_id,
        environment={
            "XBRAINLAB_MODEL_CACHE_DIR": str(model_cache),
            "XBRAINLAB_RAG_CACHE_DIR": str(rag_cache),
        },
    )
    ok, reason = handoff.verify(
        model_cache_dir=model_cache,
        rag_cache_dir=rag_cache,
    )
    assert ok is False
    assert "environment policy was edited" in reason


@pytest.mark.parametrize("invalid_utf8", [False, True])
def test_validator_inspects_the_same_registered_json_bytes_it_hashes(
    invalid_utf8,
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_cache = _d_cache_path("models")
    artifact = handoff.evidence / "runtime.json"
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

    handoff.record(spec, model_cache_dir=model_cache)

    artifact.write_bytes(
        b"\xff"
        if invalid_utf8
        else json.dumps({"cache_dir": str(model_cache)}).encode()
    )
    dossier_path = handoff.dossier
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
    ok, reason = handoff.verify(model_cache_dir=model_cache)

    assert ok is False
    assert ("unreadable" if invalid_utf8 else "sensitive cache path") in reason


def test_recorded_command_fails_when_source_changes_during_gate(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    record = handoff.record(spec)

    assert record["return_code"] == 0
    assert record["passed"] is False
    assert record["source_stable"] is False
    assert "source changed" in record["failure_reason"].lower()


def test_recorder_refuses_dirty_product_source_but_allows_local_settings(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (handoff.repo / "settings.json").write_text('{"local": true}\n', encoding="utf-8")
    spec = _python_gate(
        "settings-exception",
        "1",
        "print('ok')",
    )
    _install_test_gates(monkeypatch, spec)

    record = handoff.record(spec)
    assert record["passed"] is True
    assert record["protected_dirty_paths"] == ["settings.json"]

    (handoff.repo / "module.py").write_text("VALUE = 3\n", encoding="utf-8")
    with pytest.raises(HandoffEvidenceError, match="dirty product source"):
        handoff.record(spec)


def test_recorder_rejects_staged_local_settings(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (handoff.repo / "settings.json").write_text('{"local": true}\n', encoding="utf-8")
    git_output(handoff.repo, "add", "-f", "settings.json")
    spec = _python_gate(
        "staged-settings",
        "1",
        "print('must not run')",
    )
    _install_test_gates(monkeypatch, spec)

    with pytest.raises(HandoffEvidenceError, match="dirty product source"):
        handoff.record(spec)


def test_recorder_preserves_porcelain_status_columns_for_tracked_settings(
    handoff,
) -> None:
    (handoff.repo / "settings.json").write_text('{"local": true}\n', encoding="utf-8")

    dirty, protected = recorder_module._dirty_paths(handoff.repo)

    assert dirty == []
    assert protected == ["settings.json"]


def test_recorder_removes_python_and_pytest_injection_environment(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    spec = _python_gate(
        "sanitized-environment",
        "1",
        source,
    )
    _install_test_gates(monkeypatch, spec)

    record = handoff.record(spec)

    assert record["return_code"] == 0
    assert record["passed"] is True
    assert record["sanitized_environment_names"] == list(names)


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group contract")
def test_recorder_timeout_terminates_its_owned_child_process_group(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child_pid_path = handoff.evidence / "child.pid"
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

    record = handoff.record(spec)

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


def _record_pytest_case(
    handoff,
    monkeypatch,
    check_id,
    source,
    *,
    filename="test_required_gate.py",
    artifacts=(),
    environment=None,
):
    repo = handoff.repo
    (repo / filename).write_text(source, encoding="utf-8")
    # A checkout under CI's .test-tmp must not inherit the outer pytest root.
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    git_output(repo, "add", filename, "pytest.ini")
    git_output(repo, "commit", "-qm", "add required gate")
    handoff.sha = git_output(repo, "rev-parse", "HEAD")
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
    return handoff.record(spec)


def test_non_test_gate_output_cannot_supply_pytest_counts(handoff, monkeypatch):
    spec = GateSpec(
        check_id="report",
        section="1",
        argv=(sys.executable, "-c", "print('12 passed in 0.01s')"),
        timeout_seconds=30,
    )
    _install_test_gates(monkeypatch, spec)
    record = handoff.record(spec)
    assert record["passed"] and "12 passed" in record["stdout_tail"]
    assert record["pytest_completion_attestation"] is None
    assert record["pytest_outcomes"]["passed"] == 0
    assert handoff.verify() == (True, "")


def test_pytest_outcome_policy_requires_attestation():
    with pytest.raises(ValueError, match="attestation"):
        OutcomePolicy(forbidden_pytest_outcomes=("skipped",))


def test_pytest_skip_summary_cannot_be_recorded_as_pass(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record_pytest_case(
        handoff,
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
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record_pytest_case(
        handoff,
        monkeypatch,
        "pytest-required-selector",
        "def test_present(request):\n"
        "    request.node._nodeid = 'other.py::test_present'\n",
    )
    assert record["return_code"] == 0
    assert record["passed"] is False
    assert "no terminal evidence" in record["failure_reason"].lower()


def test_early_pytest_exit_with_fake_summary_cannot_be_recorded_as_pass(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record_pytest_case(
        handoff,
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


def test_verifier_fails_closed_on_non_object_dossier(handoff):
    handoff.evidence.mkdir(parents=True)
    (handoff.evidence / recorder_module.DOSSIER_NAME).write_text("[]", encoding="utf-8")
    ok, reason = handoff.verify()
    assert not ok and "schema" in reason


@pytest.fixture
def artifact_gate(handoff, monkeypatch):
    record = _record_pytest_case(
        handoff,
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
    assert record["passed"] is True, record["failure_reason"]
    return record["check_id"]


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
    handoff,
    artifact_gate,
    changes: dict[str, object],
    reason_fragment: str,
) -> None:
    _rewrite_check(handoff.evidence, artifact_gate, **changes)

    ok, reason = handoff.verify()

    assert ok is False
    assert reason_fragment in reason


def test_failed_exit_cannot_be_edited_into_a_pass(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _python_gate(
        "failed-command",
        "2",
        "raise SystemExit(7)",
    )
    _install_test_gates(monkeypatch, spec)
    record = handoff.record(spec)
    assert record["passed"] is False
    _rewrite_check(handoff.evidence, spec.check_id, passed=True, failure_reason="")

    ok, reason = handoff.verify()

    assert ok is False
    assert "passed summary was edited" in reason


def test_verifier_rejects_mutated_registered_artifact(
    handoff,
    artifact_gate,
) -> None:
    (handoff.evidence / "result.json").write_text(
        '{"ok": false}\n',
        encoding="utf-8",
    )

    ok, reason = handoff.verify()

    assert ok is False
    assert "registered artifact identity is stale" in reason


@pytest.mark.parametrize("stale", [False, True], ids=["missing", "stale"])
def test_new_gate_requires_fresh_registered_artifact(handoff, monkeypatch, stale):
    output = handoff.evidence / "fresh-output" / "result.json"
    if stale:
        output.parent.mkdir(parents=True)
        output.write_text('{"stale": true}\n', encoding="utf-8")
    spec = _python_gate(
        "fresh-artifact",
        "5",
        "print('returned zero without output')",
        required_artifact_paths=("fresh-output",),
    )
    _install_test_gates(monkeypatch, spec)

    record = handoff.record(spec)

    assert record["return_code"] == 0
    assert record["passed"] is False
    assert not output.exists()
    assert "required registered artifact" in record["failure_reason"].lower()


def test_registered_input_artifact_can_be_preserved_for_validation_gate(
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    input_path = handoff.evidence / "capture" / "result.json"
    input_path.parent.mkdir(parents=True)
    input_path.write_text('{"captured": true}\n', encoding="utf-8")
    spec = _python_gate(
        "preserved-artifact",
        "5",
        "print('validated existing capture')",
        required_artifact_paths=("capture",),
        preserved_input_artifact_paths=("capture",),
    )
    _install_test_gates(monkeypatch, spec)

    record = handoff.record(spec)

    assert record["passed"] is True
    assert input_path.exists()
    assert record["artifact_policy"]["preserved_input_paths"] == ["capture"]


@pytest.mark.parametrize("filename", ["result.txt", "large.bin"])
def test_verifier_recursively_hashes_registered_artifact_directories(
    filename,
    handoff,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    record = handoff.record(spec)
    assert record["passed"] is True
    (handoff.evidence / "bundle" / "nested" / filename).write_text(
        "mutated\n",
        encoding="utf-8",
    )

    ok, reason = handoff.verify()

    assert ok is False
    assert "registered artifact identity is stale" in reason
