"""Exercise the summary entry point against a real checked-out Git branch."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import scripts.dev.handoff_evidence_recorder as recorder
import scripts.dev.update_quality_dashboard as dashboard
from scripts.dev.run_handoff_validation_manifest import run_handoff_manifest


@pytest.fixture
def source(tmp_path, monkeypatch):
    git = shutil.which("git")
    assert git

    def run(*args):
        subprocess.run([git, *args], cwd=tmp_path, check=True, capture_output=True)  # noqa: S603

    run("init", "-q", "-b", "candidate")
    (tmp_path / ".gitignore").write_text("build/\n", encoding="utf-8")
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    run("add", ".")
    run(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-qm",
        "initial",
    )
    run("branch", "base")
    run("branch", "--set-upstream-to", "base")
    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    return tmp_path


@pytest.fixture
def dossier(source, monkeypatch, request):
    profile = getattr(request, "param", "handoff")
    identity = dashboard.collect_source_identity(source, refresh=True)
    folder = source / "build" / identity["commit_sha"]
    folder.mkdir(parents=True)
    prior = dashboard.handoff_profile_check_ids(profile)[:-1]
    payload = {
        "schema_version": dashboard.SCHEMA_VERSION,
        "checkout": dashboard.read_checkout_identity(
            source, expected_branch="candidate", require_upstream=True
        ),
        "profile": profile,
        "evidence_root_policy": {
            "kind": "repo-ignored",
            "relative_path": folder.relative_to(source).as_posix(),
        },
        "source_identity": identity,
        "execution_order": list(prior),
        "checks": {
            key: {
                "check_id": key,
                "passed": True,
                "return_code": 0,
                "timed_out": False,
                "failure_reason": "",
                "source_stable": True,
                "source_before": identity,
                "source_after": identity,
            }
            for key in prior
        },
    }
    path = folder / dashboard.DOSSIER_NAME
    calibration = folder / "resource-calibration.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    calibration.write_text('{"calibrated": true}', encoding="utf-8")

    # The resource contract has its own CUDA evidence suite. Verify this consumer
    # requires both the exact source and freshness when it reads that evidence.
    def calibration_checks(record, *, repo_root, validate_source, validate_freshness):
        assert repo_root == source and validate_source and validate_freshness
        return [] if record.get("calibrated") is True else ["invalid calibration"]

    monkeypatch.setattr(
        dashboard, "strict_calibration_failure_reasons", calibration_checks
    )
    return folder


def _run(folder, *extra):
    return dashboard.main(
        [
            "--handoff",
            "--output-dir",
            str(folder / "dashboard"),
            "--resource-calibration-path",
            str(folder / "resource-calibration.json"),
            "--handoff-evidence-path",
            str(folder / dashboard.DOSSIER_NAME),
            *extra,
        ]
    )


def test_summary_uses_recorded_gates_and_does_not_certify_its_own_run(dossier):
    assert _run(dossier) == 0
    out = dossier / "dashboard"
    summary = json.loads((out / "latest.json").read_text(encoding="utf-8"))
    assert summary["certifies_full_manifest"] is False
    expected = list(dashboard.handoff_profile_check_ids("handoff")[:-1])
    assert summary["summarized_check_ids"] == expected
    assert summary["source_identity"]["commit_sha"] == dossier.name
    assert (out / "latest.md").read_text(encoding="utf-8").count("\n- ") == len(
        expected
    )
    assert json.loads((out / "history.jsonl").read_text(encoding="utf-8")) == summary


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_identity", {"source_digest": "f" * 64}),
        ("checkout", {"branch": "other"}),
        ("evidence_root_policy", {"relative_path": "other"}),
        ("checks", {}),
        ("execution_order", ["resource-calibration"]),
        ("profile", "desktop-source"),
    ],
)
def test_summary_rejects_a_dossier_from_another_run(dossier, field, value):
    path = dossier / dashboard.DOSSIER_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload[field] = value
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert _run(dossier) == 1
    assert not (dossier / "dashboard").exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"passed": "false"},
        {"return_code": 17},
        {"return_code": False},
        {"timed_out": True},
        {"failure_reason": "timeout"},
        {"source_after": {}},
    ],
)
def test_success_flag_cannot_override_a_failed_gate(dossier, changes):
    path = dossier / dashboard.DOSSIER_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    first = payload["execution_order"][0]
    payload["checks"][first].update(changes)
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert _run(dossier) == 1
    assert not (dossier / "dashboard").exists()


def test_summary_requires_registered_paths_and_branch(dossier, source):
    for option, value in [
        ("--expected-branch", "other"),
        ("--output-dir", str(source / dossier.name / "dashboard")),
        ("--resource-calibration-path", str(source / "settings.json")),
    ]:
        assert _run(dossier, option, value) == 1
    assert not (dossier / "dashboard").exists()


def test_summary_requires_valid_calibration(dossier):
    (dossier / "resource-calibration.json").write_text("{}", encoding="utf-8")
    assert _run(dossier) == 1
    assert not (dossier / "dashboard").exists()


def test_summary_rechecks_source_after_reading_calibration(
    dossier, source, monkeypatch
):
    def change_source(*_, **__):
        (source / "run.py").write_text("pass", encoding="utf-8")
        return []

    monkeypatch.setattr(dashboard, "strict_calibration_failure_reasons", change_source)
    assert _run(dossier) == 1
    assert not (dossier / "dashboard").exists()


def test_summary_refuses_staged_local_settings(dossier, source):
    (source / "settings.json").write_text('{"changed":true}', encoding="utf-8")
    git = shutil.which("git")
    assert git
    subprocess.run([git, "add", "settings.json"], cwd=source, check=True)  # noqa: S603
    assert _run(dossier) == 1
    assert not (dossier / "dashboard").exists()


@pytest.mark.parametrize("failure", ["calibration", "dossier", "dirty source"])
def test_failed_rerun_withdraws_both_latest_views_and_keeps_history(
    dossier, source, failure
):
    assert _run(dossier) == 0
    output = dossier / "dashboard"
    history = (output / "history.jsonl").read_bytes()
    if failure == "dossier":
        (dossier / dashboard.DOSSIER_NAME).write_text("[]", encoding="utf-8")
    elif failure == "calibration":
        (dossier / "resource-calibration.json").write_text("{}", encoding="utf-8")
    else:
        (source / "run.py").write_text("x = 1", encoding="utf-8")
    assert _run(dossier) == 1
    assert {item.name for item in output.iterdir()} == {"history.jsonl"}
    assert (output / "history.jsonl").read_bytes() == history


def test_sealed_manifest_cannot_be_modified_by_standalone_rerun(dossier):
    assert _run(dossier) == 0
    output = dossier / "dashboard"
    original = {item: item.read_bytes() for item in output.iterdir()}
    path = dossier / dashboard.DOSSIER_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    final = dashboard.handoff_profile_check_ids("handoff")[-1]
    payload["checks"][final] = {"check_id": final, "passed": True}
    payload["execution_order"].append(final)
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert _run(dossier) == 1
    assert {item: item.read_bytes() for item in output.iterdir()} == original


@pytest.mark.parametrize("name", ["latest.json", "latest.md", "history.jsonl"])
def test_publishing_never_writes_through_an_existing_output_link(dossier, source, name):
    output = dossier / "dashboard"
    output.mkdir()
    independent = source / "settings.json"
    original = independent.read_bytes()
    os.link(independent, output / name)
    assert _run(dossier) == (1 if name == "history.jsonl" else 0)
    assert independent.read_bytes() == original


@pytest.mark.parametrize("dossier", ["handoff", "desktop-source"], indirect=True)
def test_manifest_rerun_withdraws_previous_pass_before_first_command(
    dossier, source, monkeypatch
):
    path = dossier / dashboard.DOSSIER_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    profile = payload["profile"]
    assert _run(dossier, "--handoff-profile", profile) == 0
    output = dossier / "dashboard"
    history = (output / "history.jsonl").read_bytes()
    final = dashboard.handoff_profile_check_ids(profile)[-1]
    payload["checks"][final] = {"check_id": final, "passed": True}
    payload["execution_order"].append(final)
    path.write_text(json.dumps(payload), encoding="utf-8")
    (source / "settings.json").write_text('{"local": true}   \n', encoding="utf-8")
    run_command = recorder._run_bounded_command
    observed = []

    def observe(*args, **kwargs):
        assert {item.name for item in output.iterdir()} == {"history.jsonl"}
        assert final not in json.loads(path.read_text(encoding="utf-8"))["checks"]
        observed.append(args[0])
        return run_command(*args, **kwargs)

    monkeypatch.setattr(recorder, "_run_bounded_command", observe)
    # The six Git gates receive registered cache paths and never open them.
    drive = Path("D:/" if os.name == "nt" else "/mnt/d") / "XBrainLabCache"
    result = run_handoff_manifest(
        repo_root=source,
        evidence_root=dossier,
        model_cache_dir=drive / "models",
        rag_cache_dir=drive / "rag",
        expected_branch="candidate",
        release_profile=profile,
    )
    assert not result["ok"] and result["completed_check_ids"][-1] == "git-diff-check"
    assert len(observed) == len(result["completed_check_ids"])
    assert (
        json.loads(path.read_text(encoding="utf-8"))["checks"]["git-diff-check"][
            "return_code"
        ]
        == 2
    )
    assert {item.name for item in output.iterdir()} == {"history.jsonl"}
    assert (output / "history.jsonl").read_bytes() == history


@pytest.mark.parametrize("outcome", ["pass", "error", "interrupted"])
def test_final_recorder_preserves_history_and_only_publishes_a_passing_run(
    dossier, source, monkeypatch, outcome
):
    assert _run(dossier) == 0
    output = dossier / "dashboard"
    previous = (output / "history.jsonl").read_bytes()

    def run_final(*args, **kwargs):
        assert {item.name for item in output.iterdir()} == {"history.jsonl"}
        assert (output / "history.jsonl").read_bytes() == previous
        assert _run(dossier) == 0
        if outcome == "interrupted":
            raise OSError("interrupted before recording")
        return (0 if outcome == "pass" else 1), "", "", False

    monkeypatch.setattr(recorder, "_run_bounded_command", run_final)
    spec = dashboard.HANDOFF_GATE_SPECS[
        dashboard.handoff_profile_check_ids("handoff")[-1]
    ]
    args = {
        "repo_root": source,
        "evidence_root": dossier,
        "section": spec.section,
        "check_id": spec.check_id,
        "command": spec.resolve_argv(dossier),
        "timeout_seconds": spec.timeout_seconds,
        "expected_branch": "candidate",
        "release_profile": "handoff",
    }
    if outcome == "interrupted":
        with pytest.raises(OSError, match="interrupted"):
            recorder.record_handoff_command(**args)
    else:
        assert recorder.record_handoff_command(**args)["passed"] == (outcome == "pass")
    assert (output / "latest.json").exists() == (outcome == "pass")
    assert (output / "latest.md").exists() == (outcome == "pass")
    assert (output / "history.jsonl").read_bytes().startswith(previous)
