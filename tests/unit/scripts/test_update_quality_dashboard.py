"""Exercise the summary entry point against a real checked-out Git branch."""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

import scripts.dev.update_quality_dashboard as dashboard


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
def dossier(source, monkeypatch):
    identity = dashboard.collect_source_identity(source, refresh=True)
    folder = source / "build" / identity["commit_sha"]
    folder.mkdir(parents=True)
    prior = dashboard.handoff_profile_check_ids("handoff")[:-1]
    payload = {
        "schema_version": dashboard.SCHEMA_VERSION,
        "checkout": dashboard.read_checkout_identity(
            source, expected_branch="candidate", require_upstream=True
        ),
        "profile": "handoff",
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
