from __future__ import annotations

import copy
import hashlib
import subprocess
from pathlib import Path

import pytest
from PIL import Image

import scripts.validation.run_chatpanel_ui_dpi_gate as dpi_gate
from scripts.validation import capture_artifacts as artifact_integrity
from scripts.validation.capture_artifacts import (
    source_identity_digest,
)
from scripts.validation.chatpanel_capture_contract import image_content_evidence
from scripts.validation.run_chatpanel_ui_dpi_gate import (
    DPI_CONTENT_SCREENSHOTS,
    FULL_WINDOW_DOCK_SCREENSHOTS,
    NARROW_CROP_SCREENSHOTS,
    REQUIRED_QT_SCALE_FACTORS,
    SELECTED_SCREENSHOTS,
    validate_cross_scale_records,
    validate_dpi_manifest,
)


def _gradient(size):
    return Image.linear_gradient("L").resize(size).convert("RGB")


def _payload(scale: float = 1.25) -> dict:
    """Selected subprocess output only. Full widget evidence is tested on real Qt."""

    def screen(filename, width, height=720, **values):
        size = [int(n * scale + 0.5) for n in (width, height)]
        if filename in DPI_CONTENT_SCREENSHOTS:
            values["render_content"] = image_content_evidence(
                _gradient(tuple(size)),
                required_regions={
                    "message_content": (0, 0, 200, 100),
                    "warning_or_error": (0, 110, 200, 100),
                    "confirmation_card": (0, 220, 200, 100),
                },
            )
        return {
            "file": filename,
            "logical_size": [width, height],
            "pixel_size": size,
            "failures": [],
            **values,
        }

    first, response = FULL_WINDOW_DOCK_SCREENSHOTS
    content = [
        screen(
            filename,
            width,
            capture_method="widget_grab",
            capture_device_pixel_ratio=scale,
            image_sha256=f"{width:064x}",
            message_kinds=["user", "error"],
            visible_messages=[
                {"text": "Review this setting."},
                {"text": "A warning needs review."},
            ],
            confirmation={
                "visible": True,
                "title": "Start training",
                "impact": "Starts a potentially long GPU or CPU job.",
            },
        )
        for width, filename in zip(
            (320, 420, 760), DPI_CONTENT_SCREENSHOTS, strict=True
        )
    ]
    return {
        "status": "passed",
        "failures": [],
        "configured_qt_scale_factor": f"{scale:g}",
        "observed_screen_device_pixel_ratio": scale,
        "source_fingerprint": "current-source",
        "capture_source": {"stable": True},
        "first_paint_320_contract": {
            "real_dock": screen(
                first,
                1024,
                760,
                surface="real_dock",
                real_main_window=True,
                real_qdockwidget=True,
                dock_visible=True,
                dock_floating=False,
                passed=True,
            )
        },
        "screens": [
            screen(
                response,
                1180,
                760,
                checks={
                    "real_main_window_visible": True,
                    "real_qdockwidget_visible": True,
                    "dock_is_not_floating": True,
                    "render_content_ready": True,
                },
            ),
            *(screen(name, 320) for name in NARROW_CROP_SCREENSHOTS),
            *content,
        ],
    }


def _source_identity() -> dict:
    identity = {
        "version": 3,
        "repo_root": str(dpi_gate.ROOT.resolve()),
        "branch": "test",
        "commit_sha": "a" * 40,
        "head_tree_sha": "b" * 40,
        "dirty": True,
        "dirty_digest": "c" * 64,
        "source_content_digest": "d" * 64,
        "untracked_source_count": 0,
        "excluded_generated_prefixes": ["artifacts/", "build/"],
        "excluded_local_paths": ["settings.json"],
        "included_file_policy": "test-source-policy",
        "error": "",
    }
    identity["source_digest"] = source_identity_digest(identity)
    return identity


def test_interrupted_publication_restores_the_last_capture(tmp_path, monkeypatch):
    destination = tmp_path / "current"
    destination.mkdir()
    previous = b'{"generator":"test","result":"last good"}'
    (destination / "evidence").write_bytes(previous)
    staged = tmp_path / "staging"
    staged.mkdir()
    (staged / "evidence").write_bytes(b'{"generator":"test","result":"fresh"}')
    rename = Path.replace

    def interrupt_install(path, target):
        if path == staged:
            raise KeyboardInterrupt
        return rename(path, target)

    monkeypatch.setattr(Path, "replace", interrupt_install)
    with pytest.raises(KeyboardInterrupt):
        artifact_integrity.replace_capture_directory(
            staged, destination, manifest="evidence"
        )
    assert (destination / "evidence").read_bytes() == previous
    assert set(tmp_path.iterdir()) == {staged, destination}


def test_unknown_destination_is_not_a_capture_even_if_filenames_overlap(tmp_path):
    output = tmp_path / "user"
    staged = tmp_path / "new"
    for directory in (output, staged):
        directory.mkdir()
        (directory / "README.md").write_text(directory.name)
    (staged / "dpi-gate.json").write_text("{}")
    with pytest.raises(ValueError, match="manifest"):
        artifact_integrity.replace_capture_directory(
            staged, output, manifest="dpi-gate.json"
        )
    assert (output / "README.md").read_text() == "user"


def test_default_dpi_evidence_uses_dev_artifact_namespace() -> None:
    assert (
        dpi_gate.ROOT / "build" / "dev-artifacts" / "chatpanel-dpi"
    ) == dpi_gate.DEFAULT_OUTPUT_DIR


def test_dpi_gate_covers_required_full_window_and_narrow_evidence() -> None:
    assert REQUIRED_QT_SCALE_FACTORS == (1.0, 1.25, 1.5)
    assert FULL_WINDOW_DOCK_SCREENSHOTS == (
        "first-paint-320-real-dock.png",
        "main-window-dock-420-response-visible.png",
    )
    assert NARROW_CROP_SCREENSHOTS == (
        "responsive-320-idle.png",
        "narrow-message-content-boundaries.png",
    )
    assert (
        *FULL_WINDOW_DOCK_SCREENSHOTS,
        *NARROW_CROP_SCREENSHOTS,
        *DPI_CONTENT_SCREENSHOTS,
    ) == SELECTED_SCREENSHOTS


def test_scale_record_reports_subprocess_and_observed_scale_failures():
    assert dpi_gate._scale_record(_payload(), 1.25, 0)["failures"] == []
    payload = _payload(1.0)
    payload["failures"] = ["damaged"]
    assert dpi_gate._scale_record(payload, 1.25, 17)["failures"] == [
        "focused ChatPanel capture failed",
        "configured QT scale factor does not match 1.25",
        "observed Qt device pixel ratio does not match 1.25",
        "capture subprocess exited with 17",
    ]


def test_scale_payload_requires_full_window_dock_and_narrow_records():
    payload = _payload()
    payload["screens"] = payload["screens"][:1]
    payload["first_paint_320_contract"] = {}
    failures = dpi_gate._scale_record(payload, 1.25, 0)["failures"]
    assert (
        "full-window dock evidence is missing: first-paint-320-real-dock.png"
        in failures
    )
    for name in NARROW_CROP_SCREENSHOTS:
        assert f"narrow crop evidence is missing: {name}" in failures


@pytest.mark.parametrize(
    "width, name", zip((320, 420, 760), DPI_CONTENT_SCREENSHOTS, strict=True)
)
def test_scale_record_checks_and_retains_the_same_observation(width, name):
    payload = _payload()
    screen = next(item for item in payload["screens"] if item["file"] == name)
    # A later valid duplicate must not conceal the earlier rejected observation.
    payload["screens"].append(copy.deepcopy(screen))
    screen["pixel_size"] = screen["logical_size"]
    screen["capture_device_pixel_ratio"] = 1.0
    screen["message_kinds"] = ["user"]
    screen["confirmation"]["visible"] = False

    record = dpi_gate._scale_record(payload, 1.25, 0)
    assert record["failures"] == [
        f"{name}: physical capture size does not reflect observed DPR",
        f"{name}: capture DPR does not match observed Qt DPR",
        f"{width}px DPI evidence has no warning/error message",
        f"{width}px DPI evidence confirmation card is missing",
    ]
    retained = next(
        item for item in record["dpi_content"] if item["source_file"] == name
    )
    assert retained["pixel_size"] == screen["logical_size"]
    assert retained["confirmation"]["visible"] is False


def test_cross_scale_gate_rejects_identical_capture_fingerprints() -> None:
    records = [
        {
            "scale": scale,
            "dpi_content": [
                {"source_file": name, "image_sha256": f"{index:064x}"}
                for index, name in enumerate(DPI_CONTENT_SCREENSHOTS)
            ],
        }
        for scale in REQUIRED_QT_SCALE_FACTORS
    ]

    failures = validate_cross_scale_records(records)

    assert len(failures) == len(DPI_CONTENT_SCREENSHOTS)
    assert all("fingerprint did not change" in failure for failure in failures)


@pytest.mark.parametrize(
    "field", ["configured_qt_scale_factor", "observed_screen_device_pixel_ratio"]
)
@pytest.mark.parametrize("invalid", ["nan", "inf", {}, None])
def test_nonfinite_or_invalid_scale_cannot_certify_a_capture(field, invalid):
    payload = _payload()
    payload[field] = invalid
    assert dpi_gate._scale_record(payload, 1.25, 0)["failures"]


def test_dpi_manifest_binds_source_environment_roles_and_hashes(
    monkeypatch,
    tmp_path: Path,
) -> None:
    def fake_capture(*, scale: float, output_dir: Path):
        payload = _payload(scale)
        payload["source_fingerprint"] = source_identity["source_digest"]
        output_dir.mkdir(parents=True)
        screens = [
            *payload["screens"],
            payload["first_paint_320_contract"]["real_dock"],
        ]
        for index, screen in enumerate(screens):
            filename = screen["file"]
            size = tuple(screen["pixel_size"])
            color = (35 + round(scale * 20), 70 + index, 105)
            path = output_dir / filename
            image = (
                _gradient(size)
                if filename in DPI_CONTENT_SCREENSHOTS
                else Image.new("RGB", size, color)
            )
            image.save(path)
            screen["image_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        return subprocess.CompletedProcess([], 0, "", ""), payload

    monkeypatch.setattr(dpi_gate, "_run_scale_capture", fake_capture)
    monkeypatch.setattr(dpi_gate.sys, "platform", "linux")
    source_identity = _source_identity()
    monkeypatch.setattr(
        dpi_gate,
        "collect_source_identity",
        lambda *_args, **_kwargs: dict(source_identity),
    )
    monkeypatch.setattr(
        artifact_integrity,
        "collect_source_identity",
        lambda *_args, **_kwargs: dict(source_identity),
    )
    output_dir = tmp_path / "dpi"

    older_backup = tmp_path / ".dpi-backup"
    older_backup.mkdir()
    (older_backup / "evidence").write_bytes(b"previously interrupted run")

    result = dpi_gate.run_dpi_gate(output_dir)

    assert (older_backup / "evidence").read_bytes() == b"previously interrupted run"

    assert result["status"] == "passed"
    assert result["generator"] == "scripts/validation/run_chatpanel_ui_dpi_gate.py"
    assert result["source_identity"]["commit_sha"]
    assert result["source_identity"]["head_tree_sha"]
    assert result["source_identity"]["source_digest"]
    assert isinstance(result["source_identity"]["dirty"], bool)
    assert result["capture_environment"]["required_scales"] == [1.0, 1.25, 1.5]
    assert result["claims"]
    assert result["limitations"]
    assert set(result["screenshots"]) == {
        f"scale-{round(scale * 100):03d}-{filename}"
        for scale in REQUIRED_QT_SCALE_FACTORS
        for filename in SELECTED_SCREENSHOTS
    }
    assert all(item["sha256"] for item in result["screenshots"].values())
    assert {
        record["scale"] for record in result["records"] if record["status"] == "passed"
    } == set(REQUIRED_QT_SCALE_FACTORS)
    assert all(record["full_window_dock"] for record in result["records"])
    assert all(record["narrow_crops"] for record in result["records"])

    def verify(payload):
        return validate_dpi_manifest(
            payload, output_dir=output_dir, current_source_identity=source_identity
        )

    ok, reason = verify(result)
    assert ok, reason

    for field, replacement, reason_text in (
        ("status", "failed", "status"),
        ("subprocess_returncode", False, "status"),
        ("subprocess_returncode", 0.0, "status"),
        ("scale", True, "scale"),
        ("observed_screen_device_pixel_ratio", True, "scale"),
        ("source_fingerprint", "0" * 64, "source"),
        ("configured_qt_scale_factor", "nan", "scale"),
        ("dpi_content", [{}] * len(DPI_CONTENT_SCREENSHOTS), "inventory"),
    ):
        tampered = copy.deepcopy(result)
        tampered["records"][0][field] = replacement
        ok, reason = verify(tampered)
        assert not ok and reason_text in reason.lower()

    for role, index in (
        ("full_window_dock", 0),
        ("full_window_dock", 1),
        ("narrow_crops", 0),
        ("dpi_content", 0),
    ):
        tampered = copy.deepcopy(result)
        tampered["records"][0][role][index]["image_sha256"] = "0" * 64
        ok, reason = verify(tampered)
        assert not ok and "fingerprint" in reason.lower(), (role, index)

    for role, field, replacement, reason_text in (
        ("dpi_content", "pixel_size", [1, 1], "dimensions"),
        ("dpi_content", "message_kinds", [], "message"),
        ("narrow_crops", "logical_size", [999, 99], "viewport"),
        ("narrow_crops", "logical_size", [320, True], "viewport"),
        ("full_window_dock", "logical_size", [], "logical size"),
    ):
        tampered = copy.deepcopy(result)
        tampered["records"][0][role][-1][field] = replacement
        ok, reason = verify(tampered)
        assert not ok and reason_text in reason.lower(), (role, field, reason)

    tampered = copy.deepcopy(result)
    content = tampered["records"][0]["dpi_content"][0]["render_content"]
    content["regions"]["message_content"]["pixel_count"] = 0
    ok, reason = verify(tampered)
    assert not ok and "not painted" in reason

    for key, field, value in (
        ("capture_scope", "selected_scales", [True, 1.25, 1.5]),
        ("capture_environment", "platform", "win32"),
        ("capture_environment", "selected_scales", [1.0]),
        ("capture_scope", "required_scales", []),
        ("capture_environment", "scale_variable", "OTHER"),
        (None, "claim_boundary", "approved by humans"),
    ):
        tampered = copy.deepcopy(result)
        target = tampered if key is None else tampered[key]
        target[field] = value
        ok, _ = verify(tampered)
        assert not ok, field

    # A plausible region count still has to match the actual pixels.
    tampered = copy.deepcopy(result)
    content = tampered["records"][1]["dpi_content"][1]["render_content"]
    content["regions"]["confirmation_card"]["color_count"] += 1
    ok, reason = verify(tampered)
    assert not ok and "pixel evidence mismatch" in reason, reason

    # A matching hash and dimensions do not prove the retained pixels were measured.
    tampered = copy.deepcopy(result)
    entry = tampered["records"][-1]["dpi_content"][-1]
    filename = f"scale-150-{entry['source_file']}"
    path = output_dir / filename
    original = path.read_bytes()
    Image.new("RGB", tuple(entry["pixel_size"]), "white").save(path)
    metadata = artifact_integrity.screenshot_manifest(output_dir, [filename])[filename]
    tampered["screenshots"][filename] = metadata
    entry["image_sha256"] = metadata["sha256"]
    ok, reason = verify(tampered)
    assert not ok and "pixel evidence mismatch" in reason and filename in reason, reason
    path.write_bytes(original)

    first = output_dir / next(iter(result["screenshots"]))
    first.write_bytes(b"tampered")
    ok, reason = verify(result)
    assert ok is False
    assert "metadata/hash mismatch" in reason
