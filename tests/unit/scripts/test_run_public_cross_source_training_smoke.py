from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import torch

import scripts.validation.run_public_cross_source_training_smoke as smoke_script
from scripts.validation.capture_artifacts import publication_io_path
from scripts.validation.run_public_cross_source_training_smoke import (
    PUBLIC_EPOCH_ONLY_FIXTURES,
    PUBLIC_TRAINING_FIXTURES,
    REQUIRED_PUBLIC_SMOKE_CASE_IDS,
    build_snapshot,
    render_markdown,
)
from scripts.validation.training_evidence_fixture import (
    verify_real_training_artifacts,
    write_training_ready_raw_fif,
)
from tests.integration.backend.training_inputs import (
    make_synthetic_dataset,
)
from XBrainLab.backend.application import ApplicationService
from XBrainLab.backend.model_base.EEGNet import EEGNet
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption
from XBrainLab.backend.training.record import EvalRecord, RecordKey, TrainRecord


@pytest.fixture
def real_smoke_case(monkeypatch, request):
    directory = tempfile.TemporaryDirectory(prefix="xbl-public-")
    request.addfinalizer(directory.cleanup)
    tmp_path = Path(directory.name)
    source = write_training_ready_raw_fif(
        tmp_path / "tests/fixtures/data/public/training_raw.fif"
    )
    boundary = request.param == "boundary"
    fixture: smoke_script.PublicTrainingFixture = {
        **(PUBLIC_EPOCH_ONLY_FIXTURES[0] if boundary else PUBLIC_TRAINING_FIXTURES[0]),
        "filename": source.name,
        "label_event_ids": [] if boundary else ["left", "right"],
        "epoch_event_ids": ["left", "right"],
        "not_label_event_ids": ["left", "right"] if boundary else [],
        "class_map": {} if boundary else {"left": "left", "right": "right"},
        "run_event_mappings": {},
        "tmax": 1.5,
    }
    service = ApplicationService()
    request.addfinalizer(service.close)
    monkeypatch.setattr(smoke_script, "get_application_service", lambda _study: service)

    def run():
        return smoke_script.run_fixture_smoke(fixture, tmp_path)

    return service, run, source, tmp_path / "build/validation/public-cross-source"


@pytest.mark.parametrize("real_smoke_case", ["training", "boundary"], indirect=True)
def test_public_runner_real_case_finishes_and_releases_resources(real_smoke_case):
    service, run, _, output_parent = real_smoke_case

    result = run()

    assert result.status == "passed", result.message
    assert service.is_closed
    assert result.artifacts_reloaded is (result.protocol == "training")
    assert result.dataset_count == (1 if result.protocol == "training" else 0)
    assert not output_parent.exists() or not list(output_parent.iterdir())


@pytest.mark.parametrize("real_smoke_case", ["training"], indirect=True)
def test_public_runner_reports_owned_output_cleanup_failure(
    real_smoke_case, monkeypatch
):
    service, run, _, output_parent = real_smoke_case
    remove = smoke_script.shutil.rmtree

    def deny_output_cleanup(path, *args, **kwargs):
        if Path(path).parent.name == output_parent.name:
            raise PermissionError("owned training output locked")
        return remove(path, *args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(smoke_script.shutil, "rmtree", deny_output_cleanup)
            result = run()
    finally:
        if output_parent.exists():
            remove(publication_io_path(output_parent))

    assert service.is_closed
    assert result.artifacts_reloaded
    assert result.status == "failed"
    assert "owned training output locked" in result.message


@pytest.mark.parametrize("real_smoke_case", ["training"], indirect=True)
def test_public_runner_rejects_corrupted_actual_training_export(
    real_smoke_case, monkeypatch
):
    service, run, _, output_parent = real_smoke_case
    export = TrainRecord.export_checkpoint
    exported = []

    def corrupt_export(record):
        export(record)
        artifact = publication_io_path(Path(record.target_path)) / "record.npz"
        assert artifact.is_file()
        artifact.write_bytes(b"damaged training history")
        exported.append(artifact)

    monkeypatch.setattr(TrainRecord, "export_checkpoint", corrupt_export)
    result = run()

    assert exported
    assert result.status == "failed", result.message
    assert result.artifacts_reloaded is False
    assert service.is_closed
    assert not list(output_parent.iterdir())


@pytest.mark.parametrize("real_smoke_case", ["training", "boundary"], indirect=True)
@pytest.mark.parametrize("close_fault", ["incomplete", "exception"])
def test_public_runner_reports_incomplete_cleanup(
    real_smoke_case, monkeypatch, close_fault
):
    service, run, _, output_parent = real_smoke_case

    def failed_close():
        if close_fault == "exception":
            raise RuntimeError("close fault")

    monkeypatch.setattr(service, "close", failed_close)
    result = run()

    assert not service.is_closed
    assert result.status == "failed"
    assert "close" in result.message.lower()
    assert not output_parent.exists() or not list(output_parent.iterdir())


@pytest.mark.parametrize("real_smoke_case", ["training", "boundary"], indirect=True)
def test_public_runner_keeps_primary_failure_when_close_raises(
    real_smoke_case, monkeypatch
):
    service, run, source, _ = real_smoke_case
    source.write_bytes(b"damaged FIF")

    def failed_close():
        raise RuntimeError("close fault")

    monkeypatch.setattr(service, "close", failed_close)
    result = run()

    assert result.status == "failed"
    assert "reviewed import failed" in result.message
    assert "close fault" in result.message


@pytest.mark.parametrize("real_smoke_case", ["training"], indirect=True)
@pytest.mark.parametrize("failure_stage", ["parent_directory", "output_allocation"])
def test_output_setup_failure_closes_real_imported_service(
    real_smoke_case, monkeypatch, failure_stage
):
    service, run, _, output_parent = real_smoke_case
    if failure_stage == "parent_directory":
        output_parent.parents[1].write_text("not a directory", encoding="utf-8")
    else:
        original = smoke_script.tempfile.mkdtemp

        def fail_allocation(*args, **kwargs):
            if kwargs.get("dir") == output_parent:
                raise OSError("output allocation denied")
            return original(*args, **kwargs)

        monkeypatch.setattr(smoke_script.tempfile, "mkdtemp", fail_allocation)

    result = run()
    assert service.is_closed
    assert result.status == "failed"
    assert not result.artifacts_reloaded and result.dataset_count == 0
    assert result.message and "reviewed import failed" not in result.message
    if failure_stage == "output_allocation":
        assert "output allocation denied" in result.message


@pytest.fixture
def persisted_training_artifacts(tmp_path, request):
    dataset, *_ = make_synthetic_dataset()
    option = TrainingOption(
        output_dir=str(tmp_path),
        optim=torch.optim.Adam,
        optim_params={},
        use_cpu=True,
        gpu_idx=None,
        epoch=1,
        bs=2,
        lr=0.001,
        checkpoint_epoch=1,
        evaluation_option=TrainingEvaluation.VAL_ACC,
        repeat_num=1,
    )
    model = ModelHolder(EEGNet, {}, None).get_model(
        dataset.get_epoch_data().get_model_args()
    )
    record = TrainRecord(0, dataset, model, option, seed=42)
    for _epoch in range(getattr(request, "param", 1)):
        record.update_train({RecordKey.LOSS: 0.5, RecordKey.ACC: 75.0})
        record.update_validation({RecordKey.LOSS: 0.6, RecordKey.ACC: 70.0})
        record.step()
        record.export_checkpoint()
    assert record.target_path is not None
    artifact_dir = publication_io_path(Path(record.target_path))
    EvalRecord(
        np.array([0, 1]),
        np.array([[0.8, 0.2], [0.1, 0.9]]),
        {},
        {},
        {},
        {},
        {},
    ).export(str(artifact_dir))
    return artifact_dir


@pytest.mark.parametrize("persisted_training_artifacts", [1, 2], indirect=True)
def test_training_artifact_evidence_loads_real_record(persisted_training_artifacts):
    verify_real_training_artifacts(persisted_training_artifacts)


def test_training_artifact_evidence_reloads_deep_repeat(
    tmp_path, persisted_training_artifacts
):
    with tempfile.TemporaryDirectory(dir=publication_io_path(tmp_path)) as directory:
        root = tmp_path / Path(directory).name
        repeat = root.joinpath(*(["recording" * 7] * 4), "Repeat-0")
        assert len(str(repeat)) > 260
        native = publication_io_path(repeat)
        shutil.copytree(persisted_training_artifacts, native)
        verify_real_training_artifacts(root)
        (native / "record.npz").write_bytes(b"damaged history")
        with pytest.raises(RuntimeError, match="SHA-256"):
            verify_real_training_artifacts(root)


@pytest.mark.parametrize("persisted_training_artifacts", [1, 2], indirect=True)
def test_training_artifact_evidence_rejects_wrong_checkpoint(
    persisted_training_artifacts,
):
    artifact_dir = persisted_training_artifacts
    manifest = json.loads((artifact_dir / "record").read_text(encoding="utf-8"))
    checkpoint = artifact_dir / f"Epoch-{manifest['payload']['epoch']}-model"
    checkpoint.rename(checkpoint.with_name(checkpoint.name + "-unrelated"))
    with pytest.raises(RuntimeError, match="checkpoint"):
        verify_real_training_artifacts(artifact_dir)


@pytest.mark.parametrize("corruption", ["npz", "schema", "history", "epoch"])
def test_training_artifact_evidence_rejects_corrupt_record(
    persisted_training_artifacts, corruption
):
    artifact_dir = persisted_training_artifacts
    verify_real_training_artifacts(artifact_dir)
    if corruption == "npz":
        (artifact_dir / "record.npz").write_bytes(b"not a numeric archive")
    else:
        manifest_path = artifact_dir / "record"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload = manifest["payload"]
        if corruption == "schema":
            payload["record_schema_version"] = -1
        elif corruption == "history":
            payload["train"] = []
        else:
            payload["epoch"] = 99
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError):
        verify_real_training_artifacts(artifact_dir)


def test_build_snapshot_summarizes_and_renders_runner_results(public_runner_rows):
    failed = public_runner_rows["physionet-edf"]
    public_runner_rows["physionet-edf"] = replace(
        failed,
        status="failed",
        dataset_count=0,
        message="boom",
        artifacts_reloaded=False,
    )
    public_runner_rows["sccn-eeglab"].status = "missing"
    repo_root = Path("/tmp/xbrainlab")
    snapshot = build_snapshot(repo_root)

    assert snapshot["public_data_dir"] == str(
        repo_root / "tests" / "fixtures" / "data" / "public"
    )
    assert snapshot["summary"]["passed"] == 2
    assert snapshot["summary"]["missing"] == 1
    assert snapshot["summary"]["failed"] == 1

    rendered = render_markdown(snapshot)

    assert "# Public Cross-Source Training Smoke" in rendered
    assert "bbci-competition-iii-O3VR.gdf" in rendered
    assert "| BBCI | training | passed | True | 1 | ok |" in rendered
    assert "| PhysioNet | training | failed | False | 0 | boom |" in rendered
    assert "training smoke" in rendered


def test_public_smoke_protocol_keeps_reviewed_roles_and_source_boundaries():
    training, boundary = PUBLIC_TRAINING_FIXTURES, PUBLIC_EPOCH_ONLY_FIXTURES
    fixtures = {item["name"]: item for item in (*training, *boundary)}
    assert len(training) + len(boundary) == len(fixtures)
    assert set(fixtures) == REQUIRED_PUBLIC_SMOKE_CASE_IDS
    assert {item["name"] for item in boundary} == {"mne-cnt", "sccn-eeglab"}
    assert fixtures["mne-cnt"]["filename"] == "scan41_short.cnt"
    assert "lacks protocol ground truth" in fixtures["sccn-eeglab"].get(
        "boundary_reason", ""
    )
    for name, labels, excluded in (
        ("physionet-edf", ["T1", "T2"], ["T0"]),
        ("bbci-gdf", ["769", "770"], ["768", "781", "783", "785"]),
        ("mne-cnt", ["7"], ["0", "109"]),
        ("sccn-eeglab", [], ["rt", "square"]),
    ):
        fixture = fixtures[name]
        assert fixture["label_event_ids"] == labels
        assert fixture["not_label_event_ids"] == excluded
        assert fixture["epoch_event_ids"] == (labels or excluded)
        assert fixture["tmax"] == (1.5 if fixture in boundary else 2)
    assert fixtures["physionet-edf"]["run_event_mappings"] == {
        "physionet-eegmmidb-S008R04.edf": {"T1": "left fist", "T2": "right fist"}
    }


def test_cli_help_does_not_require_writable_mne_home(tmp_path):
    readonly_home = tmp_path / "readonly-home"
    readonly_home.mkdir()
    readonly_home.chmod(0o555)
    env = dict(os.environ)
    env.pop("MNE_DONTWRITE_HOME", None)
    env["HOME"] = str(readonly_home)

    completed = subprocess.run(  # noqa: S603 - fixed interpreter and checked-in script
        [sys.executable, str(smoke_script.__file__), "--help"],
        cwd=Path(smoke_script.__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "--strict" in completed.stdout


@pytest.mark.parametrize(
    "target, source",
    [
        ("PUBLIC_TRAINING_FIXTURES", PUBLIC_EPOCH_ONLY_FIXTURES[0]),
        ("PUBLIC_EPOCH_ONLY_FIXTURES", PUBLIC_TRAINING_FIXTURES[0]),
    ],
)
def test_misplaced_boundary_fixture_is_rejected_before_training(
    monkeypatch, target, source
):
    monkeypatch.setattr(
        smoke_script, target, (*getattr(smoke_script, target), source.copy())
    )
    monkeypatch.setattr(
        smoke_script,
        "run_fixture_smoke",
        lambda fixture, repo_root: pytest.fail(
            "ran a fixture before validating groups"
        ),
    )
    with pytest.raises(ValueError, match="unexpected public fixture group"):
        build_snapshot()


def test_strict_denominator_survives_configuration_shrink(
    public_runner_rows, monkeypatch
):
    monkeypatch.setattr(
        smoke_script, "PUBLIC_EPOCH_ONLY_FIXTURES", PUBLIC_EPOCH_ONLY_FIXTURES[1:]
    )
    summary = build_snapshot()["summary"]
    assert summary["required_case_count"] == len(REQUIRED_PUBLIC_SMOKE_CASE_IDS) == 4
    assert summary["missing_required_case_ids"] == ["sccn-eeglab"]
    assert summary["all_required_passed"] is False


def test_strict_snapshot_rejects_duplicate_case_after_failure_then_pass(
    public_runner_rows, monkeypatch
):
    first, second = PUBLIC_TRAINING_FIXTURES
    monkeypatch.setattr(
        smoke_script, "PUBLIC_TRAINING_FIXTURES", (first, first, second)
    )
    passed = public_runner_rows["physionet-edf"]
    failed = replace(
        passed,
        status="failed",
        dataset_count=0,
        message="boom",
        artifacts_reloaded=False,
    )
    runs = iter([failed, *public_runner_rows.values()])
    monkeypatch.setattr(
        smoke_script, "run_fixture_smoke", lambda fixture, repo_root: next(runs)
    )
    summary = build_snapshot()["summary"]
    assert summary["duplicate_configured_case_ids"] == ["physionet-edf"]
    assert summary["duplicate_result_case_ids"] == ["physionet-edf"]
    assert summary["failed_required_case_ids"] == ["physionet-edf"]
    assert "physionet-edf" not in summary["passed_required_case_ids"]
    assert summary["all_required_passed"] is False


def test_strict_snapshot_rejects_duplicate_result_ids(public_runner_rows):
    public_runner_rows["bbci-gdf"].name = "physionet-edf"
    summary = build_snapshot()["summary"]
    assert summary["duplicate_configured_case_ids"] == []
    assert summary["duplicate_result_case_ids"] == ["physionet-edf"]
    assert summary["all_required_passed"] is False


def test_json_output_keeps_runner_noise_off_stdout(monkeypatch, capfd):
    def fake_build_snapshot():
        os.write(1, b"native progress\n")
        print("mne progress that should not corrupt json")
        return {
            "repo_root": "/tmp/xbrainlab",
            "public_data_dir": "/tmp/xbrainlab/tests/fixtures/data/public",
            "results": [],
            "summary": {
                "passed": 0,
                "missing": 0,
                "failed": 0,
                "message": "ok",
            },
        }

    monkeypatch.setattr(smoke_script, "build_snapshot", fake_build_snapshot)
    monkeypatch.setattr(
        "sys.argv",
        ["run_public_cross_source_training_smoke.py", "--format", "json"],
    )

    assert smoke_script.main() == 0
    captured = capfd.readouterr()
    assert "native progress" in captured.err

    assert json.loads(captured.out)["summary"]["message"] == "ok"
    assert "mne progress" not in captured.out
    assert "mne progress that should not corrupt json" in captured.err


def test_strict_smoke_rejects_training_without_real_artifact_reload(public_runner_rows):
    for row in public_runner_rows.values():
        row.artifacts_reloaded = False
    summary = build_snapshot()["summary"]

    assert summary["missing_artifact_reload_case_ids"] == [
        "bbci-gdf",
        "physionet-edf",
    ]
    assert summary["passed_required_case_count"] == 2
    assert summary["all_required_passed"] is False


def test_snapshot_checks_the_fixture_directory_it_reports(tmp_path):
    snapshot = build_snapshot(tmp_path)
    public = tmp_path / "tests/fixtures/data/public"
    assert snapshot["public_data_dir"] == str(public)
    assert snapshot["summary"]["missing"] == len(REQUIRED_PUBLIC_SMOKE_CASE_IDS)
    for row in snapshot["results"]:
        assert str(public / row["filename"]) in row["message"]
