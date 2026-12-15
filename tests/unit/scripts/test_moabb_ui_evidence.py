from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TypedDict

import pytest
from PIL import Image

from scripts.validation.moabb_ui_evidence import cli
from scripts.validation.moabb_ui_evidence.contract import (
    ARTIFACT_TYPE,
    build_capture_manifest,
    require_build_output_path,
    validate_capture_manifest,
)
from tests.unit.scripts.moabb_inputs import DATASET_IDS, capture_stages, file_sha256


def _write_png(
    path: Path,
    color: tuple[int, int, int],
    *,
    relative_to: Path,
) -> dict[str, object]:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (96, 64), color).save(path)
    return {
        "path": path.relative_to(relative_to).as_posix(),
        "sha256": file_sha256(path),
        "size_bytes": path.stat().st_size,
        "dimensions": [96, 64],
        "format": "PNG",
    }


def _source_file(path: Path, content: bytes) -> dict[str, object]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    digest = file_sha256(path)
    return {
        "path": str(path.resolve()),
        "size_bytes": len(content),
        "sha256": digest,
        "expected_checksum": {"algorithm": "sha256", "value": digest},
        "url": "https://example.test/source",
    }


class _DatasetRecord(TypedDict):
    dataset_id: str
    dataset_revision: str
    exact_source: dict[str, object]
    execution: dict[str, object]
    stages: dict[str, dict[str, object]]
    limitations: list[str]


def _dataset_record(root: Path, dataset_id: str) -> _DatasetRecord:
    dataset_dir = root / dataset_id
    source = _source_file(dataset_dir / "source.edf", dataset_id.encode())
    evidence_path = dataset_dir / "journey-evidence.json"
    evidence_path.write_text('{"status":"completed"}\n', encoding="utf-8")

    def shot(filename: str, color: tuple[int, int, int]):
        return _write_png(dataset_dir / filename, color, relative_to=root)

    return {
        "dataset_id": dataset_id,
        "dataset_revision": hashlib.sha256(dataset_id.encode()).hexdigest(),
        "exact_source": {
            "status": "verified",
            "plan_id": "plan-123",
            "files": [source],
        },
        "execution": {
            "profile": "smoke",
            "status": "completed",
            "evidence_path": evidence_path.relative_to(root).as_posix(),
            "evidence_sha256": file_sha256(evidence_path),
            "quality_evidence_status": "pending",
        },
        "stages": capture_stages(
            shot("import-review.png", (24, 80, 120)),
            shot("evaluation.png", (80, 120, 24)),
            shot("saliency.png", (120, 24, 80)),
            sample_count=8,
        ),
        "limitations": [],
    }


def _records(root: Path) -> list[_DatasetRecord]:
    return [_dataset_record(root, dataset_id) for dataset_id in DATASET_IDS]


def _manifest(records, *, dirty=False, source_at_start=None):
    return build_capture_manifest(
        run_id="capture-20260809",
        registry_sha256=hashlib.sha256(b"registry").hexdigest(),
        registry_profile="moabb-compact-user-journeys-v1",
        plan_id="plan-123",
        application_source={
            "commit_sha": "a" * 40,
            "source_digest": hashlib.sha256(b"source").hexdigest(),
            "dirty": dirty,
        },
        application_source_at_start=source_at_start,
        qt_platform="offscreen",
        datasets=records,
    )


def test_complete_exact_source_capture_is_bounded_and_valid(tmp_path: Path) -> None:
    manifest = _manifest(_records(tmp_path))

    assert manifest["artifact_type"] == ARTIFACT_TYPE
    assert manifest["status"] == "completed"
    assert manifest["site_qualification"] == {
        "eligible": True,
        "publication_status_ceiling": "bounded",
        "reason_codes": [],
    }
    assert validate_capture_manifest(manifest, output_dir=tmp_path) == (True, "")


@pytest.mark.parametrize("stage", ["evaluation", "saliency"])
def test_missing_product_trace_cannot_qualify_a_screenshot(tmp_path, stage):
    from scripts.validation.moabb_ui_evidence.capture import _trace_commands

    manifest = _manifest(_records(tmp_path))
    record = manifest["datasets"][0]["stages"][stage]
    record["application_service_commands"] = _trace_commands(
        {"command_trace": [{"stage": "scan", "command": "scan_source"}]}, stages={stage}
    )
    ok, reason = validate_capture_manifest(manifest, output_dir=tmp_path)
    assert not ok
    assert f"{stage} command trace is incomplete" in reason


def test_capture_metadata_must_describe_the_same_bytes_as_the_digest(
    tmp_path, monkeypatch
):
    records = _records(tmp_path)
    shot = records[0]["stages"]["evaluation"]["screenshot"]
    assert isinstance(shot, dict) and isinstance(shot["path"], str)
    path = (tmp_path / shot["path"]).resolve()
    shot["dimensions"] = [16, 16]
    manifest = _manifest(records)
    read = Path.read_bytes

    def replace_after_read(target):
        content = read(target)
        if target == path:
            Image.new("RGB", (16, 16)).save(path)
        return content

    monkeypatch.setattr(Path, "read_bytes", replace_after_read)
    ok, reason = validate_capture_manifest(manifest, output_dir=tmp_path)
    assert not ok
    assert "metadata" in reason


def test_unverified_placeholder_can_never_qualify_site(tmp_path: Path) -> None:
    manifest = _manifest(_records(tmp_path))
    saliency = manifest["datasets"][0]["stages"]["saliency"]
    saliency["status"] = "UNVERIFIED"
    saliency["placeholder"] = True

    ok, reason = validate_capture_manifest(manifest, output_dir=tmp_path)

    assert not ok
    assert "UNVERIFIED" in reason


@pytest.mark.parametrize(
    ("observed", "claimed_match", "valid"),
    [
        (["T1", "T2"], True, False),
        (["left", "right"], False, False),
        (["right", "left"], True, True),
    ],
    ids=["false-positive", "false-negative", "order-independent"],
)
def test_evaluation_route_flag_agrees_with_recorded_labels(
    tmp_path: Path, observed, claimed_match: bool, valid: bool
) -> None:
    records = _records(tmp_path)
    evaluation = records[0]["stages"]["evaluation"]
    evaluation["observed_class_labels"] = observed
    evaluation["route_semantics_match"] = claimed_match
    manifest = _manifest(records)

    ok, reason = validate_capture_manifest(manifest, output_dir=tmp_path)

    assert ok is valid
    if valid:
        assert manifest["site_qualification"]["eligible"] is True
        assert reason == ""
    else:
        assert "evaluation route semantics contradict recorded class labels" in reason


def test_missing_exact_source_file_fails_closed(tmp_path: Path) -> None:
    manifest = _manifest(_records(tmp_path))
    source_path = Path(manifest["datasets"][1]["exact_source"]["files"][0]["path"])
    source_path.unlink()

    ok, reason = validate_capture_manifest(manifest, output_dir=tmp_path)

    assert not ok
    assert "exact-source" in reason


def test_missing_final_stage_forces_unverified_site_ceiling(tmp_path: Path) -> None:
    records = _records(tmp_path)
    records[2]["stages"]["saliency"] = {
        "status": "unverified",
        "reason": "ApplicationService saliency evidence is unavailable.",
    }

    manifest = _manifest(records)

    assert manifest["status"] == "partial"
    assert manifest["site_qualification"]["eligible"] is False
    assert manifest["site_qualification"]["publication_status_ceiling"] == "unverified"
    assert validate_capture_manifest(manifest, output_dir=tmp_path) == (True, "")


def test_output_path_must_remain_under_repo_build(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    build_root = repo_root / "build"
    build_root.mkdir(parents=True)

    assert (
        require_build_output_path(build_root / "moabb-ui", repo_root=repo_root)
        == (build_root / "moabb-ui").resolve()
    )
    with pytest.raises(ValueError, match="repo build"):
        require_build_output_path(tmp_path / "outside", repo_root=repo_root)


def test_capture_cli_does_not_accept_force_overwrite() -> None:
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(["--run-id", "new-run", "--force"])

    assert error.value.code == 2


def test_capture_cli_refuses_an_existing_output_directory(
    monkeypatch, tmp_path: Path
) -> None:
    output_dir = tmp_path / "build" / "qt-captures" / "existing-run"
    output_dir.mkdir(parents=True)
    sentinel = output_dir / "retained-result.bin"
    sentinel.write_bytes(b"must survive rejected capture")
    monkeypatch.setattr(cli, "load_validated_plan", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(cli, "validate_plan_cache", lambda _plan: {})
    require_output = cli.require_build_output_path
    monkeypatch.setattr(
        cli,
        "require_build_output_path",
        lambda path: require_output(path, repo_root=tmp_path),
    )

    with pytest.raises(FileExistsError, match="choose a new run-id"):
        cli.main(
            [
                "--run-id",
                "existing-run",
                "--plan",
                str(tmp_path / "plan.json"),
                "--output-dir",
                str(output_dir),
            ]
        )
    assert sentinel.read_bytes() == b"must survive rejected capture"


def test_source_change_during_capture_prevents_site_qualification(
    tmp_path: Path,
) -> None:
    records = _records(tmp_path)
    start = {
        "commit_sha": "a" * 40,
        "source_digest": hashlib.sha256(b"source-before").hexdigest(),
        "dirty": False,
    }
    manifest = _manifest(records, source_at_start=start)

    assert manifest["site_qualification"]["eligible"] is False
    assert manifest["site_qualification"]["reason_codes"] == [
        "application_source_changed_during_capture"
    ]
    assert validate_capture_manifest(manifest, output_dir=tmp_path) == (True, "")


def test_route_semantics_mismatch_keeps_real_screenshot_bounded_but_unqualified(
    tmp_path: Path,
) -> None:
    records = _records(tmp_path)
    evaluation = records[1]["stages"]["evaluation"]
    evaluation["observed_class_labels"] = ["T1", "T2"]
    evaluation["route_semantics_match"] = False
    records[1]["stages"]["saliency"]["route_semantics_match"] = False

    manifest = _manifest(records)

    assert manifest["site_qualification"]["eligible"] is False
    assert manifest["site_qualification"]["reason_codes"] == [
        "physionetmi-edf-run-semantics:evaluation_route_semantics_mismatch",
        "physionetmi-edf-run-semantics:saliency_route_semantics_mismatch",
    ]
    assert validate_capture_manifest(manifest, output_dir=tmp_path) == (True, "")


def test_dirty_application_source_cannot_qualify_site(tmp_path: Path) -> None:
    records = _records(tmp_path)
    manifest = _manifest(records, dirty=True)

    assert manifest["site_qualification"]["eligible"] is False
    assert manifest["site_qualification"]["reason_codes"] == [
        "application_source_dirty"
    ]
    assert validate_capture_manifest(manifest, output_dir=tmp_path) == (True, "")


@pytest.mark.parametrize(
    "close_failure,replace_image",
    [(None, False), (None, True), ("incomplete", False), ("exception", False)],
)
def test_real_finished_journey_keeps_service_open_until_capture(
    qapp, tmp_path_factory, monkeypatch, close_failure, replace_image
):
    from scripts.validation.capture_config import isolated_capture_config
    from scripts.validation.moabb_ui_evidence import capture
    from tests.unit.scripts.moabb_inputs import synthetic_training_dataset
    from XBrainLab.backend import application

    tmp_path = tmp_path_factory.mktemp("ui-j")
    dataset = synthetic_training_dataset(tmp_path, "ui-j")
    captured = []
    real_capture = capture._capture_final_panels
    if replace_image:
        from scripts.validation import (
            capture_visualization_render_walkthrough as walkthrough,
        )

        render = walkthrough._capture_render_tab

        def replace_after_render(*args, **kwargs):
            result = render(*args, **kwargs)
            path = capture._resolve_generated_screenshot(result["screenshot"])
            Image.new("RGB", (320, 240)).save(path)
            return result

        monkeypatch.setattr(walkthrough, "_capture_render_tab", replace_after_render)

    def fail_close():
        if close_failure == "exception":
            raise OSError("capture shutdown unavailable")

    def observe_final_panels(app, **kwargs):
        service = application.get_application_service(kwargs["study"])
        assert not service.is_closed
        assert kwargs["evidence"]["failures"] == []
        assert service.get_state().training.finished_run_count == 1
        captured.append((service, service.close))
        if close_failure:
            monkeypatch.setattr(service, "close", fail_close)
            return {"status": "unverified"}, {"status": "unverified"}, []
        with isolated_capture_config():
            return real_capture(app, **kwargs)

    monkeypatch.setattr(capture, "_capture_final_panels", observe_final_panels)
    record = {"stages": {}, "limitations": []}
    try:
        capture._capture_finished_journey(
            qapp,
            dataset,
            dataset_dir=tmp_path,
            output_root=tmp_path,
            source_artifacts=[],
            execution_profile="smoke",
            confirm_resource_plan=False,
            record=record,
        )
        assert len(captured) == 1, record["limitations"]
        assert record["execution"]["status"] == (
            "failed" if close_failure else "completed"
        )
        if close_failure:
            persisted = json.loads((tmp_path / "journey-evidence.json").read_text())
            assert persisted["failures"][-1]["stage"] == "cleanup"
            assert record["limitations"]
        else:
            service, _ = captured[0]
            assert service.is_closed
            if replace_image:
                assert record["stages"]["saliency"]["status"] == "unverified"
                assert "verified render" in str(record["limitations"])
                return
            assert not record["limitations"]
            for stage_name in ("evaluation", "saliency"):
                stage = record["stages"][stage_name]
                assert stage["status"] == "bounded"
                assert stage["route_semantics_match"] is True
                artifact = stage["screenshot"]
                path = tmp_path / artifact["path"]
                assert artifact["sha256"] == file_sha256(path)
                assert artifact["sha256"][:12] in path.name
                with Image.open(path) as image:
                    image.verify()
    finally:
        for _, close in captured:
            close()


@pytest.mark.parametrize("close_raises", [False, True])
def test_finished_journey_setup_exception_closes_real_service(
    qapp, tmp_path, monkeypatch, close_raises
):
    from scripts.validation.moabb_ui_evidence import capture
    from XBrainLab.backend import application

    service = application.ApplicationService()
    real_close = service.close
    monkeypatch.setattr(application, "get_application_service", lambda: service)

    if close_raises:

        def fail_close():
            raise OSError("capture shutdown unavailable")

        monkeypatch.setattr(service, "close", fail_close)

    # Force the real output setup failure before any application command executes.
    (tmp_path / "application-service").mkdir()
    (tmp_path / "application-service" / "busy").write_text("not a directory")
    record = {"stages": {}, "limitations": []}
    try:
        with pytest.raises(FileExistsError):
            capture._capture_finished_journey(
                qapp,
                {"id": "busy"},
                dataset_dir=tmp_path,
                output_root=tmp_path,
                source_artifacts=[],
                execution_profile="smoke",
                confirm_resource_plan=False,
                record=record,
            )
        if close_raises:
            assert record["execution"]["status"] == "failed"
            assert record["limitations"] == ["capture shutdown unavailable"]
        else:
            assert service.is_closed
    finally:
        real_close()


@pytest.mark.parametrize(
    ("decision", "expected"),
    [("needs_confirmation", 0), ("safe", 0), ("blocked", 1), ("unknown", 1), (None, 1)],
)
def test_partial_review_reports_the_real_verdict_without_requiring_training(
    tmp_path, decision, expected
):
    records = _records(tmp_path)
    for row in records:
        row["execution"]["status"] = "not_run"
        row["stages"]["import_review"]["decision"] = "safe"
        for name in ("evaluation", "saliency"):
            row["stages"][name] = {"status": "unverified", "reason": "Not requested"}
    records[1]["stages"]["import_review"]["decision"] = decision
    manifest = _manifest(records)
    assert manifest["status"] == "partial"
    assert cli.capture_exit_code(manifest, mode="import-review") == expected
    assert cli.capture_exit_code(manifest, mode="complete") == 0
    assert manifest["datasets"][1]["stages"]["import_review"]["decision"] == decision
    manifest["failures"].append({"stage": "cleanup"})
    assert cli.capture_exit_code(manifest, mode="import-review") == 1
