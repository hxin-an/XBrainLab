"""Validate native-render outcomes and run live probes in an isolated process."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.validation import native_render_checks as checks

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_importing_native_checks_preserves_collecting_process():
    probe = """
import os, runpy, sys
def snapshot():
    limit = None
    if os.name == "posix":
        import resource
        limit = resource.getrlimit(resource.RLIMIT_CORE)
    native = {name for name in sys.modules if name.startswith(("PyQt6", "pyvista", "vtk"))}
    return dict(os.environ), limit, native
before = snapshot()
runpy.run_path(sys.argv[1])
assert snapshot() == before
"""
    subprocess.run(  # noqa: S603 - fixed interpreter and repository-owned probes
        [sys.executable, "-c", probe, __file__],
        cwd=REPO_ROOT,
        timeout=30,
        check=True,
    )


def test_native_failure_and_close_probes_run_in_isolated_process(tmp_path):
    result = subprocess.run(  # noqa: S603 - fixed interpreter and repository-owned probes
        [
            sys.executable,
            "-c",
            "from scripts.dev.native_process_safety import disable_core_dumps; "
            "safety = disable_core_dumps(); "
            "assert not safety.core_dump_limit_supported or safety.core_dumps_disabled; "
            "import pytest, sys; sys.exit(pytest.main(sys.argv[1:]))",
            "--capture=sys",
            "-q",
            "--basetemp",
            str(tmp_path / "child"),
            "tests/unit/scripts/native_stress_probes.py",
        ],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONUTF8": "1", "MNE_DONTWRITE_HOME": "true"},
        timeout=180,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _passing_stress_result(*, cycles=1, interactive_3d=False, headless_macos=False):
    """Describe one native lifecycle. Memory metrics have their own sampled inputs."""
    views = (
        ["map", "spectrogram"] if headless_macos else ["map", "spectrogram", "topomap"]
    )
    expected_2d = cycles * len(views)
    updates = 0 if headless_macos else cycles
    installed = cycles if interactive_3d else 0
    closed = True if interactive_3d else None
    blocked = (
        "Headless macOS CI does not provide interactive OpenGL."
        if headless_macos
        else ""
    )
    status = "BLOCKED" if headless_macos else "PASS"
    reason_3d = blocked or "Interactive OpenGL runtime is unavailable."
    return {
        "qt_qpa_platform": checks.native_qt_platform(sys.platform),
        "core_dump_limit_supported": True,
        "core_dumps_disabled": True,
        "active_render_owned_before_close": True,
        "active_render_owner": "publication_preparation",
        "active_render_close_fenced": True,
        "active_render_close_completed": True,
        "pool_drained_before_close": True,
        "app_owned_render_idle_after_close": True,
        "unrelated_global_work_started": True,
        "unrelated_global_work_active_at_finalize": True,
        "unrelated_global_work_completed": True,
        "child_finalizers_completed": True,
        "child_finalizers_exactly_once": True,
        "two_d_resources_released": True,
        "active_3d_worker_status": status,
        "active_3d_worker_block_reason": blocked,
        "active_3d_engine_close_safe": None if headless_macos else True,
        "active_3d_probe_close_safe": None if headless_macos else True,
        "active_3d_engine_late_callbacks": None if headless_macos else 0,
        "active_3d_probe_late_callbacks": None if headless_macos else 0,
        "active_3d_worker_gui_heartbeat_ticks": None if headless_macos else 2,
        "resources_finalized": True,
        "native_render_scope": "headless_macos_safe_2d"
        if headless_macos
        else "full_native_lifecycle",
        "product_2d_view_names": views,
        "product_saliency_cycles": cycles,
        "product_saliency_warmup_cycles": 0,
        "product_saliency_measurement_cycles": cycles,
        "product_saliency_operations_primed": 1,
        "product_saliency_operations_served": expected_2d + updates,
        "product_2d_renders_installed": expected_2d,
        "product_2d_loading_cleared": expected_2d,
        "product_2d_replaced_resources_released": expected_2d,
        "product_map_renders_installed": cycles,
        "product_spectrogram_renders_installed": cycles,
        "product_topomap_renders_installed": 0 if headless_macos else cycles,
        "product_topomap_status": status,
        "product_topomap_block_reason": blocked,
        "product_3d_tab_updates": updates,
        "product_3d_status": "PASS"
        if interactive_3d
        else ("BLOCKED" if headless_macos else "SKIP"),
        "product_3d_renders_installed": installed,
        "product_3d_replaced_interactors_closed": max(installed - 1, 0),
        "product_3d_block_reason": "" if interactive_3d else reason_3d,
        "three_d_interactor_closed": closed,
        "three_d_interactor_wrapper_released": closed,
        "three_d_interactor_close_verified": closed,
        "three_d_interactor_close_attempts": installed,
        "three_d_interactor_close_successes": installed,
        "three_d_finalizer_count": 1,
    }


def test_native_stress_defaults_to_cocoa_on_darwin_and_offscreen_elsewhere(
    monkeypatch,
) -> None:
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)

    assert checks.native_qt_platform("darwin") == "cocoa"
    assert checks.native_qt_platform("linux") == "offscreen"
    assert checks.native_qt_platform("win32") == "offscreen"


def test_native_stress_preserves_explicit_windows_desktop(monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    assert checks.native_qt_platform("win32") == "windows"
    assert checks.native_qt_platform("linux") == "offscreen"
    assert checks.native_qt_platform("darwin") == "cocoa"


def test_native_stress_preserves_explicit_headless_windows_ci(monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    assert checks.native_qt_platform("win32") == "offscreen"


def test_native_render_scope_only_bounds_headless_macos_ci():
    assert checks.native_render_scope("darwin", "true") == "headless_macos_safe_2d"
    assert checks.native_render_scope("darwin", "") == "full_native_lifecycle"
    assert checks.native_render_scope("linux", "true") == "full_native_lifecycle"
    assert checks.native_render_scope("win32", "true") == "full_native_lifecycle"


def test_memory_series_separates_warmup_from_steady_state_growth():
    metrics = checks.memory_series_metrics(
        [
            {"rss_bytes": 100, "uss_bytes": 80},
            {"rss_bytes": 300, "uss_bytes": 260},
            {"rss_bytes": 320, "uss_bytes": 275},
            {"rss_bytes": 330, "uss_bytes": 280},
            {"rss_bytes": 335, "uss_bytes": 282},
        ],
        warmup_cycles=2,
        measurement_cycles=2,
    )

    assert metrics == {
        "product_memory_sample_count": 5,
        "product_initialization_rss_growth_bytes": 200,
        "product_initialization_uss_growth_bytes": 180,
        "product_warmup_rss_growth_bytes": 220,
        "product_warmup_uss_growth_bytes": 195,
        "steady_rss_samples_bytes": [320, 330, 335],
        "steady_uss_samples_bytes": [275, 280, 282],
        "steady_rss_cycle_deltas_bytes": [10, 5],
        "steady_uss_cycle_deltas_bytes": [5, 2],
        "steady_rss_growth_bytes": 15,
        "steady_uss_growth_bytes": 7,
        "steady_rss_peak_growth_bytes": 15,
        "steady_uss_peak_growth_bytes": 7,
        "steady_rss_slope_bytes_per_cycle": 7.5,
        "steady_uss_slope_bytes_per_cycle": 3.5,
    }


@pytest.mark.parametrize(
    ("samples", "warmup_cycles", "measurement_cycles"),
    [
        ([], 2, 3),
        ([{"rss_bytes": 1, "uss_bytes": 1}], 0, 1),
        (
            [
                {"rss_bytes": 1, "uss_bytes": 1},
                {"rss_bytes": 2, "uss_bytes": 2},
            ],
            1,
            1,
        ),
    ],
)
def test_memory_series_rejects_incomplete_evidence(
    samples,
    warmup_cycles,
    measurement_cycles,
):
    with pytest.raises(ValueError, match="memory samples"):
        checks.memory_series_metrics(
            samples,
            warmup_cycles=warmup_cycles,
            measurement_cycles=measurement_cycles,
        )


def _memory_samples(*, retained=False):
    samples = []
    # Baseline, two warmup cycles, then 4, 3 and 2 MiB steady growth.
    for index, mib in enumerate((100, 420, 500, 504, 507, 509)):
        owners = min(index, 2 if retained else 1)
        samples.append(
            {
                "rss_bytes": mib * 1024**2,
                "uss_bytes": 90,
                "saliency_3d_scene_count": owners,
                "saliency_3d_engine_count": owners,
                "qt_interactor_wrapper_count": owners,
            }
        )
    return {
        "product_3d_status": "PASS",
        "product_memory_samples": samples,
        **checks.memory_series_metrics(samples, warmup_cycles=2, measurement_cycles=3),
    }


def test_memory_contract_accepts_bounded_warmup_and_stable_trend():
    result = _memory_samples()
    assert (
        checks.memory_contract_failures(result, warmup_cycles=2, measurement_cycles=3)
        == []
    )


@pytest.mark.parametrize(
    ("metric", "value"),
    [
        ("product_initialization_rss_growth_bytes", 385 * 1024 * 1024),
        ("product_warmup_rss_growth_bytes", 449 * 1024 * 1024),
        ("steady_rss_peak_growth_bytes", 257 * 1024 * 1024),
        ("steady_rss_slope_bytes_per_cycle", 9 * 1024 * 1024),
    ],
)
def test_memory_contract_fails_closed_for_unbounded_native_growth(metric, value):
    result = _memory_samples()
    result[metric] = value

    assert metric in checks.memory_contract_failures(
        result,
        warmup_cycles=2,
        measurement_cycles=3,
    )


def test_memory_contract_rejects_retained_3d_python_owners():
    result = _memory_samples(retained=True)
    failures = checks.memory_contract_failures(
        result,
        warmup_cycles=2,
        measurement_cycles=3,
    )

    assert "product_3d_python_owner_counts" in failures


@pytest.mark.parametrize(
    ("failed_metric", "failed_value"),
    [
        ("pool_drained_before_close", False),
        ("unrelated_global_work_started", False),
        ("unrelated_global_work_active_at_finalize", False),
        ("child_finalizers_completed", False),
        ("child_finalizers_exactly_once", False),
        ("two_d_resources_released", False),
        ("active_3d_engine_close_safe", False),
        ("active_3d_probe_close_safe", False),
        ("resources_finalized", False),
        ("product_saliency_operations_primed", 0),
        ("product_saliency_operations_served", 1),
        ("product_2d_replaced_resources_released", 2),
        ("product_map_renders_installed", 0),
        ("product_spectrogram_renders_installed", 0),
        ("product_topomap_renders_installed", 0),
        ("active_3d_engine_late_callbacks", 1),
        ("active_3d_probe_late_callbacks", 1),
        ("active_3d_worker_gui_heartbeat_ticks", 0),
    ],
)
def test_stress_contract_fails_closed_for_required_resource_metrics(
    failed_metric,
    failed_value,
):
    result = _passing_stress_result()
    result[failed_metric] = failed_value

    assert failed_metric in checks.stress_contract_failures(result, cycles=1)


@pytest.mark.parametrize(
    ("failed_metric", "failed_value"),
    [
        ("three_d_interactor_closed", False),
        ("three_d_interactor_wrapper_released", False),
        ("three_d_interactor_close_verified", False),
        ("three_d_interactor_close_attempts", 0),
        ("three_d_interactor_close_successes", 0),
        ("three_d_finalizer_count", 0),
    ],
)
def test_stress_contract_fails_closed_for_interactive_3d_finalization(
    failed_metric,
    failed_value,
):
    result = _passing_stress_result(interactive_3d=True)
    result[failed_metric] = failed_value

    assert failed_metric in checks.stress_contract_failures(result, cycles=1)


def test_stress_contract_requires_3d_render_for_every_interactive_cycle():
    result = _passing_stress_result(cycles=3, interactive_3d=True)

    assert checks.stress_contract_failures(result, cycles=3) == []

    result["product_3d_tab_updates"] = 1
    result["product_3d_renders_installed"] = 1
    failures = checks.stress_contract_failures(result, cycles=3)

    assert "product_3d_tab_updates" in failures
    assert "product_3d_renders_installed" in failures


def test_stress_contract_accepts_explicit_headless_macos_blocked_scope():
    result = _passing_stress_result(headless_macos=True, cycles=3)

    assert checks.stress_contract_failures(result, cycles=3) == []


@pytest.mark.parametrize(
    "metric",
    [
        "product_topomap_block_reason",
        "product_3d_block_reason",
        "active_3d_worker_block_reason",
    ],
)
def test_headless_macos_contract_requires_a_reason_for_each_blocked_surface(metric):
    result = _passing_stress_result(headless_macos=True)
    result[metric] = ""

    assert metric in checks.stress_contract_failures(result, cycles=1)


def test_headless_macos_contract_rejects_claimed_unexecuted_worker_metrics():
    result = _passing_stress_result(headless_macos=True)
    result["active_3d_engine_close_safe"] = True

    assert "active_3d_engine_close_safe" in checks.stress_contract_failures(
        result, cycles=1
    )


@pytest.mark.parametrize("status", ["SKIP", "BLOCKED"])
def test_stress_contract_requires_a_reason_when_interactive_3d_does_not_run(status):
    result = _passing_stress_result()
    result["product_3d_status"] = status
    result["product_3d_block_reason"] = ""

    assert "product_3d_block_reason" in checks.stress_contract_failures(
        result, cycles=1
    )
