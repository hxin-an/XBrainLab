from __future__ import annotations

import json
import sys
from pathlib import Path
from threading import Barrier

import pytest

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


def _install_plan(monkeypatch, *specs):
    # Keep real subprocesses, registry lookups, on-disk evidence and validation.
    profiles = {
        profile: tuple(s.check_id for s in specs if s.profile in (None, profile))
        for profile in ("handoff", "desktop-source")
    }
    monkeypatch.setattr(registry, "HANDOFF_RELEASE_PROFILES", profiles)
    monkeypatch.setattr(registry, "HANDOFF_GATE_SPECS", {s.check_id: s for s in specs})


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


@pytest.mark.parametrize(
    "required",
    [("missing",), ("first",), ("first", "final", "first"), ("final", "first")],
)
def test_registry_drift_stops_before_execution(monkeypatch, checkout, required):
    _install_plan(monkeypatch, _gate("first"), _gate("final", lane="final"))
    monkeypatch.setattr(registry, "HANDOFF_RELEASE_PROFILES", {"handoff": required})
    with pytest.raises(runner.HandoffManifestError, match="release profile drift"):
        runner.run_handoff_manifest(**checkout)
    assert not checkout["evidence_root"].exists()


@pytest.mark.parametrize(
    "lanes", [("serial", "checks"), ("final", "final"), ("checks", "serial", "final")]
)
def test_misplaced_publication_stops_before_execution(monkeypatch, checkout, lanes):
    _install_plan(
        monkeypatch,
        *(_gate(f"gate-{index}", lane=lane) for index, lane in enumerate(lanes)),
    )
    with pytest.raises(runner.HandoffManifestError, match="serial prefix"):
        runner.run_handoff_manifest(**checkout)
    assert not checkout["evidence_root"].exists()


@pytest.mark.parametrize("profile", ["handoff", "desktop-source"])
def test_profile_runs_selected_commands_and_verifies_their_evidence(
    monkeypatch, checkout, profile
):
    _install_plan(
        monkeypatch,
        _gate("first-gate"),
        _gate("second-gate"),
        _gate("stable", lane="models", profile="handoff"),
        _gate("bounded", lane="models", profile="desktop-source"),
        _gate("dashboard", lane="final", profile="handoff"),
        _gate("desktop-dashboard", lane="final", profile="desktop-source"),
    )
    evidence_root = checkout["evidence_root"]
    if profile == "handoff":
        del checkout["evidence_root"]  # Default must use the captured source commit.
    result = runner.run_handoff_manifest(**checkout, release_profile=profile)
    selected = ["first-gate", "second-gate"] + (
        ["bounded", "desktop-dashboard"]
        if profile == "desktop-source"
        else ["stable", "dashboard"]
    )
    assert result == {
        "ok": True,
        "reason": "",
        "completed_check_ids": selected,
        "required_check_ids": selected,
        "release_profile": profile,
        "dossier_verified": True,
    }
    dossier = json.loads((evidence_root / "handoff-evidence.json").read_bytes())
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
        _gate("lane-a-first", lane="checks"),
        _gate("lane-a-second", lane="checks"),
        _gate("lane-b", lane="desktop"),
        _gate("fetch-gate", lane="prepare"),
        _gate("final-gate", lane="final"),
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


@pytest.mark.parametrize("stage", ["serial", "prepare", "checks", "final"])
@pytest.mark.parametrize("failure", ["return-code", "missing-artifact"])
def test_failure_preserves_diagnostic_and_stops_publication(
    monkeypatch, checkout, stage, failure
):
    failing = _gate(
        "failing-gate",
        "print('gate diagnostic'); raise SystemExit(1)"
        if failure == "return-code"
        else "print('gate diagnostic')",
        lane=stage,
        required_artifact_paths=("required.json",)
        if failure == "missing-artifact"
        else (),
    )
    # A sibling in another lane may complete. A later gate in the failed lane
    # must not run; no deferred results become part of a verified dossier.
    parallel = stage == "checks"
    gates = [failing]
    if parallel:
        gates.extend([_gate("sibling", lane="desktop"), _gate("later", lane="checks")])
    elif stage == "prepare":
        gates.append(_gate("later", lane="checks"))
    if stage != "final":
        gates.append(_gate("final-gate", lane="final"))
    _install_plan(monkeypatch, *gates)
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
    if stage in ("prepare", "checks"):
        assert not (evidence / "handoff-evidence.json").exists()


def test_parallel_failures_are_reported_in_registry_order(monkeypatch, checkout):
    _install_plan(
        monkeypatch,
        _gate("desktop-first", "raise SystemExit(1)", lane="desktop"),
        _gate("checks-second", "raise SystemExit(2)", lane="checks"),
        _gate("dashboard", lane="final"),
    )
    result = runner.run_handoff_manifest(**checkout)
    assert not result["ok"] and not result["dossier_verified"]
    assert result["completed_check_ids"] == ["desktop-first", "checks-second"]
    assert result["reason"].startswith("desktop-first: ")
    assert not (checkout["evidence_root"] / "handoff-evidence.json").exists()
