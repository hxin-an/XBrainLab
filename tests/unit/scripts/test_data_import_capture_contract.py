from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from PIL import Image

import scripts.validation.capture_data_import_wizard_steps as capture_script
from scripts.validation.app_polish_capture_contract import SCHEMA_VERSION
from scripts.validation.capture_artifacts import (
    ROOT,
    source_identity_digest,
    write_capture_manifest,
)
from scripts.validation.data_import_capture_contract import (
    MANIFEST_NAME,
    build_data_import_capture_manifest,
    load_data_import_capture_manifest,
    validate_data_import_capture_manifest,
)


def _source_identity():
    identity = {
        "version": 3,
        "repo_root": str(ROOT.resolve()),
        "branch": "test/data-import-capture-contract",
        "commit_sha": "1" * 40,
        "head_tree_sha": "2" * 40,
        "dirty": False,
        "dirty_digest": "3" * 64,
        "source_content_digest": "4" * 64,
        "untracked_source_count": 0,
        "excluded_generated_prefixes": ["artifacts/", "build/"],
        "excluded_local_paths": ["settings.json"],
        "included_file_policy": "all-non-generated-tracked-and-untracked-files",
        "error": "",
    }
    identity["source_digest"] = source_identity_digest(identity)
    return identity


def _payload(tmp_path):
    filenames = ("01-choose-eeg-data.png", "05-review-and-import.png")
    for index, filename in enumerate(filenames):
        Image.new("RGB", (80 + index, 60), (35, 70, 105)).save(tmp_path / filename)
    identity = _source_identity()
    payload = build_data_import_capture_manifest(
        tmp_path,
        expected_surfaces=filenames,
        selected_surfaces=filenames,
        source_identity=identity,
        source_identity_at_start=identity,
        capture_started_at=datetime(2026, 7, 18, 4, 0, tzinfo=UTC),
        generated_at=datetime(2026, 7, 18, 4, 1, tzinfo=UTC),
        qt_platform="xcb",
        session_id="test-session",
    )
    return payload, identity, filenames


def test_data_import_manifest_binds_complete_capture_to_source_and_environment(
    tmp_path,
) -> None:
    payload, identity, filenames = _payload(tmp_path)

    ok, reason = validate_data_import_capture_manifest(
        payload,
        output_dir=tmp_path,
        expected_surfaces=filenames,
        now=datetime(2026, 7, 18, 4, 1, tzinfo=UTC),
        refresh_source_identity=False,
        current_source_identity=identity,
    )

    assert ok is True, reason
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["source_identity"]["branch"]
    assert payload["source_identity"]["commit_sha"]
    assert payload["source_identity"]["dirty_digest"]
    assert payload["capture_environment"]["qt_platform"] == "xcb"
    assert payload["capture_scope"]["complete"] is True
    assert payload["capture_session"]["session_id"] == "test-session"


@pytest.mark.parametrize(
    ("damage", "diagnostic"),
    [("future clock", "future"), ("truthy complete", "completeness")],
)
def test_data_import_rejects_invalid_capture_claims(tmp_path, damage, diagnostic):
    payload, identity, filenames = _payload(tmp_path)
    now = datetime(2026, 7, 18, 4, 1, tzinfo=UTC)
    if damage == "future clock":
        now = now.replace(day=17)
    else:
        payload["capture_scope"]["complete"] = "false"
    ok, reason = validate_data_import_capture_manifest(
        payload,
        output_dir=tmp_path,
        expected_surfaces=filenames,
        now=now,
        refresh_source_identity=False,
        current_source_identity=identity,
    )
    assert not ok
    assert diagnostic in reason


def test_data_import_manifest_uses_content_freshness_and_rejects_tampered_completion(
    tmp_path,
) -> None:
    payload, identity, filenames = _payload(tmp_path)
    same_content = deepcopy(identity)
    same_content["branch"] = f"{identity['branch']}-different"
    same_content["commit_sha"] = "a" * 40
    same_content["head_tree_sha"] = "b" * 40
    same_content["dirty"] = not bool(identity["dirty"])
    same_content["dirty_digest"] = "c" * 64
    same_content["source_digest"] = "d" * 64

    ok, reason = validate_data_import_capture_manifest(
        payload,
        output_dir=tmp_path,
        expected_surfaces=filenames,
        now=datetime(2026, 7, 18, 4, 1, tzinfo=UTC),
        refresh_source_identity=False,
        current_source_identity=same_content,
    )
    assert ok is True, reason

    stale_content = deepcopy(identity)
    stale_content["source_content_digest"] = "0" * 64
    ok, reason = validate_data_import_capture_manifest(
        payload,
        output_dir=tmp_path,
        expected_surfaces=filenames,
        now=datetime(2026, 7, 18, 4, 1, tzinfo=UTC),
        refresh_source_identity=False,
        current_source_identity=stale_content,
    )
    assert ok is False
    assert "stale (source_content_digest)" in reason.lower()

    payload["capture_session"]["source_digest_at_completion"] = "0" * 64
    ok, reason = validate_data_import_capture_manifest(
        payload,
        output_dir=tmp_path,
        expected_surfaces=filenames,
        now=datetime(2026, 7, 18, 4, 1, tzinfo=UTC),
        refresh_source_identity=False,
        current_source_identity=identity,
    )
    assert ok is False
    assert "capture completion" in reason.lower()


def test_data_import_manifest_writer_publishes_manifest_atomically(tmp_path) -> None:
    payload, _identity, _filenames = _payload(tmp_path)

    write_capture_manifest(tmp_path / MANIFEST_NAME, payload)

    assert (tmp_path / MANIFEST_NAME).is_file()
    with pytest.raises(TypeError):
        write_capture_manifest(tmp_path / MANIFEST_NAME, {"bad": object()})
    assert not list(tmp_path.glob(f".{MANIFEST_NAME}.*"))
    assert load_data_import_capture_manifest(tmp_path) == payload


def test_data_import_manifest_rejects_source_mutation_during_capture(tmp_path) -> None:
    _payload_value, identity, filenames = _payload(tmp_path)
    changed_at_start = deepcopy(identity)
    changed_at_start["source_digest"] = "0" * 64

    with pytest.raises(RuntimeError, match="source changed"):
        build_data_import_capture_manifest(
            tmp_path,
            expected_surfaces=filenames,
            selected_surfaces=filenames,
            source_identity=identity,
            source_identity_at_start=changed_at_start,
            capture_started_at=datetime(2026, 7, 18, 4, 0, tzinfo=UTC),
            generated_at=datetime(2026, 7, 18, 4, 1, tzinfo=UTC),
            qt_platform="xcb",
            session_id="changed-source",
        )


def test_data_import_publication_replaces_manifest_after_every_png(
    monkeypatch,
    tmp_path,
) -> None:
    staging_dir = tmp_path / "staging"
    output_dir = tmp_path / "canonical"
    staging_dir.mkdir()
    filenames = ["01-choose-eeg-data.png", "05-review-and-import.png"]
    for filename in filenames:
        Image.new("RGB", (20, 12), (40, 80, 120)).save(staging_dir / filename)
    (staging_dir / MANIFEST_NAME).write_text("{}\n", encoding="utf-8")
    replaced: list[str] = []
    original_replace = type(staging_dir).replace

    def tracking_replace(source, target):
        if source.name == MANIFEST_NAME:
            assert all((output_dir / filename).is_file() for filename in filenames)
        replaced.append(source.name)
        return original_replace(source, target)

    monkeypatch.setattr(type(staging_dir), "replace", tracking_replace)

    capture_script._publish_capture(
        staging_dir,
        output_dir,
        selected_surfaces=filenames,
    )

    assert replaced == [*filenames, MANIFEST_NAME]
    assert (output_dir / MANIFEST_NAME).is_file()


def test_validate_only_returns_nonzero_for_stale_source_evidence(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(
        capture_script,
        "load_data_import_capture_manifest",
        lambda _output_dir: {"schema_version": SCHEMA_VERSION},
    )
    monkeypatch.setattr(
        capture_script,
        "validate_data_import_capture_manifest",
        lambda *_args, **_kwargs: (
            False,
            "Data Import capture source identity is stale (branch).",
        ),
    )

    result = capture_script.main(["--output-dir", str(tmp_path), "--validate-only"])

    assert result == 1
