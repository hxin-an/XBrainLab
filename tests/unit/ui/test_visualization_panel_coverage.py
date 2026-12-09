"""Contract coverage for publication-backed VisualizationPanel behavior."""

from __future__ import annotations

import threading
from dataclasses import replace
from time import sleep
from typing import Any, cast
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from matplotlib.figure import Figure
from PyQt6.QtCore import QRunnable, Qt, QThreadPool
from PyQt6.QtWidgets import QApplication, QLabel, QWidget

from tests.unit.ui.visualization.render_view_spy import (
    isolated_render_views,
    panel_render_service,
)
from tests.unit.ui.visualization.render_view_spy import render_data as _render_data
from XBrainLab.backend.application import (
    ApplicationViewPublication,
    SaliencyCrossFoldIdentity,
    SaliencyPlanIdentity,
    SaliencyRenderData,
    SaliencyRenderPublication,
    SaliencyRenderRequest,
    SaliencyRunIdentity,
)
from XBrainLab.backend.application.commands import SaliencyCommand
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
from XBrainLab.ui.interaction_outcome import InteractionStatus


def _complete_coverage(method: str = "Gradient") -> SaliencyMethodCoverageSnapshot:
    return SaliencyMethodCoverageSnapshot(
        method=method,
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
    *,
    plan_index: int,
    run_index: int,
    model_name: str,
    run_name: str = "",
    methods: tuple[SaliencyMethodCoverageSnapshot, ...] | None = None,
) -> SaliencyRunCoverageSnapshot:
    return SaliencyRunCoverageSnapshot(
        plan_index=plan_index,
        run_index=run_index,
        model_name=model_name,
        run_name=run_name,
        methods=list(methods or (_complete_coverage(),)),
    )


def _publish_panel_state(
    panel,
    result: CommandResult,
    *,
    publication: ApplicationViewPublication | None = None,
) -> ApplicationViewPublication:
    """Install one exact application publication and populate its selectors."""
    assert isinstance(result.state, ApplicationStateSnapshot)
    publication = (
        publication
        or ApplicationViewStore(
            result.state,
            TrainingReadBoundary.no_trainer(),
        ).read()
    )
    assert panel._accept_application_publication(publication) is True
    panel.last_application_query = result
    panel._application_summary_dirty = False
    with patch.object(panel, "on_update"):
        panel.refresh_combos()
    return publication


def _publish_eegnet_run(panel):
    return _publish_panel_state(
        panel,
        _visualization_result(
            _run_coverage(
                plan_index=0,
                run_index=0,
                model_name="EEGNet",
            ),
        ),
    )


def _select_run(panel, run_identity: SaliencyRunIdentity) -> None:
    plan_index = next(
        (
            index
            for index in range(panel.plan_combo.count())
            if panel.plan_combo.itemData(index) == run_identity.plan
        ),
        -1,
    )
    assert plan_index >= 0
    panel.plan_combo.blockSignals(True)
    panel.plan_combo.setCurrentIndex(plan_index)
    panel.plan_combo.blockSignals(False)
    with patch.object(panel, "on_update"):
        panel.on_plan_changed(
            panel.plan_combo.currentText(),
            preferred_run=run_identity,
        )
    assert panel.run_combo.currentData() == run_identity


def _make_panel(qtbot, *, application_runtime=None, parent=None):
    class _SidebarStub(QWidget):
        def __init__(self, *args, **kwargs):
            super().__init__()
            self.update_info = MagicMock()
            self.refresh_view_controls = MagicMock()

    with patch(
        "XBrainLab.ui.panels.visualization.panel.ControlSidebar",
        _SidebarStub,
    ):
        from XBrainLab.ui.panels.visualization.panel import VisualizationPanel

        runtime = panel_render_service()
        if application_runtime is not None:
            runtime._execute_command = application_runtime.execute
            runtime.get_view_publication.side_effect = (
                application_runtime.get_view_publication
            )
            runtime.get_saliency_render.side_effect = (
                application_runtime.get_saliency_render
            )
        panel = VisualizationPanel(
            parent=parent,
            query_port=runtime,
            publication_port=runtime,
            action_port=runtime,
        )
        qtbot.addWidget(panel)
    return panel


@pytest.fixture
def visualization_panel(qtbot):
    with isolated_render_views():
        return _make_panel(qtbot)


@pytest.mark.parametrize(
    "selector_name",
    ("plan_combo", "run_combo", "subject_combo", "method_combo", "saliency_combo"),
)
@pytest.mark.parametrize("item_count", (2, 50))
def test_visualization_popup_has_no_white_bands_and_keeps_keyboard_selection(
    visualization_panel, qtbot, qapp, tmp_path, selector_name, item_count
):
    """Inspect the popup frame, not only the already-dark list viewport."""
    previous_style = qapp.style().objectName()
    qapp.setStyle("Fusion")  # Same style as the native application entry point.
    panel = visualization_panel
    combo = getattr(panel, selector_name)
    combo.blockSignals(True)  # Isolate presentation from render/GPU work.
    combo.clear()
    combo.addItems([f"Result {index + 1}" for index in range(item_count)])
    combo.setMaxVisibleItems(8)
    combo.setEnabled(True)
    panel.resize(1000, 600)
    panel.show()
    try:
        combo.showPopup()
        popup = combo.view().window()
        qtbot.waitUntil(popup.isVisible)
        QApplication.processEvents()
        pixmap = popup.grab()
        image = pixmap.toImage()
        pixmap.save(str(tmp_path / f"{selector_name}-popup.png"))
        for y in (2, image.height() - 3):
            colors = [image.pixelColor(x, y) for x in range(3, image.width() - 3)]
            near_white = sum(
                min(color.red(), color.green(), color.blue()) >= 220 for color in colors
            )
            assert near_white / len(colors) < 0.1, (
                f"White popup band at y={y}; capture: {tmp_path}"
            )
        qtbot.keyClick(combo.view(), Qt.Key.Key_Down)
        expected_index = 1
        if item_count > 8:
            qtbot.keyClick(combo.view(), Qt.Key.Key_End)
            expected_index = item_count - 1
            last_row = combo.view().currentIndex()
            assert last_row.row() == expected_index
            assert (
                combo.view()
                .viewport()
                .rect()
                .contains(combo.view().visualRect(last_row).center())
            )
        qtbot.keyClick(combo.view(), Qt.Key.Key_Return)
        assert combo.currentIndex() == expected_index
        assert not popup.isVisible()
    finally:
        combo.hidePopup()
        combo.blockSignals(False)
        qapp.setStyle(previous_style)


def _current_widget(panel) -> Any:
    widget = panel.tabs.currentWidget()
    assert widget is not None
    return cast(Any, widget)


def test_overview_class_activation_invalidates_existing_native_binding(qtbot):
    """Changing display mode/class must rerender an already bound canvas."""
    coverage = SaliencyMethodCoverageSnapshot(
        method="Gradient",
        available=True,
        complete=True,
        classes=[
            SaliencyClassCoverageSnapshot(
                class_index=0,
                display_name="motor",
                event_code=10,
                store_key="left-key",
                available=True,
            ),
            SaliencyClassCoverageSnapshot(
                class_index=1,
                display_name="motor",
                event_code=20,
                store_key="right-key",
                available=True,
            ),
        ],
    )
    result = _visualization_result(
        _run_coverage(
            plan_index=0,
            run_index=0,
            model_name="EEGNet",
            methods=(coverage,),
        )
    )
    with isolated_render_views():
        panel = _make_panel(qtbot)
    publication = _publish_panel_state(panel, result)
    service = panel._query_port
    data = replace(
        _render_data(),
        saliency_by_class={
            "left-key": np.ones((1, 2, 3)),
            "right-key": np.full((1, 2, 3), 2.0),
        },
        class_map=(("left-key", "motor"), ("right-key", "motor")),
        event_ids={"motor": 10},
    )
    service.get_saliency_render.side_effect = lambda request: SaliencyRenderPublication(
        request=request,
        generation=publication.generation,
        training_generation=1,
        data=data,
    )
    view = panel.tab_map
    view.active_render_generation = 1
    view.active_render_publication_generation = publication.generation
    panel.on_update()
    qtbot.waitUntil(
        lambda: view.update_plot.call_count == 1 and panel.native_render_work_idle()
    )
    overview = view.update_plot.call_args.args[0].operation_id
    assert service.get_owned_operation(overview).phase is OwnedWorkPhase.RUNNING
    assert view.update_plot.call_args.kwargs == {
        "selected_label_key": None,
        "display_mode": "all",
    }

    view.active_render_generation = 2
    view.class_selected.emit("right-key")
    qtbot.waitUntil(
        lambda: view.update_plot.call_count == 2 and panel.native_render_work_idle()
    )
    assert service.get_owned_operation(overview).phase is OwnedWorkPhase.CANCELLED
    detail = view.update_plot.call_args.args[0].operation_id
    assert detail != overview
    assert view.update_plot.call_args.kwargs == {
        "selected_label_key": "right-key",
        "display_mode": "single",
    }
    view.render_terminal.emit(2, publication.generation, "completed")
    qtbot.waitUntil(
        lambda: service.get_owned_operation(detail).phase is OwnedWorkPhase.COMPLETED
    )
    assert panel.saliency_combo.currentData() == "right-key"


@pytest.mark.parametrize(
    "view",
    ("channel_time", "topographic_map", "three_dimensional"),
)
def test_normalized_render_worker_claims_the_raw_operation_identity(view) -> None:
    from XBrainLab.ui.panels.visualization.panel import (
        VisualizationPanel,
        _SaliencyRenderTask,
    )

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
    task = _SaliencyRenderTask(
        request=normalized_request,
        operation_id=operation.operation_id,
    )

    returned_task, raw_publication, normalized_publication = (
        VisualizationPanel._load_saliency_render(service, task)
    )

    assert returned_task == task
    assert raw_publication.request == raw_request
    assert raw_publication.operation_id == operation.operation_id
    assert normalized_publication is not None
    assert normalized_publication.request == normalized_request
    assert normalized_publication.operation_id == operation.operation_id
    assert (
        service.get_owned_operation(operation.operation_id).phase
        is OwnedWorkPhase.RUNNING
    )


def test_publication_runtime_composes_through_active_real_map_view(qtbot):
    from XBrainLab.ui.panels.visualization.saliency_views.base_saliency_view import (
        SaliencyViewUnavailableError,
    )

    result = _visualization_result(
        _run_coverage(plan_index=0, run_index=0, model_name="EEGNet"),
    )
    assert isinstance(result.state, ApplicationStateSnapshot)
    publication = ApplicationViewStore(
        result.state,
        TrainingReadBoundary.no_trainer(),
    ).read()
    render_requests: list[SaliencyRenderRequest] = []

    class _PublicationRuntime:
        def execute(self, command, *, expected_publication_generation=None, **_kwargs):
            assert expected_publication_generation in {None, publication.generation}
            return CommandResult.success_result(
                command_name=command.name.value,
                message="Native saliency stress fixture ready.",
                state=result.state,
                changed_state=ChangedState(),
                diagnostics={
                    "payload_type": "visualization_summary",
                    "available": True,
                    "plot_views_available": True,
                    "visualization_publication_generation": publication.generation,
                },
            )

        def get_view_publication(self):
            return publication

        def get_saliency_render(self, request):
            render_requests.append(request)
            return SaliencyRenderPublication(
                request=request,
                generation=publication.generation,
                training_generation=1,
                data=replace(
                    _render_data(),
                    saliency_by_class={0: np.arange(12.0).reshape(2, 2, 3)},
                ),
            )

    runtime = _PublicationRuntime()
    panel = _make_panel(qtbot, application_runtime=runtime)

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

    axes = panel.tab_map.fig.axes[0]
    np.testing.assert_array_equal(axes.images[0].get_array(), [[3, 4, 5], [6, 7, 8]])
    assert len(render_requests) == 1
    assert render_requests[-1].publication_generation == publication.generation
    assert render_requests[-1].run == panel.run_combo.currentData()
    assert panel.tabs.currentWidget() is panel.tab_map

    assert panel.tab_map.canvas.isVisibleTo(panel.tab_map)
    panel.tab_map.require_complete_saliency_coverage("Gradient")
    publication = replace(publication, stale=True)
    assert not panel._refresh_application_publication()
    assert not panel.tab_map.canvas.isVisibleTo(panel.tab_map)
    assert not panel.tab_map.error_label.isHidden()
    assert panel.tab_map.active_render_publication_generation is None
    assert panel._current_saliency_render_task() is None
    assert not panel._native_render_bindings
    with pytest.raises(SaliencyViewUnavailableError, match="has not been published"):
        panel.tab_map.require_complete_saliency_coverage("Gradient")


def test_real_panel_close_ignores_global_pool_saturation_before_submission(
    qtbot,
    monkeypatch,
):
    from XBrainLab.ui.main_window import MainWindow
    from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
        SaliencyMapWidget,
    )

    result = _visualization_result(
        _run_coverage(plan_index=0, run_index=0, model_name="EEGNet"),
    )
    assert isinstance(result.state, ApplicationStateSnapshot)
    publication = ApplicationViewStore(
        result.state,
        TrainingReadBoundary.no_trainer(),
    ).read()
    render_publication = SaliencyRenderPublication(
        request=SaliencyRenderRequest(
            publication_generation=publication.generation,
            run=SaliencyRunIdentity(
                plan=SaliencyPlanIdentity(plan_index=0),
                run_index=0,
            ),
            method="Gradient",
        ),
        generation=publication.generation,
        training_generation=1,
        data=_render_data(),
    )
    render_requests: list[SaliencyRenderRequest] = []

    class _PublicationRuntime:
        def execute(self, command, *, expected_publication_generation=None, **_kwargs):
            assert expected_publication_generation in {None, publication.generation}
            return CommandResult.success_result(
                command_name=command.name.value,
                message="Native saliency saturation fixture ready.",
                state=result.state,
                changed_state=ChangedState(),
            )

        def get_view_publication(self):
            return publication

        def get_saliency_render(self, request):
            render_requests.append(request)
            return replace(render_publication, request=request)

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
    pool.setMaxThreadCount(1)

    with (
        patch("XBrainLab.ui.main_window.MainWindow.init_panels"),
        patch("XBrainLab.ui.main_window.MainWindow.init_agent"),
        patch("XBrainLab.ui.main_window.MainWindow._schedule_initial_panel_load"),
        patch("XBrainLab.ui.main_window.MainWindow._schedule_startup_prewarm"),
        patch("XBrainLab.ui.main_window.MainWindow.apply_vscode_theme"),
    ):
        window = MainWindow(MagicMock())
    qtbot.addWidget(window)
    panel = _make_panel(
        qtbot,
        application_runtime=_PublicationRuntime(),
        parent=window,
    )
    cast(Any, window).visualization_panel = panel
    _publish_panel_state(panel, result, publication=publication)
    window.show()
    blocker = _GlobalBlocker()
    pool.start(blocker)

    try:
        qtbot.waitUntil(global_started.is_set, timeout=1000)
        panel.on_update()
        qtbot.waitUntil(render_started.is_set, timeout=1000)
        assert render_requests
        assert pool.activeThreadCount() == 1

        with (
            patch.object(
                window,
                "_ensure_shutdown_fence_for_close",
                return_value=True,
            ),
            patch.object(window, "_stop_training_for_close", return_value=True),
            patch.object(
                window.window_geometry,
                "persist_before_close",
                return_value=True,
            ),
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
        qtbot.waitUntil(global_finished.is_set, timeout=3000)
        qtbot.waitUntil(panel.native_render_work_idle, timeout=3000)
        if not panel.native_render_resources_finalized():
            panel.begin_native_render_shutdown()
            assert panel.finalize_native_render_resources() is True
        pool.setMaxThreadCount(previous_max_threads)
        window.hide()


def test_tab_switch_invalidates_previous_saliency_view(visualization_panel):
    panel = visualization_panel
    previous = cast(Any, panel.tab_map)
    # Initialization already invalidates the empty Subject selection.
    previous.invalidate_render_publication.reset_mock()

    with patch.object(panel, "on_update"):
        panel.tabs.setCurrentIndex(1)

    previous.invalidate_render_publication.assert_called_once_with()
    assert panel._last_active_saliency_view is panel.tab_spectro


def test_panel_shutdown_fences_all_saliency_views(visualization_panel):
    panel = visualization_panel
    views = (panel.tab_map, panel.tab_spectro, panel.tab_topo, panel.tab_3d)

    panel.begin_native_render_shutdown()

    for view in views:
        cast(Any, view).begin_render_shutdown.assert_called_once_with()
    cast(Any, panel.tab_topo).native_render_work_idle.return_value = False
    assert panel.native_render_work_idle() is False
    cast(Any, panel.tab_topo).native_render_work_idle.return_value = True
    assert panel.native_render_work_idle() is True
    panel.cancel_native_render_shutdown()
    for view in views:
        cast(Any, view).cancel_render_shutdown.assert_called_once_with()


def test_panel_cleanup_fences_late_saliency_worker_callbacks(visualization_panel):
    panel = visualization_panel
    views = (panel.tab_map, panel.tab_spectro, panel.tab_topo, panel.tab_3d)

    panel.cleanup()

    assert panel._native_render_shutdown_requested is True
    assert panel._saliency_render_pending_task is None
    for view in views:
        cast(Any, view).begin_render_shutdown.assert_called_once_with()


def test_saliency_worker_ownership_lasts_until_finished_callback(
    visualization_panel,
):
    from XBrainLab.ui.panels.visualization.panel import _SaliencyRenderTask

    panel = visualization_panel
    run = SaliencyRunIdentity(
        plan=SaliencyPlanIdentity(plan_index=0),
        run_index=0,
    )
    active = _SaliencyRenderTask(
        request=SaliencyRenderRequest(
            publication_generation=1,
            run=run,
            method="Gradient",
        ),
    )
    operation_id = panel._query_port.begin_saliency_render(active.request).operation_id
    active = replace(active, operation_id=operation_id)
    stale_pending = replace(
        active,
        request=replace(active.request, method="SmoothGrad"),
    )
    worker = MagicMock()
    worker.is_alive.return_value = False
    panel._saliency_render_worker = worker
    panel._saliency_render_active_task = active
    panel._saliency_render_pending_task = stale_pending

    assert panel.native_render_work_idle() is False

    # Returning A while A's Qt callbacks are queued must clear stale B rather
    # than replace the still-owned worker or launch B after A finishes.
    panel._request_saliency_render(replace(active, operation_id=""))

    assert panel._saliency_render_worker is worker
    assert panel._saliency_render_pending_task is None
    worker.start.assert_not_called()

    panel._on_saliency_render_finished(worker)

    assert panel._saliency_render_worker is None
    assert panel.native_render_work_idle() is True


def test_saliency_worker_error_for_fresh_task_finishes_owned_operation(
    visualization_panel,
):
    """A current task without its owner ID is still the failed active render."""
    from XBrainLab.ui.panels.visualization.panel import _SaliencyRenderTask

    panel = visualization_panel
    active = _SaliencyRenderTask(
        request=SaliencyRenderRequest(
            publication_generation=1,
            run=SaliencyRunIdentity(
                plan=SaliencyPlanIdentity(plan_index=0),
                run_index=0,
            ),
            method="Gradient",
        ),
    )
    operation_id = panel._query_port.begin_saliency_render(active.request).operation_id
    active = replace(active, operation_id=operation_id)
    worker = MagicMock()
    panel._saliency_render_worker = worker
    panel._saliency_render_active_task = active

    with patch.object(
        panel,
        "_current_saliency_render_task",
        return_value=replace(active, operation_id=""),
    ):
        panel._on_saliency_render_error(worker, ("RuntimeError", "boom"))

    failed = panel._query_port.get_owned_operation(operation_id)
    assert failed.phase is OwnedWorkPhase.FAILED
    assert failed.message == "boom"
    _current_widget(panel).show_error.assert_called_once()


def test_saliency_worker_requeues_active_task_after_its_result_was_discarded(
    visualization_panel,
):
    from XBrainLab.ui.panels.visualization.panel import _SaliencyRenderTask

    panel = visualization_panel
    run = SaliencyRunIdentity(
        plan=SaliencyPlanIdentity(plan_index=0),
        run_index=0,
    )
    active = _SaliencyRenderTask(
        request=SaliencyRenderRequest(
            publication_generation=1,
            run=run,
            method="Gradient",
        ),
    )
    worker = MagicMock()
    panel._saliency_render_worker = worker
    panel._saliency_render_active_task = active
    different_selection = replace(
        active,
        request=replace(active.request, method="SmoothGrad"),
    )
    publication = SaliencyRenderPublication(
        request=active.request,
        generation=active.request.publication_generation,
        training_generation=1,
        data=_render_data(),
    )

    with patch.object(
        panel,
        "_current_saliency_render_task",
        return_value=different_selection,
    ):
        panel._on_saliency_render_ready(worker, (active, publication, None))

    assert panel._saliency_render_result_seen is True
    assert not panel._saliency_render_cache

    # A completed while B was selected, so A's result was intentionally
    # discarded. Returning to A before its finished signal must queue a fresh
    # A request instead of leaving the view on a permanent loading message.
    panel._request_saliency_render(active)

    assert panel._saliency_render_pending_task == active

    with patch.object(panel, "_request_saliency_render") as request_render:
        panel._on_saliency_render_finished(worker)

    request_render.assert_called_once_with(active)


def test_saliency_worker_terminal_for_current_result_avoids_duplicate_render(
    visualization_panel,
):
    from XBrainLab.ui.panels.visualization.panel import _SaliencyRenderTask

    panel = visualization_panel
    active = _SaliencyRenderTask(
        request=SaliencyRenderRequest(
            publication_generation=1,
            run=SaliencyRunIdentity(
                plan=SaliencyPlanIdentity(plan_index=0),
                run_index=0,
            ),
            method="Gradient",
        ),
    )
    publication = SaliencyRenderPublication(
        request=active.request,
        generation=active.request.publication_generation,
        training_generation=1,
        data=_render_data(),
    )
    worker = MagicMock()
    panel._saliency_render_worker = worker
    panel._saliency_render_active_task = active

    with (
        patch.object(
            panel,
            "_current_saliency_render_task",
            return_value=active,
        ),
        patch.object(panel, "on_update"),
    ):
        panel._on_saliency_render_ready(worker, (active, publication, None))

    assert panel._saliency_render_publication(active.request) is publication
    assert panel._saliency_render_result_seen is False

    panel._request_saliency_render(active)

    assert panel._saliency_render_pending_task is None


def test_saliency_cache_miss_never_queries_backend_on_gui_thread(
    visualization_panel,
):
    panel = visualization_panel
    request = SaliencyRenderRequest(
        publication_generation=1,
        run=SaliencyRunIdentity(
            plan=SaliencyPlanIdentity(plan_index=0),
            run_index=0,
        ),
        method="Gradient",
    )

    publish = panel._query_port.get_saliency_render
    publish.reset_mock()

    publication = panel._saliency_render_publication(request)

    assert publication is None
    publish.assert_not_called()


def test_panel_native_resource_finalizer_is_idempotent(visualization_panel):
    panel = visualization_panel
    views = (panel.tab_map, panel.tab_spectro, panel.tab_topo, panel.tab_3d)

    assert panel.native_render_resources_finalized() is False
    assert panel.finalize_native_render_resources() is True
    assert panel.finalize_native_render_resources() is True
    assert panel.native_render_resources_finalized() is True

    for view in views:
        cast(Any, view).finalize_native_render_resources.assert_called_once_with()


def test_real_panel_propagates_3d_native_close_failure_until_verified(qtbot):
    panel = _make_panel(qtbot)

    class _RecoverableInteractor(QWidget):
        def __init__(self, parent):
            super().__init__(parent)
            self.fail_close = True
            self.close_calls = 0
            self.delete_later_calls = 0
            self._closed = False
            self._RenderWindow = object()
            self.iren = object()
            self.renderer = object()

        def close(self) -> bool:
            self.close_calls += 1
            if self.fail_close:
                raise RuntimeError("recoverable native close failure")
            self._closed = True
            self._RenderWindow = None
            self.iren = None
            self.renderer = None
            return True

        def deleteLater(self) -> None:
            self.delete_later_calls += 1

    plotter = _RecoverableInteractor(panel.tab_3d.plot_container)
    panel.tab_3d.plot_layout.addWidget(plotter)
    panel.tab_3d.plotter_widget = plotter
    panel.begin_native_render_shutdown()

    assert panel.native_render_work_idle() is True
    assert panel.finalize_native_render_resources() is False
    assert panel.native_render_resources_finalized() is False
    assert panel.tab_3d.plotter_widget is plotter
    assert plotter.delete_later_calls == 0

    plotter.fail_close = False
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
    QWidget.deleteLater(plotter)


def test_cancelled_shutdown_resubmits_active_tab_with_current_publication(
    visualization_panel,
):
    panel = visualization_panel
    publication = MagicMock(usable=True)
    panel._application_view_publication = publication
    views = (panel.tab_map, panel.tab_spectro, panel.tab_topo, panel.tab_3d)

    with patch.object(panel, "on_update") as on_update:
        panel.begin_native_render_shutdown()
        panel.cancel_native_render_shutdown()

    assert panel._application_view_publication is publication
    assert panel.tabs.currentWidget() is panel.tab_map
    for view in views:
        cast(Any, view).cancel_render_shutdown.assert_called_once_with()
    on_update.assert_called_once_with()


def test_cancelled_shutdown_resubmits_2d_publication_to_true_worker(
    qtbot,
    monkeypatch,
):
    from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
        SaliencyMapWidget,
    )

    panel = _make_panel(qtbot)
    result = _visualization_result(
        _run_coverage(plan_index=0, run_index=0, model_name="EEGNet"),
    )
    publication = _publish_panel_state(panel, result)
    run_identity = cast(SaliencyRunIdentity, panel.run_combo.currentData())
    render_publication = SaliencyRenderPublication(
        request=SaliencyRenderRequest(
            publication_generation=publication.generation,
            run=run_identity,
            method="Gradient",
            view="channel_time",
        ),
        generation=publication.generation,
        training_generation=1,
        data=_render_data(),
    )
    first_started = threading.Event()
    release_first = threading.Event()
    worker_threads: list[int] = []
    render_count = 0

    def render(_data, _absolute, *_display_options) -> Figure:
        nonlocal render_count
        render_count += 1
        worker_threads.append(threading.get_ident())
        figure = Figure()
        figure.set_label(f"resumed-2d-{render_count}")
        figure.add_subplot(111).plot([0, 1], [render_count, 0])
        if render_count == 1:
            first_started.set()
            assert release_first.wait(timeout=3.0)
        return figure

    monkeypatch.setattr(SaliencyMapWidget, "_render_plot", staticmethod(render))
    with patch.object(
        panel._query_port.get_saliency_render,
        "side_effect",
        lambda _request: render_publication,
    ):
        panel.on_update()
        qtbot.waitUntil(first_started.is_set, timeout=2000)
        panel.begin_native_render_shutdown()
        release_first.set()
        qtbot.waitUntil(panel.native_render_work_idle, timeout=3000)

        panel.cancel_native_render_shutdown()
        qtbot.waitUntil(
            lambda: (
                panel.tab_map.fig is not None
                and panel.tab_map.fig.get_label() == "resumed-2d-2"
                and panel.native_render_work_idle()
            ),
            timeout=3000,
        )

    assert render_count == 2
    assert panel.tab_map.error_label.isHidden()
    assert all(thread_id != threading.get_ident() for thread_id in worker_threads)


def test_cancelled_shutdown_resubmits_3d_publication_to_true_worker(
    qtbot,
    monkeypatch,
):
    from XBrainLab.ui.panels.visualization.saliency_views import plot_3d_view

    panel = _make_panel(qtbot)
    result = _visualization_result(
        _run_coverage(plan_index=0, run_index=0, model_name="EEGNet"),
    )
    publication = _publish_panel_state(panel, result)
    run_identity = cast(SaliencyRunIdentity, panel.run_combo.currentData())
    render_publication = SaliencyRenderPublication(
        request=SaliencyRenderRequest(
            publication_generation=publication.generation,
            run=run_identity,
            method="Gradient",
            view="three_dimensional",
        ),
        generation=publication.generation,
        training_generation=1,
        data=_render_data(),
    )
    first_started = threading.Event()
    release_first = threading.Event()
    worker_threads: list[int] = []
    prepare_count = 0

    class _FakeInteractor(QWidget):
        def __init__(self, parent):
            super().__init__(parent)
            self.interactor = self

        def Initialize(self) -> None:
            return

    def prepare_engine(*_args, **_kwargs):
        nonlocal prepare_count
        prepare_count += 1
        worker_threads.append(threading.get_ident())
        if prepare_count == 1:
            first_started.set()
            assert release_first.wait(timeout=3.0)
        return object(), 2

    monkeypatch.setattr(
        plot_3d_view.Saliency3D,
        "prepare_engine",
        staticmethod(prepare_engine),
    )
    monkeypatch.setattr(
        plot_3d_view.Saliency3DPlotWidget,
        "_interactive_3d_runtime_available",
        staticmethod(lambda: (True, "")),
    )
    monkeypatch.setattr(plot_3d_view.pyvistaqt, "QtInteractor", _FakeInteractor)
    monkeypatch.setattr(panel.tab_3d, "_do_3d_plot", MagicMock())
    with patch.object(panel, "on_update"):
        panel.tabs.setCurrentIndex(3)

    with patch.object(
        panel._query_port.get_saliency_render,
        "side_effect",
        lambda _request: render_publication,
    ):
        panel.on_update()
        qtbot.waitUntil(first_started.is_set, timeout=2000)
        panel.begin_native_render_shutdown()
        release_first.set()
        qtbot.waitUntil(panel.native_render_work_idle, timeout=3000)

        panel.cancel_native_render_shutdown()
        qtbot.waitUntil(
            lambda: (
                isinstance(panel.tab_3d.plotter_widget, _FakeInteractor)
                and panel.native_render_work_idle()
            ),
            timeout=3000,
        )

    plot_widgets = []
    for index in range(panel.tab_3d.plot_layout.count()):
        item = panel.tab_3d.plot_layout.itemAt(index)
        if item is not None:
            plot_widgets.append(item.widget())
    assert prepare_count == 2
    assert panel.tab_3d.plotter_widget in plot_widgets
    assert not any(
        isinstance(widget, QLabel) and widget.text() == "Preparing 3D view..."
        for widget in plot_widgets
    )
    assert all(thread_id != threading.get_ident() for thread_id in worker_threads)


def test_shared_saliency_selector_drives_real_3d_worker(qtbot, monkeypatch):
    from XBrainLab.ui.panels.visualization.saliency_views import plot_3d_view

    panel = _make_panel(qtbot)
    coverage = SaliencyMethodCoverageSnapshot(
        method="Gradient",
        available=True,
        complete=True,
        classes=[
            SaliencyClassCoverageSnapshot(
                class_index=index,
                display_name=name,
                event_code=index + 1,
                store_key=str(index),
                available=True,
            )
            for index, name in enumerate(("left", "right"))
        ],
    )
    publication = _publish_panel_state(
        panel,
        _visualization_result(
            _run_coverage(
                plan_index=0,
                run_index=0,
                model_name="EEGNet",
                methods=(coverage,),
            )
        ),
    )
    data = replace(
        _render_data(),
        saliency_by_class={"0": np.ones((1, 2, 3)), "1": np.full((1, 2, 3), 2.0)},
        class_map=((1, "left"), (2, "right")),
        event_ids={"left": 1, "right": 2},
    )
    rendered_keys = []

    def prepare_engine(render_data, key, **_kwargs):
        rendered_keys.append((key, threading.get_ident()))
        assert render_data.class_map == data.class_map
        return object(), 2

    scene = MagicMock()
    scene.prepare_engine.side_effect = prepare_engine
    scene.return_value.engine = None
    monkeypatch.setattr(plot_3d_view, "Saliency3D", scene)
    monkeypatch.setattr(
        plot_3d_view.Saliency3DPlotWidget,
        "_interactive_3d_runtime_available",
        staticmethod(lambda: (True, "")),
    )
    monkeypatch.setattr(plot_3d_view.pyvistaqt, "QtInteractor", QWidget)
    with patch.object(panel, "on_update"):
        panel.tabs.setCurrentIndex(3)

    def render(request):
        return SaliencyRenderPublication(
            request=request,
            generation=publication.generation,
            training_generation=1,
            data=data,
        )

    with patch.object(panel._query_port.get_saliency_render, "side_effect", render):
        panel.on_update()
        qtbot.waitUntil(
            lambda: bool(rendered_keys) and panel.native_render_work_idle(),
            timeout=3000,
        )
        assert panel.saliency_combo.currentData() == "0"
        index = panel.saliency_combo.findData("1")
        assert index >= 0
        panel.saliency_combo.setCurrentIndex(index)
        qtbot.waitUntil(
            lambda: len(rendered_keys) == 2 and panel.native_render_work_idle(),
            timeout=3000,
        )

    assert [key for key, _thread in rendered_keys] == ["0", "1"]
    assert all(worker != threading.get_ident() for _key, worker in rendered_keys)


class TestRefreshCombos:
    @pytest.mark.parametrize(
        "busy_field", ("_saliency_command_busy", "_saliency_compute_in_progress")
    )
    def test_refresh_keeps_fold_fenced_until_idle(
        self, visualization_panel, busy_field
    ):
        panel = visualization_panel
        result = _visualization_result(
            _run_coverage(plan_index=0, run_index=0, model_name="EEGNet"),
        )
        _publish_panel_state(panel, result)
        assert panel.plan_combo.isEnabled()
        setattr(panel, busy_field, True)
        panel._active_saliency_operation_id = "saliency-operation-1"
        panel._sync_saliency_busy_controls()
        # A navigation refresh of the same publication must not release the
        # owned-operation fence; replacing the trainer is a different scenario.
        with patch.object(panel, "on_update"):
            panel.refresh_combos()
        assert not panel.plan_combo.isEnabled()
        setattr(panel, busy_field, False)
        panel._active_saliency_operation_id = None
        panel._sync_saliency_busy_controls()
        assert panel.plan_combo.isEnabled()

    def test_idle_after_cleared_busy_selection_does_not_enable_empty_fold(
        self, visualization_panel
    ):
        panel = visualization_panel
        _publish_eegnet_run(panel)
        panel.set_busy(True)
        panel._clear_plan_controls()
        panel.set_busy(False)
        assert panel.plan_combo.count() == 0
        assert not panel.plan_combo.isEnabled()

    def test_partial_method_is_selectable_only_in_the_3d_tab(
        self,
        visualization_panel,
    ):
        """The four visible views retain their distinct partial-coverage policy."""
        panel = visualization_panel
        partial = SaliencyMethodCoverageSnapshot(
            method="Gradient",
            available=True,
            complete=False,
            classes=[
                SaliencyClassCoverageSnapshot(
                    class_index=0,
                    display_name="left",
                    available=True,
                ),
                SaliencyClassCoverageSnapshot(
                    class_index=1,
                    display_name="right",
                    available=False,
                ),
            ],
        )
        coverage = {partial.method: partial}

        assert [panel.tabs.tabText(index) for index in range(panel.tabs.count())] == [
            "Saliency Map",
            "Spectrogram",
            "Topographic Map",
            "3D Plot",
        ]
        panel.tabs.blockSignals(True)
        try:
            panel.tabs.setCurrentIndex(0)
            panel._sync_method_options(coverage)
            assert panel.method_combo.findText("Gradient") == -1

            panel.tabs.setCurrentIndex(3)
            panel._sync_method_options(coverage)
        finally:
            panel.tabs.blockSignals(False)

        assert panel.method_combo.findText("Gradient") == 0

    def test_empty_publication_has_no_selectable_fold(self, visualization_panel):
        panel = visualization_panel

        publication = _publish_panel_state(panel, _visualization_result())

        assert publication.usable is True
        assert panel.plan_combo.count() == 0
        assert panel.plan_combo.placeholderText() == "Select a fold"
        assert panel.plan_combo.currentIndex() == -1
        assert not panel.plan_combo.isEnabled()
        assert panel.run_combo.count() == 0
        assert not panel.subject_combo.isEnabled()

    def test_populates_sorted_typed_plan_and_run_identities(
        self,
        visualization_panel,
    ):
        panel = visualization_panel
        result = _visualization_result(
            _run_coverage(
                plan_index=1,
                run_index=1,
                model_name="SCCNet",
                run_name="Repeat B",
            ),
            _run_coverage(
                plan_index=0,
                run_index=1,
                model_name="EEGNet",
                run_name="Repeat B",
            ),
            _run_coverage(
                plan_index=1,
                run_index=0,
                model_name="SCCNet",
                run_name="Repeat A",
            ),
            _run_coverage(
                plan_index=0,
                run_index=0,
                model_name="EEGNet",
                run_name="Repeat A",
            ),
        )

        _publish_panel_state(panel, result)

        plan_zero = SaliencyPlanIdentity(plan_index=0)
        plan_one = SaliencyPlanIdentity(plan_index=1)
        assert [
            panel.plan_combo.itemText(index)
            for index in range(panel.plan_combo.count())
        ] == ["Fold 1", "Fold 2"]
        assert panel.plan_combo.isEnabled()
        assert panel.plan_combo.currentData() == plan_zero
        assert panel.plan_combo.itemData(0) == plan_zero
        assert panel.plan_combo.itemData(1) == plan_one
        assert isinstance(panel.plan_combo.itemData(0), SaliencyPlanIdentity)
        assert [
            panel.run_combo.itemData(index) for index in range(panel.run_combo.count())
        ] == [
            SaliencyRunIdentity(plan=plan_zero, run_index=0),
            SaliencyRunIdentity(plan=plan_zero, run_index=1),
        ]
        assert [
            panel.run_combo.itemText(index) for index in range(panel.run_combo.count())
        ] == ["Run 1", "Run 2"]

        _select_run(
            panel,
            SaliencyRunIdentity(plan=plan_one, run_index=1),
        )

        assert [
            panel.run_combo.itemData(index) for index in range(panel.run_combo.count())
        ] == [
            SaliencyRunIdentity(plan=plan_one, run_index=0),
            SaliencyRunIdentity(plan=plan_one, run_index=1),
        ]
        assert panel.run_combo.findText("Average") == -1

    @pytest.mark.parametrize(
        "invalid_member", [None, {"plan_index": 0.5, "run_index": 0}]
    )
    def test_malformed_fold_member_never_selects_a_different_cohort(
        self, visualization_panel, invalid_member
    ):
        choice = _two_fold_saliency_choice()
        if invalid_member is None:
            choice["identity"]["members"].append(None)
        else:
            choice["identity"]["members"][0] = invalid_member
        _publish_panel_state(
            visualization_panel,
            _visualization_result(
                _run_coverage(plan_index=0, run_index=0, model_name="EEGNet"),
                cross_fold_choices=(choice,),
            ),
        )
        assert visualization_panel.plan_combo.findText("All Folds") == -1
        assert visualization_panel.plan_combo.count() == 1

    def test_backend_admitted_cross_fold_summary_preserves_exact_identity(
        self,
        visualization_panel,
        qtbot,
    ):
        panel = visualization_panel
        cross_choice = _two_fold_saliency_choice()
        result = _visualization_result(
            _run_coverage(plan_index=0, run_index=0, model_name="EEGNet"),
            _run_coverage(plan_index=1, run_index=0, model_name="EEGNet"),
            cross_fold_choices=(cross_choice,),
        )
        publication = _publish_panel_state(panel, result)

        all_folds_index = panel.plan_combo.findText("All Folds")
        assert all_folds_index > 0
        panel.plan_combo.blockSignals(True)
        panel.plan_combo.setCurrentIndex(all_folds_index)
        panel.plan_combo.blockSignals(False)
        with patch.object(panel, "on_update"):
            panel.on_plan_changed(panel.plan_combo.currentText())

        identity = panel.run_combo.currentData()
        assert isinstance(identity, SaliencyCrossFoldIdentity)
        assert panel.run_combo.currentText() == "Run 1"
        assert [member.plan.plan_index for member in identity.members] == [0, 1]
        coverage = panel._published_coverage_for_selection()
        assert coverage is not None
        assert coverage["Gradient"].complete is True

        panel.normalize_check.blockSignals(True)
        panel.normalize_check.setChecked(True)
        panel.normalize_check.blockSignals(False)
        requests: list[SaliencyRenderRequest] = []
        render_thread_ids: list[int] = []
        gui_thread_id = threading.get_ident()

        def get_render(request):
            requests.append(request)
            render_thread_ids.append(threading.get_ident())
            return SaliencyRenderPublication(
                request=request,
                generation=request.publication_generation,
                training_generation=8,
                data=replace(_render_data(), fold_count=2),
            )

        current_widget = _current_widget(panel)
        current_widget.update_plot.reset_mock()
        with patch.object(
            panel._query_port.get_saliency_render, "side_effect", get_render
        ):
            panel.on_update()
            qtbot.waitUntil(
                lambda: current_widget.update_plot.call_count == 1,
                timeout=2000,
            )

        assert requests == [
            SaliencyRenderRequest(
                publication_generation=publication.generation,
                run=identity,
                method="Gradient",
            )
        ]
        assert render_thread_ids and render_thread_ids[0] != gui_thread_id
        assert [
            panel.method_combo.itemText(index)
            for index in range(panel.method_combo.count())
        ] == ["Gradient"]
        rendered = current_widget.update_plot.call_args.args[0]
        assert rendered.request.normalize is True
        assert rendered.data.normalized is True
        assert rendered.data.fold_count == 2

    def test_evaluation_admitted_fold_set_is_selectable_before_saliency_exists(
        self,
        visualization_panel,
    ):
        """Newly finished folds must not inherit an earlier rendered result."""
        panel = visualization_panel
        admitted = _finished_evaluation_choice()
        result = _visualization_result(
            _run_coverage(plan_index=0, run_index=0, model_name="EEGNet"),
            _run_coverage(
                plan_index=2,
                run_index=0,
                model_name="EEGNet",
                methods=(SaliencyMethodCoverageSnapshot(method="Gradient"),),
            ),
            _run_coverage(
                plan_index=3,
                run_index=0,
                model_name="EEGNet",
                methods=(SaliencyMethodCoverageSnapshot(method="Gradient"),),
            ),
            evaluation_cross_fold_choices=(admitted,),
        )

        _publish_panel_state(panel, result)

        fold_set_index = panel.plan_combo.findText("Fold Set 2")
        assert fold_set_index > 0
        # First publication defaults to the latest admitted training round.
        assert panel.plan_combo.currentIndex() == fold_set_index
        assert panel.run_combo.currentText() == "Run 1"
        assert isinstance(panel.run_combo.currentData(), SaliencyCrossFoldIdentity)
        assert panel._published_coverage_for_selection() == {}

    @pytest.mark.parametrize("summary_available", [True, False])
    def test_replacement_study_with_reused_indexes_selects_its_newest_fold_set(
        self, visualization_panel, summary_available
    ):
        panel = visualization_panel
        result = _visualization_result(
            _run_coverage(plan_index=2, run_index=0, model_name="EEGNet"),
            _run_coverage(plan_index=3, run_index=0, model_name="EEGNet"),
            evaluation_cross_fold_choices=(_finished_evaluation_choice(),),
        )
        store = ApplicationViewStore(result.state, TrainingReadBoundary.no_trainer())

        def publish(summary):
            publication = store.publish(
                summary.state, TrainingReadBoundary.no_trainer()
            )
            _publish_panel_state(panel, summary, publication=publication)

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
        visualization_panel,
        monkeypatch,
    ):
        """A Fold Set is display context; Compute covers all finished results."""
        panel = visualization_panel
        admitted = _finished_evaluation_choice()
        result = _visualization_result(
            _run_coverage(
                plan_index=2,
                run_index=0,
                model_name="EEGNet",
                methods=(SaliencyMethodCoverageSnapshot(method="Gradient"),),
            ),
            _run_coverage(
                plan_index=3,
                run_index=0,
                model_name="EEGNet",
                methods=(SaliencyMethodCoverageSnapshot(method="Gradient"),),
            ),
            evaluation_cross_fold_choices=(admitted,),
        )
        publication = _publish_panel_state(panel, result)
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

    def test_cross_fold_normalize_during_first_load_reschedules_owned_variant(
        self,
        visualization_panel,
        qtbot,
    ):
        panel = visualization_panel
        cross_choice = _two_fold_saliency_choice()
        result = _visualization_result(
            _run_coverage(plan_index=0, run_index=0, model_name="EEGNet"),
            _run_coverage(plan_index=1, run_index=0, model_name="EEGNet"),
            cross_fold_choices=(cross_choice,),
        )
        publication = _publish_panel_state(panel, result)
        panel.plan_combo.blockSignals(True)
        panel.plan_combo.setCurrentIndex(panel.plan_combo.findText("All Folds"))
        panel.plan_combo.blockSignals(False)
        with patch.object(panel, "on_update"):
            panel.on_plan_changed(panel.plan_combo.currentText())

        identity = panel.run_combo.currentData()
        assert isinstance(identity, SaliencyCrossFoldIdentity)
        render_started = threading.Event()
        release_render = threading.Event()
        requests: list[SaliencyRenderRequest] = []

        def get_render(request):
            requests.append(request)
            render_started.set()
            assert release_render.wait(timeout=2.0)
            return SaliencyRenderPublication(
                request=request,
                generation=request.publication_generation,
                training_generation=8,
                data=replace(_render_data(), fold_count=2),
            )

        current_widget = _current_widget(panel)
        current_widget.update_plot.reset_mock()
        try:
            with patch.object(
                panel._query_port.get_saliency_render, "side_effect", get_render
            ):
                panel.on_update()
                assert render_started.wait(timeout=2.0)
                panel.normalize_check.setChecked(True)
                release_render.set()
                qtbot.waitUntil(
                    lambda: current_widget.update_plot.call_count == 1
                    and panel.native_render_work_idle(),
                    timeout=3000,
                )
        finally:
            release_render.set()

        expected_request = SaliencyRenderRequest(
            publication_generation=publication.generation,
            run=identity,
            method="Gradient",
        )
        assert requests == [expected_request, expected_request]
        rendered = current_widget.update_plot.call_args.args[0]
        assert rendered.request.normalize is True
        assert rendered.data.normalized is True

    def test_preserves_selection_by_identity_across_publication_generation(
        self,
        visualization_panel,
    ):
        panel = visualization_panel
        initial_result = _visualization_result(
            _run_coverage(
                plan_index=0,
                run_index=0,
                model_name="EEGNet",
                run_name="Initial 1",
            ),
            _run_coverage(
                plan_index=1,
                run_index=0,
                model_name="SCCNet",
                run_name="Initial 1",
            ),
            _run_coverage(
                plan_index=1,
                run_index=1,
                model_name="SCCNet",
                run_name="Initial 2",
            ),
        )
        assert isinstance(initial_result.state, ApplicationStateSnapshot)
        store = ApplicationViewStore(
            initial_result.state,
            TrainingReadBoundary.no_trainer(),
        )
        first_publication = store.read()
        _publish_panel_state(
            panel,
            initial_result,
            publication=first_publication,
        )
        selected_run = SaliencyRunIdentity(
            plan=SaliencyPlanIdentity(plan_index=1),
            run_index=1,
        )
        _select_run(panel, selected_run)

        updated_result = _visualization_result(
            _run_coverage(
                plan_index=1,
                run_index=1,
                model_name="SCCNet v2",
                run_name="Updated 2",
            ),
            _run_coverage(
                plan_index=0,
                run_index=0,
                model_name="EEGNet",
                run_name="Updated 1",
            ),
            _run_coverage(
                plan_index=1,
                run_index=0,
                model_name="SCCNet v2",
                run_name="Updated 1",
            ),
        )
        assert isinstance(updated_result.state, ApplicationStateSnapshot)
        second_publication = store.publish(
            updated_result.state,
            TrainingReadBoundary.no_trainer(),
        )
        assert second_publication.generation == first_publication.generation + 1

        _publish_panel_state(
            panel,
            updated_result,
            publication=second_publication,
        )

        assert panel.plan_combo.currentData() == selected_run.plan
        assert panel.plan_combo.currentText() == "Fold 2"
        assert panel.run_combo.currentData() == selected_run
        assert panel.run_combo.currentText() == "Run 2"

    @pytest.mark.parametrize(
        ("verified", "stale"),
        [(False, False), (True, True)],
        ids=("unverified", "stale"),
    )
    def test_rejects_unusable_publication_and_clears_controls(
        self,
        visualization_panel,
        verified,
        stale,
    ):
        panel = visualization_panel
        result = _visualization_result(
            _run_coverage(
                plan_index=0,
                run_index=0,
                model_name="EEGNet",
            ),
            evaluation_cross_fold_choices=(_finished_evaluation_choice(),),
        )
        accepted = _publish_panel_state(panel, result)
        rejected = replace(accepted, verified=verified, stale=stale)
        assert rejected.usable is False
        # Count invalidation for rejection, separately from initial/run setup.
        for view in (panel.tab_map, panel.tab_spectro, panel.tab_topo, panel.tab_3d):
            cast(Any, view).invalidate_render_publication.reset_mock()

        assert panel._accept_application_publication(rejected) is False
        with patch.object(panel, "on_update"):
            panel.refresh_combos()

        assert panel._application_view_publication is None
        assert panel.plan_combo.count() == 0
        assert panel.plan_combo.placeholderText() == "Select a fold"
        assert not panel.plan_combo.isEnabled()
        assert panel.run_combo.count() == 0
        assert not panel.subject_combo.isEnabled()
        for view in (panel.tab_map, panel.tab_spectro, panel.tab_topo, panel.tab_3d):
            cast(Any, view).invalidate_render_publication.assert_called_once_with()

    def test_rejects_publication_with_unreliable_state(
        self,
        visualization_panel,
    ):
        panel = visualization_panel
        result = _visualization_result(
            _run_coverage(
                plan_index=0,
                run_index=0,
                model_name="EEGNet",
            ),
        )
        accepted = _publish_panel_state(panel, result)
        unreliable = replace(
            accepted,
            state=replace(accepted.state, state_reliable=False),
        )
        assert unreliable.usable is True
        assert unreliable.state.state_reliable is False

        assert panel._accept_application_publication(unreliable) is False
        assert panel._application_view_publication is None


class TestOnPlanChanged:
    def test_populates_runs_only_for_typed_plan_identity(
        self,
        visualization_panel,
    ):
        panel = visualization_panel
        plan = SaliencyPlanIdentity(plan_index=0)
        result = _visualization_result(
            _run_coverage(
                plan_index=0,
                run_index=1,
                model_name="EEGNet",
            ),
            _run_coverage(
                plan_index=0,
                run_index=0,
                model_name="EEGNet",
            ),
        )
        _publish_panel_state(panel, result)

        panel.run_combo.clear()
        with patch.object(panel, "on_update"):
            panel.on_plan_changed("display text is not the identity")

        assert panel.plan_combo.currentData() == plan
        assert [
            panel.run_combo.itemData(index) for index in range(panel.run_combo.count())
        ] == [
            SaliencyRunIdentity(plan=plan, run_index=0),
            SaliencyRunIdentity(plan=plan, run_index=1),
        ]

    def test_cleared_identity_clears_run_selection(
        self,
        visualization_panel,
    ):
        panel = visualization_panel
        _publish_eegnet_run(panel)
        panel.plan_combo.blockSignals(True)
        panel.plan_combo.setCurrentIndex(-1)
        panel.plan_combo.blockSignals(False)

        with patch.object(panel, "on_update"):
            panel.on_plan_changed("Fold 1 (EEGNet)")

        assert panel.plan_combo.currentData() is None
        assert panel.run_combo.count() == 0


class TestOnUpdate:
    def test_without_valid_selection_shows_placeholder(
        self,
        visualization_panel,
    ):
        panel = visualization_panel
        _publish_panel_state(panel, _visualization_result())
        current_widget = _current_widget(panel)
        current_widget.show_message.reset_mock()
        current_widget.show_error.reset_mock()
        current_widget.update_plot.reset_mock()

        panel.on_update()

        current_widget.update_plot.assert_not_called()
        current_widget.show_error.assert_not_called()
        current_widget.show_message.assert_called_once_with(
            "Select a fold and run to continue."
        )

    def test_without_run_identity_shows_placeholder(
        self,
        visualization_panel,
    ):
        panel = visualization_panel
        _publish_eegnet_run(panel)
        panel.run_combo.blockSignals(True)
        panel.run_combo.clear()
        panel.run_combo.blockSignals(False)
        current_widget = _current_widget(panel)
        current_widget.show_message.reset_mock()
        current_widget.update_plot.reset_mock()

        panel.on_update()

        assert isinstance(panel.plan_combo.currentData(), SaliencyPlanIdentity)
        assert panel.run_combo.currentData() is None
        current_widget.update_plot.assert_not_called()
        current_widget.show_message.assert_called_once_with(
            "Select a fold and run to continue."
        )

    def test_missing_publication_with_typed_selection_fails_closed(
        self,
        visualization_panel,
    ):
        panel = visualization_panel
        _publish_eegnet_run(panel)
        assert isinstance(panel.plan_combo.currentData(), SaliencyPlanIdentity)
        assert isinstance(panel.run_combo.currentData(), SaliencyRunIdentity)
        panel._application_view_publication = None
        current_widget = _current_widget(panel)
        current_widget.show_message.reset_mock()
        current_widget.update_plot.reset_mock()

        with patch(
            "XBrainLab.ui.panels.visualization.panel.begin_saliency_render_operation",
        ) as begin_render:
            panel.on_update()

        begin_render.assert_not_called()
        current_widget.set_saliency_coverage.assert_called_with(None)
        current_widget.update_plot.assert_not_called()
        current_widget.show_message.assert_called_once_with(
            "Saliency coverage is unavailable because application state could "
            "not be verified."
        )

    def test_unknown_typed_run_identity_fails_closed(
        self,
        visualization_panel,
    ):
        panel = visualization_panel
        _publish_eegnet_run(panel)
        plan_identity = cast(
            SaliencyPlanIdentity,
            panel.plan_combo.currentData(),
        )
        stale_run = SaliencyRunIdentity(plan=plan_identity, run_index=99)
        panel.run_combo.blockSignals(True)
        panel.run_combo.clear()
        panel.run_combo.addItem("Stale run", stale_run)
        panel.run_combo.blockSignals(False)
        current_widget = _current_widget(panel)
        current_widget.show_message.reset_mock()
        current_widget.update_plot.reset_mock()

        with patch(
            "XBrainLab.ui.panels.visualization.panel.begin_saliency_render_operation",
        ) as begin_render:
            panel.on_update()

        begin_render.assert_not_called()
        current_widget.set_saliency_coverage.assert_called_with(None)
        current_widget.update_plot.assert_not_called()
        current_widget.show_message.assert_called_once_with(
            "Saliency coverage is unavailable for the selected result."
        )

    def test_unavailable_published_method_never_requests_render(
        self,
        visualization_panel,
    ):
        panel = visualization_panel
        unavailable = SaliencyMethodCoverageSnapshot(
            method="Gradient",
            available=False,
            complete=False,
            classes=[
                SaliencyClassCoverageSnapshot(
                    class_index=0,
                    display_name="left",
                    available=False,
                ),
            ],
        )
        _publish_panel_state(
            panel,
            _visualization_result(
                _run_coverage(
                    plan_index=0,
                    run_index=0,
                    model_name="EEGNet",
                    methods=(unavailable,),
                ),
            ),
        )
        current_widget = _current_widget(panel)
        current_widget.show_message.reset_mock()
        current_widget.update_plot.reset_mock()

        with patch(
            "XBrainLab.ui.panels.visualization.panel.begin_saliency_render_operation",
        ) as begin_render:
            panel.on_update()

        begin_render.assert_not_called()
        current_widget.set_saliency_coverage.assert_called_with(unavailable)
        current_widget.update_plot.assert_not_called()
        current_widget.show_message.assert_called_once_with(
            "Gradient saliency has not been computed for this run. "
            "Use Compute Saliency to continue."
        )

    def test_render_request_uses_exact_publication_and_run_identity(
        self,
        visualization_panel,
        qtbot,
    ):
        panel = visualization_panel
        coverage = _complete_coverage()
        publication = _publish_panel_state(
            panel,
            _visualization_result(
                _run_coverage(
                    plan_index=2,
                    run_index=4,
                    model_name="EEGNet",
                    run_name="Held-out repeat",
                    methods=(coverage,),
                ),
            ),
        )
        plan_identity = SaliencyPlanIdentity(plan_index=2)
        run_identity = SaliencyRunIdentity(
            plan=plan_identity,
            run_index=4,
        )
        assert panel.plan_combo.currentData() == plan_identity
        assert panel.run_combo.currentData() == run_identity
        expected_request = SaliencyRenderRequest(
            publication_generation=publication.generation,
            run=run_identity,
            method="Gradient",
        )
        requests: list[SaliencyRenderRequest] = []
        data = _render_data()
        render_thread_ids: list[int] = []
        gui_thread_id = threading.get_ident()

        def get_render(request):
            requests.append(request)
            render_thread_ids.append(threading.get_ident())
            return SaliencyRenderPublication(
                request=request,
                generation=request.publication_generation,
                training_generation=8,
                data=data,
            )

        current_widget = _current_widget(panel)
        current_widget.update_plot.reset_mock()
        with patch.object(
            panel._query_port.get_saliency_render, "side_effect", get_render
        ):
            panel.on_update()
            qtbot.waitUntil(
                lambda: current_widget.update_plot.call_count == 1
                and panel.native_render_work_idle(),
                timeout=3000,
            )

        assert requests == [expected_request]
        assert render_thread_ids and render_thread_ids[0] != gui_thread_id
        current_widget.set_saliency_coverage.assert_called_with(coverage)
        current_widget.update_plot.assert_called_once()
        rendered, absolute = current_widget.update_plot.call_args.args
        assert isinstance(rendered, SaliencyRenderPublication)
        assert rendered.request == expected_request
        assert rendered.generation == publication.generation
        assert rendered.training_generation == 8
        assert rendered.data == data
        assert current_widget.update_plot.call_args.kwargs == {
            "selected_label_key": None,
            "display_mode": "all",
        }
        assert absolute is False

    def test_display_transform_toggles_use_fresh_owned_render_operations(
        self,
        visualization_panel,
        qtbot,
    ):
        panel = visualization_panel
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
        backend_requests: list[SaliencyRenderRequest] = []

        def get_render(request):
            sleep(0.05)
            backend_requests.append(request)
            return SaliencyRenderPublication(
                request=request,
                generation=request.publication_generation,
                training_generation=8,
                data=source_data,
            )

        current_widget = _current_widget(panel)
        current_widget.update_plot.reset_mock()
        with patch.object(
            panel._query_port.get_saliency_render, "side_effect", get_render
        ):
            panel.on_update()
            qtbot.waitUntil(
                lambda: current_widget.update_plot.call_count == 1
                and panel.native_render_work_idle(),
                timeout=3000,
            )

            for checkbox, checked in (
                (panel.abs_check, True),
                (panel.normalize_check, True),
                (panel.abs_check, False),
                (panel.normalize_check, False),
            ):
                checkbox.blockSignals(True)
                checkbox.setChecked(checked)
                checkbox.blockSignals(False)
                panel.on_update()
                qtbot.waitUntil(
                    lambda: panel.native_render_work_idle(),
                    timeout=3000,
                )

        expected_request = SaliencyRenderRequest(
            publication_generation=publication.generation,
            run=panel.run_combo.currentData(),
            method="Gradient",
        )
        assert backend_requests == [expected_request] * 5
        operation_ids = {
            call.args[0].operation_id
            for call in current_widget.update_plot.call_args_list
        }
        assert len(operation_ids) == 5
        assert [call.args[1] for call in current_widget.update_plot.call_args_list] == [
            False,
            True,
            True,
            False,
            False,
        ]
        normalized_publication = next(
            call.args[0]
            for call in current_widget.update_plot.call_args_list
            if call.args[0].request.normalize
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
        visualization_panel,
        qtbot,
    ):
        panel = visualization_panel
        publication = _publish_eegnet_run(panel)
        backend_requests: list[SaliencyRenderRequest] = []

        def get_render(request):
            backend_requests.append(request)
            return SaliencyRenderPublication(
                request=request,
                generation=request.publication_generation,
                training_generation=8,
                data=_render_data(),
            )

        with patch.object(
            panel._query_port.get_saliency_render, "side_effect", get_render
        ):
            panel.on_update()
            qtbot.waitUntil(
                lambda: len(backend_requests) == 1 and panel.native_render_work_idle(),
                timeout=3000,
            )
            next_publication = replace(
                publication,
                generation=publication.generation + 1,
                revision=publication.revision + 1,
            )
            assert panel._accept_application_publication(next_publication) is True
            panel.on_update()
            qtbot.waitUntil(
                lambda: len(backend_requests) == 2 and panel.native_render_work_idle(),
                timeout=3000,
            )

        assert [request.publication_generation for request in backend_requests] == [
            publication.generation,
            publication.generation + 1,
        ]

    def test_stale_render_publication_is_rejected(
        self,
        visualization_panel,
        qtbot,
    ):
        panel = visualization_panel
        publication = _publish_eegnet_run(panel)
        run_identity = cast(
            SaliencyRunIdentity,
            panel.run_combo.currentData(),
        )
        stale_request = SaliencyRenderRequest(
            publication_generation=publication.generation + 1,
            run=run_identity,
            method="Gradient",
        )
        stale_render = SaliencyRenderPublication(
            request=stale_request,
            generation=stale_request.publication_generation,
            training_generation=8,
            data=_render_data(),
        )
        current_widget = _current_widget(panel)
        current_widget.show_message.reset_mock()
        current_widget.update_plot.reset_mock()

        with patch(
            "XBrainLab.ui.panels.visualization.panel.prepare_saliency_render_variants_operation",
            return_value=(stale_render, None),
        ):
            panel.on_update()
            qtbot.waitUntil(
                lambda: panel._application_view_publication is None
                and panel.native_render_work_idle(),
                timeout=3000,
            )

        current_widget.update_plot.assert_not_called()
        current_widget.show_message.assert_called_with(
            "Visualization results changed. Refresh Visualization and try again."
        )
        assert panel._application_view_publication is None
        assert panel._application_summary_dirty is True
