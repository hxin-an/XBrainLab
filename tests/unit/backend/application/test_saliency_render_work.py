from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import replace

import numpy as np
import pytest

from XBrainLab.backend.application import saliency_render
from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
    OwnedOperationClaimError,
    OwnedWorkKind,
    OwnedWorkPhase,
    OwnedWorkRegistry,
    owned_work_checkpoint,
)
from XBrainLab.backend.application.saliency_render import (
    SaliencyCrossFoldClass,
    SaliencyPlanIdentity,
    SaliencyRenderData,
    SaliencyRenderPublication,
    SaliencyRenderRequest,
    SaliencyRunIdentity,
    _pool_cross_fold_saliency,
    normalized_saliency_render_publication,
)
from XBrainLab.backend.application.saliency_render_work import (
    SaliencyRenderWorkController,
)


def _request(*, generation: int = 3) -> SaliencyRenderRequest:
    return SaliencyRenderRequest(
        publication_generation=generation,
        run=SaliencyRunIdentity(
            plan=SaliencyPlanIdentity(plan_index=0),
            run_index=0,
        ),
        method="Gradient",
    )


def _publication(request: SaliencyRenderRequest) -> SaliencyRenderPublication:
    return SaliencyRenderPublication(
        request=request,
        generation=request.publication_generation,
        training_generation=2,
        data=SaliencyRenderData(
            method=request.method,
            saliency_by_class={0: np.ones((1, 2, 3), dtype=np.float32)},
            class_map=((0, "Left"),),
            event_ids={"Left": 769},
            channel_names=("C3", "C4"),
            channel_positions=(),
            sfreq=128.0,
            tmin=-0.2,
        ),
    )


@pytest.mark.parametrize("cancel", ["never", "before_commit", "after_commit"])
def test_native_commit_is_the_cancellation_boundary(cancel):
    registry = OwnedWorkRegistry()
    controller = SaliencyRenderWorkController(
        registry=registry,
        publish=_publication,
    )
    request = _request()
    scheduled = controller.begin(request)

    publication, normalized = controller.prepare_variants(
        scheduled.operation_id, request, include_normalized=False
    )

    running = registry.snapshot(scheduled.operation_id)
    assert scheduled.kind is OwnedWorkKind.RENDER
    assert running.phase is OwnedWorkPhase.RUNNING
    assert running.stage == "Rendering saliency canvas"
    assert publication.operation_id == scheduled.operation_id
    assert normalized is None

    if cancel == "before_commit":
        assert registry.cancel(scheduled.operation_id) is True
        assert controller.enter_commit(scheduled.operation_id) is False
        controller.finish(scheduled.operation_id, "completed")
        assert (
            registry.snapshot(scheduled.operation_id).phase is OwnedWorkPhase.CANCELLED
        )
        request = _request(generation=4)
        scheduled = controller.begin(request)
        controller.prepare_variants(
            scheduled.operation_id, request, include_normalized=False
        )
    assert controller.enter_commit(scheduled.operation_id) is True
    if cancel == "after_commit":
        assert registry.cancel(scheduled.operation_id) is False
    controller.finish(scheduled.operation_id, "completed")
    assert registry.snapshot(scheduled.operation_id).phase is OwnedWorkPhase.COMPLETED


def test_saliency_render_cancel_during_normalization_terminalizes_and_retries(
    monkeypatch,
) -> None:
    registry = OwnedWorkRegistry()
    controller = SaliencyRenderWorkController(
        registry=registry,
        publish=_publication,
    )
    entered = threading.Event()
    release = threading.Event()

    def blocked_normalize(publication):
        entered.set()
        assert release.wait(timeout=2.0)
        owned_work_checkpoint("Normalizing blocked saliency class")
        return publication

    monkeypatch.setattr(
        "XBrainLab.backend.application.saliency_render_work."
        "normalized_saliency_render_publication",
        blocked_normalize,
    )
    request = _request()
    scheduled = controller.begin(request)
    failures: list[BaseException] = []

    def prepare() -> None:
        try:
            controller.prepare_variants(
                scheduled.operation_id,
                request,
                include_normalized=True,
            )
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=prepare)
    worker.start()
    assert entered.wait(timeout=2.0)
    assert registry.cancel(scheduled.operation_id) is True
    release.set()
    worker.join(timeout=2.0)

    assert not worker.is_alive()
    assert len(failures) == 1
    assert isinstance(failures[0], OwnedOperationCancelledError)
    assert registry.snapshot(scheduled.operation_id).phase is OwnedWorkPhase.CANCELLED

    monkeypatch.setattr(
        "XBrainLab.backend.application.saliency_render_work."
        "normalized_saliency_render_publication",
        normalized_saliency_render_publication,
    )
    retry_request = _request(generation=4)
    retry = controller.begin(retry_request)
    raw, normalized = controller.prepare_variants(
        retry.operation_id,
        retry_request,
        include_normalized=True,
    )
    assert raw.operation_id == retry.operation_id
    assert normalized is not None
    assert normalized.request.normalize is True


def _cancel_during_render(
    registry: OwnedWorkRegistry,
    render: Callable[[], object],
    entered: threading.Event,
    release: threading.Event,
) -> None:
    scheduled = registry.begin(OwnedWorkKind.RENDER, cancellable=True)
    registry.claim_start(scheduled.operation_id)
    publications: list[object] = []
    failures: list[BaseException] = []

    def run() -> None:
        try:
            with registry.bind(scheduled.operation_id):
                publications.append(render())
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(timeout=2.0)
        assert registry.cancel(scheduled.operation_id) is True
    finally:
        release.set()
        worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert publications == []
    assert len(failures) == 1
    assert isinstance(failures[0], OwnedOperationCancelledError)
    assert registry.snapshot(scheduled.operation_id).phase is OwnedWorkPhase.CANCELLED


def test_cross_fold_pool_cancel_after_store_read_discards_partial_result() -> None:
    registry = OwnedWorkRegistry()
    entered = threading.Event()
    release = threading.Event()
    second = np.full((1, 1, 2), 2.0)

    class BlockingStore(dict[object, np.ndarray]):
        def __getitem__(self, key: object) -> np.ndarray:
            assert key == 0
            entered.set()
            assert release.wait(timeout=2.0)
            return super().__getitem__(key)

    def pool(store: Mapping[object, np.ndarray]):
        return _pool_cross_fold_saliency(
            ({0: np.ones((1, 1, 2))}, store),
            (
                SaliencyCrossFoldClass(
                    class_index=0, display_name="Left", event_code=769, store_key=0
                ),
            ),
            normalize=False,
        )

    _cancel_during_render(
        registry, lambda: pool(BlockingStore({0: second})), entered, release
    )
    retry = registry.begin(OwnedWorkKind.RENDER, cancellable=True)
    registry.claim_start(retry.operation_id)
    with registry.bind(retry.operation_id):
        pooled = pool({0: second})
    registry.complete(retry.operation_id)
    np.testing.assert_array_equal(pooled[0][:, 0, 0], [1.0, 2.0])
    assert registry.snapshot(retry.operation_id).phase is OwnedWorkPhase.COMPLETED


def test_single_fold_class_copy_observes_cancel_after_array_copy(monkeypatch) -> None:
    entered = threading.Event()
    release = threading.Event()
    copy_array = saliency_render.readonly_array

    def block_after_copy(value: np.ndarray) -> np.ndarray:
        copied = copy_array(value)
        entered.set()
        assert release.wait(timeout=2.0)
        return copied

    monkeypatch.setattr(saliency_render, "readonly_array", block_after_copy)

    def copy_single_fold():
        return SaliencyRenderData(
            method="Gradient",
            saliency_by_class={0: np.ones((1, 2, 3), dtype=np.float32)},
            class_map=((0, "Left"),),
            event_ids={"Left": 769},
            channel_names=("C3", "C4"),
            channel_positions=(),
            sfreq=128.0,
            tmin=-0.2,
        )

    _cancel_during_render(OwnedWorkRegistry(), copy_single_fold, entered, release)


def test_saliency_work_cannot_prepare_a_different_subject_than_admitted():
    registry = OwnedWorkRegistry()
    controller = SaliencyRenderWorkController(registry=registry, publish=_publication)
    admitted = replace(_request(), subject_id=10)
    scheduled = controller.begin(admitted)
    with pytest.raises(OwnedOperationClaimError):
        controller.prepare_variants(
            scheduled.operation_id,
            replace(admitted, subject_id=20),
            include_normalized=False,
        )
