from __future__ import annotations

import json
import sys
from pathlib import Path
from threading import Barrier

import pytest

from scripts.dev import handoff_evidence_recorder as recorder
from scripts.dev import handoff_gate_spec as registry
from scripts.dev import run_handoff_validation_manifest as runner
from scripts.dev.handoff_gate_spec import GateSpec
from tests.unit.scripts.handoff_checkout import make_handoff_checkout

pytestmark = pytest.mark.usefixtures("isolated_handoff_git_environment")


def _gate(name: str, code: str = "print('gate diagnostic')", **kwargs) -> GateSpec:
    return GateSpec(
        check_id=name,
        section="1",
        argv=(sys.executable, "-c", code),
        timeout_seconds=30,
        **kwargs,
    )


def _install_plan(
    monkeypatch,
    specs,
    *,
    serial=(),
    prerequisite=(),
    lanes=(),
    final=(),
    desktop_ids=(),
):
    # Only replace the expensive commands and their schedule. Source identity,
    # subprocesses, artifact verification and the dossier are the real owners.
    profiles = {"handoff": tuple(spec.check_id for spec in specs)}
    if desktop_ids:
        profiles["desktop-source"] = desktop_ids
    registered = {s.check_id: s for s in specs}
    registered.update(
        {name: _gate(name) for name in desktop_ids if name not in registered}
    )
    for module in (runner, recorder, registry):
        monkeypatch.setattr(module, "HANDOFF_RELEASE_PROFILES", profiles)
        monkeypatch.setattr(module, "HANDOFF_GATE_SPECS", registered)
    monkeypatch.setattr(runner, "_SERIAL_GATE_IDS", serial)
    monkeypatch.setattr(runner, "_DEFERRED_PREREQUISITE_IDS", prerequisite)
    monkeypatch.setattr(runner, "_POST_REGRESSION_LANES", lanes)
    monkeypatch.setattr(runner, "_FINAL_GATE_IDS", final)


@pytest.fixture
def checkout(tmp_path):
    repo, sha, branch = make_handoff_checkout(tmp_path)
    evidence = repo / "build" / "handoff-evidence" / sha
    cache = Path(
        "D:/XBrainLabCache" if sys.platform == "win32" else "/mnt/d/XBrainLabCache"
    )
    return {
        "repo_root": repo,
        "expected_branch": branch,
        "require_upstream": False,
        "evidence_root": evidence,
        "model_cache_dir": cache / "models",
        "rag_cache_dir": cache / "rag",
    }


def test_runner_rejects_registry_required_id_drift(monkeypatch, checkout):
    _install_plan(monkeypatch, [_gate("present")], serial=("present",))
    monkeypatch.setattr(registry, "HANDOFF_RELEASE_PROFILES", {"handoff": ("missing",)})
    with pytest.raises(runner.HandoffManifestError, match="release profile drift"):
        runner.run_handoff_manifest(**checkout)
    assert not checkout["evidence_root"].exists()


@pytest.mark.parametrize("serial", [("first",), ("first", "second", "first")])
def test_missing_or_repeated_scheduled_gate_stops_before_execution(
    monkeypatch, checkout, serial
):
    _install_plan(monkeypatch, [_gate("first"), _gate("second")], serial=serial)
    with pytest.raises(runner.HandoffManifestError, match="execution plan drifted"):
        runner.run_handoff_manifest(**checkout)
    assert not checkout["evidence_root"].exists()


@pytest.mark.parametrize("profile", ["handoff", "desktop-source"])
def test_profile_runs_selected_commands_and_verifies_their_evidence(
    monkeypatch, checkout, profile
):
    main_ids = (
        "first-gate",
        "second-gate",
        "stable-assistant-model-eval",
        "handoff-dashboard",
    )
    desktop_ids = (
        "first-gate",
        "second-gate",
        "bounded-assistant-model-eval",
        "desktop-source-handoff-dashboard",
    )
    _install_plan(
        monkeypatch,
        [_gate(name) for name in main_ids],
        serial=("second-gate", "first-gate"),
        lanes=(main_ids[2:3],),
        final=main_ids[3:],
        desktop_ids=desktop_ids,
    )
    result = runner.run_handoff_manifest(**checkout, release_profile=profile)
    selected = list(desktop_ids if profile == "desktop-source" else main_ids)
    assert result == {
        "ok": True,
        "reason": "",
        "completed_check_ids": selected,
        "required_check_ids": selected,
        "release_profile": profile,
        "dossier_verified": True,
    }
    dossier = json.loads(
        (checkout["evidence_root"] / "handoff-evidence.json").read_bytes()
    )
    assert dossier["profile"] == profile
    assert dossier["execution_order"] == selected
    assert set(dossier["checks"]) == set(selected)
    for gate in selected:
        record = dossier["checks"][gate]
        assert (
            record["source_before"]
            == record["source_after"]
            == dossier["source_identity"]
        )
        assert record["command"] == list(registry.HANDOFF_GATE_SPECS[gate].argv)
        assert (
            record["timeout_seconds"]
            == registry.HANDOFF_GATE_SPECS[gate].timeout_seconds
        )


def test_parallel_lanes_wait_for_prerequisite_and_publish_before_final_gate(
    monkeypatch, checkout
):
    ids = ("lane-a-first", "lane-a-second", "lane-b", "fetch-gate", "final-gate")
    _install_plan(
        monkeypatch,
        [_gate(i) for i in ids],
        prerequisite=("fetch-gate",),
        lanes=(("lane-a-first", "lane-a-second"), ("lane-b",)),
        final=("final-gate",),
    )
    rendezvous = Barrier(2)
    record_gate = runner.record_handoff_command
    evidence = checkout["evidence_root"]
    logs = evidence / "logs"

    def observe(**kwargs):
        name = kwargs["check_id"]
        if name in ("lane-a-first", "lane-b"):
            assert (
                logs / "section-1-fetch-gate.stdout.log"
            ).read_text().strip() == "gate diagnostic"
            rendezvous.wait(timeout=10)
        if name == "lane-a-second":
            assert (logs / "section-1-lane-a-first.stdout.log").is_file()
        if name == "final-gate":
            dossier = json.loads((evidence / "handoff-evidence.json").read_bytes())
            assert dossier["execution_order"] == list(ids[:-1])
        return record_gate(**kwargs)

    monkeypatch.setattr(runner, "record_handoff_command", observe)
    result = runner.run_handoff_manifest(**checkout)
    assert result["dossier_verified"], result["reason"]


@pytest.mark.parametrize("stage", ["serial", "prerequisite", "parallel", "final"])
@pytest.mark.parametrize("failure", ["return-code", "missing-artifact"])
def test_failure_preserves_diagnostic_and_stops_publication(
    monkeypatch, checkout, stage, failure
):
    failing = _gate(
        "failing-gate",
        "print('gate diagnostic'); raise SystemExit(1)"
        if failure == "return-code"
        else "print('gate diagnostic')",
        required_artifact_paths=("required.json",)
        if failure == "missing-artifact"
        else (),
    )
    # A sibling in another lane may complete. A later gate in the failed lane
    # must not run; no deferred results become part of a verified dossier.
    parallel = stage == "parallel"
    extra = [_gate("sibling"), _gate("later")] if parallel else []
    gates = [failing, *extra]
    if stage != "final":
        gates.append(_gate("final-gate"))
    _install_plan(
        monkeypatch,
        gates,
        serial=("failing-gate",) if stage == "serial" else (),
        prerequisite=("failing-gate",) if stage == "prerequisite" else (),
        lanes=(("failing-gate", "later"), ("sibling",)) if parallel else (),
        final=("failing-gate",) if stage == "final" else ("final-gate",),
    )
    result = runner.run_handoff_manifest(**checkout)
    assert not result["ok"] and not result["dossier_verified"]
    assert result["completed_check_ids"] == (
        ["failing-gate", "sibling"] if parallel else ["failing-gate"]
    )
    assert result["reason"].startswith("failing-gate: ")
    assert ("required.json" if failure == "missing-artifact" else "1") in result[
        "reason"
    ]
    evidence = checkout["evidence_root"]
    logs = evidence / "logs"
    assert (
        logs / "section-1-failing-gate.stdout.log"
    ).read_text().strip() == "gate diagnostic"
    assert (logs / "section-1-failing-gate.stderr.log").is_file()
    assert not (logs / "section-1-later.stdout.log").exists()
    assert not (logs / "section-1-final-gate.stdout.log").exists()
    if stage in ("prerequisite", "parallel"):
        assert not (evidence / "handoff-evidence.json").exists()
