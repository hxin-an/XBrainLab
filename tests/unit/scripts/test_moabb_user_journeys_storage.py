from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts.dev.evidence_io import write_json_atomic
from scripts.validation.moabb_ui_evidence import cli as capture
from scripts.validation.moabb_user_journeys.registry import load_registry
from scripts.validation.moabb_user_journeys.storage import (
    build_plan,
    load_validated_plan,
    validate_cached_file,
    validate_plan_cache,
)


@pytest.mark.usefixtures("moabb_disk")
def test_plan_is_no_download_serial_and_below_cap(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "scripts.validation.moabb_user_journeys.storage.REPO_ROOT", tmp_path
    )

    path = tmp_path / "plan.json"
    assert capture.main(["--write-plan", "--plan", str(path)]) == 0
    plan = json.loads(path.read_text(encoding="utf-8"))
    with pytest.raises(FileNotFoundError, match="Cached dataset file is missing"):
        capture.main(["--run-id", "check", "--plan", str(path)])

    assert list(tmp_path.iterdir()) == [path]
    assert plan["validated"] is True
    assert plan["serial_downloads"] is True
    assert plan["expected_download_bytes"] == 979_833_042
    assert plan["expected_download_bytes"] <= plan["max_download_bytes"]
    assert plan["expected_download_bytes"] < 1024**3
    assert all(
        Path(item["cache_path"]).is_relative_to(Path(plan["data_root"]))
        for item in plan["files"]
    )


def test_plan_rechecks_disk_headroom_before_reading_cached_files(tmp_path, moabb_disk):
    moabb_disk.free = 979_833_042 + 2 * 1024**3
    path = tmp_path / "plan.json"
    assert capture.main(["--write-plan", "--plan", str(path)]) == 0

    moabb_disk.free -= 1
    output = tmp_path / "capture"
    with pytest.raises(OSError, match=r"Insufficient .* free space"):
        capture.main(
            ["--run-id", "check", "--plan", str(path), "--output-dir", str(output)]
        )
    assert not output.exists()


@pytest.mark.usefixtures("moabb_disk")
def test_plan_binds_the_registry_that_was_validated(tmp_path, monkeypatch):
    from scripts.validation.moabb_user_journeys import registry

    path = tmp_path / "registry.json"
    original = registry.DEFAULT_REGISTRY_PATH.read_bytes()
    path.write_bytes(original)
    validate = registry.validate_registry

    def swap_after_validation(payload, *, repo_root):
        validate(payload, repo_root=repo_root)
        path.write_bytes(b"{}")

    monkeypatch.setattr(registry, "validate_registry", swap_after_validation)
    output = tmp_path / "plan.json"
    assert (
        capture.main(["--registry", str(path), "--write-plan", "--plan", str(output)])
        == 0
    )
    assert (
        json.loads(output.read_bytes())["registry_sha256"]
        == hashlib.sha256(original).hexdigest()
    )


@pytest.mark.parametrize(
    ("field", "invalid"),
    [("expected_download_bytes", 0), ("serial_downloads", 1), ("validated", 1)],
)
@pytest.mark.usefixtures("moabb_disk")
def test_written_plan_fails_closed_after_tampering(
    tmp_path: Path, field, invalid
) -> None:
    registry = load_registry()
    plan = build_plan(registry)
    plan[field] = invalid
    path = tmp_path / "plan.json"
    write_json_atomic(path, plan)

    with pytest.raises(ValueError, match=field):
        load_validated_plan(path, registry=registry)


@pytest.mark.usefixtures("moabb_disk")
def test_mutating_a_plan_cannot_rewrite_the_next_plan():
    registry = load_registry()
    plan = build_plan(registry)
    plan["moabb_release"]["commit"] = "0" * 40
    plan["files"][0]["checksum"]["value"] = "0" * 64
    assert build_plan(registry)["plan_id"] == plan["plan_id"]


@pytest.mark.parametrize("changed", ["registry", "cache"])
@pytest.mark.usefixtures("moabb_disk")
def test_capture_rejects_source_change_before_writing_manifest(
    tmp_path, monkeypatch, changed
):
    from scripts.validation.moabb_ui_evidence import capture as renderer

    registry = load_registry()
    path = tmp_path / "registry.json"
    path.write_bytes(registry.content)
    target = tmp_path / "captured"
    plan = build_plan(registry)
    cache = {}
    for item in plan["files"]:
        cache.setdefault(item["dataset_id"], []).append({"path": item["cache_path"]})

    def change_registry(*args, **kwargs):
        path.write_bytes(b"{}")
        return {}

    monkeypatch.setattr(renderer, "collect_source_identity", lambda *a, **kw: {})
    monkeypatch.setattr(renderer, "_capture_import_review", change_registry)
    if changed == "cache":
        cache[plan["dataset_ids"][0]].reverse()
    reason = (
        "registry changed during capture"
        if changed == "registry"
        else "cache no longer matches dataset"
    )
    with pytest.raises(ValueError, match=reason):
        renderer.capture_all_datasets(
            app=None,
            registry=registry.payload,
            registry_path=path,
            plan=plan,
            cache=cache,
            output_dir=target,
            run_id="captured",
            profile="smoke",
            mode="import-review",
            confirm_resource_plan=False,
        )
    assert not (target / "qt-capture-manifest.json").exists()


@pytest.mark.parametrize(
    ("content", "error", "message"),
    [
        (b"abc", None, ""),
        (None, FileNotFoundError, "Cached dataset file is missing"),
        (b"abcd", ValueError, "Cached size mismatch"),
        (b"xyz", ValueError, "Checksum mismatch"),
    ],
    ids=["valid", "missing", "wrong-size", "wrong-checksum"],
)
def test_cache_validation_requires_exact_existing_bytes(
    tmp_path: Path, content: bytes | None, error, message: str
) -> None:
    path = tmp_path / "source.edf"
    if content is not None:
        path.write_bytes(content)
    digest = hashlib.sha256(b"abc").hexdigest()
    plan = {
        "files": [
            {
                "dataset_id": "first",
                "cache_path": str(path),
                "url": "https://physionet.org/files/example.edf",
                "size_bytes": 3,
                "checksum": {"algorithm": "sha256", "value": digest},
            }
        ],
    }

    if error is not None:
        with pytest.raises(error, match=message):
            validate_plan_cache(plan)
    else:
        plan["files"].append({**plan["files"][0], "dataset_id": "second"})
        verified = validate_plan_cache(plan)
        assert verified["first"] == verified["second"]
        assert len(verified["first"]) == 1
        assert verified["first"][0]["sha256"] == digest
        assert verified["first"][0]["path"] == str(path.resolve())
    assert path.read_bytes() == content if content is not None else not path.exists()


@pytest.mark.parametrize("run_id", ["../escape", ".", "nested/run"])
def test_capture_rejects_unsafe_run_ids_before_loading_files(run_id):
    with pytest.raises(ValueError, match="run-id"):
        capture.main(["--run-id", run_id])


def test_plan_cannot_overwrite_a_capture_request():
    with pytest.raises(SystemExit) as exc:
        capture.main(["--write-plan", "--run-id", "review"])
    assert exc.value.code == 2


@pytest.mark.parametrize("algorithm", ["md5", "sha256"])
def test_published_file_digest_matches_the_bytes_that_passed_source_verification(
    recording_replaced_on_read, algorithm
):
    cached, original, _replacement = recording_replaced_on_read()
    checked = validate_cached_file(
        {
            "cache_path": str(cached),
            "url": "fixture",
            "size_bytes": len(original),
            "checksum": {
                "algorithm": algorithm,
                "value": hashlib.new(algorithm, original).hexdigest(),
            },
        }
    )
    assert checked["sha256"] == hashlib.sha256(original).hexdigest()


def test_source_size_must_match_the_bytes_that_were_hashed(recording_replaced_on_read):
    cached, original, replacement = recording_replaced_on_read(1, b"other bytes")
    with pytest.raises(ValueError, match="Cached size mismatch"):
        validate_cached_file(
            {
                "cache_path": str(cached),
                "url": "fixture",
                "size_bytes": len(original),
                "checksum": {
                    "algorithm": "sha256",
                    "value": hashlib.sha256(replacement).hexdigest(),
                },
            }
        )


@pytest.mark.usefixtures("moabb_disk")
def test_files_only_checks_the_entire_cache_without_starting_qt(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        "scripts.validation.moabb_user_journeys.storage.REPO_ROOT", tmp_path
    )
    registry = load_registry().payload
    cached = tmp_path / "build/moabb-data"
    paths = []
    for dataset in registry["datasets"]:
        for item in dataset["files"]:
            path = cached / item["relative_path"]
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"x")
            paths.append(path)
            item.update(
                size_bytes=1,
                checksum={
                    "algorithm": "sha256",
                    "value": hashlib.sha256(b"x").hexdigest(),
                },
            )
    source = tmp_path / "registry.json"
    write_json_atomic(source, registry)
    args = ["--registry", str(source), "--plan", str(tmp_path / "plan.json")]
    assert capture.main([*args, "--write-plan"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert capture.main([*args, "--files-only"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "validated"
    assert summary["plan_id"] == plan["plan_id"]
    assert summary["file_count"] == len(paths)
    assert list((tmp_path / "build").iterdir()) == [cached]
    paths[-1].write_bytes(b"z")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        capture.main([*args, "--files-only"])
