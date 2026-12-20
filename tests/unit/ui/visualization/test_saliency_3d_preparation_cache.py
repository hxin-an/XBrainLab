from __future__ import annotations

import gc
import weakref
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import pyvistaqt
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QWidget

from tests.unit.ui.visualization.render_view_spy import method_coverage, scalp_data
from XBrainLab.backend.application.saliency_render import (
    SaliencyPlanIdentity,
    SaliencyRenderData,
    SaliencyRenderPublication,
    SaliencyRenderRequest,
    SaliencyRunIdentity,
)
from XBrainLab.ui.core.worker import Worker
from XBrainLab.ui.panels.visualization.saliency_views import plot_3d_view
from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
    Saliency3DPlotWidget,
)


class _ImmediatePool:
    """Run the actual Qt worker synchronously for deterministic cache transitions."""

    def start(self, worker):
        worker.run()

    def clear(self):
        pass


def _publication(
    *,
    normalize: bool = False,
    generation: int = 7,
) -> SaliencyRenderPublication:
    request = SaliencyRenderRequest(
        publication_generation=generation,
        run=SaliencyRunIdentity(
            plan=SaliencyPlanIdentity(plan_index=0),
            run_index=0,
        ),
        method="Gradient",
        normalize=normalize,
    )
    data = SaliencyRenderData(
        method="Gradient",
        saliency_by_class={
            0: np.ones((1, 2, 4)),
            1: np.full((1, 2, 4), 2.0),
        },
        class_map=((0, "left"), (1, "right")),
        event_ids={"left": 0, "right": 1},
        channel_names=("C3", "C4"),
        channel_positions=((0.0, 0.0, 0.1), (0.1, 0.0, 0.1)),
        sfreq=128.0,
        tmin=0.0,
        normalized=normalize,
    )
    return SaliencyRenderPublication(
        request=request,
        generation=generation,
        training_generation=3,
        data=data,
    )


@pytest.fixture
def widget(qtbot, monkeypatch) -> Saliency3DPlotWidget:
    monkeypatch.setattr(
        Saliency3DPlotWidget,
        "_interactive_3d_runtime_available",
        staticmethod(lambda: (True, "")),
    )
    instance = Saliency3DPlotWidget(parent=None)
    qtbot.addWidget(instance)
    pool = _ImmediatePool()
    monkeypatch.setattr(instance._worker_pool_owner, "_thread_pool", pool)
    plotter = QWidget(instance.plot_container)
    instance.plot_layout.addWidget(plotter)
    instance.plotter_widget = plotter
    instance.set_saliency_coverage(method_coverage(left=True, right=True))
    return instance


@pytest.fixture
def rendered(widget, monkeypatch):
    """Observe engine delivery without retaining requests or starting VTK."""
    engines = []

    def record(*_args, prepared_engine, **_kwargs):
        engines.append(prepared_engine)

    monkeypatch.setattr(widget, "_do_3d_plot_if_alive", record)
    return engines


@pytest.fixture
def prepared(monkeypatch):
    """Keep detached engines alive so the weak-reference test detects retained inputs."""
    engines = []

    def prepare(render_data, *_args, **_kwargs):
        values = np.asarray(render_data.saliency_by_class[0]).mean(axis=0)
        engine = SimpleNamespace(saliency=values)
        engines.append(engine)
        return engine, 2

    monkeypatch.setattr(
        plot_3d_view.Saliency3D, "prepare_engine", staticmethod(prepare)
    )
    return engines


def test_prepared_engine_cache_reuses_exact_toggle_requests(
    qtbot, widget: Saliency3DPlotWidget, prepared, rendered
) -> None:
    raw = _publication()
    normalized = _publication(normalize=True)

    def plot(publication, *, absolute=False):
        expected = len(rendered) + 1
        widget.update_plot(publication, absolute)
        qtbot.waitUntil(lambda: len(rendered) == expected)

    plot(raw)
    plot(raw, absolute=True)
    plot(raw)
    widget.select_class_key(1)
    plot(raw)
    widget.select_class_key(0)
    plot(raw)
    plot(normalized)
    plot(raw)

    assert len(prepared) == 4
    assert len(rendered) == 7
    assert rendered[0] is rendered[2] is rendered[4] is rendered[6]

    widget.update_plot(replace(raw), False)
    assert len(prepared) == 5


def test_prepared_engine_cache_does_not_own_full_publication_payloads(
    widget: Saliency3DPlotWidget, local_saliency_meshes, rendered
) -> None:
    publication_refs = []
    data_refs = []
    payload_refs = []
    for generation in range(1, widget._MAX_PREPARED_ENGINE_CACHE_ENTRIES + 1):
        publication = replace(_publication(generation=generation), data=scalp_data())
        publication_refs.append(weakref.ref(publication))
        data_refs.append(weakref.ref(publication.data))
        payload_refs.append(weakref.ref(publication.data.saliency_by_class[0]))
        widget.update_plot(publication, False)

    widget.update_plot(publication, False)
    assert (
        len(widget._prepared_engine_cache) == widget._MAX_PREPARED_ENGINE_CACHE_ENTRIES
    )
    assert len(rendered) == widget._MAX_PREPARED_ENGINE_CACHE_ENTRIES
    del publication
    # Qt defers disposal of disconnected Python signal proxies.
    gc.collect()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()

    assert all(reference() is None for reference in publication_refs)
    assert all(reference() is None for reference in data_refs)
    assert all(reference() is None for reference in payload_refs)


def test_prepared_engine_cache_is_bounded_and_cleared_by_lifecycle(
    widget: Saliency3DPlotWidget, prepared, rendered
) -> None:
    publications = [
        _publication(generation=index + 1)
        for index in range(widget._MAX_PREPARED_ENGINE_CACHE_ENTRIES + 2)
    ]
    for publication in publications:
        widget.update_plot(publication, False)

    assert len(widget._prepared_engine_cache) == (
        widget._MAX_PREPARED_ENGINE_CACHE_ENTRIES
    )

    widget.invalidate_render_publication()
    assert not widget._prepared_engine_cache

    widget.update_plot(publications[-1], False)
    assert len(prepared) == len(publications) + 1
    assert widget._prepared_engine_cache

    widget.begin_render_shutdown()
    assert not widget._prepared_engine_cache


@pytest.mark.parametrize("failed", [False, True], ids=["late-result", "late-failure"])
def test_stale_engine_callback_cannot_replace_a_newer_scene(
    widget: Saliency3DPlotWidget, rendered, failed
) -> None:
    publication = _publication(generation=32 if failed else 31)
    request_id = widget._invalidate_async_requests()
    widget._current_publication_generation = publication.generation
    worker = Worker(lambda: None)
    widget._engine_worker = worker
    try:
        cache_key = widget._prepared_engine_cache_key(
            publication, "left", absolute=False
        )
        widget._invalidate_async_requests()
        widget._current_publication_generation = publication.generation + 1
        newer_scene_key = ("newer-scene",)
        widget._active_scene_key = newer_scene_key
        if failed:
            widget._on_3d_engine_error(
                worker,
                request_id,
                (RuntimeError, RuntimeError("stale engine failure"), ""),
                publication_generation=publication.generation,
            )
        else:
            widget._on_3d_engine_ready(
                worker,
                request_id,
                (object(), 2),
                publication_generation=publication.generation,
                publication=publication,
                prepared_cache_key=cache_key,
            )

        assert widget._active_scene_key == newer_scene_key
        assert not widget._prepared_engine_cache
        assert not rendered
    finally:
        widget._engine_worker = None


def test_cached_engine_failure_releases_scene_key_for_identical_retry(
    qtbot,
    rendered,
    widget: Saliency3DPlotWidget,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    publication = _publication(generation=33)
    prepared = (object(), 2)
    widget._active_scene_key = ("previous-scene",)
    monkeypatch.setattr(pyvistaqt, "QtInteractor", QWidget)
    monkeypatch.setattr(
        widget,
        "_cached_prepared_engine",
        MagicMock(side_effect=[RuntimeError("cached engine unavailable"), prepared]),
    )

    widget.update_plot(publication, False)

    assert widget._active_scene_key is None
    assert widget._current_publication_generation is None
    assert not rendered

    widget.update_plot(publication, False)

    qtbot.waitUntil(lambda: len(rendered) == 1)
    assert rendered[0] is prepared[0]


def test_cached_engine_failure_preserves_newer_scene_key(
    widget: Saliency3DPlotWidget,
    rendered,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    publication = _publication(generation=34)
    newer_scene_key = ("newer-scene",)

    def fail_after_newer_scene_key(*_args, **_kwargs):
        widget._invalidate_async_requests()
        widget._current_publication_generation = publication.generation + 1
        widget._active_scene_key = newer_scene_key
        raise RuntimeError("cached engine unavailable")

    monkeypatch.setattr(widget, "_cached_prepared_engine", fail_after_newer_scene_key)

    widget.update_plot(publication, False)

    assert widget._active_scene_key == newer_scene_key
    assert widget._current_publication_generation == publication.generation + 1
    assert not rendered


def test_identical_queued_requests_wait_for_actual_render(qtbot, widget, monkeypatch):
    publication = _publication()
    phases = []
    widget.render_terminal.connect(lambda *args: phases.append(args))
    scene = SimpleNamespace(engine=None, get_3d_head_plot=MagicMock())
    monkeypatch.setattr(plot_3d_view, "Saliency3D", lambda **_: scene)
    key = widget._prepared_engine_cache_key(publication, 0, absolute=False)
    widget._cache_prepared_engine(key, publication, (object(), 2))

    widget.update_plot(publication, False)
    widget.update_plot(publication, False)
    current = widget.active_render_generation
    assert all(phase != "completed" for _, _, phase in phases)
    qtbot.waitUntil(lambda: widget.scene_ready)
    assert phases[-1] == (current, publication.generation, "completed")
    widget.update_plot(publication, False)
    assert phases[-1] == (
        widget.active_render_generation,
        publication.generation,
        "completed",
    )
    scene.get_3d_head_plot.assert_called_once()
