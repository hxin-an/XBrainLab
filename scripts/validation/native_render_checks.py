"""Platform, memory and outcome checks for native visualization lifecycle evidence."""

from __future__ import annotations

import itertools
import os
import sys

MAX_STRESS_RSS_GROWTH_BYTES = 256 * 1024 * 1024
MAX_PRODUCT_INITIALIZATION_RSS_GROWTH_BYTES = 384 * 1024 * 1024
MAX_PRODUCT_WARMUP_RSS_GROWTH_BYTES = 448 * 1024 * 1024
MAX_STEADY_RSS_SLOPE_BYTES_PER_CYCLE = 8 * 1024 * 1024
MAX_STEADY_RSS_CYCLE_DELTA_BYTES = 64 * 1024 * 1024
PRODUCT_2D_VIEW_NAMES = ("map", "spectrogram", "topomap")
HEADLESS_MACOS_SAFE_2D_VIEW_NAMES = ("map", "spectrogram")
HEADLESS_MACOS_NATIVE_SCOPE = "headless_macos_safe_2d"
FULL_NATIVE_SCOPE = "full_native_lifecycle"


def native_qt_platform(platform_name: str) -> str:
    """Select the stable Qt plugin for native lifecycle coverage on each OS."""
    if (
        platform_name == "win32"
        and os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "windows"
    ):
        return "windows"
    return "cocoa" if platform_name == "darwin" else "offscreen"


def native_render_scope(platform_name: str, ci_value: str) -> str:
    """Bound unsupported headless macOS native surfaces without hiding them."""
    is_ci = ci_value.strip().casefold() in {"1", "true", "yes"}
    return (
        HEADLESS_MACOS_NATIVE_SCOPE
        if platform_name == "darwin" and is_ci
        else FULL_NATIVE_SCOPE
    )


def memory_series_metrics(
    samples: list[dict[str, int]],
    *,
    warmup_cycles: int,
    measurement_cycles: int,
) -> dict[str, object]:
    """Separate one-time native initialization from post-warm-up memory trend."""
    expected_samples = warmup_cycles + measurement_cycles + 1
    if warmup_cycles < 1 or measurement_cycles < 1 or len(samples) != expected_samples:
        raise ValueError(
            "product memory samples must contain one baseline, every warm-up "
            "cycle, and every measurement cycle"
        )

    rss_samples = [int(sample["rss_bytes"]) for sample in samples]
    uss_samples = [int(sample["uss_bytes"]) for sample in samples]
    steady_rss_samples = rss_samples[warmup_cycles:]
    steady_uss_samples = uss_samples[warmup_cycles:]
    steady_rss_deltas = [
        current - previous
        for previous, current in itertools.pairwise(steady_rss_samples)
    ]
    steady_uss_deltas = [
        current - previous
        for previous, current in itertools.pairwise(steady_uss_samples)
    ]
    steady_rss_baseline = steady_rss_samples[0]
    steady_uss_baseline = steady_uss_samples[0]
    return {
        "product_memory_sample_count": len(samples),
        "product_initialization_rss_growth_bytes": max(
            rss_samples[1] - rss_samples[0],
            0,
        ),
        "product_initialization_uss_growth_bytes": max(
            uss_samples[1] - uss_samples[0],
            0,
        ),
        "product_warmup_rss_growth_bytes": max(
            rss_samples[warmup_cycles] - rss_samples[0],
            0,
        ),
        "product_warmup_uss_growth_bytes": max(
            uss_samples[warmup_cycles] - uss_samples[0],
            0,
        ),
        "steady_rss_samples_bytes": steady_rss_samples,
        "steady_uss_samples_bytes": steady_uss_samples,
        "steady_rss_cycle_deltas_bytes": steady_rss_deltas,
        "steady_uss_cycle_deltas_bytes": steady_uss_deltas,
        "steady_rss_growth_bytes": max(
            steady_rss_samples[-1] - steady_rss_baseline,
            0,
        ),
        "steady_uss_growth_bytes": max(
            steady_uss_samples[-1] - steady_uss_baseline,
            0,
        ),
        "steady_rss_peak_growth_bytes": max(
            max(steady_rss_samples) - steady_rss_baseline,
            0,
        ),
        "steady_uss_peak_growth_bytes": max(
            max(steady_uss_samples) - steady_uss_baseline,
            0,
        ),
        "steady_rss_slope_bytes_per_cycle": (
            steady_rss_samples[-1] - steady_rss_baseline
        )
        / measurement_cycles,
        "steady_uss_slope_bytes_per_cycle": (
            steady_uss_samples[-1] - steady_uss_baseline
        )
        / measurement_cycles,
    }


def stress_contract_failures(
    result: dict[str, object],
    *,
    cycles: int,
    warmup_cycles: int = 0,
) -> list[str]:
    required_true_metrics = (
        "active_render_owned_before_close",
        "active_render_close_fenced",
        "active_render_close_completed",
        "pool_drained_before_close",
        "app_owned_render_idle_after_close",
        "unrelated_global_work_started",
        "unrelated_global_work_active_at_finalize",
        "unrelated_global_work_completed",
        "child_finalizers_completed",
        "child_finalizers_exactly_once",
        "two_d_resources_released",
        "resources_finalized",
    )
    failures = [
        metric for metric in required_true_metrics if result.get(metric) is not True
    ]
    if result.get("qt_qpa_platform") != native_qt_platform(sys.platform):
        failures.append("qt_qpa_platform")
    product_cycles = cycles + warmup_cycles
    native_render_scope = result.get("native_render_scope", FULL_NATIVE_SCOPE)
    safe_headless_macos = native_render_scope == HEADLESS_MACOS_NATIVE_SCOPE
    expected_view_names = (
        HEADLESS_MACOS_SAFE_2D_VIEW_NAMES
        if safe_headless_macos
        else PRODUCT_2D_VIEW_NAMES
    )
    if result.get("product_2d_view_names") != list(expected_view_names):
        failures.append("product_2d_view_names")
    expected_2d_renders = product_cycles * len(expected_view_names)
    expected_3d_updates = 0 if safe_headless_macos else product_cycles
    if result.get("product_saliency_cycles") != product_cycles:
        failures.append("product_saliency_cycles")
    if result.get("product_saliency_warmup_cycles", 0) != warmup_cycles:
        failures.append("product_saliency_warmup_cycles")
    if result.get("product_saliency_measurement_cycles", cycles) != cycles:
        failures.append("product_saliency_measurement_cycles")
    if result.get("product_saliency_operations_primed") != 1:
        failures.append("product_saliency_operations_primed")
    # Every measured tab activation owns a fresh exact render operation,
    # including the 3D data preparation that may end in a truthful
    # native-runtime block. The unmeasured first Map is completed in priming.
    expected_operations_after_prime = expected_2d_renders + expected_3d_updates
    if (
        result.get("product_saliency_operations_served")
        != expected_operations_after_prime
    ):
        failures.append("product_saliency_operations_served")
    if result.get("active_render_owner") != "publication_preparation":
        failures.append("active_render_owner")
    if result.get("product_2d_renders_installed") != expected_2d_renders:
        failures.append("product_2d_renders_installed")
    if result.get("product_2d_loading_cleared") != expected_2d_renders:
        failures.append("product_2d_loading_cleared")
    if result.get("product_2d_replaced_resources_released") != expected_2d_renders:
        failures.append("product_2d_replaced_resources_released")
    for view_name in PRODUCT_2D_VIEW_NAMES:
        metric = f"product_{view_name}_renders_installed"
        expected = product_cycles if view_name in expected_view_names else 0
        if result.get(metric) != expected:
            failures.append(metric)
    if safe_headless_macos:
        if result.get("product_topomap_status") != "BLOCKED":
            failures.append("product_topomap_status")
        if not str(result.get("product_topomap_block_reason", "")).strip():
            failures.append("product_topomap_block_reason")
    elif result.get("product_topomap_status") != "PASS":
        failures.append("product_topomap_status")
    if result.get("active_3d_worker_status") == "PASS":
        for worker_kind in ("engine", "probe"):
            close_metric = f"active_3d_{worker_kind}_close_safe"
            if result.get(close_metric) is not True:
                failures.append(close_metric)
            callback_metric = f"active_3d_{worker_kind}_late_callbacks"
            if result.get(callback_metric) != 0:
                failures.append(callback_metric)
        active_3d_heartbeat_ticks = result.get(
            "active_3d_worker_gui_heartbeat_ticks",
        )
        if (
            not isinstance(active_3d_heartbeat_ticks, int)
            or active_3d_heartbeat_ticks < 2
        ):
            failures.append("active_3d_worker_gui_heartbeat_ticks")
    elif result.get("active_3d_worker_status") == "BLOCKED":
        if not str(result.get("active_3d_worker_block_reason", "")).strip():
            failures.append("active_3d_worker_block_reason")
        for metric in (
            "active_3d_engine_close_safe",
            "active_3d_probe_close_safe",
            "active_3d_engine_late_callbacks",
            "active_3d_probe_late_callbacks",
            "active_3d_worker_gui_heartbeat_ticks",
        ):
            if result.get(metric) is not None:
                failures.append(metric)
    else:
        failures.append("active_3d_worker_status")
    if result.get("product_3d_tab_updates") != expected_3d_updates:
        failures.append("product_3d_tab_updates")
    if result.get("product_3d_status") == "PASS":
        if result.get("product_3d_renders_installed") != product_cycles:
            failures.append("product_3d_renders_installed")
        if result.get("product_3d_replaced_interactors_closed") != max(
            product_cycles - 1,
            0,
        ):
            failures.append("product_3d_replaced_interactors_closed")
        if result.get("three_d_interactor_closed") is not True:
            failures.append("three_d_interactor_closed")
        if result.get("three_d_interactor_wrapper_released") is not True:
            failures.append("three_d_interactor_wrapper_released")
        if result.get("three_d_interactor_close_verified") is not True:
            failures.append("three_d_interactor_close_verified")
        if result.get("three_d_interactor_close_attempts") != product_cycles:
            failures.append("three_d_interactor_close_attempts")
        if result.get("three_d_interactor_close_successes") != product_cycles:
            failures.append("three_d_interactor_close_successes")
        if result.get("three_d_finalizer_count") != 1:
            failures.append("three_d_finalizer_count")
    elif result.get("product_3d_status") in {"SKIP", "BLOCKED"}:
        if not str(result.get("product_3d_block_reason", "")).strip():
            failures.append("product_3d_block_reason")
        if result.get("product_3d_renders_installed") != 0:
            failures.append("product_3d_renders_installed")
        if result.get("product_3d_replaced_interactors_closed") != 0:
            failures.append("product_3d_replaced_interactors_closed")
        if result.get("three_d_interactor_close_attempts") != 0:
            failures.append("three_d_interactor_close_attempts")
        if result.get("three_d_interactor_close_successes") != 0:
            failures.append("three_d_interactor_close_successes")
        if result.get("three_d_finalizer_count") != 1:
            failures.append("three_d_finalizer_count")
        for metric in (
            "three_d_interactor_closed",
            "three_d_interactor_wrapper_released",
            "three_d_interactor_close_verified",
        ):
            if result.get(metric) is not None:
                failures.append(metric)
    else:
        failures.append("product_3d_status")
    return failures


def memory_contract_failures(
    result: dict[str, object],
    *,
    warmup_cycles: int,
    measurement_cycles: int,
) -> list[str]:
    """Fail closed on oversized initialization or an unbounded steady trend."""
    failures: list[str] = []
    expected_samples = warmup_cycles + measurement_cycles + 1
    if result.get("product_memory_sample_count") != expected_samples:
        failures.append("product_memory_sample_count")

    samples = result.get("product_memory_samples")
    if not isinstance(samples, list) or len(samples) != expected_samples:
        failures.append("product_memory_samples")
    else:
        expected_owner_count = 1 if result.get("product_3d_status") == "PASS" else 0
        owner_keys = (
            "saliency_3d_scene_count",
            "saliency_3d_engine_count",
            "qt_interactor_wrapper_count",
        )
        if any(
            not isinstance(sample, dict)
            or any(sample.get(key) != expected_owner_count for key in owner_keys)
            for sample in samples[1:]
        ):
            failures.append("product_3d_python_owner_counts")

    limits = {
        "product_initialization_rss_growth_bytes": (
            MAX_PRODUCT_INITIALIZATION_RSS_GROWTH_BYTES
        ),
        "product_warmup_rss_growth_bytes": (MAX_PRODUCT_WARMUP_RSS_GROWTH_BYTES),
        "steady_rss_peak_growth_bytes": MAX_STRESS_RSS_GROWTH_BYTES,
        "steady_rss_slope_bytes_per_cycle": (MAX_STEADY_RSS_SLOPE_BYTES_PER_CYCLE),
    }
    for metric, limit in limits.items():
        value = result.get(metric)
        if not isinstance(value, (int, float)) or value > limit:
            failures.append(metric)

    cycle_deltas = result.get("steady_rss_cycle_deltas_bytes")
    if (
        not isinstance(cycle_deltas, list)
        or len(cycle_deltas) != measurement_cycles
        or any(
            not isinstance(delta, (int, float))
            or delta > MAX_STEADY_RSS_CYCLE_DELTA_BYTES
            for delta in cycle_deltas
        )
    ):
        failures.append("steady_rss_cycle_deltas_bytes")
    return failures
