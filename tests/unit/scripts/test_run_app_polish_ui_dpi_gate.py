from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from scripts.validation.run_app_polish_ui_dpi_gate import (
    DPI_APP_POLISH_SURFACES,
    REQUIRED_SCALE_FACTORS,
    _capture_scale,
    build_dpi_gate_manifest,
    validate_dpi_gate_manifest,
)


def _capture(scale: float) -> dict[str, object]:
    return {
        "requested_scale_factor": scale,
        "observed_device_pixel_ratio": scale,
        "platform_system": "Windows",
        "qt_platform": "windows",
        "evidence_path": (f"scale-{round(scale * 100):03d}/app-polish-evidence.json"),
        "evidence_valid": True,
        "selected_surfaces": list(DPI_APP_POLISH_SURFACES),
    }


def test_dpi_gate_requires_exact_windows_100_125_150_matrix():
    assert REQUIRED_SCALE_FACTORS == (1.0, 1.25, 1.5)
    payload = build_dpi_gate_manifest(
        captures=[_capture(scale) for scale in REQUIRED_SCALE_FACTORS],
        source_identity={"source_digest": "a" * 64},
    )

    ok, reason = validate_dpi_gate_manifest(
        payload,
        expected_source_digest="a" * 64,
    )

    assert ok, reason


@pytest.mark.parametrize(
    "field", ["requested_scale_factor", "observed_device_pixel_ratio"]
)
@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), float("-inf"), "NaN", True, 10**400]
)
def test_dpi_gate_rejects_invalid_scale_from_json(field, value):
    payload = build_dpi_gate_manifest(
        captures=[_capture(scale) for scale in REQUIRED_SCALE_FACTORS],
        source_identity={"source_digest": "a" * 64},
    )
    captures = payload["captures"]
    assert isinstance(captures, list)
    captures[0][field] = value
    loaded = json.loads(json.dumps(payload))

    ok, reason = validate_dpi_gate_manifest(loaded, expected_source_digest="a" * 64)

    assert not ok
    assert reason


@pytest.mark.parametrize(
    "change",
    [
        None,
        {"platform_system": "Linux"},
        {"qt_platform": "offscreen"},
        {"selected_surfaces": []},
    ],
)
def test_dpi_gate_requires_all_native_windows_surfaces(change):
    captures = [_capture(scale) for scale in REQUIRED_SCALE_FACTORS]
    if change is None:
        captures.pop()
    else:
        captures[0].update(change)
    payload = build_dpi_gate_manifest(
        captures=captures,
        source_identity={"source_digest": "a" * 64},
    )

    ok, reason = validate_dpi_gate_manifest(
        payload,
        expected_source_digest="a" * 64,
    )

    assert not ok
    assert "Windows" in reason or "scale" in reason


def test_capture_scale_forces_native_windows_qt_and_exact_scale(monkeypatch, tmp_path):
    observed = {}

    def fake_run(command, **kwargs):
        observed["command"] = command
        observed["env"] = kwargs["env"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        "scripts.validation.run_app_polish_ui_dpi_gate.subprocess.run",
        fake_run,
    )
    scale_dir = tmp_path / "scale-125"
    scale_dir.mkdir()
    evidence = {
        "source_identity": {"source_digest": "a" * 64},
        "capture_scope": {"selected_surfaces": [DPI_APP_POLISH_SURFACES[0]]},
        "capture_environment": {
            "requested_scale_factor": 1.25,
            "observed_device_pixel_ratio": 1.25,
            "platform_system": "Windows",
            "qt_platform": "windows",
        },
    }
    (scale_dir / "app-polish-evidence.json").write_text(
        json.dumps(evidence), encoding="utf-8"
    )
    record = _capture_scale(
        scale=1.25,
        output_dir=tmp_path,
        source_identity={"source_digest": "a" * 64},
        timeout_seconds=30.0,
    )

    assert observed["env"]["QT_QPA_PLATFORM"] == "windows"
    assert observed["env"]["QT_SCALE_FACTOR"] == "1.25"
    assert observed["command"].count("--only") == len(DPI_APP_POLISH_SURFACES)
    assert record["qt_platform"] == "windows"
    assert record["evidence_valid"] is False
    assert "schema" in str(record["validation_reason"])

    payload = build_dpi_gate_manifest(
        captures=[_capture(1.0), record, _capture(1.5)],
        source_identity={"source_digest": "a" * 64},
    )
    ok, reason = validate_dpi_gate_manifest(payload, expected_source_digest="a" * 64)
    assert not ok
    assert "failed" in reason
