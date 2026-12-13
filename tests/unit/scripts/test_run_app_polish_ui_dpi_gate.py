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


@pytest.fixture
def matrix():
    captures = [
        {
            "requested_scale_factor": scale,
            "observed_device_pixel_ratio": scale,
            "platform_system": "Windows",
            "qt_platform": "windows",
            "evidence_path": f"scale-{round(scale * 100):03d}/app-polish-evidence.json",
            "evidence_valid": True,
            "selected_surfaces": list(DPI_APP_POLISH_SURFACES),
        }
        for scale in REQUIRED_SCALE_FACTORS
    ]
    return build_dpi_gate_manifest(
        captures=captures, source_identity={"source_digest": "a" * 64}
    )


def _validate(matrix):
    return validate_dpi_gate_manifest(
        json.loads(json.dumps(matrix)), expected_source_digest="a" * 64
    )


def test_dpi_gate_requires_exact_windows_100_125_150_matrix(matrix):
    assert REQUIRED_SCALE_FACTORS == (1.0, 1.25, 1.5)
    assert len(DPI_APP_POLISH_SURFACES) == 20
    assert not any(name.startswith("assistant-") for name in DPI_APP_POLISH_SURFACES)
    ok, reason = _validate(matrix)
    assert ok, reason


@pytest.mark.parametrize(
    "field", ["requested_scale_factor", "observed_device_pixel_ratio"]
)
@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), float("-inf"), "NaN", True, 10**400]
)
def test_dpi_gate_rejects_invalid_scale_from_json(matrix, field, value):
    matrix["captures"][0][field] = value
    ok, reason = _validate(matrix)
    assert not ok and reason


@pytest.mark.parametrize(
    "change",
    [
        None,
        {"platform_system": "Linux"},
        {"qt_platform": "offscreen"},
        {"selected_surfaces": []},
        {"evidence_path": "scale-125/app-polish-evidence.json"},
        {"requested_scale_factor": 1.25},
        {"observed_device_pixel_ratio": 1.04},
    ],
)
def test_dpi_gate_requires_all_native_windows_surfaces(matrix, change):
    if change is None:
        matrix["captures"].pop()
    else:
        matrix["captures"][0].update(change)
    ok, reason = _validate(matrix)
    assert not ok
    assert "Windows" in reason or "scale" in reason


def test_capture_scale_forces_native_windows_qt_and_exact_scale(
    matrix, monkeypatch, tmp_path
):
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

    matrix["captures"][1] = record
    ok, reason = _validate(matrix)
    assert not ok
    assert "failed" in reason
