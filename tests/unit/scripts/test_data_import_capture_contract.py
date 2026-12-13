from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from PIL import Image

import scripts.validation.capture_data_import_wizard_steps as capture_script
from scripts.validation import capture_artifacts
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


@pytest.fixture
def wizard_capture(monkeypatch, tmp_path):
    """Substitute Git and Xvfb only, keeping the real manifest and disk operations."""
    identity = _source_identity()

    def current_source(_root, *, refresh):
        return dict(identity)

    def capture(specs, staging):
        for index, spec in enumerate(specs):
            path = staging / spec.filename
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", spec.expected_size, (35, 70, index)).save(path)

    monkeypatch.setattr(capture_script, "collect_source_identity", current_source)
    monkeypatch.setattr(capture_artifacts, "collect_source_identity", current_source)
    monkeypatch.setattr(capture_script, "_capture_specs_in_process", capture)

    def capture_all(staging, source_digest):
        assert source_digest == identity["source_digest"]
        for family in capture_script.CAPTURE_FAMILIES.values():
            capture(family, staging)

    monkeypatch.setattr(
        capture_script, "_capture_specs_in_isolated_processes", capture_all
    )
    monkeypatch.setattr(capture_script.QApplication, "platformName", lambda: "xcb")
    return tmp_path / "canonical", identity


def test_capture_never_replaces_a_regular_file(wizard_capture):
    output, _identity = wizard_capture
    output.write_bytes(b"unrelated")

    with pytest.raises(SystemExit) as error:
        capture_script.main(["--output-dir", str(output)])

    assert error.value.code == 2
    assert output.read_bytes() == b"unrelated"


@pytest.mark.parametrize(
    "modes",
    [
        ["--capture-family", "placement", "--validate-only"],
        ["--only", "01-choose-eeg-data.png", "--validate-only"],
        ["--capture-family", "placement", "--only", "01-choose-eeg-data.png"],
    ],
)
def test_conflicting_capture_modes_never_write_even_in_child(
    wizard_capture, monkeypatch, modes
):
    output, _identity = wizard_capture
    monkeypatch.setenv("XBRAINLAB_WIZARD_SOURCE_DIGEST", _identity["source_digest"])
    with pytest.raises(SystemExit) as error:
        capture_script.main(["--output-dir", str(output), *modes])
    assert error.value.code == 2
    assert not output.exists()


def test_only_placement_child_can_capture_the_placement_batch(
    wizard_capture, monkeypatch
):
    output, _identity = wizard_capture
    args = ["--output-dir", str(output), "--capture-family", "placement"]
    monkeypatch.delenv("XBRAINLAB_WIZARD_SOURCE_DIGEST", raising=False)
    with pytest.raises(SystemExit) as error:
        capture_script.main(args)
    assert error.value.code == 2
    assert not output.exists()

    monkeypatch.setenv("XBRAINLAB_WIZARD_SOURCE_DIGEST", _identity["source_digest"])
    assert capture_script.main(args) == 0
    assert {
        p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()
    } == set(capture_script.PLACEMENT_MODE_SCREENSHOTS.values())


def test_only_preserves_earlier_batches_and_publishes_manifest_last(
    monkeypatch, wizard_capture
):
    output, _identity = wizard_capture
    output.mkdir()
    earlier = output / "03-review-metadata.png"
    earlier.write_bytes(b"previous batch")
    first, last = "01-choose-eeg-data.png", "05-review-and-import.png"
    rename = type(output).replace

    published = []

    def track_manifest(source, target):
        if target == output / MANIFEST_NAME:
            published.append({p.name for p in output.glob("*.png")})
        return rename(source, target)

    monkeypatch.setattr(type(output), "replace", track_manifest)
    args = ["--output-dir", str(output)]
    assert capture_script.main([*args, "--only", first, "--only", last]) == 0
    assert published == [{first, last, earlier.name}]
    assert earlier.read_bytes() == b"previous batch"
    assert set(load_data_import_capture_manifest(output)["screenshots"]) == {
        first,
        last,
    }
    assert capture_script.main([*args, "--validate-only"]) == 1


@pytest.mark.parametrize(
    "relative", ["research.csv", "nested/recording.fif", "notes.png"]
)
def test_full_capture_does_not_erase_unrelated_files(wizard_capture, relative):
    output, _identity = wizard_capture
    args = ["--output-dir", str(output)]
    assert capture_script.main(args) == 0
    old = (output / MANIFEST_NAME).read_bytes()
    unrelated = output / relative
    unrelated.parent.mkdir(exist_ok=True)
    unrelated.write_bytes(b"keep this file")
    with pytest.raises(ValueError, match="unrelated"):
        capture_script.main(args)
    assert unrelated.read_bytes() == b"keep this file"
    assert (output / MANIFEST_NAME).read_bytes() == old


def test_replacing_manifest_during_publication_retains_moved_capture(
    wizard_capture, monkeypatch
):
    output, _identity = wizard_capture
    args = ["--output-dir", str(output)]
    assert capture_script.main(args) == 0
    rename = type(output).replace
    swapped = b'{"generator":"other"}'

    def swap_manifest(source, target):
        if source == output:
            (output / MANIFEST_NAME).write_bytes(swapped)
        return rename(source, target)

    monkeypatch.setattr(type(output), "replace", swap_manifest)
    with pytest.raises(ValueError, match="generator"):
        capture_script.main(args)
    assert (output / MANIFEST_NAME).read_bytes() == swapped


@pytest.mark.parametrize("interrupted", [False, True])
def test_complete_capture_preserves_siblings_and_recovers_previous_output(
    wizard_capture, monkeypatch, interrupted
):
    output, _identity = wizard_capture
    assert capture_script.main(["--output-dir", str(output)]) == 0
    original = (output / MANIFEST_NAME).read_bytes()
    (output / "01-choose-eeg-data.png").write_bytes(b"old")
    siblings = [
        output.with_name(f".canonical-{suffix}") for suffix in ("backup", "publish")
    ]
    for sibling in siblings:
        sibling.mkdir()
        (sibling / "sentinel").write_bytes(b"unrelated")

    args = ["--output-dir", str(output)]
    if interrupted:
        rename = type(output).replace

        def interrupt_install(source, target):
            if target == output and source.name != "previous":
                raise KeyboardInterrupt
            return rename(source, target)

        monkeypatch.setattr(type(output), "replace", interrupt_install)
        with pytest.raises(KeyboardInterrupt):
            capture_script.main(args)
        assert (output / "01-choose-eeg-data.png").read_bytes() == b"old"
        assert (output / MANIFEST_NAME).read_bytes() == original
    else:
        assert capture_script.main(args) == 0
        assert capture_script.main([*args, "--validate-only"]) == 0
        manifest = load_data_import_capture_manifest(output)
        assert {
            p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()
        } == {
            MANIFEST_NAME,
            *manifest["screenshots"],
            *capture_script.PLACEMENT_MODE_SCREENSHOTS.values(),
        }
    for sibling in siblings:
        assert (sibling / "sentinel").read_bytes() == b"unrelated"


def test_validate_only_returns_nonzero_for_stale_source_evidence(
    wizard_capture, capsys
):
    output, identity = wizard_capture
    args = ["--output-dir", str(output)]
    assert capture_script.main(args) == 0
    identity["source_content_digest"] = "a" * 64
    identity["source_digest"] = source_identity_digest(identity)

    assert capture_script.main([*args, "--validate-only"]) == 1
    assert "stale (source_content_digest)" in capsys.readouterr().err


@pytest.mark.parametrize(
    "change",
    [
        "offscreen",
        "canonical_size",
        "placement_size",
        "canonical_format",
        "placement_format",
    ],
)
def test_validate_only_rejects_evidence_inconsistent_with_the_capture(
    wizard_capture, change
):
    output, _identity = wizard_capture
    args = ["--output-dir", str(output)]
    assert capture_script.main(args) == 0
    manifest = load_data_import_capture_manifest(output)
    if change == "offscreen":
        manifest["capture_environment"]["qt_platform"] = "offscreen"
    else:
        key = (
            "screenshots"
            if change.startswith("canonical")
            else "placement_mode_screenshots"
        )
        metadata = next(iter(manifest[key].values()))
        filename = metadata["path"]
        path = output / filename
        if change.endswith("_size"):
            Image.new("RGB", (8, 8), "#eeeeee").save(path)
        else:
            Image.new("RGB", tuple(metadata["dimensions"]), "#eeeeee").save(
                path, format="JPEG"
            )
        metadata.update(
            capture_artifacts.inspect_screenshot_artifact(path), path=filename
        )
    write_capture_manifest(output / MANIFEST_NAME, manifest)
    assert capture_script.main([*args, "--validate-only"]) == 1


@pytest.mark.parametrize("when", ["before", "after"])
def test_isolated_family_rejects_source_drift(wizard_capture, monkeypatch, when):
    output, identity = wizard_capture
    monkeypatch.setenv("XBRAINLAB_WIZARD_SOURCE_DIGEST", identity["source_digest"])

    def change(*args):
        identity["source_digest"] = "a" * 64

    if when == "before":
        change()
    monkeypatch.setattr(capture_script, "_capture_specs_in_process", change)
    with pytest.raises(RuntimeError, match="source changed"):
        capture_script.main(["--capture-family", "labels", "--output-dir", str(output)])
    assert not output.exists()


@pytest.mark.parametrize("damage", ["tampered", "missing_at_binding"])
def test_placement_evidence_is_bound_and_verified_by_both_commands(
    wizard_capture, monkeypatch, damage
):
    output, identity = wizard_capture
    args = ["--output-dir", str(output)]
    if damage == "missing_at_binding":
        capture = capture_script._capture_specs_in_isolated_processes

        def missing(staging, digest):
            capture(staging, digest)
            (staging / capture_script.PLACEMENT_SPECS[0].filename).unlink()

        monkeypatch.setattr(
            capture_script, "_capture_specs_in_isolated_processes", missing
        )
        with pytest.raises(RuntimeError, match="unreadable"):
            capture_script.main(args)
        assert not output.exists()
        return
    assert capture_script.main(args) == 0
    manifest = load_data_import_capture_manifest(output)
    assert (
        manifest["generator"]
        == "scripts/validation/capture_data_import_wizard_steps.py"
    )
    assert manifest["source_identity"] == identity
    assert manifest["claims"] and manifest["limitations"]
    assert manifest["capture_environment"]["virtual_screen"] == [1600, 1400]
    assert manifest["capture_environment"]["scale_factor"]
    modes = manifest["placement_mode_screenshots"]
    assert set(modes) == {"eeg_event", "time_field", "interval", "event_code"}
    assert all(
        entry["path"].startswith("match-label-placement-modes/") and entry["sha256"]
        for entry in modes.values()
    )
    assert capture_script.main([*args, "--validate-only"]) == 0
    (output / modes["eeg_event"]["path"]).write_bytes(b"tampered")
    assert capture_script.main([*args, "--validate-only"]) == 1
