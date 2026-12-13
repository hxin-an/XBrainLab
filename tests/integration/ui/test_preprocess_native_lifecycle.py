"""Subprocess coverage for real-data Preprocess PyQtGraph ownership."""

from __future__ import annotations

from tests.qt_lifecycle import run_native_stress


def test_real_gdf_time_psd_cancelled_close_and_final_close_are_native_safe():
    result = run_native_stress(
        "run_preprocess_native_lifecycle_stress.py",
        "PREPROCESS_NATIVE_STRESS=",
        QT_QPA_PLATFORM="offscreen",
    )
    assert result["cycles"] == 8
    assert result["time_render_cycles"] == 8
    assert result["psd_render_cycles"] == 8
    assert result["cancelled_close_resume_cycles"] == 8
    assert result["detached_shutdown_cycles"] == 8
    assert result["restored_ownership_cycles"] == 8
    assert result["destroy_recreate_cycles"] == 8
    assert result["explicit_plot_finalization_cycles"] == 8
    assert result["minimum_owned_items_checked"] >= 20
    assert result["plot_update_callbacks"] >= 8
    assert result["minimum_time_samples"] > 0
    assert result["minimum_psd_bins"] > 0
    assert result["final_shutdown"] is True
    assert result["final_proxy_slots_disconnected"] is True
    assert result["final_items_detached"] is True
    assert result["uncaught_exceptions"] == []
