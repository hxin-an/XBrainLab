from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts.dev.evidence_io import write_json_atomic
from scripts.validation.moabb_ui_evidence import cli as capture
from scripts.validation.moabb_user_journeys import cli as journeys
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
    assert journeys.main(["plan", "--output", str(path)]) == 0
    plan = json.loads(path.read_text(encoding="utf-8"))
    with pytest.raises(FileNotFoundError, match="Cached dataset file is missing"):
        journeys.main(["validate", "--plan", str(path), "--files-only"])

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
    assert journeys.main(["plan", "--output", str(path)]) == 0

    moabb_disk.free -= 1
    receipt = tmp_path / "receipt.json"
    with pytest.raises(OSError, match=r"Insufficient .* free space"):
        journeys.main(
            ["validate", "--plan", str(path), "--files-only", "--output", str(receipt)]
        )
    assert not receipt.exists()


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
        journeys.main(["--registry", str(path), "plan", "--output", str(output)]) == 0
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


@pytest.mark.usefixtures("moabb_disk")
def test_capture_rejects_registry_change_before_writing_manifest(tmp_path, monkeypatch):
    from scripts.validation.moabb_ui_evidence import capture as renderer

    registry = load_registry()
    path = tmp_path / "registry.json"
    path.write_bytes(registry.content)
    target = tmp_path / "captured"

    def change_registry(*args, **kwargs):
        path.write_bytes(b"{}")
        return {}

    monkeypatch.setattr(renderer, "collect_source_identity", lambda *a, **kw: {})
    monkeypatch.setattr(renderer, "_capture_import_review", change_registry)
    with pytest.raises(ValueError, match="registry changed during capture"):
        renderer.capture_all_datasets(
            app=None,
            registry=registry.payload,
            registry_path=path,
            plan=build_plan(registry),
            cache={},
            output_dir=target,
            run_id="captured",
            profile="smoke",
            mode="import-review",
            confirm_resource_plan=False,
        )
    assert not (target / "qt-capture-manifest.json").exists()


def test_atomic_json_is_valid_and_complete(tmp_path: Path) -> None:
    path = tmp_path / "receipt.json"
    write_json_atomic(path, {"serial": True, "count": 3})

    assert json.loads(path.read_text(encoding="utf-8")) == {
        "count": 3,
        "serial": True,
    }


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
        "plan_id": "selected-plan",
        "registry_sha256": "registry-digest",
        "files": [
            {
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
        receipt = validate_plan_cache(plan)
        assert receipt["plan_id"] == plan["plan_id"]
        assert receipt["registry_sha256"] == plan["registry_sha256"]
        assert receipt["files"][0]["sha256"] == digest
        assert receipt["files"][0]["path"] == str(path.resolve())
    assert path.read_bytes() == content if content is not None else not path.exists()


@pytest.mark.parametrize("run_id", ["../escape", ".", "nested/run"])
def test_capture_rejects_unsafe_run_ids_before_loading_files(run_id):
    with pytest.raises(ValueError, match="run-id"):
        capture.main(["--run-id", run_id])


def test_one_time_fetch_command_is_not_available() -> None:
    parser = journeys.build_parser()

    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["fetch"])

    assert exc.value.code == 2
    assert "fetch" not in parser.format_help()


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
