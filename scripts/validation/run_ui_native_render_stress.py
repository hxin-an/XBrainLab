#!/usr/bin/env python3
"""Exercise real Qt plot lifecycles in a subprocess so native aborts are observable."""

from __future__ import annotations

import argparse
import gc
import json
import os
import sys
import threading
import time
import traceback
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.dev.native_process_safety import disable_core_dumps

_NATIVE_PROCESS_SAFETY = disable_core_dumps()
if (
    _NATIVE_PROCESS_SAFETY.core_dump_limit_supported
    and not _NATIVE_PROCESS_SAFETY.core_dumps_disabled
):
    raise RuntimeError(
        "Native render stress refused to load Qt because RLIMIT_CORE=0 failed."
    )

from scripts.validation.capture_config import isolated_capture_config
from scripts.validation.native_render_checks import (
    HEADLESS_MACOS_NATIVE_SCOPE,
    PRODUCT_2D_VIEW_NAMES,
    memory_contract_failures,
    memory_series_metrics,
    native_qt_platform,
    stress_contract_failures,
)
from scripts.validation.native_render_checks import (
    native_render_scope as select_native_render_scope,
)

_NATIVE_QT_PLATFORM = native_qt_platform(sys.platform)
os.environ["QT_QPA_PLATFORM"] = _NATIVE_QT_PLATFORM
os.environ.setdefault("PYVISTA_OFF_SCREEN", "true")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
import psutil
from matplotlib.figure import Figure
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QRunnable, QThreadPool, QTimer
from PyQt6.QtWidgets import QApplication, QLabel, QWidget

from scripts.validation.ui_navigation import open_workflow_panel
from XBrainLab.backend.application import (
    ApplicationService,
    ApplicationViewPublication,
    ApplyInterpretationCommand,
    PreviewInterpretationCommand,
    SaliencyPlanIdentity,
    SaliencyRenderData,
    SaliencyRenderPublication,
    SaliencyRunIdentity,
    ScanSourceCommand,
    ValidateInterpretationCommand,
    VisualizeCommand,
    build_capability_policy,
    get_application_service,
    saliency_render_work,
)
from XBrainLab.backend.application.commands import Command
from XBrainLab.backend.application.owned_work import (
    OwnedOperationSnapshot,
    OwnedWorkKind,
    OwnedWorkPhase,
)
from XBrainLab.backend.application.results import ChangedState, CommandResult
from XBrainLab.backend.application.saliency_render import SaliencyRenderRequest
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    PreparedCommandBoundary,
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
    SaliencyRunCoverageSnapshot,
    VisualizationStateSnapshot,
)
from XBrainLab.backend.study import Study
from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine
from XBrainLab.ui.main_window import MainWindow
from XBrainLab.ui.panels.visualization.panel import VisualizationPanel
from XBrainLab.ui.panels.visualization.saliency_views.base_saliency_view import (
    BaseSaliencyView,
)
from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_head import Saliency3D
from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
    Saliency3DPlotWidget,
)
from XBrainLab.ui.qt_runtime import drain_qt_runtime_after_event_loop

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "data" / "A01T.gdf"
DEFAULT_PRODUCT_WARMUP_CYCLES = 2


def _native_stress_saliency_state() -> ApplicationStateSnapshot:
    coverage = SaliencyMethodCoverageSnapshot(
        method="Gradient",
        available=True,
        complete=True,
        classes=[
            SaliencyClassCoverageSnapshot(
                class_index=0,
                display_name="left",
                event_code=0,
                available=True,
            ),
        ],
    )
    return replace(
        ApplicationStateSnapshot.empty(),
        pipeline_stage="evaluated",
        visualization=VisualizationStateSnapshot(
            saliency_available=True,
            saliency_coverage=[
                SaliencyRunCoverageSnapshot(
                    plan_index=0,
                    run_index=0,
                    model_name="NativeStressEEGNet",
                    run_name="Native render fixture",
                    methods=[coverage],
                ),
            ],
        ),
    )


def _native_stress_render_data(sequence: int) -> SaliencyRenderData:
    sample_count = 256
    channel_count = 9
    time_axis = np.linspace(-0.25, 1.25, sample_count, dtype=float)
    channel_scale = np.linspace(0.7, 1.3, channel_count, dtype=float)[:, None]
    phase = float(sequence) * 0.11
    waveform = np.sin((2.0 * np.pi * 7.0 * time_axis) + phase)[None, :]
    base = channel_scale * waveform
    saliency = np.stack(
        (
            base,
            (base * 0.8) + 0.03,
            (base * 1.1) - 0.02,
        ),
        axis=0,
    )
    angles = np.linspace(0.0, 2.0 * np.pi, channel_count - 1, endpoint=False)
    positions = [
        (0.085 * float(np.cos(angle)), 0.085 * float(np.sin(angle)), 0.075)
        for angle in angles
    ]
    positions.append((0.0, 0.0, 0.105))
    return SaliencyRenderData(
        method="Gradient",
        saliency_by_class={0: saliency},
        class_map=((0, "left"),),
        event_ids={"left": 0},
        channel_names=(
            "Fp1",
            "Fp2",
            "C3",
            "C4",
            "P3",
            "P4",
            "O1",
            "O2",
            "Cz",
        ),
        channel_positions=tuple(positions),
        sfreq=128.0,
        tmin=-0.25,
    )


_STRESS_RUN = SaliencyRunIdentity(SaliencyPlanIdentity(0), 0)


def _native_stress_render_publication(
    sequence: int, request: SaliencyRenderRequest | None = None
) -> SaliencyRenderPublication:
    if request is None:
        request = SaliencyRenderRequest(
            publication_generation=10_000 + sequence, run=_STRESS_RUN, method="Gradient"
        )
    return SaliencyRenderPublication(
        request=request,
        generation=request.publication_generation,
        training_generation=1,
        data=_native_stress_render_data(sequence),
    )


class _StressSaliencyFixture:
    """Supply detached data while the desktop owns cancellation and commit."""

    def __init__(self, service: ApplicationService) -> None:
        identity = service.get_view_publication()
        state = _native_stress_saliency_state()
        self._publication = ApplicationViewPublication(
            generation=identity.generation,
            revision=identity.revision,
            state=state,
            capabilities=build_capability_policy(state),
        )
        self.render_publications_served = 0
        self.render_operations_started = 0
        self._barrier: tuple[threading.Event, threading.Event] | None = None
        self.prepare_saliency_render_variants = partial(
            saliency_render_work.prepare_variants,
            service.owned_work,
            self.get_saliency_render,
        )
        self.finish_saliency_render = service.finish_saliency_render
        self.enter_saliency_render_commit = service.enter_saliency_render_commit
        self._begin_render = service.begin_saliency_render
        self._registry = service.owned_work
        self.begin_owned_operation = service.begin_owned_operation
        self.fail_owned_operation = service.fail_owned_operation
        self.cancel_owned_operation = service.cancel_owned_operation
        self.get_owned_operation = service.get_owned_operation

    def block_next_render(
        self,
        *,
        started: threading.Event,
        release: threading.Event,
    ) -> None:
        """Hold exactly one publication read for deterministic close coverage."""
        if self._barrier is not None:
            raise RuntimeError("A native stress render is already blocked.")
        self._barrier = (started, release)

    def get_view_publication(self) -> ApplicationViewPublication:
        """Keep the synthetic panel inside the desktop revision ledger."""
        return deepcopy(self._publication)

    def execute(
        self,
        command: Command,
        *,
        expected_publication_generation: int | None = None,
        reviewed_preprocess_boundary: PreparedCommandBoundary | None = None,
        operation_id: str | None = None,
    ) -> CommandResult:
        if operation_id is None:
            raise RuntimeError("Native stress expected a registered query.")
        with self._registry.claim(
            operation_id, kind=OwnedWorkKind.RENDER, command_identity=command.name.value
        ):
            if (
                not isinstance(command, VisualizeCommand)
                or expected_publication_generation != self._publication.generation
                or reviewed_preprocess_boundary is not None
            ):
                raise RuntimeError(
                    "Native stress expected a current visualization query."
                )
            result = CommandResult.success_result(
                command_name=command.name.value,
                message="Native saliency publication fixture ready.",
                state=self._publication.state,
                changed_state=ChangedState(),
                diagnostics={
                    "visualization_publication_generation": self._publication.generation,
                },
            )
            self._registry.complete(operation_id)
            return result

    def get_saliency_render(
        self,
        request: SaliencyRenderRequest,
    ) -> SaliencyRenderPublication:
        if (
            request.publication_generation != self._publication.generation
            or request.run != _STRESS_RUN
            or request.method != "Gradient"
        ):
            raise RuntimeError("Native stress received a stale saliency request.")
        if self._barrier is not None:
            started, release = self._barrier
            self._barrier = None
            started.set()
            if not release.wait(timeout=15.0):
                raise RuntimeError("Native stress render release timed out.")
        self.render_publications_served += 1
        return _native_stress_render_publication(
            self.render_publications_served, request
        )

    def begin_saliency_render(
        self,
        request: SaliencyRenderRequest,
    ) -> OwnedOperationSnapshot:
        self.render_operations_started += 1
        return self._begin_render(request)


def _pump_events(app: QApplication, milliseconds: int = 30) -> None:
    deadline = time.monotonic() + (milliseconds / 1000.0)
    while time.monotonic() < deadline:
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        time.sleep(0.002)


def _pump_until(
    app: QApplication,
    predicate,
    *,
    timeout_seconds: float = 3.0,
    collect_garbage: bool = False,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise RuntimeError("Timed out waiting for native render lifecycle cleanup.")
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        if collect_garbage:
            gc.collect()
        time.sleep(0.002)


def _sample_process_memory(
    *,
    app: QApplication,
    process: psutil.Process,
) -> dict[str, int]:
    """Collect RSS/USS after queued Qt deletion and Python GC have settled."""
    _pump_events(app, 40)
    gc.collect()
    _pump_events(app, 40)
    rss_bytes = int(process.memory_info().rss)
    try:
        uss_bytes = int(process.memory_full_info().uss)
    except (AttributeError, psutil.AccessDenied, psutil.Error):
        uss_bytes = rss_bytes
    tracked_objects = gc.get_objects()
    return {
        "rss_bytes": rss_bytes,
        "uss_bytes": uss_bytes,
        "saliency_3d_scene_count": sum(
            type(obj) is Saliency3D for obj in tracked_objects
        ),
        "saliency_3d_engine_count": sum(
            type(obj) is Saliency3DEngine for obj in tracked_objects
        ),
        "qt_interactor_wrapper_count": sum(
            type(obj).__name__ == "QtInteractor"
            and type(obj).__module__.startswith("pyvistaqt")
            for obj in tracked_objects
        ),
    }


def _replace_visualization_panel_with_publication_fixture(
    *,
    app: QApplication,
    window: MainWindow,
    runtime: _StressSaliencyFixture,
) -> VisualizationPanel:
    """Install a real product panel backed by typed application publications."""
    previous_panel = open_workflow_panel(window, 4)
    if not isinstance(previous_panel, VisualizationPanel):
        raise RuntimeError("Expected the product Visualization panel.")
    previous_panel.begin_native_render_shutdown()
    _pump_until(app, previous_panel.native_render_work_idle, timeout_seconds=8.0)
    _pump_until(
        app, previous_panel.finalize_native_render_resources, timeout_seconds=8.0
    )

    panel = VisualizationPanel(
        parent=window,
        query_port=runtime,
        action_port=runtime,
    )
    panel.resize(1100, 700)
    window.stack.removeWidget(previous_panel)
    window.stack.insertWidget(4, panel)
    cast(Any, window).visualization_panel = panel
    window._loaded_panel_indices.add(4)
    previous_panel.deleteLater()
    window.stack.setCurrentIndex(4)
    panel.show()
    _pump_events(app, 80)
    return panel


def _activate_saliency_tab(panel: VisualizationPanel, index: int) -> None:
    if panel.tabs.currentIndex() == index:
        panel.on_update()
        return
    panel.tabs.setCurrentIndex(index)


def _three_d_actor_count(plotter: object) -> int:
    renderer = getattr(plotter, "renderer", None)
    actors = getattr(renderer, "actors", None)
    try:
        return len(actors) if actors is not None else 0
    except TypeError:
        return 0


def _visible_3d_message(view: Saliency3DPlotWidget) -> str:
    messages: list[str] = []
    for index in range(view.plot_layout.count()):
        item = view.plot_layout.itemAt(index)
        widget = item.widget() if item is not None else None
        if widget is not None and isinstance(widget, QLabel) and widget.isVisible():
            messages.append(widget.text())
    return " ".join(messages)


def _exercise_product_saliency_tabs(
    *,
    app: QApplication,
    panel: VisualizationPanel,
    runtime: _StressSaliencyFixture,
    process: psutil.Process,
    cycles: int,
    native_render_scope: str,
) -> dict[str, object]:
    """Render every real saliency tab through the public panel path."""
    all_views = (panel.tab_map, panel.tab_spectro, panel.tab_topo)
    if not all(isinstance(view, BaseSaliencyView) for view in all_views):
        raise RuntimeError("Visualization panel did not expose the real saliency tabs.")
    safe_headless_macos = native_render_scope == HEADLESS_MACOS_NATIVE_SCOPE
    view_specs = [
        ("map", 0, panel.tab_map),
        ("spectrogram", 1, panel.tab_spectro),
    ]
    if not safe_headless_macos:
        view_specs.append(("topomap", 2, panel.tab_topo))

    # Populate the real selection controls once. ``refresh_combos`` performs
    # the resulting product update itself.
    panel.refresh_combos()
    _pump_until(
        app,
        lambda: (
            panel.last_application_query is not None
            and not panel._application_summary_dirty
            and runtime.render_operations_started == 1
            and panel.native_render_work_idle()
            and panel.tab_map.fig is not None
            and panel.tab_map.canvas is not None
            and panel.tab_map.error_label.isHidden()
        ),
        timeout_seconds=12.0,
    )

    native_block_reason = (
        "Headless macOS CI does not provide a supported interactive OpenGL "
        "desktop; topographic and 3D native lifecycle coverage runs on the "
        "Linux/Windows matrix instead."
    )
    interactive_3d_probe = (
        {
            "status": "BLOCKED",
            "actual_probe_executed": False,
            "reason": native_block_reason,
        }
        if safe_headless_macos
        else _probe_interactive_3d_gate()
    )
    two_d_installed = 0
    two_d_loading_cleared = 0
    two_d_replaced_resources_released = 0
    installed_by_view = dict.fromkeys(PRODUCT_2D_VIEW_NAMES, 0)
    three_d_installed = 0
    three_d_replaced_interactors_closed = 0
    three_d_block_reason = ""
    three_d_tab_updates = 0
    operations_before_cycles = runtime.render_operations_started
    product_memory_samples = [_sample_process_memory(app=app, process=process)]

    for _cycle in range(cycles):
        for view_name, view_index, view in view_specs:
            print(f"UI_NATIVE_PHASE=before:{view_name}:{_cycle}", flush=True)
            previous_figure = view.fig
            previous_canvas = view.canvas
            _activate_saliency_tab(panel, view_index)
            _pump_until(
                app,
                lambda target=view,
                old_figure=previous_figure,
                old_canvas=previous_canvas: (
                    target.native_render_work_idle()
                    and target.fig is not None
                    and target.canvas is not None
                    and target.fig is not old_figure
                    and target.canvas is not old_canvas
                    and bool(target.fig.axes)
                    and target.fig.canvas is target.canvas
                    and target.canvas.figure is target.fig
                    and target.error_label.isHidden()
                ),
                timeout_seconds=12.0,
            )
            two_d_installed += 1
            installed_by_view[view_name] += 1
            if view.error_label.isHidden():
                two_d_loading_cleared += 1
            if previous_canvas is not None:
                _pump_until(
                    app,
                    lambda old_canvas=previous_canvas: sip.isdeleted(old_canvas),
                    timeout_seconds=3.0,
                )
            if previous_figure is not None and previous_canvas is not None:
                if (
                    previous_figure.canvas is not None
                    or previous_canvas.figure is not None
                ):
                    raise RuntimeError(
                        f"{view_name} retained its replaced QTAgg resources."
                    )
                two_d_replaced_resources_released += 1
            print(f"UI_NATIVE_PHASE=after:{view_name}:{_cycle}", flush=True)

        if not safe_headless_macos:
            previous_plotter = panel.tab_3d.plotter_widget
            previous_plotter_ref = (
                weakref.ref(previous_plotter) if previous_plotter is not None else None
            )
            _activate_saliency_tab(panel, 3)
            three_d_tab_updates += 1
            if interactive_3d_probe["status"] == "PASS":
                _pump_until(
                    app,
                    lambda old_plotter=previous_plotter: (
                        panel.tab_3d.native_render_work_idle()
                        and panel.tab_3d.plotter_widget is not None
                        and panel.tab_3d.plotter_widget is not old_plotter
                        and not sip.isdeleted(panel.tab_3d.plotter_widget)
                        and getattr(panel.tab_3d.plotter_widget, "interactor", None)
                        is not None
                        and _three_d_actor_count(panel.tab_3d.plotter_widget) > 0
                    ),
                    timeout_seconds=30.0,
                )
                three_d_installed += 1
                if previous_plotter is not None:
                    _pump_until(
                        app,
                        lambda old_plotter=previous_plotter: sip.isdeleted(old_plotter),
                        timeout_seconds=5.0,
                    )
                    previous_plotter = None
                    _pump_until(
                        app,
                        lambda old_ref=previous_plotter_ref: old_ref is not None
                        and old_ref() is None,
                        timeout_seconds=5.0,
                        collect_garbage=True,
                    )
                    three_d_replaced_interactors_closed += 1
            else:
                _pump_until(
                    app,
                    lambda: panel.tab_3d.native_render_work_idle(),
                    timeout_seconds=3.0,
                )
                if panel.tab_3d.plotter_widget is not None:
                    raise RuntimeError(
                        "3D created an interactor after its runtime gate was blocked."
                    )
                three_d_block_reason = _visible_3d_message(panel.tab_3d) or str(
                    interactive_3d_probe["reason"]
                )
        else:
            three_d_block_reason = native_block_reason
        product_memory_samples.append(_sample_process_memory(app=app, process=process))

    return {
        "product_saliency_cycles": cycles,
        "native_render_scope": native_render_scope,
        "product_2d_view_names": [name for name, _index, _view in view_specs],
        "product_saliency_operations_primed": operations_before_cycles,
        "product_saliency_operations_served": (
            runtime.render_operations_started - operations_before_cycles
        ),
        "product_2d_renders_installed": two_d_installed,
        "product_2d_loading_cleared": two_d_loading_cleared,
        "product_2d_replaced_resources_released": (two_d_replaced_resources_released),
        "product_map_renders_installed": installed_by_view["map"],
        "product_spectrogram_renders_installed": installed_by_view["spectrogram"],
        "product_topomap_renders_installed": installed_by_view["topomap"],
        "product_topomap_status": "BLOCKED" if safe_headless_macos else "PASS",
        "product_topomap_block_reason": (
            native_block_reason if safe_headless_macos else ""
        ),
        "product_3d_status": interactive_3d_probe["status"],
        "product_3d_tab_updates": three_d_tab_updates,
        "product_3d_renders_installed": three_d_installed,
        "product_3d_replaced_interactors_closed": (three_d_replaced_interactors_closed),
        "product_3d_block_reason": three_d_block_reason,
        "interactive_3d_probe": interactive_3d_probe,
        "product_memory_samples": product_memory_samples,
    }


@contextmanager
def _gui_heartbeat() -> Iterator[Callable[[], int]]:
    ticks = 0
    timer = QTimer()

    def heartbeat() -> None:
        nonlocal ticks
        ticks += 1

    timer.timeout.connect(heartbeat)
    timer.start(1)
    try:
        yield lambda: ticks
    finally:
        timer.stop()


@contextmanager
def _held_render(view: QWidget) -> Iterator[threading.Event]:
    """Hold the worker through view deletion and always release it on failure."""
    release = threading.Event()
    try:
        yield release
    finally:
        release.set()
        if not sip.isdeleted(view):
            view.close()
            view.deleteLater()


def _start_held_3d_worker(
    view: Saliency3DPlotWidget,
    worker_kind: str,
    release: threading.Event,
    late_callbacks: list[str],
) -> threading.Event:
    started = threading.Event()
    view_ref = weakref.ref(view)

    def record_late_callback(*_args, **_kwargs) -> None:
        receiver = view_ref()
        if receiver is not None and sip.isdeleted(receiver):
            late_callbacks.append(worker_kind)

    def controlled_worker(*_args, **_kwargs):
        started.set()
        if not release.wait(timeout=5.0):
            raise RuntimeError(f"Active 3D {worker_kind} stress release timed out.")
        return (object(), 1) if worker_kind == "engine" else (True, "")

    view._on_worker_finished = record_late_callback
    if worker_kind == "engine":
        view._on_3d_engine_ready = record_late_callback
        view._on_3d_engine_error = record_late_callback
        publication = _native_stress_render_publication(101)
        request_id = view._invalidate_async_requests()
        view._current_publication_generation = publication.generation
        with patch.object(
            Saliency3D, "prepare_engine", staticmethod(controlled_worker)
        ):
            view._start_3d_engine_worker(
                publication.data,
                "left",
                method=publication.data.method,
                absolute=False,
                request_id=request_id,
                publication_generation=publication.generation,
            )
    elif worker_kind == "probe":
        view._on_interactive_3d_runtime_probe_result = record_late_callback
        view._on_interactive_3d_runtime_probe_error = record_late_callback
        publication = _native_stress_render_publication(102)
        with patch.object(view, "_probe_interactive_3d_runtime", controlled_worker):
            view._start_interactive_3d_runtime_probe(publication, False)
    else:
        raise ValueError(f"Unsupported active 3D worker kind: {worker_kind}")
    return started


def _exercise_one_active_3d_worker_deletion(
    *,
    app: QApplication,
    worker_kind: str,
) -> tuple[bool, int, int]:
    """Delete one 3D view while its owned engine or probe worker is active."""
    late_callbacks: list[str] = []
    with _gui_heartbeat() as ticks:
        view = Saliency3DPlotWidget(parent=None)
        with _held_render(view) as release:
            view.resize(320, 240)
            view.show()
            _pump_events(app, 4)
            started = _start_held_3d_worker(view, worker_kind, release, late_callbacks)
            owner = view._worker_pool_owner
            _pump_until(
                app,
                lambda started_event=started, cleanup_owner=owner: (
                    started_event.is_set() and cleanup_owner.active_worker_count == 1
                ),
                timeout_seconds=3.0,
            )
            view.deleteLater()
            _pump_until(app, lambda target=view: sip.isdeleted(target))
            heartbeat_after_delete = ticks()
            try:
                _pump_until(
                    app,
                    lambda: (
                        ticks() > heartbeat_after_delete
                        and not sip.isdeleted(owner)
                        and owner.active_worker_count == 1
                    ),
                    timeout_seconds=1.0,
                )
            except RuntimeError:
                gui_remained_responsive = False
            else:
                gui_remained_responsive = True

        _pump_until(
            app,
            lambda cleanup_owner=owner: cleanup_owner.active_worker_count == 0,
            timeout_seconds=5.0,
        )
        _pump_until(
            app,
            lambda cleanup_owner=owner: sip.isdeleted(cleanup_owner),
            timeout_seconds=3.0,
        )
        safe = bool(
            sip.isdeleted(view)
            and not late_callbacks
            and gui_remained_responsive
            and sip.isdeleted(owner)
        )
        return safe, len(late_callbacks), ticks()


def _exercise_active_3d_worker_deletion(
    *,
    app: QApplication,
) -> dict[str, object]:
    """Cover active engine and probe deletion using application-owned pools."""
    metrics: dict[str, object] = {}
    heartbeat_ticks = 0
    for worker_kind in ("engine", "probe"):
        safe, late_callback_count, worker_heartbeat_ticks = (
            _exercise_one_active_3d_worker_deletion(
                app=app,
                worker_kind=worker_kind,
            )
        )
        metrics[f"active_3d_{worker_kind}_close_safe"] = safe
        metrics[f"active_3d_{worker_kind}_late_callbacks"] = late_callback_count
        heartbeat_ticks += worker_heartbeat_ticks

    metrics["active_3d_worker_gui_heartbeat_ticks"] = heartbeat_ticks
    metrics["active_3d_worker_status"] = "PASS"
    metrics["active_3d_worker_block_reason"] = ""
    return metrics


def _blocked_active_3d_worker_metrics(reason: str) -> dict[str, object]:
    """Publish explicit not-run evidence for unsupported native CI surfaces."""
    return {
        "active_3d_worker_status": "BLOCKED",
        "active_3d_worker_block_reason": reason,
        "active_3d_engine_close_safe": None,
        "active_3d_probe_close_safe": None,
        "active_3d_engine_late_callbacks": None,
        "active_3d_probe_late_callbacks": None,
        "active_3d_worker_gui_heartbeat_ticks": None,
    }


def _probe_interactive_3d_gate() -> dict[str, object]:
    """Classify interactive PyVista availability without false PASS results."""
    available, reason = Saliency3DPlotWidget._interactive_3d_runtime_available()
    if available is False:
        return {
            "status": "SKIP",
            "actual_probe_executed": False,
            "reason": reason or "Interactive OpenGL runtime is unavailable.",
        }

    probed, probe_reason = Saliency3DPlotWidget._probe_interactive_3d_runtime()
    return {
        "status": "PASS" if probed else "BLOCKED",
        "actual_probe_executed": True,
        "reason": "" if probed else probe_reason,
    }


def _exercise_saliency_lifecycle(
    *,
    app: QApplication,
    cycles: int,
) -> dict[str, int]:
    metrics = {
        "saliency_cycles": cycles,
        "saliency_cleanup_owners_drained": 0,
        "saliency_cleanup_owners_deleted": 0,
        "saliency_views_deleted": 0,
        "saliency_canvases_deleted": 0,
        "saliency_figures_released": 0,
        "saliency_workers_released": 0,
        "saliency_signals_released": 0,
        "saliency_gui_heartbeat_ticks": 0,
    }

    @contextmanager
    def expect_plot_release(view: BaseSaliencyView, missing: str) -> Iterator[None]:
        """Keep the wrappers until Qt deletes the canvas, then check Python release."""
        canvas, figure = view.canvas, view.fig
        if canvas is None or figure is None:
            raise RuntimeError(missing)
        canvas_ref, figure_ref = weakref.ref(canvas), weakref.ref(figure)
        yield
        _pump_until(app, lambda target=canvas: sip.isdeleted(target))
        metrics["saliency_canvases_deleted"] += 1
        del canvas, figure
        _pump_until(
            app,
            lambda: canvas_ref() is None and figure_ref() is None,
            collect_garbage=True,
        )
        metrics["saliency_figures_released"] += 1

    def exercise_cycle(cycle: int, ticks: Callable[[], int]) -> None:
        view = BaseSaliencyView()
        with _held_render(view) as release_render:
            view.resize(320, 240)
            view.show()
            _pump_events(app, 4)

            with expect_plot_release(
                view, "Saliency view did not create its initial Qt canvas."
            ):
                replacement = Figure(figsize=(3, 2), dpi=80)
                replacement.add_subplot(111).plot([0, 1], [cycle, cycle + 1])
                if not view._replace_figure(replacement):
                    raise RuntimeError(
                        "Saliency replacement figure could not be installed."
                    )

            rendered_figure_refs: list[weakref.ReferenceType[Figure]] = []
            render_started = threading.Event()

            def render() -> Figure:
                figure = Figure(figsize=(3, 2), dpi=80)
                figure.add_subplot(111).plot(
                    [0, 1],
                    [cycle + 1, cycle],
                )
                rendered_figure_refs.append(weakref.ref(figure))
                render_started.set()
                if not release_render.wait(timeout=3.0):
                    raise RuntimeError("Stress render release timed out.")
                return figure

            with expect_plot_release(view, "Replacement Qt canvas was not retained."):
                del replacement
                view._render_figure_async(render, error_context="native stress")
                _pump_until(app, render_started.is_set)
                owner = view._render_cleanup_owner
                if owner.active_worker_count != 1:
                    raise RuntimeError(
                        "Cleanup owner did not retain the active worker."
                    )
                worker = owner.active_worker
                if worker is None:
                    raise RuntimeError(
                        "Owned saliency worker disappeared during capture."
                    )
                worker_ref = weakref.ref(worker)
                signals_ref = weakref.ref(worker.signals)
                worker = None

            heartbeat_before_wait = ticks()
            _pump_events(app, 12)
            if ticks() <= heartbeat_before_wait:
                raise RuntimeError(
                    "GUI heartbeat stopped during saliency worker render."
                )

            view.deleteLater()
            _pump_until(app, lambda target=view: sip.isdeleted(target))
            metrics["saliency_views_deleted"] += 1
            if owner.active_worker_count != 1:
                raise RuntimeError("View deletion released its worker before finished.")

        _pump_until(
            app,
            lambda: owner.active_worker_count == 0,
        )
        metrics["saliency_cleanup_owners_drained"] += 1
        _pump_until(app, lambda: sip.isdeleted(owner))
        metrics["saliency_cleanup_owners_deleted"] += 1
        del view
        _pump_until(
            app,
            lambda: (
                worker_ref() is None
                and signals_ref() is None
                and bool(rendered_figure_refs)
                and rendered_figure_refs[0]() is None
            ),
            collect_garbage=True,
        )
        metrics["saliency_workers_released"] += 1
        metrics["saliency_signals_released"] += 1
        metrics["saliency_figures_released"] += 1

    with _gui_heartbeat() as ticks:
        for cycle in range(cycles):
            exercise_cycle(cycle, ticks)
        metrics["saliency_gui_heartbeat_ticks"] = ticks()
    return metrics


def _exercise_render_cycle(
    *,
    app: QApplication,
    window: MainWindow,
    panel: Any,
    cycle: int,
) -> None:
    tabs = panel.preview_widget.plot_tabs
    slider = panel.preview_widget.time_slider
    tabs.setCurrentIndex(0)
    slider.setValue(min(slider.maximum(), cycle * 3))
    panel.update_panel()
    _pump_events(app)

    tabs.setCurrentIndex(1)
    panel.update_plot_only()
    _pump_events(app)

    for page in (0, 1, 3, 1, 4, 1):
        open_workflow_panel(window, page)
        _pump_events(app, 12)


class _UnrelatedGlobalPoolWork(QRunnable):
    """Global-pool work intentionally outside MainWindow ownership."""

    def __init__(
        self,
        *,
        started: threading.Event,
        release: threading.Event,
        finished: threading.Event,
    ) -> None:
        super().__init__()
        self._started = started
        self._release = release
        self._finished = finished

    def run(self) -> None:
        self._started.set()
        self._release.wait(timeout=20.0)
        self._finished.set()


def _capture_2d_resource_refs(
    panel: VisualizationPanel,
) -> list[tuple[weakref.ReferenceType[Figure], weakref.ReferenceType[Any]]]:
    refs: list[tuple[weakref.ReferenceType[Figure], weakref.ReferenceType[Any]]] = []
    for view in (panel.tab_map, panel.tab_spectro, panel.tab_topo):
        if view.fig is not None and view.canvas is not None:
            refs.append((weakref.ref(view.fig), weakref.ref(view.canvas)))
    return refs


def _captured_2d_resources_released(
    refs: list[tuple[weakref.ReferenceType[Figure], weakref.ReferenceType[Any]]],
) -> bool:
    return all(
        figure_ref() is None and canvas_ref() is None for figure_ref, canvas_ref in refs
    )


def _interactor_closed(
    interactor_ref: weakref.ReferenceType[Any] | None,
) -> bool:
    if interactor_ref is None:
        return True
    interactor = interactor_ref()
    return interactor is None or sip.isdeleted(interactor)


def _interactor_wrapper_released(
    interactor_ref: weakref.ReferenceType[Any] | None,
) -> bool:
    return interactor_ref is None or interactor_ref() is None


def _background_diagnostics(service: Any) -> dict[str, object]:
    """Poll every owner independently, even when one timeout probe fails."""

    def poll(resolve, *args):
        try:
            return bool(resolve(service)(*args, timeout=0.0))
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"

    return {
        "bids_montage_idle": poll(lambda s: s.bids_montage_preparation.wait_for_idle),
        "training_resource_preview_idle": poll(
            lambda s: s.training_resource_preview.wait_for_idle
        ),
        "training_terminal_idle": poll(
            lambda s: s.training.wait_for_terminal_notification, None
        ),
        "training_delivery_idle": poll(
            lambda s: s.training_publications.wait_for_training_delivery
        ),
        "saliency_job_idle": poll(lambda s: s.training_runtime.wait_for_saliency_job),
        "saliency_runtime_delivery_idle": poll(
            lambda s: s.training_runtime.wait_for_saliency_delivery
        ),
        "saliency_publication_delivery_idle": poll(
            lambda s: s.training_publications.wait_for_saliency_delivery
        ),
    }


def _exercise_active_render_close(
    *,
    app: QApplication,
    window: MainWindow,
    visualization_panel: VisualizationPanel,
    runtime: _StressSaliencyFixture,
    application_service: Any,
    thread_pool: QThreadPool,
    interactive_3d_status: str,
) -> dict[str, object]:
    """Close while a product saliency worker and unrelated pool work coexist."""
    two_d_resource_refs = _capture_2d_resource_refs(visualization_panel)
    plotter = visualization_panel.tab_3d.plotter_widget
    interactor_ref = weakref.ref(plotter) if plotter is not None else None
    plotter = None

    render_started = threading.Event()
    render_release = threading.Event()
    unrelated_started = threading.Event()
    unrelated_release = threading.Event()
    unrelated_finished = threading.Event()
    owned_idle_observations: list[bool] = []
    global_pool_observations: list[int] = []
    unrelated_active_observations: list[bool] = []
    finalizer_results: list[bool] = []
    child_finalizer_observations: list[bool] = []
    original_finalize = visualization_panel.finalize_native_render_resources

    def finalize_with_measurements() -> bool:
        owned_idle_observations.append(visualization_panel.native_render_work_idle())
        global_pool_observations.append(thread_pool.activeThreadCount())
        unrelated_active_observations.append(
            unrelated_started.is_set() and not unrelated_finished.is_set()
        )
        finalized = bool(original_finalize())
        finalizer_results.append(finalized)
        child_finalizer_observations.append(
            visualization_panel.native_render_resources_finalized()
        )
        return finalized

    try:
        runtime.block_next_render(started=render_started, release=render_release)
        # Map and Spectrogram intentionally share the channel-time publication.
        # Invalidate it so this close probe owns a real blocked backend read on
        # every platform, including the reduced headless-macOS view set.
        visualization_panel.mark_refresh_dirty()
        _activate_saliency_tab(visualization_panel, 0)
        _pump_until(app, render_started.is_set, timeout_seconds=3.0)
        render = application_service.get_active_owned_operation(OwnedWorkKind.RENDER)
        if render is None or render.phase is not OwnedWorkPhase.RUNNING:
            raise RuntimeError("Desktop does not own the blocked native render.")
        if visualization_panel.native_render_work_idle():
            raise RuntimeError(
                "Product visualization render did not retain active close ownership."
            )

        unrelated_work = _UnrelatedGlobalPoolWork(
            started=unrelated_started,
            release=unrelated_release,
            finished=unrelated_finished,
        )
        thread_pool.start(unrelated_work)
        _pump_until(app, unrelated_started.is_set, timeout_seconds=3.0)

        visualization_panel.finalize_native_render_resources = (
            finalize_with_measurements
        )
        window.close()
        close_fenced = window.isVisible() and window._closing_in_progress
        if not close_fenced:
            raise RuntimeError("MainWindow did not fence the active product render.")

        render_release.set()
        try:
            _pump_until(
                app,
                lambda: not window.isVisible(),
                timeout_seconds=15.0,
            )
        except RuntimeError as exc:
            view_diagnostics = {}
            for name in ("tab_map", "tab_spectro", "tab_topo", "tab_3d"):
                view = getattr(visualization_panel, name, None)
                idle = getattr(view, "native_render_work_idle", None)
                owner = getattr(view, "_render_cleanup_owner", None)
                if owner is None:
                    owner = getattr(view, "_worker_pool_owner", None)
                view_diagnostics[name] = {
                    "idle": bool(idle()) if callable(idle) else None,
                    "active_workers": getattr(owner, "active_worker_count", None),
                    "shutdown_requested": getattr(
                        view,
                        "_render_shutdown_requested",
                        getattr(view, "_shutdown_requested", None),
                    ),
                }
            preparation = window._panel_preparation
            diagnostics = {
                "window_visible": window.isVisible(),
                "closing_in_progress": window._closing_in_progress,
                "shutdown_fence_active": window._shutdown_fence_active,
                "training_close_ready": window._training_close_ready,
                "training_close_check_in_flight": (
                    window._training_close_check_in_flight
                ),
                "close_retry_pending": window._close_retry_pending,
                "startup_prewarm_worker": (
                    type(window._startup_prewarm_worker).__name__
                    if window._startup_prewarm_worker is not None
                    else None
                ),
                "panel_prepare_workers": [preparation.index]
                if preparation and preparation.worker is not None
                else [],
                "panel_prepare_active_index": preparation.index
                if preparation
                else None,
                "owned_ui_background_idle": window.background_work_snapshot()["idle"],
                "visualization_native_idle": (
                    visualization_panel.native_render_work_idle()
                ),
                "application_background": _background_diagnostics(application_service),
                "views": view_diagnostics,
            }
            raise RuntimeError(
                "Timed out waiting for active-render close: "
                f"{json.dumps(diagnostics, sort_keys=True)}"
            ) from exc
    finally:
        if (
            vars(visualization_panel).get("finalize_native_render_resources")
            is finalize_with_measurements
        ):
            del visualization_panel.finalize_native_render_resources
        render_release.set()
        unrelated_release.set()
    if (
        application_service.get_owned_operation(render.operation_id).phase
        is not OwnedWorkPhase.CANCELLED
    ):
        raise RuntimeError("Desktop did not cancel the blocked native render.")
    _pump_until(app, unrelated_finished.is_set, timeout_seconds=3.0)
    _pump_until(
        app,
        lambda: _captured_2d_resources_released(two_d_resource_refs),
        timeout_seconds=5.0,
        collect_garbage=True,
    )
    _pump_until(
        app,
        lambda: _interactor_closed(interactor_ref),
        timeout_seconds=5.0,
    )
    _pump_until(
        app,
        lambda: _interactor_wrapper_released(interactor_ref),
        timeout_seconds=5.0,
        collect_garbage=True,
    )

    cleanup_states = [
        view._native_plot_cleanup_state
        for view in (
            visualization_panel.tab_map,
            visualization_panel.tab_spectro,
            visualization_panel.tab_topo,
        )
    ]
    child_finalizers_exactly_once = all(
        state is not None and state.finalized and state.release_count == 1
        for state in cleanup_states
    )
    three_d_cleanup_state = visualization_panel.tab_3d._native_interactor_cleanup_state
    child_finalizers_exactly_once = bool(
        child_finalizers_exactly_once
        and three_d_cleanup_state.finalized
        and three_d_cleanup_state.finalize_count == 1
    )
    resources_finalized = (
        bool(finalizer_results)
        and finalizer_results[-1]
        and bool(child_finalizer_observations)
        and child_finalizer_observations[-1]
        and visualization_panel.native_render_resources_finalized()
        and _interactor_wrapper_released(interactor_ref)
    )
    pool_drained_before_close = bool(owned_idle_observations) and all(
        owned_idle_observations
    )
    three_d_interactor_closed: bool | None = (
        _interactor_closed(interactor_ref) if interactive_3d_status == "PASS" else None
    )
    three_d_interactor_wrapper_released: bool | None = (
        _interactor_wrapper_released(interactor_ref)
        if interactive_3d_status == "PASS"
        else None
    )
    three_d_interactor_close_verified: bool | None = (
        bool(
            three_d_cleanup_state.close_attempts > 0
            and three_d_cleanup_state.close_attempts
            == three_d_cleanup_state.close_successes
            and not three_d_cleanup_state.failure
        )
        if interactive_3d_status == "PASS"
        else None
    )
    return {
        "active_render_owned_before_close": True,
        "active_render_owner": "publication_preparation",
        "active_render_close_fenced": close_fenced,
        "active_render_close_completed": not window.isVisible(),
        "pool_drained_before_close": pool_drained_before_close,
        "pool_drained_measurement": "application_owned_visualization",
        "app_owned_render_idle_after_close": (
            visualization_panel.native_render_work_idle()
        ),
        "global_pool_active_at_finalize": max(
            global_pool_observations,
            default=0,
        ),
        "unrelated_global_work_started": unrelated_started.is_set(),
        "unrelated_global_work_active_at_finalize": bool(unrelated_active_observations)
        and all(unrelated_active_observations),
        "unrelated_global_work_completed": unrelated_finished.is_set(),
        "child_finalizers_completed": bool(child_finalizer_observations)
        and child_finalizer_observations[-1],
        "child_finalizers_exactly_once": child_finalizers_exactly_once,
        "two_d_resources_released": _captured_2d_resources_released(
            two_d_resource_refs
        ),
        "three_d_interactor_closed": three_d_interactor_closed,
        "three_d_interactor_wrapper_released": (three_d_interactor_wrapper_released),
        "three_d_interactor_close_verified": three_d_interactor_close_verified,
        "three_d_interactor_close_attempts": (three_d_cleanup_state.close_attempts),
        "three_d_interactor_close_successes": (three_d_cleanup_state.close_successes),
        "three_d_finalizer_count": three_d_cleanup_state.finalize_count,
        "resources_finalized": resources_finalized,
    }


def run_stress(
    *,
    fixture: Path,
    cycles: int,
    warmup_cycles: int = DEFAULT_PRODUCT_WARMUP_CYCLES,
) -> dict[str, object]:
    existing_app = QApplication.instance()
    app = existing_app if isinstance(existing_app, QApplication) else QApplication([])
    try:
        return _measure_render_lifecycle(app, fixture, cycles, warmup_cycles)
    finally:
        drain_qt_runtime_after_event_loop(app)
        if existing_app is None:
            sip.delete(app)


def _measure_render_lifecycle(
    app: QApplication, fixture: Path, cycles: int, warmup_cycles: int
) -> dict[str, object]:
    process = psutil.Process()
    initial_rss = process.memory_info().rss
    native_render_scope = select_native_render_scope(
        sys.platform,
        os.environ.get("CI", ""),
    )

    study = Study()
    service = get_application_service(study)
    for command in (
        ScanSourceCommand(source_path=str(fixture), source_hint="file"),
        PreviewInterpretationCommand(
            choices={"selected_eeg_files": [str(fixture)], "skip_labels": True}
        ),
        ValidateInterpretationCommand(),
        ApplyInterpretationCommand(confirmed=True),
    ):
        load_result = service.execute(command)
        if load_result.failed:
            raise RuntimeError(load_result.message)

    window = MainWindow(study)
    window.resize(1280, 800)
    window.show()
    _pump_events(app, 80)
    panel = cast(Any, open_workflow_panel(window, 1))
    _pump_events(app, 80)

    _exercise_render_cycle(app=app, window=window, panel=panel, cycle=0)
    warmed_rss = process.memory_info().rss
    for cycle in range(cycles):
        _exercise_render_cycle(app=app, window=window, panel=panel, cycle=cycle + 1)

    saliency_metrics = _exercise_saliency_lifecycle(app=app, cycles=cycles)
    publication_runtime = _StressSaliencyFixture(service)
    visualization_panel = _replace_visualization_panel_with_publication_fixture(
        app=app,
        window=window,
        runtime=publication_runtime,
    )
    product_saliency_metrics = _exercise_product_saliency_tabs(
        app=app,
        panel=visualization_panel,
        runtime=publication_runtime,
        process=process,
        cycles=cycles + warmup_cycles,
        native_render_scope=native_render_scope,
    )
    product_memory_samples = cast(
        list[dict[str, int]],
        product_saliency_metrics.pop("product_memory_samples"),
    )
    product_memory_metrics = memory_series_metrics(
        product_memory_samples,
        warmup_cycles=warmup_cycles,
        measurement_cycles=cycles,
    )
    active_3d_worker_metrics = (
        _blocked_active_3d_worker_metrics(
            str(product_saliency_metrics["product_3d_block_reason"])
        )
        if native_render_scope == HEADLESS_MACOS_NATIVE_SCOPE
        else _exercise_active_3d_worker_deletion(app=app)
    )
    thread_pool = QThreadPool.globalInstance()
    if thread_pool is None:
        raise RuntimeError("Qt global thread pool is unavailable.")
    active_close_metrics = _exercise_active_render_close(
        app=app,
        window=window,
        visualization_panel=visualization_panel,
        runtime=publication_runtime,
        application_service=service,
        thread_pool=thread_pool,
        interactive_3d_status=str(product_saliency_metrics["product_3d_status"]),
    )
    # Closing a QMainWindow hides it. Release its Cocoa/Qt children while
    # QApplication and their Python callbacks are still alive.
    window.deleteLater()
    _pump_until(app, lambda: sip.isdeleted(window), timeout_seconds=5.0)
    drain_qt_runtime_after_event_loop(app)

    final_rss = process.memory_info().rss
    result = {
        "cycles": cycles,
        "fixture": str(fixture),
        "qt_qpa_platform": app.platformName(),
        "startup_rss_growth_bytes": max(warmed_rss - initial_rss, 0),
        "total_post_startup_rss_growth_bytes": max(final_rss - warmed_rss, 0),
        "active_qthreadpool_workers": (
            thread_pool.activeThreadCount() if thread_pool is not None else 0
        ),
        **saliency_metrics,
        **product_saliency_metrics,
        "product_saliency_warmup_cycles": warmup_cycles,
        "product_saliency_measurement_cycles": cycles,
        "product_memory_samples": product_memory_samples,
        **product_memory_metrics,
        **active_3d_worker_metrics,
        **active_close_metrics,
        "core_dump_limit_supported": (_NATIVE_PROCESS_SAFETY.core_dump_limit_supported),
        "core_dumps_disabled": _NATIVE_PROCESS_SAFETY.core_dumps_disabled,
    }

    failed_contracts = stress_contract_failures(
        result,
        cycles=cycles,
        warmup_cycles=warmup_cycles,
    )
    if failed_contracts:
        raise RuntimeError(
            "Native render lifecycle contract failed "
            f"({', '.join(failed_contracts)}): {result}"
        )
    memory_failures = memory_contract_failures(
        result,
        warmup_cycles=warmup_cycles,
        measurement_cycles=cycles,
    )
    result["memory_contract_failures"] = memory_failures
    if memory_failures:
        raise RuntimeError(
            "Native render memory contract failed "
            f"({', '.join(memory_failures)}): {result}"
        )
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--cycles", type=int, default=12)
    parser.add_argument(
        "--warmup-cycles",
        type=int,
        default=DEFAULT_PRODUCT_WARMUP_CYCLES,
    )
    parser.add_argument(
        "--require-interactive-3d",
        action="store_true",
        help="Exit nonzero unless the real PyVista/OpenGL probe passes.",
    )
    args = parser.parse_args()
    if args.cycles < 1:
        parser.error("--cycles must be positive")
    if args.warmup_cycles < 1:
        parser.error("--warmup-cycles must be positive")
    fixture = args.fixture.expanduser().resolve()
    if not fixture.is_file():
        parser.error(f"fixture does not exist: {fixture}")

    try:
        with isolated_capture_config():
            result = run_stress(
                fixture=fixture,
                cycles=args.cycles,
                warmup_cycles=args.warmup_cycles,
            )
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 1
    print("UI_NATIVE_STRESS=" + json.dumps(result, sort_keys=True))
    probe = cast(dict[str, object], result["interactive_3d_probe"])
    if args.require_interactive_3d and probe["status"] != "PASS":
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
