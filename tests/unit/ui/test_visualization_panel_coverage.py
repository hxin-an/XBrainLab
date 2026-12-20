"""Contract coverage for publication-backed VisualizationPanel behavior."""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Any, cast
from unittest.mock import patch

import numpy as np
import pytest
import pyvistaqt
from matplotlib.figure import Figure
from PyQt6.QtCore import QRunnable, QSignalBlocker, Qt, QThreadPool
from PyQt6.QtWidgets import QApplication, QLabel

from tests.unit.ui.button_pixels import assert_result_popup
from tests.unit.ui.visualization.render_view_spy import (
    NativeInteractor,
    RecordingInteractor,
    current_view,
    displayed_message,
    expect_view_calls,
    observe_render_view,
    panel_render_service,
    publish_panel_state,
    render_panel,
    render_publication,
    render_service,
    spy,
    wait_for_plot,
)
from tests.unit.ui.visualization.render_view_spy import render_data as _render_data
from XBrainLab.backend.application import (
    SaliencyCrossFoldIdentity,
    SaliencyPlanIdentity,
    SaliencyRenderData,
    SaliencyRenderPublication,
    SaliencyRenderRequest,
    SaliencyRunIdentity,
)
from XBrainLab.backend.application.commands import SaliencyCommand
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.owned_work import OwnedWorkPhase
from XBrainLab.backend.application.results import ChangedState, CommandResult
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
    SaliencyRunCoverageSnapshot,
    VisualizationStateSnapshot,
)
from XBrainLab.backend.application.view_publication import ApplicationViewStore
from XBrainLab.backend.training.state import TrainingReadBoundary
from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine
from XBrainLab.ui.interaction_outcome import InteractionStatus
from XBrainLab.ui.panels.visualization.panel import (
    VisualizationPanel,
)
from XBrainLab.ui.panels.visualization.saliency_views import (
    base_saliency_view,
    plot_3d_view,
)
from XBrainLab.ui.panels.visualization.saliency_views.map_view import SaliencyMapWidget


def _covered_classes(*classes) -> SaliencyMethodCoverageSnapshot:
    return SaliencyMethodCoverageSnapshot(
        method="Gradient",
        available=True,
        complete=True,
        classes=[
            SaliencyClassCoverageSnapshot(
                index, label, event_code=code, store_key=key, available=True
            )
            for index, (label, code, key) in enumerate(classes)
        ],
    )


def _two_fold_saliency_choice():
    return {
        "identity": {
            "members": [
                {"plan_index": 0, "run_index": 0},
                {"plan_index": 1, "run_index": 0},
            ]
        },
        "display_name": "All Folds",
        "run_label": "Run 1 (Summary)",
        "methods": ["Gradient"],
        "source_split": "test",
        "fold_count": 2,
        "classes": [
            {
                "class_index": 0,
                "display_name": "left",
                "event_code": 769,
                "store_key": 0,
            }
        ],
    }


def _finished_evaluation_choice():
    return {
        "identity": {
            "members": [
                {"plan_index": 2, "run_index": 0},
                {"plan_index": 3, "run_index": 0},
            ]
        },
        "display_name": "Fold Set 2",
        "run_label": "Run 1 (Summary)",
        "evaluation_splits": ["test"],
        "fold_count": 2,
        "sample_count": 12,
        "saliency_available": False,
        "saliency_reason": "Saliency has not been computed for this Fold Set.",
    }


def _visualization_result(
    *run_coverages: SaliencyRunCoverageSnapshot,
    cross_fold_choices: tuple[dict[str, object], ...] = (),
    evaluation_cross_fold_choices: tuple[dict[str, object], ...] = (),
) -> CommandResult:
    state = replace(
        ApplicationStateSnapshot.empty(),
        visualization=VisualizationStateSnapshot(
            saliency_available=any(
                method.available for run in run_coverages for method in run.methods
            ),
            saliency_coverage=list(run_coverages),
        ),
    )
    return CommandResult.success_result(
        command_name="visualize",
        message="Visualization ready.",
        state=state,
        changed_state=ChangedState(),
        diagnostics={
            "payload_type": "visualization_summary",
            "available": True,
            "plot_views_available": True,
            "saliency_cross_fold_choices": list(cross_fold_choices),
            "evaluation_cross_fold_choices": list(evaluation_cross_fold_choices),
        },
    )


def _run_coverage(
    plan_index: int,
    run_index: int = 0,
    *,
    model_name: str = "EEGNet",
    run_name: str = "",
    methods: tuple[SaliencyMethodCoverageSnapshot, ...] | None = None,
) -> SaliencyRunCoverageSnapshot:
    return SaliencyRunCoverageSnapshot(
        plan_index=plan_index,
        run_index=run_index,
        model_name=model_name,
        run_name=run_name,
        methods=list(methods or (_covered_classes(("left", 0, None)),)),
    )


def _single_run_result() -> CommandResult:
    return _visualization_result(_run_coverage(0))


def _publish_eegnet_run(panel):
    return publish_panel_state(panel, _single_run_result())


def _select_run(panel, run_identity: SaliencyRunIdentity) -> None:
    with patch.object(panel, "on_update"):
        for combo, identity in (
            (panel.plan_combo, run_identity.plan),
            (panel.run_combo, run_identity),
        ):
            index = next(
                i for i in range(combo.count()) if combo.itemData(i) == identity
            )
            combo.setCurrentIndex(index)
    assert panel.run_combo.currentData() == run_identity


@pytest.fixture
def panel(qtbot):
    return render_panel(qtbot)


@pytest.fixture
def map_submission(panel, qtbot):
    """Let the real view create its request and hold it at the worker queue."""
    view = panel.tab_map
    with (
        patch.object(
            base_saliency_view._MATPLOTLIB_RENDER_COORDINATOR, "submit_render"
        ) as queue,
        patch.object(view, "update_plot", wraps=view.update_plot) as update,
    ):

        def wait_for_submission(count):
            qtbot.waitUntil(
                lambda: update.call_count >= count and panel.native_render_work_idle()
            )
            assert update.call_count == queue.call_count == count
            target, request = queue.call_args.args
            assert target is view
            assert request.generation == view.active_render_generation
            assert request.publication_generation == update.call_args.args[0].generation
            return update.call_args

        yield wait_for_submission


@pytest.mark.parametrize(
    "selector_name",
    ("plan_combo", "run_combo", "subject_combo", "method_combo", "saliency_combo"),
)
@pytest.mark.parametrize("item_count", (2, 50))
def test_visualization_popup_has_no_white_bands_and_keeps_keyboard_selection(
    panel, qtbot, qapp, tmp_path, selector_name, item_count
):
    """Inspect the popup frame, not only the already-dark list viewport."""
    panel.resize(1000, 600)
    keys = [Qt.Key.Key_Down]
    if item_count > 8:
        keys.append(Qt.Key.Key_End)
    assert_result_popup(
        qtbot,
        qapp,
        panel,
        selector_name,
        item_count,
        tmp_path / f"{selector_name}-popup.png",
        keys=keys,
    )


def test_overview_class_activation_invalidates_existing_native_binding(
    panel, qtbot, map_submission
):
    """Changing display mode/class must rerender an already bound canvas."""
    coverage = _covered_classes(("motor", 10, "left-key"), ("motor", 20, "right-key"))
    result = _visualization_result(_run_coverage(0, methods=(coverage,)))
    publication = publish_panel_state(panel, result)
    service = render_service(panel)
    data = replace(
        _render_data(),
        saliency_by_class={
            "left-key": np.ones((1, 2, 3)),
            "right-key": np.full((1, 2, 3), 2.0),
        },
        class_map=(("left-key", "motor"), ("right-key", "motor")),
        event_ids={"motor": 10},
    )
    spy(service.get_saliency_render).side_effect = (
        lambda request: SaliencyRenderPublication(
            request=request,
            generation=publication.generation,
            training_generation=1,
            data=data,
        )
    )
    view = panel.tab_map
    panel.on_update()
    overview_call = map_submission(1)
    overview = overview_call.args[0].operation_id
    assert service.get_owned_operation(overview).phase is OwnedWorkPhase.RUNNING
    assert overview_call.kwargs == {
        "selected_label_key": None,
        "display_mode": "all",
    }

    assert not view._detail_interactions_enabled
    overview_generation = view.active_render_generation
    view.class_selected.emit("right-key")
    detail_call = map_submission(2)
    assert service.get_owned_operation(overview).phase is OwnedWorkPhase.CANCELLED
    detail = detail_call.args[0].operation_id
    assert view._detail_interactions_enabled
    assert detail != overview
    assert detail_call.kwargs == {
        "selected_label_key": "right-key",
        "display_mode": "single",
    }
    assert view.active_render_generation > overview_generation
    view.render_terminal.emit(
        view.active_render_generation, publication.generation, "completed"
    )
    qtbot.waitUntil(
        lambda: service.get_owned_operation(detail).phase is OwnedWorkPhase.COMPLETED
    )
    assert panel.saliency_combo.currentData() == "right-key"


@pytest.mark.parametrize(
    "view",
    ("channel_time", "topographic_map", "three_dimensional"),
)
def test_normalized_render_worker_claims_the_raw_operation_identity(view) -> None:
    service = panel_render_service()
    normalized_request = SaliencyRenderRequest(
        publication_generation=7,
        run=SaliencyRunIdentity(
            plan=SaliencyPlanIdentity(plan_index=0),
            run_index=1,
        ),
        method="Gradient",
        normalize=True,
        view=cast(Any, view),
    )
    raw_request = replace(normalized_request, normalize=False)
    operation = service.begin_saliency_render(raw_request)
    returned_request, raw_publication, normalized_publication = (
        VisualizationPanel._load_saliency_render(
            service, normalized_request, operation.operation_id
        )
    )
    assert returned_request is normalized_request
    assert not isinstance(raw_publication, PreconditionError)
    assert raw_publication.request == raw_request
    assert raw_publication.operation_id == operation.operation_id
    assert normalized_publication is not None
    assert normalized_publication.request == normalized_request
    assert normalized_publication.operation_id == operation.operation_id
    assert (
        service.get_owned_operation(operation.operation_id).phase
        is OwnedWorkPhase.RUNNING
    )


def test_dirty_publication_releases_uncommitted_render(panel, map_submission):
    publication = _publish_eegnet_run(panel)
    panel.on_update()
    operation = map_submission(1).args[0].operation_id
    lookup = panel._query_port.get_owned_operation
    assert lookup(operation).phase is OwnedWorkPhase.RUNNING
    panel.mark_refresh_dirty()
    assert lookup(operation).phase is OwnedWorkPhase.CANCELLED
    assert not panel._native_render_bindings


def test_publication_runtime_composes_through_active_real_map_view(qtbot, monkeypatch):
    from XBrainLab.ui.panels.visualization.saliency_views.base_saliency_view import (
        SaliencyViewUnavailableError,
    )

    panel = render_panel(qtbot)
    service = render_service(panel)
    result = _single_run_result()
    assert isinstance(result.state, ApplicationStateSnapshot)
    publication = ApplicationViewStore(
        result.state, TrainingReadBoundary.no_trainer()
    ).read()
    monkeypatch.setattr(service, "get_view_publication", lambda: publication)

    def execute(command, *, expected_publication_generation=None, **_kwargs):
        assert expected_publication_generation in {None, publication.generation}
        return replace(
            result,
            command_name=command.name.value,
            diagnostics={
                **result.diagnostics,
                "visualization_publication_generation": publication.generation,
            },
        )

    monkeypatch.setattr(service, "_execute_command", execute)
    samples = np.arange(12.0).reshape(2, 2, 3)
    spy(service.get_saliency_render).side_effect = lambda request: replace(
        render_publication(request),
        data=replace(_render_data(), saliency_by_class={0: samples}),
    )

    previous_canvas = panel.tab_map.canvas
    panel.update_panel()

    qtbot.waitUntil(
        lambda: (
            panel.tab_map.native_render_work_idle()
            and panel.tab_map.fig is not None
            and panel.tab_map.canvas is not None
            and panel.tab_map.canvas is not previous_canvas
            and bool(panel.tab_map.fig.axes)
            and panel.tab_map.error_label.isHidden()
        ),
        timeout=5000,
    )

    assert panel.tab_map.fig is not None
    assert panel.tab_map.canvas is not None
    axes = panel.tab_map.fig.axes[0]
    np.testing.assert_array_equal(axes.images[0].get_array(), [[3, 4, 5], [6, 7, 8]])
    fetch = spy(service.get_saliency_render)
    fetch.assert_called_once()
    request = fetch.call_args.args[0]
    assert request.publication_generation == publication.generation
    assert request.run == panel.run_combo.currentData()
    assert panel.tabs.currentWidget() is panel.tab_map

    assert panel.tab_map.canvas.isVisibleTo(panel.tab_map)
    panel.tab_map.require_complete_saliency_coverage("Gradient")
    operation = panel.tab_map.property("operationId")
    publication = replace(publication, stale=True)
    assert not panel._refresh_application_publication()
    assert not panel.tab_map.canvas.isVisibleTo(panel.tab_map)
    assert not panel.tab_map.error_label.isHidden()
    assert panel.tab_map.active_render_publication_generation is None
    assert panel._current_saliency_request() is None
    # The canvas commits before Qt delivers the queued terminal to the panel.
    qtbot.waitUntil(lambda: not panel._native_render_bindings)
    assert service.get_owned_operation(operation).phase is OwnedWorkPhase.COMPLETED
    with pytest.raises(SaliencyViewUnavailableError, match="has not been published"):
        panel.tab_map.require_complete_saliency_coverage("Gradient")


def test_real_panel_close_ignores_global_pool_saturation_before_submission(
    qtbot,
    lazy_window,
    monkeypatch,
):
    global_started = threading.Event()
    global_release = threading.Event()
    global_finished = threading.Event()
    render_started = threading.Event()
    render_release = threading.Event()

    class _GlobalBlocker(QRunnable):
        def run(self) -> None:
            global_started.set()
            global_release.wait(timeout=5.0)
            global_finished.set()

    def render(_data, _absolute, *_display_options) -> Figure:
        render_started.set()
        assert render_release.wait(timeout=5.0)
        figure = Figure()
        figure.set_label("owned-pool-render")
        figure.add_subplot(111).plot([0, 1], [1, 0])
        return figure

    monkeypatch.setattr(SaliencyMapWidget, "_render_plot", staticmethod(render))
    pool = QThreadPool.globalInstance()
    assert pool is not None
    qtbot.waitUntil(lambda: pool.activeThreadCount() == 0, timeout=2000)
    previous_max_threads = pool.maxThreadCount()

    window = lazy_window
    panel = render_panel(qtbot, parent=window)
    window.visualization_panel = panel
    # Prime the summary before blocking the global command pool. Only
    # saliency rendering must proceed independently of that pool.
    _publish_eegnet_run(panel)
    window.show()
    blocker = _GlobalBlocker()
    pool.setMaxThreadCount(1)
    try:
        pool.start(blocker)
        qtbot.waitUntil(global_started.is_set, timeout=1000)
        panel.on_update()
        qtbot.waitUntil(render_started.is_set, timeout=1000)
        spy(render_service(panel).get_saliency_render).assert_called_once()
        assert pool.activeThreadCount() == 1

        with patch.object(
            window.window_geometry, "persist_before_close", return_value=True
        ):
            window.close()
            assert window.isVisible()
            assert window._closing_in_progress is True
            assert global_finished.is_set() is False

            render_release.set()
            qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)

        assert global_finished.is_set() is False
        assert pool.activeThreadCount() == 1
        assert panel.native_render_work_idle() is True
        assert panel.native_render_resources_finalized() is True
    finally:
        render_release.set()
        global_release.set()
        try:
            qtbot.waitUntil(global_finished.is_set, timeout=3000)
            qtbot.waitUntil(panel.native_render_work_idle, timeout=3000)
            if not panel.native_render_resources_finalized():
                panel.begin_native_render_shutdown()
                assert panel.finalize_native_render_resources() is True
        finally:
            pool.setMaxThreadCount(previous_max_threads)
            window.hide()


def test_tab_switch_invalidates_previous_saliency_view(panel):
    previous = panel.tab_map
    with (
        patch.object(panel, "on_update"),
        patch.object(
            previous,
            "invalidate_render_publication",
            wraps=previous.invalidate_render_publication,
        ) as invalidate,
    ):
        panel.tabs.setCurrentIndex(1)
    invalidate.assert_called_once_with()
    assert panel._last_active_saliency_view is panel.tab_spectro


def test_panel_shutdown_fences_all_saliency_views(panel):
    with expect_view_calls(panel, "begin_render_shutdown"):
        panel.begin_native_render_shutdown()
    with patch.object(panel.tab_topo, "native_render_work_idle", return_value=False):
        assert panel.native_render_work_idle() is False
    assert panel.native_render_work_idle() is True
    with expect_view_calls(panel, "cancel_render_shutdown"):
        panel.cancel_native_render_shutdown()


def test_panel_cleanup_fences_late_saliency_worker_callbacks(active_render):
    panel, active, signals = active_render
    operation_id = active.operation_id
    assert operation_id

    with (
        expect_view_calls(panel, "begin_render_shutdown"),
        patch.object(
            panel.tab_map, "show_error", wraps=panel.tab_map.show_error
        ) as error,
    ):
        panel.cleanup()
        assert panel._native_render_shutdown_requested
        assert not panel.native_render_work_idle()
        publication = replace(
            render_publication(active.request), operation_id=operation_id
        )
        signals.result.emit((active.request, publication, None))
        signals.error.emit((RuntimeError, "late error", ""))
        signals.finished.emit()
        assert panel.native_render_work_idle()
        assert panel._saliency_render_job is None
        assert (
            panel._query_port.get_owned_operation(operation_id).phase
            is OwnedWorkPhase.CANCELLED
        )
        panel.tab_map.update_plot.assert_not_called()
        error.assert_not_called()


def test_deferred_delete_fences_the_active_render_without_a_close_event(qapp):
    from PyQt6 import sip
    from PyQt6.QtCore import QEvent

    panel = render_panel(None)
    runtime = render_service(panel)
    _publish_eegnet_run(panel)
    with patch("XBrainLab.ui.panels.visualization.panel.PythonThreadWorker.start"):
        panel.on_update()
    job = panel._saliency_render_job
    assert job is not None
    operation_id = job.operation_id
    assert operation_id
    signals = job.worker.signals
    panel.deleteLater()
    QApplication.sendPostedEvents(panel, QEvent.Type.DeferredDelete)
    assert sip.isdeleted(panel)
    assert runtime.get_owned_operation(operation_id).cancel_requested

    signals.error.emit((RuntimeError, "failure after deferred deletion", ""))
    signals.finished.emit()
    assert panel._saliency_render_job is None
    assert runtime.get_owned_operation(operation_id).phase is OwnedWorkPhase.CANCELLED


def test_identical_fold_labels_preserve_exact_cohort_and_reset_subject(
    panel,
):
    first = _two_fold_saliency_choice()
    second = {**first, "identity": _finished_evaluation_choice()["identity"]}
    result = _visualization_result(cross_fold_choices=(first, second))
    publish_panel_state(panel, result)
    assert panel.plan_combo.itemText(0) == panel.plan_combo.itemText(1)
    with patch.object(panel, "on_update"):
        panel.subject_combo.addItem("Subject 9", 9)
        panel.subject_combo.setCurrentIndex(1)
        panel.plan_combo.setCurrentIndex(1)
    expected = SaliencyCrossFoldIdentity(
        tuple(SaliencyRunIdentity(SaliencyPlanIdentity(i), 0) for i in (2, 3))
    )
    assert panel.run_combo.currentData() == expected
    assert panel.subject_combo.currentData() is None
    publish_panel_state(panel, result)
    assert panel.run_combo.currentData() == expected


@pytest.fixture
def active_render(panel):
    """Keep a real application operation owned until the queued finish arrives."""

    observe_render_view(panel.tab_map)
    _publish_eegnet_run(panel)
    with patch(
        "XBrainLab.ui.panels.visualization.panel.PythonThreadWorker.start"
    ) as start:
        panel.on_update()
        start.assert_called_once()
        job = panel._saliency_render_job
        assert job is not None
        try:
            yield panel, job, job.worker.signals
        finally:
            if panel._saliency_render_job is job:
                job.worker.signals.finished.emit()
            start.assert_called_once()


def test_saliency_worker_ownership_lasts_until_finished_callback(
    active_render,
):
    panel, active, signals = active_render
    panel._request_saliency_render(replace(active.request, method="SmoothGrad"))
    assert active.pending is not None

    assert panel.native_render_work_idle() is False

    # Returning A while A's Qt callbacks are queued must clear stale B rather
    # than replace the still-owned worker or launch B after A finishes.
    panel._request_saliency_render(active.request)

    assert panel._saliency_render_job is active
    assert active.pending is None
    signals.finished.emit()

    assert panel._saliency_render_job is None
    assert panel.native_render_work_idle() is True


def test_saliency_worker_error_for_fresh_task_finishes_owned_operation(active_render):
    panel, active, signals = active_render
    operation_id = active.operation_id
    assert operation_id
    view = current_view(panel)
    with patch.object(view, "show_error", wraps=view.show_error) as error:
        signals.error.emit(("RuntimeError", "boom"))
    error.assert_called_once()
    assert displayed_message(view).startswith("Error: ")

    failed = panel._query_port.get_owned_operation(operation_id)
    assert failed.phase is OwnedWorkPhase.FAILED
    assert failed.message == "boom"


def test_saliency_worker_requeues_active_task_after_its_result_was_discarded(
    active_render,
):
    panel, active, signals = active_render
    operation_id = active.operation_id
    assert operation_id
    publication = replace(render_publication(active.request), operation_id=operation_id)
    with QSignalBlocker(panel.method_combo):
        panel.method_combo.addItem("SmoothGrad")
        panel.method_combo.setCurrentText("SmoothGrad")
        signals.result.emit((active.request, publication, None))
        panel.method_combo.setCurrentText("Gradient")
    assert active.discarded is True
    assert not panel._saliency_render_cache

    # A completed while B was selected, so A's result was intentionally
    # discarded. Returning to A before its finished signal must queue a fresh
    # A request instead of leaving the view on a permanent loading message.
    panel._request_saliency_render(active.request)

    assert active.pending == active.request

    with patch(
        "XBrainLab.ui.panels.visualization.panel.PythonThreadWorker.start"
    ) as restart:
        signals.finished.emit()
        restart.assert_called_once()
    retry = panel._saliency_render_job
    assert retry is not None and retry.request == active.request
    assert retry.operation_id != operation_id
    # Late terminal notifications belong to the old worker, even when both
    # requests have identical data and display settings.
    signals.finished.emit()
    assert panel._saliency_render_job is retry
    retry.worker.signals.finished.emit()
    assert panel.native_render_work_idle()


def test_saliency_worker_terminal_for_current_result_avoids_duplicate_render(
    active_render,
):
    panel, active, signals = active_render
    publication = replace(
        render_publication(active.request), operation_id=active.operation_id
    )
    signals.result.emit((active.request, publication, None))

    panel.tab_map.update_plot.assert_called_once()
    assert panel.tab_map.update_plot.call_args.args[0] is publication
    assert not panel._saliency_render_cache
    assert active.discarded is False

    panel._request_saliency_render(active.request)

    assert active.pending is None


def test_panel_native_resource_finalizer_is_idempotent(panel):
    with expect_view_calls(panel, "finalize_native_render_resources"):
        assert panel.native_render_resources_finalized() is False
        assert panel.finalize_native_render_resources() is True
        assert panel.finalize_native_render_resources() is True
        assert panel.native_render_resources_finalized() is True


def test_real_panel_propagates_3d_native_close_failure_until_verified(qtbot):
    panel = render_panel(qtbot)

    plotter = NativeInteractor(panel.tab_3d, failure="close")
    panel.begin_native_render_shutdown()

    assert panel.native_render_work_idle() is True
    assert panel.finalize_native_render_resources() is False
    assert panel.native_render_resources_finalized() is False
    assert panel.tab_3d.plotter_widget is plotter
    assert plotter.delete_later_calls == 0

    plotter.failure = None
    assert panel.finalize_native_render_resources() is True
    assert panel.native_render_resources_finalized() is True
    assert panel.tab_3d.plotter_widget is None
    assert plotter.close_calls == 2
    assert plotter.delete_later_calls == 1
    cleanup_state = panel.tab_3d._native_interactor_cleanup_state
    assert cleanup_state.finalized is True
    assert cleanup_state.finalize_count == 1
    assert cleanup_state.close_attempts == 2
    assert cleanup_state.close_successes == 1


def test_cancelled_shutdown_resubmits_active_tab_with_current_publication(
    panel,
):
    publication = _publish_eegnet_run(panel)
    assert publication.usable

    with (
        expect_view_calls(panel, "cancel_render_shutdown"),
        patch.object(panel, "on_update") as on_update,
    ):
        panel.begin_native_render_shutdown()
        panel.cancel_native_render_shutdown()

    assert panel._application_view_publication is publication
    assert panel.tabs.currentWidget() is panel.tab_map
    on_update.assert_called_once_with()


@pytest.fixture
def held_render():
    started, release = threading.Event(), threading.Event()
    workers = []

    def record():
        workers.append(threading.get_ident())
        if len(workers) == 1:
            started.set()
            assert release.wait(timeout=3.0)

    try:
        yield record, started, release
    finally:
        release.set()
    assert len(workers) == 2
    assert all(worker != threading.get_ident() for worker in workers)


def _cancel_and_resume_render(qtbot, panel, started, release, *, ready, expected_view):
    try:
        panel.on_update()
        qtbot.waitUntil(started.is_set, timeout=2000)
        panel.begin_native_render_shutdown()
    finally:
        release.set()
    qtbot.waitUntil(panel.native_render_work_idle, timeout=3000)
    panel.cancel_native_render_shutdown()
    qtbot.waitUntil(lambda: ready() and panel.native_render_work_idle(), timeout=3000)
    fetch = spy(render_service(panel).get_saliency_render)
    assert fetch.call_args.args[0].view == expected_view


def test_cancelled_shutdown_resubmits_2d_publication_to_true_worker(
    qtbot,
    held_render,
    monkeypatch,
):
    panel = render_panel(qtbot)
    _publish_eegnet_run(panel)
    assert panel._query_port is not None
    record, first_started, release_first = held_render

    render_count = 0

    def render(_data, _absolute, *_display_options) -> Figure:
        nonlocal render_count
        render_count += 1
        figure = Figure()
        figure.set_label(f"resumed-2d-{render_count}")
        figure.add_subplot(111).plot([0, 1], [render_count, 0])
        record()
        return figure

    monkeypatch.setattr(SaliencyMapWidget, "_render_plot", staticmethod(render))
    _cancel_and_resume_render(
        qtbot,
        panel,
        first_started,
        release_first,
        ready=lambda: panel.tab_map.fig is not None
        and panel.tab_map.fig.get_label() == "resumed-2d-2",
        expected_view="channel_time",
    )
    assert render_count == 2
    assert panel.tab_map.error_label.isHidden()


def _scalp_data():
    return replace(
        _render_data(),
        channel_names=("C3", "C4", "Fz"),
        channel_positions=((-0.04, 0, 0.08), (0.04, 0, 0.08), (0, 0.04, 0.08)),
        saliency_by_class={0: np.ones((1, 3, 3))},
    )


def _select_recorded_3d_tab(panel, monkeypatch):
    """Exercise the real 3D worker without requiring an OpenGL display."""
    monkeypatch.setattr(
        plot_3d_view.Saliency3DPlotWidget,
        "_interactive_3d_runtime_available",
        staticmethod(lambda: (True, "")),
    )
    monkeypatch.setattr(pyvistaqt, "QtInteractor", RecordingInteractor)
    with QSignalBlocker(panel.tabs):
        panel.tabs.setCurrentIndex(3)


def test_cancelled_shutdown_resubmits_3d_publication_to_true_worker(
    qtbot,
    held_render,
    local_saliency_meshes,
    monkeypatch,
):
    def render(request):
        return replace(render_publication(request), data=_scalp_data())

    panel = render_panel(qtbot, render=render)
    _publish_eegnet_run(panel)
    assert panel._query_port is not None
    record, first_started, release_first = held_render
    load_models = Saliency3DEngine._load_models

    def load_meshes(engine):
        record()
        load_models(engine)

    monkeypatch.setattr(Saliency3DEngine, "_load_models", load_meshes)
    _select_recorded_3d_tab(panel, monkeypatch)

    _cancel_and_resume_render(
        qtbot,
        panel,
        first_started,
        release_first,
        ready=lambda: panel.tab_3d.scene_ready,
        expected_view="three_dimensional",
    )
    plot_widgets = []
    for index in range(panel.tab_3d.plot_layout.count()):
        item = panel.tab_3d.plot_layout.itemAt(index)
        if item is not None:
            plot_widgets.append(item.widget())
    assert isinstance(panel.tab_3d.plotter_widget, RecordingInteractor)
    assert len(panel.tab_3d.plotter_widget.frames) == 1
    assert panel.tab_3d.plotter_widget in plot_widgets
    assert not any(
        isinstance(widget, QLabel) and widget.text() == "Preparing 3D view..."
        for widget in plot_widgets
    )


@pytest.mark.parametrize("switch", ["after", "during", "back", "burst", "shutdown"])
def test_shared_saliency_selector_drives_real_3d_worker(
    qtbot, monkeypatch, switch, local_saliency_meshes
):
    def render(request):
        return SaliencyRenderPublication(
            request=request,
            generation=publication.generation,
            training_generation=1,
            data=data,
        )

    panel = render_panel(qtbot, render=render)
    coverage = _covered_classes(("left", 1, "0"), ("right", 2, "1"))
    publication = publish_panel_state(
        panel,
        _visualization_result(_run_coverage(0, methods=(coverage,))),
    )
    data = replace(
        _scalp_data(),
        saliency_by_class={"0": np.ones((1, 3, 3)), "1": np.full((1, 3, 3), 2.0)},
        class_map=((1, "left"), (2, "right")),
        event_ids={"left": 1, "right": 2},
    )
    rendered_keys = []

    process = Saliency3DEngine.process_data

    def record_selection(engine, render_data, key, **kwargs):
        rendered_keys.append((key, threading.get_ident()))
        assert render_data.class_map == data.class_map
        return process(engine, render_data, key, **kwargs)

    monkeypatch.setattr(Saliency3DEngine, "process_data", record_selection)
    _select_recorded_3d_tab(panel, monkeypatch)

    def choose(key):
        index = panel.saliency_combo.findData(key)
        assert index >= 0
        panel.saliency_combo.setCurrentIndex(index)

    def on_terminal(_generation, _publication, phase):
        # The panel receives this signal queued, after this slot.
        if phase != "completed" or len(rendered_keys) != 1:
            return
        choose("1")
        if switch in {"back", "burst"}:
            choose("0")
        if switch == "burst":
            choose("1")
        if switch == "shutdown":
            panel.begin_native_render_shutdown()

    def settled():
        return panel.native_render_work_idle() and not panel._native_render_bindings

    if switch != "after":
        panel.tab_3d.render_terminal.connect(on_terminal)
    expected = ["0"] if switch in {"back", "shutdown"} else ["0", "1"]
    assert panel._query_port is not None
    panel.on_update()
    if switch == "after":
        qtbot.waitUntil(lambda: bool(rendered_keys) and settled(), timeout=3000)
        assert panel.saliency_combo.currentData() == "0"
        choose("1")
    qtbot.waitUntil(
        lambda: len(rendered_keys) == len(expected) and settled(),
        timeout=3000,
    )

    assert panel.saliency_combo.currentData() == ("0" if switch == "back" else "1")
    assert [key for key, _thread in rendered_keys] == expected
    if switch != "shutdown":
        assert panel.tab_3d.scene_ready
        assert isinstance(panel.tab_3d.plotter_widget, RecordingInteractor)
        np.testing.assert_allclose(
            panel.tab_3d.plotter_widget.frames[-1], float(expected[-1]) + 1
        )
    assert all(worker != threading.get_ident() for _key, worker in rendered_keys)


def _select_cross_fold(panel):
    result = _visualization_result(
        _run_coverage(0),
        _run_coverage(1),
        cross_fold_choices=(_two_fold_saliency_choice(),),
    )
    publication = publish_panel_state(panel, result)
    index = panel.plan_combo.findText("All Folds")
    assert index > 0
    with patch.object(panel, "on_update"):
        panel.plan_combo.setCurrentIndex(index)
    identity = panel.run_combo.currentData()
    assert isinstance(identity, SaliencyCrossFoldIdentity)
    return publication, identity


def _render_requests(qtbot, panel, data):
    worker_threads = []
    gui_thread = threading.get_ident()

    def get_render(request):
        worker_threads.append(threading.get_ident())
        return SaliencyRenderPublication(
            request=request,
            generation=request.publication_generation,
            training_generation=8,
            data=data,
        )

    view = current_view(panel)
    spy(view.update_plot).reset_mock()
    fetch = spy(render_service(panel).get_saliency_render)
    fetch.side_effect = get_render
    panel.on_update()
    wait_for_plot(qtbot, panel, view)
    assert len(worker_threads) == 1 and worker_threads[0] != gui_thread
    return view, [call.args[0] for call in fetch.call_args_list]


def _uncomputed_fold_set(*earlier):
    return _visualization_result(
        *earlier,
        *(
            _run_coverage(
                index, methods=(SaliencyMethodCoverageSnapshot(method="Gradient"),)
            )
            for index in (2, 3)
        ),
        evaluation_cross_fold_choices=(_finished_evaluation_choice(),),
    )


def _items(combo):
    return [combo.itemData(index) for index in range(combo.count())]


def _captions(combo):
    return [combo.itemText(index) for index in range(combo.count())]


class TestRefreshCombos:
    @pytest.mark.parametrize("computing", [False, True], ids=["command", "compute"])
    def test_refresh_keeps_fold_fenced_until_idle(self, panel, computing):
        _publish_eegnet_run(panel)
        assert panel.plan_combo.isEnabled()
        if computing:
            panel._saliency_compute_in_progress = True
            panel._active_saliency_operation_id = "saliency-operation-1"
        panel.set_busy(not computing)
        # The owned compute outlives command submission and keeps its own fence.
        with patch.object(panel, "on_update"):
            panel.refresh_combos()
        assert not panel.plan_combo.isEnabled()
        panel._saliency_compute_in_progress = False
        panel._active_saliency_operation_id = None
        panel.set_busy(False)
        assert panel.plan_combo.isEnabled()

    def test_idle_after_cleared_busy_selection_does_not_enable_empty_fold(self, panel):
        _publish_eegnet_run(panel)
        panel.set_busy(True)
        panel._clear_plan_controls()
        panel.set_busy(False)
        assert panel.plan_combo.count() == 0
        assert not panel.plan_combo.isEnabled()

    def test_empty_publication_has_no_selectable_fold(self, panel):
        publication = publish_panel_state(panel, _visualization_result())

        assert publication.usable is True
        assert panel.plan_combo.count() == 0
        assert panel.plan_combo.placeholderText() == "Select a fold"
        assert panel.plan_combo.currentIndex() == -1
        assert not panel.plan_combo.isEnabled()
        assert panel.run_combo.count() == 0
        assert not panel.subject_combo.isEnabled()

    def test_populates_sorted_typed_plan_and_run_identities(self, panel):
        result = _visualization_result(
            _run_coverage(1, 1, model_name="SCCNet", run_name="Repeat B"),
            _run_coverage(0, 1, run_name="Repeat B"),
            _run_coverage(1, model_name="SCCNet", run_name="Repeat A"),
            _run_coverage(0, run_name="Repeat A"),
        )

        publish_panel_state(panel, result)

        plan_zero = SaliencyPlanIdentity(plan_index=0)
        plan_one = SaliencyPlanIdentity(plan_index=1)
        assert _captions(panel.plan_combo) == ["Fold 1", "Fold 2"]
        assert panel.plan_combo.isEnabled()
        assert panel.plan_combo.currentData() == plan_zero
        assert panel.plan_combo.itemData(0) == plan_zero
        assert panel.plan_combo.itemData(1) == plan_one
        assert isinstance(panel.plan_combo.itemData(0), SaliencyPlanIdentity)
        assert _items(panel.run_combo) == [
            SaliencyRunIdentity(plan=plan_zero, run_index=0),
            SaliencyRunIdentity(plan=plan_zero, run_index=1),
        ]
        assert _captions(panel.run_combo) == ["Run 1", "Run 2"]

        _select_run(
            panel,
            SaliencyRunIdentity(plan=plan_one, run_index=1),
        )

        assert _items(panel.run_combo) == [
            SaliencyRunIdentity(plan=plan_one, run_index=0),
            SaliencyRunIdentity(plan=plan_one, run_index=1),
        ]
        assert panel.run_combo.findText("Average") == -1

    @pytest.mark.parametrize(
        "invalid_member", [None, {"plan_index": 0.5, "run_index": 0}]
    )
    def test_malformed_fold_member_never_selects_a_different_cohort(
        self, panel, invalid_member
    ):
        choice = _two_fold_saliency_choice()
        if invalid_member is None:
            choice["identity"]["members"].append(None)
        else:
            choice["identity"]["members"][0] = invalid_member
        publish_panel_state(
            panel,
            _visualization_result(
                _run_coverage(0),
                cross_fold_choices=(choice,),
            ),
        )
        assert panel.plan_combo.findText("All Folds") == -1
        assert panel.plan_combo.count() == 1

    def test_backend_admitted_cross_fold_summary_preserves_exact_identity(
        self,
        panel,
        qtbot,
    ):
        observe_render_view(panel.tab_map)
        publication, identity = _select_cross_fold(panel)
        assert panel.run_combo.currentText() == "Run 1"
        assert [member.plan.plan_index for member in identity.members] == [0, 1]

        with QSignalBlocker(panel.normalize_check):
            panel.normalize_check.setChecked(True)
        current_widget, requests = _render_requests(
            qtbot, panel, replace(_render_data(), fold_count=2)
        )
        assert requests == [
            SaliencyRenderRequest(
                publication_generation=publication.generation,
                run=identity,
                method="Gradient",
            )
        ]
        assert _captions(panel.method_combo) == ["Gradient"]
        rendered = spy(current_widget.update_plot).call_args.args[0]
        assert rendered.request.normalize is True
        assert rendered.data.normalized is True
        assert panel.method_combo.isEnabled()
        assert rendered.data.fold_count == 2

    def test_evaluation_admitted_fold_set_is_selectable_before_saliency_exists(
        self, panel
    ):
        """Newly finished folds must not inherit an earlier rendered result."""
        result = _uncomputed_fold_set(_run_coverage(0))
        publish_panel_state(panel, result)

        fold_set_index = panel.plan_combo.findText("Fold Set 2")
        assert fold_set_index > 0
        # First publication defaults to the latest admitted training round.
        assert panel.plan_combo.currentIndex() == fold_set_index
        assert panel.run_combo.currentText() == "Run 1"
        assert isinstance(panel.run_combo.currentData(), SaliencyCrossFoldIdentity)
        _assert_placeholder(
            panel,
            "Gradient saliency has not been computed for this run. Use Compute Saliency to continue.",
        )
        assert not panel.method_combo.isEnabled()
        assert panel.method_combo.currentText() == "No results"
        assert panel.compute_saliency_btn.isEnabled()

    @pytest.mark.parametrize("summary_available", [True, False])
    def test_replacement_study_with_reused_indexes_selects_its_newest_fold_set(
        self, panel, summary_available
    ):
        result = _visualization_result(
            _run_coverage(2),
            _run_coverage(3),
            evaluation_cross_fold_choices=(_finished_evaluation_choice(),),
        )
        store = ApplicationViewStore(result.state, TrainingReadBoundary.no_trainer())

        def publish(summary):
            store.publish(summary.state, TrainingReadBoundary.no_trainer())
            publish_panel_state(panel, summary, publication=store.read())

        publish(result)
        assert panel.plan_combo.currentText() == "Fold Set 2"
        with patch.object(panel, "on_update"):
            panel.plan_combo.setCurrentIndex(0)
        selected_fold = panel.plan_combo.currentData()
        panel.set_busy(True)
        publish(result)
        assert not panel.plan_combo.isEnabled()
        assert panel.plan_combo.currentData() == selected_fold
        panel.set_busy(False)

        empty = _visualization_result()
        empty.diagnostics["available"] = summary_available
        publish(empty)
        assert panel.plan_combo.count() == 0
        publish(result)
        assert panel.plan_combo.currentText() == "Fold Set 2"
        assert isinstance(panel.run_combo.currentData(), SaliencyCrossFoldIdentity)

    def test_evaluation_admitted_fold_set_dispatches_global_finished_compute(
        self,
        panel,
        monkeypatch,
    ):
        """A Fold Set is display context; Compute covers all finished results."""
        publication = publish_panel_state(panel, _uncomputed_fold_set())
        identity = panel.run_combo.currentData()
        assert isinstance(identity, SaliencyCrossFoldIdentity)
        assert panel.compute_saliency_btn.isEnabled()
        commands: list[SaliencyCommand] = []

        def execute_async(_panel, command, **_kwargs):
            commands.append(command)
            return True

        monkeypatch.setattr(
            "XBrainLab.ui.panels.visualization.panel.execute_application_command_async",
            execute_async,
        )

        outcome = panel._compute_saliency_from_action_bar()

        assert outcome.status is InteractionStatus.ACCEPTED
        assert len(commands) == 1
        assert commands[0] == SaliencyCommand(
            method="Gradient",
            params={
                "profile": "recommended",
                "methods": ["Gradient", "Gradient * Input"],
            },
        )
        assert panel._saliency_settings_review_required is False
        assert panel.saliency_settings_generation() == publication.generation

    @pytest.mark.parametrize("initial_normalize", [False, True])
    def test_cross_fold_normalize_during_first_load_reschedules_owned_variant(
        self,
        initial_normalize,
        panel,
        qtbot,
    ):
        observe_render_view(panel.tab_map)
        publication, identity = _select_cross_fold(panel)
        render_started = threading.Event()
        release_render = threading.Event()
        fetch = spy(render_service(panel).get_saliency_render)

        def get_render(request):
            render_started.set()
            assert release_render.wait(timeout=2.0)
            return SaliencyRenderPublication(
                request=request,
                generation=request.publication_generation,
                training_generation=8,
                data=replace(_render_data(), fold_count=2),
            )

        current_widget = current_view(panel)
        fetch.side_effect = get_render
        try:
            if initial_normalize:
                panel.normalize_check.setChecked(True)
            else:
                panel.on_update()
            assert render_started.wait(timeout=2.0)
            panel.normalize_check.setChecked(not initial_normalize)
            release_render.set()
            wait_for_plot(qtbot, panel, current_widget)
        finally:
            release_render.set()

        expected_request = SaliencyRenderRequest(
            publication_generation=publication.generation,
            run=identity,
            method="Gradient",
        )
        requests = [call.args[0] for call in fetch.call_args_list]
        assert requests == [expected_request] * (1 if initial_normalize else 2)
        rendered = spy(current_widget.update_plot).call_args.args[0]
        assert rendered.request.normalize is not initial_normalize
        assert rendered.data.normalized is not initial_normalize

    def test_preserves_selection_by_identity_across_publication_generation(self, panel):
        initial_result = _visualization_result(
            _run_coverage(0, run_name="Initial 1"),
            _run_coverage(1, model_name="SCCNet", run_name="Initial 1"),
            _run_coverage(1, 1, model_name="SCCNet", run_name="Initial 2"),
        )
        assert isinstance(initial_result.state, ApplicationStateSnapshot)
        store = ApplicationViewStore(
            initial_result.state,
            TrainingReadBoundary.no_trainer(),
        )
        first_publication = store.read()
        publish_panel_state(
            panel,
            initial_result,
            publication=first_publication,
        )
        selected_run = SaliencyRunIdentity(
            plan=SaliencyPlanIdentity(plan_index=1),
            run_index=1,
        )
        _select_run(panel, selected_run)
        assert panel.plan_combo.currentText() == "Fold 2"
        assert panel.run_combo.currentText() == "Run 2"

        panel.mark_refresh_dirty()
        publish_panel_state(panel, initial_result, publication=first_publication)
        assert panel.run_combo.currentData() == selected_run
        assert panel.plan_combo.currentText() == "Fold 2"
        assert panel.run_combo.currentText() == "Run 2"

        updated_result = _visualization_result(
            _run_coverage(1, 1, model_name="SCCNet v2", run_name="Updated 2"),
            _run_coverage(0, run_name="Updated 1"),
            _run_coverage(1, model_name="SCCNet v2", run_name="Updated 1"),
        )
        assert isinstance(updated_result.state, ApplicationStateSnapshot)
        store.publish(
            updated_result.state,
            TrainingReadBoundary.no_trainer(),
        )
        second_publication = store.read()
        assert second_publication.generation == first_publication.generation + 1

        publish_panel_state(
            panel,
            updated_result,
            publication=second_publication,
        )

        assert panel.plan_combo.currentData() == selected_run.plan
        assert panel.plan_combo.currentText() == "Fold 2"
        assert panel.run_combo.currentData() == selected_run
        assert panel.run_combo.currentText() == "Run 2"

    @pytest.mark.parametrize(
        ("verified", "stale", "reliable"),
        [(False, False, True), (True, True, True), (True, False, False)],
        ids=("unverified", "stale", "unreliable"),
    )
    def test_rejects_unusable_publication_and_clears_controls(
        self,
        panel,
        verified,
        stale,
        reliable,
    ):
        result = _visualization_result(
            replace(_run_coverage(0), plan_name="motor-imagery"),
            evaluation_cross_fold_choices=(_finished_evaluation_choice(),),
        )
        accepted = publish_panel_state(panel, result)
        _select_run(panel, SaliencyRunIdentity(SaliencyPlanIdentity(0), 0))
        with patch.object(panel, "_request_saliency_render"):
            panel.on_update()
        assert "motor-imagery" in panel.tabs.toolTip()
        assert panel.method_combo.currentText() == "Gradient"
        assert panel.method_combo.isEnabled()
        rejected = replace(
            accepted,
            verified=verified,
            stale=stale,
            state=replace(accepted.state, state_reliable=reliable),
        )
        assert rejected.usable is (verified and not stale)
        assert rejected.state.state_reliable is reliable
        with expect_view_calls(panel, "invalidate_render_publication"):
            assert panel._accept_application_publication(rejected) is False
        # Reject the old identity immediately, before a later selector refresh.
        assert panel.tabs.toolTip() == "True class · Mean over EEG epochs"
        assert panel.method_combo.currentText() == "No results"
        assert not panel.method_combo.isEnabled()
        with patch.object(panel, "on_update"):
            panel.refresh_combos()

        assert panel._application_view_publication is None
        assert panel.plan_combo.count() == 0
        assert panel.plan_combo.placeholderText() == "Select a fold"
        assert not panel.plan_combo.isEnabled()
        assert panel.run_combo.count() == 0
        assert not panel.subject_combo.isEnabled()


class TestOnPlanChanged:
    def test_populates_runs_only_for_typed_plan_identity(self, panel):
        plan = SaliencyPlanIdentity(plan_index=0)
        result = _visualization_result(
            _run_coverage(0, 1),
            _run_coverage(0),
        )
        publish_panel_state(panel, result)

        panel.run_combo.clear()
        with patch.object(panel, "on_update"):
            panel.on_plan_changed("display text is not the identity")

        assert panel.plan_combo.currentData() == plan
        assert _items(panel.run_combo) == [
            SaliencyRunIdentity(plan=plan, run_index=0),
            SaliencyRunIdentity(plan=plan, run_index=1),
        ]

    def test_cleared_identity_clears_run_selection(self, panel):
        _publish_eegnet_run(panel)
        with QSignalBlocker(panel.plan_combo):
            panel.plan_combo.setCurrentIndex(-1)

        with patch.object(panel, "on_update"):
            panel.on_plan_changed("Fold 1 (EEGNet)")

        assert panel.plan_combo.currentData() is None
        assert panel.run_combo.count() == 0


def _assert_placeholder(panel, expected):
    """Exercise the real view while refusing any attempt to dispatch a render."""
    view = current_view(panel)
    with (
        patch.object(panel._query_port, "begin_saliency_render") as begin,
        patch.object(view, "update_plot") as plot,
    ):
        panel.on_update()

    begin.assert_not_called()
    plot.assert_not_called()
    assert isinstance(view, SaliencyMapWidget)
    assert view.error_label.isVisibleTo(view)
    assert view.error_label.text() == expected


class TestOnUpdate:
    def test_fold_change_cannot_render_the_previous_folds_run(self, panel):
        _publish_eegnet_run(panel)
        assert panel.saliency_settings_generation() is not None
        # A signal may arrive while the two selectors are being refreshed.
        with QSignalBlocker(panel.plan_combo):
            panel.plan_combo.addItem("Fold 2", SaliencyPlanIdentity(1))
            panel.plan_combo.setCurrentIndex(1)
        assert panel.saliency_settings_generation() is None
        assert panel._current_saliency_request() is None
        _assert_placeholder(panel, "Select a fold and run to continue.")

    def test_without_valid_selection_shows_placeholder(self, panel):
        publish_panel_state(panel, _visualization_result())
        _assert_placeholder(panel, "Select a fold and run to continue.")

    def test_without_run_identity_shows_placeholder(self, panel):
        _publish_eegnet_run(panel)
        with QSignalBlocker(panel.run_combo):
            panel.run_combo.clear()
        assert isinstance(panel.plan_combo.currentData(), SaliencyPlanIdentity)
        assert panel.run_combo.currentData() is None
        _assert_placeholder(panel, "Select a fold and run to continue.")

    @pytest.mark.parametrize(
        ("missing_publication", "message"),
        [
            (
                True,
                "Saliency coverage is unavailable because application state could not be verified.",
            ),
            (False, "Saliency coverage is unavailable for the selected result."),
        ],
        ids=["missing-publication", "unknown-run"],
    )
    def test_unverified_selection_never_falls_back(
        self, panel, missing_publication, message
    ):
        _publish_eegnet_run(panel)
        selected = panel.run_combo.currentData()
        assert isinstance(selected, SaliencyRunIdentity)
        if missing_publication:
            panel._application_view_publication = None
        else:
            selected = replace(selected, run_index=99)
            with QSignalBlocker(panel.run_combo):
                panel.run_combo.addItem("Stale run", selected)
                panel.run_combo.setCurrentIndex(1)
        view = current_view(panel)
        view.set_saliency_coverage(_covered_classes(("left", 0, None)))
        _assert_placeholder(panel, message)
        assert panel.run_combo.currentData() == selected
        assert not panel.method_combo.isEnabled()
        assert view._saliency_coverage is None

    def test_unavailable_published_method_never_requests_render(self, panel):
        unavailable = SaliencyMethodCoverageSnapshot(
            method="Gradient",
            classes=[
                SaliencyClassCoverageSnapshot(
                    0,
                    "left",
                    event_code=0,
                    reason="No Gradient saliency is available for left.",
                )
            ],
        )
        publish_panel_state(
            panel,
            _visualization_result(
                _run_coverage(0, methods=(unavailable,)),
            ),
        )
        view = current_view(panel)
        view.set_saliency_coverage(_covered_classes(("left", 0, None)))
        _assert_placeholder(
            panel,
            "Gradient saliency has not been computed for this run. Use Compute Saliency to continue.",
        )
        assert view._saliency_coverage == unavailable
        assert panel.method_combo.currentText() == "No results"
        assert not panel.method_combo.isEnabled()
        assert panel.compute_saliency_btn.text() == "Compute Saliency"

    @pytest.mark.parametrize(("plan_index", "run_index"), [(0, 0), (2, 4)])
    def test_render_request_uses_exact_publication_and_run_identity(
        self, panel, qtbot, plan_index, run_index
    ):
        observe_render_view(panel.tab_map)
        coverage = _covered_classes(("left", 0, None))
        publication = publish_panel_state(
            panel,
            _visualization_result(
                _run_coverage(
                    plan_index,
                    run_index,
                    run_name="Held-out repeat" if run_index else "",
                    methods=(coverage,),
                )
            ),
        )
        plan_identity = SaliencyPlanIdentity(plan_index)
        run_identity = SaliencyRunIdentity(plan_identity, run_index)
        assert panel.plan_combo.currentData() == plan_identity
        assert panel.run_combo.currentData() == run_identity
        expected_request = SaliencyRenderRequest(
            publication_generation=publication.generation,
            run=run_identity,
            method="Gradient",
        )
        data = _render_data()
        current_widget, requests = _render_requests(qtbot, panel, data)
        assert requests == [expected_request]
        assert current_widget._saliency_coverage == coverage
        submit = spy(current_widget.update_plot)
        submit.assert_called_once()
        rendered, absolute = submit.call_args.args
        assert isinstance(rendered, SaliencyRenderPublication)
        assert rendered.request == expected_request
        assert rendered.generation == publication.generation
        assert rendered.training_generation == 8
        assert rendered.data == data
        assert submit.call_args.kwargs == {
            "selected_label_key": None,
            "display_mode": "all",
        }
        assert absolute is False

    def test_display_transform_toggles_use_fresh_owned_render_operations(
        self,
        panel,
        qtbot,
    ):
        observe_render_view(panel.tab_map)
        publication = _publish_eegnet_run(panel)
        source_values = np.array([[[-2.0, 1.0, 0.0]]], dtype=np.float32)
        source_data = SaliencyRenderData(
            method="Gradient",
            saliency_by_class={0: source_values},
            class_map=((0, "left"),),
            event_ids={"left": 0},
            channel_names=("C3",),
            channel_positions=((-0.04, 0.0, 0.08),),
            sfreq=128.0,
            tmin=0.0,
        )
        fetch = panel._query_port.get_saliency_render
        fetch.side_effect = lambda request: replace(
            render_publication(request), data=source_data
        )
        current_widget = current_view(panel)
        panel.on_update()
        wait_for_plot(qtbot, panel, current_widget)

        for checkbox in (panel.abs_check, panel.normalize_check) * 2:
            checkbox.click()
            qtbot.waitUntil(panel.native_render_work_idle, timeout=3000)

        expected_request = SaliencyRenderRequest(
            publication_generation=publication.generation,
            run=panel.run_combo.currentData(),
            method="Gradient",
        )
        assert [call.args[0] for call in fetch.call_args_list] == [expected_request] * 5
        plots = spy(current_widget.update_plot).call_args_list
        operation_ids = {call.args[0].operation_id for call in plots}
        assert len(operation_ids) == 5
        assert [call.args[1] for call in plots] == [
            False,
            True,
            True,
            False,
            False,
        ]
        normalized_publication = next(
            call.args[0] for call in plots if call.args[0].request.normalize
        )
        assert normalized_publication.request.normalize is True
        assert normalized_publication.data.normalized is True
        np.testing.assert_allclose(
            normalized_publication.data.saliency_by_class[0],
            [[[-1.0, 0.5, 0.0]]],
        )
        np.testing.assert_array_equal(source_values, [[[-2.0, 1.0, 0.0]]])

    def test_render_publication_cache_is_invalidated_by_application_generation(
        self,
        panel,
        qtbot,
    ):
        observe_render_view(panel.tab_map)
        publication = _publish_eegnet_run(panel)
        view = current_view(panel)
        panel.on_update()
        wait_for_plot(qtbot, panel, view)
        following = replace(
            publication,
            generation=publication.generation + 1,
            revision=publication.revision + 1,
        )
        assert panel._accept_application_publication(following)
        spy(view.update_plot).reset_mock()
        panel.on_update()
        wait_for_plot(qtbot, panel, view)
        assert [
            call.args[0].publication_generation
            for call in panel._query_port.get_saliency_render.call_args_list
        ] == [publication.generation, following.generation]
        assert (
            spy(view.update_plot).call_args.args[0].generation == following.generation
        )

    @pytest.mark.parametrize("stale_field", ["generation", "operation"])
    def test_stale_render_publication_is_rejected(
        self,
        stale_field,
        panel,
        qtbot,
    ):
        _publish_eegnet_run(panel)

        def stale_render(operation_id, request, **_kwargs):
            if stale_field == "generation":
                request = replace(
                    request, publication_generation=request.publication_generation + 1
                )
            else:
                operation_id = "unrelated-render"
            return SaliencyRenderPublication(
                request=request,
                generation=request.publication_generation,
                operation_id=operation_id,
                training_generation=8,
                data=_render_data(),
            ), None

        current_widget = current_view(panel)
        assert current_widget is panel.tab_map
        panel.tab_map.error_label.clear()
        previous_canvas = panel.tab_map.canvas

        with patch.object(
            panel._query_port,
            "prepare_saliency_render_variants",
            side_effect=stale_render,
        ):
            panel.on_update()
            qtbot.waitUntil(
                lambda: panel._application_view_publication is None
                and panel.native_render_work_idle(),
                timeout=3000,
            )

        assert panel.tab_map.canvas is previous_canvas
        assert panel.tab_map.active_render_publication_generation is None
        assert displayed_message(current_widget) == (
            "Visualization results changed. Refresh Visualization and try again."
        )
        assert panel._application_view_publication is None
        assert panel._application_summary_dirty is True
