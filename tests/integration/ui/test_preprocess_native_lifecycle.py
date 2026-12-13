"""Subprocess coverage for real-data Preprocess PyQtGraph ownership."""

from __future__ import annotations

from tests.qt_lifecycle import run_native_child


def test_real_gdf_time_psd_cancelled_close_and_final_close_are_native_safe():
    output = run_native_child(
        "-m",
        "tests.integration.ui.preprocess_native_probe",
        timeout=120,
        QT_QPA_PLATFORM="offscreen",
        PYTHONFAULTHANDLER="1",
    )
    (source,) = [line for line in output.splitlines() if line.startswith("A01T.gdf ")]
    print(source)
    cycles = [
        line
        for line in output.splitlines()
        if line.startswith("Preprocess lifecycle passed ")
    ]
    assert cycles == [f"Preprocess lifecycle passed {n}" for n in range(1, 9)], output
