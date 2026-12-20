from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from PIL import Image

from scripts.dev import validate_user_site as user_site
from scripts.dev.user_site_evidence.publication import (
    EvidencePublicationError,
    _validate_source_files,
    publish_capture_manifest,
)
from scripts.validation.capture_artifacts import (
    publication_io_path,
    source_identity_digest,
)
from scripts.validation.moabb_ui_evidence.contract import (
    CaptureMeasurements,
    build_capture_manifest,
    dataset_revision,
)
from tests.unit.scripts.moabb_inputs import DATASET_IDS, capture_stages, file_sha256


def _artifact(path: Path, *, kind: str, **metadata: Any) -> dict[str, Any]:
    return {
        "path": str(path.resolve()),
        "size_bytes": path.stat().st_size,
        "sha256": file_sha256(path),
        "kind": kind,
        **metadata,
    }


def _screenshot(path: Path, *, root: Path, color: str) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (96, 64), color).save(path)
    return {
        "path": path.relative_to(root).as_posix(),
        "size_bytes": path.stat().st_size,
        "sha256": file_sha256(path),
        "dimensions": [96, 64],
        "format": "PNG",
    }


def _source_identity(repo_root: Path) -> dict[str, Any]:
    identity = {
        "version": 3,
        "repo_root": str(repo_root.resolve()),
        "branch": "test/evidence",
        "commit_sha": "a" * 40,
        "head_tree_sha": "b" * 40,
        "dirty": False,
        "dirty_digest": hashlib.sha256(b"clean").hexdigest(),
        "source_content_digest": hashlib.sha256(b"source").hexdigest(),
        "untracked_source_count": 0,
        "excluded_generated_prefixes": ["artifacts/", "build/"],
        "excluded_local_paths": ["settings.json"],
        "included_file_policy": "all-non-generated-tracked-and-untracked-files",
        "error": "",
    }
    identity["source_digest"] = source_identity_digest(identity)
    return identity


def _trace() -> list[dict[str, Any]]:
    stages = (
        "scan",
        "preview",
        "validate",
        "apply",
        "save_recipe",
        "preprocess:bandpass",
        "epoch",
        "split",
        "configure_training",
        "configure_saliency",
        "train",
        "training_history",
        "evaluate",
        "saliency_query",
    )
    return [
        {
            "stage": stage,
            "command": stage.split(":", 1)[0],
            "status": "success",
            "error_type": "none",
        }
        for stage in stages
    ]


def _dataset_fixture(
    tmp_path: Path,
    capture_root: Path,
    dataset_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    source_path = tmp_path / "source-data" / f"{dataset_id}.bin"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes((dataset_id * 3).encode("ascii"))
    source_sha = file_sha256(source_path)
    source_url = f"https://example.test/{dataset_id}.bin"
    source_record = {
        "path": str(source_path.resolve()),
        "url": source_url,
        "size_bytes": source_path.stat().st_size,
        "expected_checksum": {"algorithm": "sha256", "value": source_sha},
        "sha256": source_sha,
    }
    registry_dataset = {
        "id": dataset_id,
        "files": [
            {
                "url": source_url,
                "relative_path": f"{dataset_id}/source.bin",
                "size_bytes": source_path.stat().st_size,
                "checksum": {"algorithm": "sha256", "value": source_sha},
            }
        ],
        "claim_boundary": [f"One identified {dataset_id} run only."],
    }

    dataset_root = capture_root / dataset_id
    import_shot = _screenshot(
        dataset_root / "import-review.png", root=capture_root, color="#184f78"
    )
    evaluation_shot = _screenshot(
        dataset_root / "evaluation.png", root=capture_root, color="#507818"
    )
    saliency_shot = _screenshot(
        dataset_root / "saliency.png", root=capture_root, color="#781850"
    )
    curve_path = dataset_root / "training-curves.json"
    curve_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "rows": [
                    {
                        "train_loss": [0.9, 0.4],
                        "validation_accuracy": [0.6, 0.8],
                        "test_accuracy": [0.75],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    recipe_path = dataset_root / "import-recipe.json"
    recipe_path.write_text('{"recipe": true}\n', encoding="utf-8")
    saliency_path = dataset_root / "gradient.npz"
    saliency_path.write_bytes(b"verified-saliency-array")

    evaluation = {
        "plan_index": 0,
        "split": "test",
        "test_prediction_read_count": 1,
        "sample_count": 20,
        "model_class_count": 2,
        "observed_class_count": 2,
        "metrics": {
            "accuracy": 0.75,
            "balanced_accuracy": 0.74,
            "macro_f1": 0.73,
            "roc_auc_ovr": 0.81,
            "internal_loss": 0.12,
        },
        "baselines": {"chance_baseline": 0.5},
        "class_labels": {"0": "left", "1": "right"},
        "valid": True,
        "acceptance_rules": [
            {
                "metric": "balanced_accuracy",
                "value": 0.74,
                "operator": ">",
                "threshold_name": "chance_baseline",
                "threshold_value": 0.5,
                "passed": True,
                "rationale": "Predeclared comparison.",
            }
        ],
        "passed": True,
    }
    journey = {
        "dataset": {"id": dataset_id},
        "selection": {"subjects": [1], "sessions": ["session"], "runs": [1]},
        "source_artifacts": [source_record],
        "import": {
            "recipe": {"source_hint": "file"},
            "recipe_artifact": _artifact(recipe_path, kind="import_recipe"),
            "validation_decision": "accepted",
            "applied": True,
        },
        "preprocessing": [{"command": {"operation": "bandpass"}}],
        "epoch": {"state": {"epoch_count": 20}},
        "split": {"state": {"has_datasets": True}},
        "model": {"name": "EEGNet", "actual_device": "cpu", "epochs": 30},
        "seed": 1729,
        "metrics": {"held_out_evaluations": [evaluation]},
        "training_curves": [_artifact(curve_path, kind="training_curves")],
        "quality_acceptance": {
            "specification": {"held_out_split": "test"},
            "evaluations": [evaluation],
            "passed": True,
            "status": "accepted",
        },
        "quality_evidence_status": "complete",
        "saliency": {
            "methods": ["Gradient"],
            "params": {},
            "artifacts": [
                _artifact(
                    saliency_path,
                    kind="saliency",
                    source="application_service_saliency_render",
                    method="Gradient",
                )
            ],
        },
        "screenshots": [
            _artifact(
                capture_root / evaluation_shot["path"],
                kind="qt_screenshot",
                stage="evaluation",
            ),
            _artifact(
                capture_root / saliency_shot["path"],
                kind="qt_screenshot",
                stage="saliency",
            ),
        ],
        "timings": {"total": 1.0},
        "command_trace": _trace(),
        "failures": [],
        "resume": {"attempt": 1},
        "claim_boundary": ["Observed metrics are from one held-out split."],
    }
    evidence_path = dataset_root / "journey-evidence.json"
    evidence_path.write_text(json.dumps(journey), encoding="utf-8")

    capture_dataset = {
        "dataset_id": dataset_id,
        "dataset_revision": dataset_revision(registry_dataset),
        "exact_source": {
            "status": "verified",
            "plan_id": "plan-123",
            "files": [source_record],
        },
        "execution": {
            "profile": "showcase",
            "status": "completed",
            "evidence_path": evidence_path.relative_to(capture_root).as_posix(),
            "evidence_sha256": file_sha256(evidence_path),
            "quality_evidence_status": "complete",
        },
        "stages": capture_stages(
            import_shot, evaluation_shot, saliency_shot, sample_count=20
        ),
        "limitations": ["Automated Qt capture is not Windows acceptance."],
    }
    return registry_dataset, capture_dataset


@pytest.fixture
def publication_fixture(tmp_path: Path) -> Iterator[dict[str, Any]]:
    run_id = "capture-20260809"
    capture_root = tmp_path / run_id
    capture_root.mkdir()
    rows = [
        _dataset_fixture(tmp_path, capture_root, dataset_id)
        for dataset_id in DATASET_IDS
    ]
    registry = {
        "schema_version": "1.0.0",
        "profile_id": "moabb-compact-user-journeys-v1",
        "moabb_release": {
            "version": "1.5.0",
            "commit": "c" * 40,
            "repository": "https://github.com/NeuroTechX/moabb",
        },
        "datasets": [item[0] for item in rows],
    }
    registry_path = tmp_path / "moabb-datasets-v1.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    registry_sha = file_sha256(registry_path)
    source_identity = _source_identity(tmp_path / "repo")
    capture = build_capture_manifest(
        run_id=run_id,
        registry_sha256=registry_sha,
        registry_profile=registry["profile_id"],
        plan_id="plan-123",
        application_source=source_identity,
        qt_platform="offscreen",
        datasets=[item[1] for item in rows],
    )
    manifest_path = capture_root / "qt-capture-manifest.json"
    manifest_path.write_text(json.dumps(capture), encoding="utf-8")
    yield {
        "capture": capture,
        "manifest_path": manifest_path,
        "registry_path": registry_path,
        "docs_dir": tmp_path / "user_docs",
        "case_ids": {
            dataset_id: {"case_id": f"case-{index}"}
            for index, dataset_id in enumerate(DATASET_IDS, start=1)
        },
    }
    # CPython's ordinary Windows rmtree cannot enumerate the longest receipts.
    docs_root = publication_io_path(tmp_path / "user_docs")
    if docs_root.exists():
        shutil.rmtree(docs_root)


def _rewrite_capture(fixture: dict[str, Any]) -> None:
    capture = fixture["capture"]
    capture_root = fixture["manifest_path"].parent
    execution = capture["datasets"][0]["execution"]
    evidence_path = capture_root / execution["evidence_path"]
    execution["evidence_sha256"] = file_sha256(evidence_path)
    fixture["manifest_path"].write_text(json.dumps(capture), encoding="utf-8")


def _publish(fixture: dict[str, Any]) -> dict[str, Any]:
    return publish_capture_manifest(
        capture_manifest_path=fixture["manifest_path"],
        registry_path=fixture["registry_path"],
        docs_dir=fixture["docs_dir"],
        case_map=fixture["case_ids"],
    )


@pytest.mark.parametrize(
    ("key", "field", "replace_on"),
    [("manifest_path", "manifest_sha256", 2), ("registry_path", "registry_sha256", 3)],
)
def test_publication_digest_identifies_the_document_that_passed_review(
    publication_fixture, monkeypatch, key, field, replace_on
):
    path = publication_fixture[key]
    reviewed = file_sha256(path)
    original = Path.open
    reads = 0

    def replace_before_reopen(candidate, mode="r", *args, **kwargs):
        nonlocal reads
        if candidate == path and "r" in mode:
            reads += 1
            if reads == replace_on:
                candidate.write_bytes(b"{}")
        return original(candidate, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", replace_before_reopen)
    published = _publish(publication_fixture)
    assert published[field] == reviewed
    assert all(
        dataset["publication"][
            "input_manifest_sha256" if key == "manifest_path" else field
        ]
        == reviewed
        for dataset in published["datasets"].values()
    )


def test_publication_accepts_the_product_training_history(
    publication_fixture, tmp_path
):
    from scripts.validation.moabb_user_journeys.evidence import persist_training_curves
    from tests.unit.backend.training.plan_fixtures import tiny_cpu_plan
    from XBrainLab.backend.application.training_history import (
        project_plan_history,
    )

    fixture = publication_fixture
    root = fixture["manifest_path"].parent
    path = root / fixture["capture"]["datasets"][0]["execution"]["evidence_path"]
    evidence = json.loads(path.read_bytes())
    plan = tiny_cpu_plan(tmp_path, "training")
    runs = plan.get_plans()
    runs[0].train["loss"] = [0.8, 0.5]
    rows = list(project_plan_history(plan, runs, 0, "TinyClassifier", active=False))
    curve = persist_training_curves(
        root / "actual.json", training_history={"rows": rows}
    )
    assert curve is not None
    evidence["training_curves"] = [curve]
    path.write_text(json.dumps(evidence), encoding="utf-8")
    _rewrite_capture(fixture)
    assert _publish(fixture)["publication_status"] == "bounded"


@pytest.mark.parametrize(
    "row",
    [
        {"notes": ["a", "b"]},
        {"metrics": {"test": {"accuracy": [0.8, 0.9]}}},
        {"train_loss": [True, False]},
        {"metrics": {"validation": {"loss": [None, 0.4]}}},
    ],
)
def test_unrelated_or_missing_observations_are_not_training_curves(row, tmp_path):
    from scripts.validation.moabb_user_journeys.evidence import persist_training_curves

    target = tmp_path / "curve.json"
    assert persist_training_curves(target, training_history={"rows": [row]}) is None
    assert not target.exists()


def test_valid_exact_run_publishes_content_addressed_bounded_evidence(
    publication_fixture: dict[str, Any],
) -> None:
    fixture = publication_fixture

    fixture["docs_dir"] /= "named-publication-workspace-" * 3

    published = _publish(fixture)

    assert published["publication_status"] == "bounded"
    assert published["run_id"] == "capture-20260809"
    assert len(published["manifest_sha256"]) == 64
    first = published["datasets"][DATASET_IDS[0]]
    assert first["identity"]["app_revision"] == "a" * 40
    assert first["observations"]["metrics"][0]["values"] == {
        "accuracy": 0.75,
        "balanced_accuracy": 0.74,
        "macro_f1": 0.73,
        "roc_auc_ovr": 0.81,
    }
    assert "internal_loss" not in json.dumps(first["observations"]["metrics"])
    assert any(
        "Windows acceptance" in item for item in first["observations"]["limitations"]
    )
    references = first["identity"]["evidence_files"]
    assert max(len(str(fixture["docs_dir"] / item)) for item in references) > 260
    assert all(published["manifest_sha256"] in item for item in references)
    assert all(
        publication_io_path(fixture["docs_dir"] / item).is_file() for item in references
    )
    assert {item["kind"] for item in first["publication"]["published_artifacts"]} >= {
        "bounded_metrics",
        "training_curves",
        "import_review_screenshot",
        "evaluation_screenshot",
        "saliency_screenshot",
    }


@pytest.mark.parametrize(
    ("mutation", "match"),
    [
        ("stale_registry", "registry"),
        ("duplicate_registry", "registry dataset inventory"),
        ("dirty_source", "dirty"),
        ("missing_saliency_trace", "saliency_query"),
        ("missing_metrics_file", "training curve"),
        ("replaced_metrics_file", "training curve"),
        ("replaced_evidence", "journey evidence hash"),
        ("tampered_screenshot", "screenshot"),
    ],
)
def test_incomplete_or_stale_run_fails_without_publishing_assets(
    publication_fixture: dict[str, Any],
    mutation: str,
    match: str,
) -> None:
    fixture = publication_fixture
    capture = fixture["capture"]
    capture_root = fixture["manifest_path"].parent
    if mutation == "stale_registry":
        fixture["registry_path"].write_text("{}\n", encoding="utf-8")
    elif mutation == "duplicate_registry":
        registry_path = fixture["registry_path"]
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        registry["datasets"].append(registry["datasets"][0])
        failures = []
        user_site._check_moabb_source(registry, failures)
        assert any("duplicate" in failure for failure in failures)
        registry_path.write_text(json.dumps(registry), encoding="utf-8")
        capture["registry"]["sha256"] = file_sha256(registry_path)
        _rewrite_capture(fixture)
    elif mutation == "dirty_source":
        capture["application_source"]["dirty"] = True
        fixture["manifest_path"].write_text(json.dumps(capture), encoding="utf-8")
    elif mutation == "missing_saliency_trace":
        execution = capture["datasets"][0]["execution"]
        path = capture_root / execution["evidence_path"]
        evidence = json.loads(path.read_text(encoding="utf-8"))
        evidence["command_trace"] = [
            item
            for item in evidence["command_trace"]
            if item["stage"] != "saliency_query"
        ]
        path.write_text(json.dumps(evidence), encoding="utf-8")
        _rewrite_capture(fixture)
    elif mutation in {
        "missing_metrics_file",
        "replaced_metrics_file",
        "replaced_evidence",
    }:
        execution = capture["datasets"][0]["execution"]
        path = capture_root / execution["evidence_path"]
        evidence = json.loads(path.read_text(encoding="utf-8"))
        curve = Path(evidence["training_curves"][0]["path"])
        if mutation == "missing_metrics_file":
            curve.unlink()
        elif mutation == "replaced_metrics_file":
            curve.write_bytes(curve.read_bytes().replace(b"0.9", b"0.8"))
        else:
            path.write_bytes(path.read_bytes().replace(b"0.75", b"0.85"))
    elif mutation == "tampered_screenshot":
        screenshot = capture["datasets"][0]["stages"]["saliency"]["screenshot"]
        (capture_root / screenshot["path"]).write_bytes(b"not a PNG")

    with pytest.raises(EvidencePublicationError, match=match):
        _publish(fixture)

    assert not (fixture["docs_dir"] / "assets").exists()


def test_published_asset_conflict_fails_closed(
    publication_fixture: dict[str, Any],
) -> None:
    fixture = publication_fixture
    published = _publish(fixture)
    first_reference = published["datasets"][DATASET_IDS[0]]["identity"][
        "evidence_files"
    ][0]
    publication_io_path(fixture["docs_dir"] / first_reference).write_bytes(
        b"changed after publication"
    )

    with pytest.raises(EvidencePublicationError, match="immutable publication target"):
        _publish(fixture)


def test_generated_case_renders_bounded_metrics_screenshots_and_limits(
    publication_fixture,
) -> None:
    source = json.loads(user_site.MOABB_SOURCE.read_text(encoding="utf-8"))
    dataset = next(item for item in source["datasets"] if item["id"] == DATASET_IDS[0])
    published = _publish(publication_fixture)["datasets"][dataset["id"]]
    published["observations"]["limitations"].append("No <external> Windows acceptance.")
    screenshot = next(
        item["reference"]
        for item in published["publication"]["published_artifacts"]
        if item["kind"] == "saliency_screenshot"
    )

    record = user_site._new_moabb_record(
        source,
        dataset,
        source_digest=hashlib.sha256(user_site.MOABB_SOURCE.read_bytes()).hexdigest(),
        evidence=published,
    )
    page = user_site._render_moabb_page(source, dataset, record)

    assert record["publication_status"] == "bounded"
    assert "Observed held-out metrics" in page
    assert "| Test plan | Samples | Accuracy | Balanced accuracy |" in page
    assert "| 1 | 20 | 0.750 | 0.740 |" in page
    assert f"![Saliency evidence](../{screenshot})" in page
    assert "No &lt;external&gt; Windows acceptance." in page
    assert "No measured value is published" not in page


def test_sync_does_not_preserve_manual_evidence_promotion() -> None:
    source = json.loads(user_site.MOABB_SOURCE.read_text(encoding="utf-8"))
    dataset = next(item for item in source["datasets"] if item["id"] == DATASET_IDS[0])
    manually_promoted = {
        "publication_status": "bounded",
        "identity": {
            "manifest_id": "manual",
            "app_revision": "a" * 40,
            "run_id": "manual",
            "dataset_revision": "manual",
            "evidence_files": ["assets/manual.png"],
        },
        "stages": {
            key: {"status": "bounded", "evidence_files": ["assets/manual.png"]}
            for _, key in user_site.CASE_STAGES
        },
    }

    record = user_site._new_moabb_record(
        source,
        dataset,
        manually_promoted,
        source_digest=hashlib.sha256(user_site.MOABB_SOURCE.read_bytes()).hexdigest(),
    )

    assert record["publication_status"] == "unverified"
    assert record["identity"]["evidence_files"] == []
    assert all(stage["status"] == "unverified" for stage in record["stages"].values())


def test_normal_site_validation_rehashes_published_receipts(
    tmp_path: Path,
    publication_fixture: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = publication_fixture
    published = _publish(fixture)
    dataset_id = DATASET_IDS[0]
    result = published["datasets"][dataset_id]
    case_id = fixture["case_ids"][dataset_id]["case_id"]
    source = json.loads(user_site.MOABB_SOURCE.read_text(encoding="utf-8"))
    dataset = next(item for item in source["datasets"] if item["id"] == dataset_id)
    record = user_site._new_moabb_record(
        source,
        dataset,
        source_digest=published["registry_sha256"],
        evidence=result,
    )
    record["case_id"] = case_id
    monkeypatch.setattr(user_site, "ROOT", tmp_path)
    monkeypatch.setattr(user_site, "DOCS_DIR", fixture["docs_dir"])
    record_path = tmp_path / "record.yml"
    record_path.write_text("record: test\n", encoding="utf-8")

    def validate(candidate):
        failures: list[str] = []
        user_site._check_moabb_publication_record(
            candidate,
            record_path,
            dataset_id=dataset_id,
            source_digest=published["registry_sha256"],
            failures=failures,
        )
        return failures

    assert not validate(record)
    assert any(
        "bounded metrics disagree on observed_metrics" in error
        for error in validate(
            record | {"observations": record["observations"] | {"metrics": []}}
        )
    )
    stages = record["stages"]
    wrong_stage = stages | {"saliency": stages["evaluation"]}
    assert validate(record | {"stages": wrong_stage})
    assert validate(record | {"stages": {}})
    assert validate(
        record | {"identity": result["identity"] | {"evidence_files": [{}]}}
    )
    assert validate(
        record
        | {"observations": record["observations"] | {"saliency_methods": ["invented"]}}
    )

    receipts = result["publication"]["published_artifacts"]
    metrics_receipt = next(
        item for item in receipts if item["kind"] == "bounded_metrics"
    )
    by_kind = {item["kind"]: item["reference"] for item in receipts}
    swapped = {
        by_kind["saliency_screenshot"]: by_kind["evaluation_screenshot"],
        by_kind["evaluation_screenshot"]: by_kind["saliency_screenshot"],
    }
    mislabeled = [
        item
        | {
            "kind": "saliency_screenshot"
            if item["kind"] == "evaluation_screenshot"
            else "evaluation_screenshot"
        }
        if item["reference"] in swapped
        else item
        for item in receipts
    ]
    mismatched = {
        key: stage
        | {"evidence_files": [swapped.get(ref, ref) for ref in stage["evidence_files"]]}
        for key, stage in stages.items()
    }
    assert validate(
        record
        | {
            "publication": record["publication"] | {"published_artifacts": mislabeled},
            "stages": mismatched,
        }
    )
    summary = publication_io_path(fixture["docs_dir"] / metrics_receipt["reference"])
    summary.write_bytes(b"changed")
    assert any("artifact integrity failed" in failure for failure in validate(record))


def test_publication_reports_preflight_failure_without_writing(
    monkeypatch, tmp_path, capsys
):
    def fail(*args, **kwargs):
        raise OSError("preflight unavailable")

    monkeypatch.setattr(user_site, "_run_site_checks", fail)
    assert (
        user_site.main(["--publish-run-manifest", str(tmp_path / "capture.json")]) == 1
    )
    assert "preflight unavailable" in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


@pytest.fixture
def isolated_site(tmp_path, monkeypatch):
    """Let the CLI derive every publication path from one isolated checkout."""
    for original in (Path(user_site.__file__), user_site.MOABB_SOURCE):
        copy = tmp_path / original.relative_to(user_site.ROOT)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, copy)
    spec = importlib.util.spec_from_file_location(
        "isolated_user_site", tmp_path / "scripts/dev/validate_user_site.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert tmp_path / "user_docs" == module.DOCS_DIR
    return module


def test_republication_rejects_yaml_damaged_after_preflight(
    publication_fixture, isolated_site, monkeypatch
):
    source = isolated_site.JsonDocument.read(isolated_site.MOABB_SOURCE)
    docs = isolated_site.DOCS_DIR
    first = next(iter(isolated_site.MOABB_CASES.values()))
    record = isolated_site.MANIFEST_DIR / f"{first['case_id']}.yml"
    page = docs / first["page"]
    previous = docs / "assets" / "evidence" / "previous.png"
    record.parent.mkdir(parents=True)
    previous.parent.mkdir(parents=True)
    record.write_bytes(b"status: original\n")
    page.write_bytes(b"previous case page")
    previous.write_bytes(b"previous evidence")

    def publish(**kwargs):
        result = _publish(publication_fixture)
        assert result["_created_asset_paths"]
        record.write_bytes(b"stages: [")
        return result

    monkeypatch.setattr(isolated_site, "publish_capture_manifest", publish)
    with (
        pytest.raises(yaml.YAMLError),
        isolated_site._write_moabb_cases(source, publication_fixture["manifest_path"]),
    ):
        pytest.fail("Damaged evidence was overwritten")

    assert record.read_bytes() == b"stages: ["
    assert page.read_bytes() == b"previous case page"
    assert previous.read_bytes() == b"previous evidence"
    assert {path for path in docs.rglob("*") if path.is_file()} == {
        record,
        page,
        previous,
    }


@pytest.mark.parametrize("failure", ["validation", "replace", "restore", "interrupt"])
def test_publication_cli_restores_pages_and_keeps_recovery_assets(
    publication_fixture, monkeypatch, failure, capsys, isolated_site
):
    fixture = publication_fixture
    docs = fixture["docs_dir"]
    records = docs / "case-studies" / "manifests"
    records.mkdir(parents=True)
    first = next(iter(isolated_site.MOABB_CASES.values()))
    record = records / f"{first['case_id']}.yml"
    record.write_bytes(b"status: original\r\n")
    page = docs / first["page"]
    monkeypatch.setattr(
        isolated_site, "publish_capture_manifest", lambda **_: _publish(fixture)
    )
    checks = iter(([], ["injected post-write validation failure"]))
    monkeypatch.setattr(
        isolated_site, "_run_site_checks", lambda *a, **kw: next(checks)
    )
    replace = os.replace

    def inject(src, dst):
        if dst == page and failure != "validation":
            if failure == "interrupt":
                replace(src, dst)
                raise KeyboardInterrupt
            raise OSError("replacement interrupted")
        if failure == "restore" and str(src).endswith(".publication-backup"):
            raise OSError("backup locked")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", inject)
    args = ["--publish-run-manifest", str(fixture["manifest_path"])]
    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            isolated_site.main(args)
    else:
        assert isolated_site.main(args) == 1
        expected = {
            "validation": "injected post-write validation failure",
            "replace": "replacement interrupted",
            "restore": "rollback failed",
        }
        assert expected[failure] in capsys.readouterr().out
    assert not page.exists()
    assets = list(publication_io_path(docs / "assets").rglob("*.png"))
    backups = list(records.glob("*.publication-backup"))
    if failure == "restore":
        assert backups and backups[0].read_bytes() == b"status: original\r\n"
        assert assets, "A published page may still reference these assets"
    else:
        assert record.read_bytes() == b"status: original\r\n"
        assert not backups and not assets
    assert not list(docs.rglob("*.publication-part"))


@pytest.mark.parametrize("interrupt", [False, True])
def test_sync_rejection_restores_registry_pages_and_case_records(
    tmp_path, monkeypatch, interrupt, capsys, isolated_site
):
    docs = tmp_path / "user_docs"
    manifests = docs / "case-studies" / "manifests"
    manifests.mkdir(parents=True)
    registry = docs / "assets" / "manifests" / "moabb-datasets-v1.json"
    registry.parent.mkdir(parents=True)
    registry.write_bytes(b"previous registry\r\n")
    page = docs / next(iter(isolated_site.MOABB_CASES.values()))["page"]
    page.write_bytes(b"previous case page\r\n")

    def reject_rendered_site(source, *, built_dir):
        assert registry.read_bytes() == isolated_site.MOABB_SOURCE.read_bytes()
        assert page.read_bytes() != b"previous case page\r\n"
        if interrupt:
            raise KeyboardInterrupt
        return ["rendered site failed validation"]

    monkeypatch.setattr(isolated_site, "_run_site_checks", reject_rendered_site)
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            isolated_site.main(["--sync-moabb"])
    else:
        assert isolated_site.main(["--sync-moabb"]) == 1
        assert "rendered site failed validation" in capsys.readouterr().out
    assert registry.read_bytes() == b"previous registry\r\n"
    assert page.read_bytes() == b"previous case page\r\n"
    assert {p for p in docs.rglob("*") if p.is_file()} == {registry, page}


def _validate_recording(cached, *, size, checksum, sha256):
    row = {
        "url": "https://example.com/source",
        "size_bytes": size,
        "checksum": checksum,
    }
    observed = {
        **row,
        "path": str(cached),
        "sha256": sha256,
        "expected_checksum": checksum,
    }
    _validate_source_files(
        [observed], [row], dataset_id="fixture", measurements=CaptureMeasurements()
    )


def test_website_rejects_source_digests_from_two_different_files(
    recording_replaced_on_read,
):
    cached, original, replacement = recording_replaced_on_read()
    checksum = {
        "algorithm": "md5",
        "value": hashlib.md5(replacement, usedforsecurity=False).hexdigest(),
    }
    with pytest.raises(EvidencePublicationError, match="source checksum changed"):
        _validate_recording(
            cached,
            size=len(original),
            checksum=checksum,
            sha256=hashlib.sha256(original).hexdigest(),
        )


def test_website_checks_size_against_the_bytes_that_were_hashed(
    recording_replaced_on_read,
):
    cached, original, replacement = recording_replaced_on_read(1, b"other bytes")
    digest = hashlib.sha256(replacement).hexdigest()
    checksum = {"algorithm": "sha256", "value": digest}
    with pytest.raises(EvidencePublicationError, match="source size does not match"):
        _validate_recording(
            cached, size=len(original), checksum=checksum, sha256=digest
        )


def test_publication_reads_each_input_once_per_review(publication_fixture, monkeypatch):
    fixture = publication_fixture
    row = fixture["capture"]["datasets"][0]
    root = fixture["manifest_path"].parent
    reads = {
        Path(row["exact_source"]["files"][0]["path"]): 0,
        root / row["execution"]["evidence_path"]: 0,
        **{root / stage["screenshot"]["path"]: 0 for stage in row["stages"].values()},
    }
    open_path = Path.open

    def count(path, mode="r", *args, **kwargs):
        if mode == "rb" and path in reads:
            reads[path] += 1
        return open_path(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count)
    for review in (1, 2):
        _publish(fixture)
        assert set(reads.values()) == {review}, reads


@pytest.mark.parametrize(
    "mutation",
    [
        "source",
        "screenshot",
        "duplicate",
        "unexpected_stage",
        "other_path",
        "replacement",
    ],
)
def test_publication_checks_each_execution_claim(
    publication_fixture, monkeypatch, mutation
):
    fixture = publication_fixture
    row = fixture["capture"]["datasets"][0]
    path = fixture["manifest_path"].parent / row["execution"]["evidence_path"]
    evidence = json.loads(path.read_bytes())
    source = evidence["source_artifacts"][0]
    original = Path(source["path"])
    other = original.with_suffix(".other")
    other.write_bytes(b"x" * original.stat().st_size)
    if mutation == "replacement":
        open_path = Path.open

        def replace(candidate, mode="r", *args, **kwargs):
            if candidate == path and mode == "rb" and other.exists():
                other.replace(original)
            return open_path(candidate, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", replace)
    else:
        if mutation == "other_path":
            source["path"] = str(other)
        elif mutation == "source":
            source["sha256"] = "0" * 64
        elif mutation == "duplicate":
            shots = evidence["screenshots"]
            shots.insert(0, shots[0] | {"sha256": "0" * 64})
        elif mutation == "unexpected_stage":
            shots = evidence["screenshots"]
            shots.append(shots[0] | {"stage": "import_review"})
        else:
            evidence["screenshots"][0]["sha256"] = "0" * 64
        path.write_text(json.dumps(evidence), encoding="utf-8")
        _rewrite_capture(fixture)
    with pytest.raises(EvidencePublicationError):
        _publish(fixture)
    assert not fixture["docs_dir"].exists()


def test_publication_rejects_unsupported_capture_checksum(publication_fixture):
    fixture = publication_fixture
    source = fixture["capture"]["datasets"][0]["exact_source"]["files"][0]
    source["expected_checksum"]["algorithm"] = "shake_128"
    _rewrite_capture(fixture)
    with pytest.raises(EvidencePublicationError, match="checksum algorithm"):
        _publish(fixture)


def test_publication_checks_the_actual_copy(publication_fixture, monkeypatch):
    copy = shutil.copyfile

    def corrupt(source, target):
        copy(source, target)
        if source.suffix == ".png":
            target.write_bytes(b"x" * target.stat().st_size)

    monkeypatch.setattr(shutil, "copyfile", corrupt)
    with pytest.raises(EvidencePublicationError, match="changed during publication"):
        _publish(publication_fixture)
    assert not any(
        path.is_file() for path in publication_fixture["docs_dir"].rglob("*")
    )
