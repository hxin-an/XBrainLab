from __future__ import annotations

from copy import copy, deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import numpy as np
import pytest
import torch

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.saliency_render import (
    SaliencyCrossFoldIdentity,
    SaliencyPlanIdentity,
    SaliencyRenderData,
    SaliencyRenderPublication,
    SaliencyRenderPublisher,
    SaliencyRenderRequest,
    SaliencyRunIdentity,
    _normalize_saliency_store,
    normalized_saliency_render_publication,
    visualization_cross_fold_choices,
)
from XBrainLab.backend.application.training_runtime import TrainingRuntimePort
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.saliency import attribution
from XBrainLab.backend.saliency.provenance import (
    SaliencyProducerIdentity,
    fingerprint_saliency_epoch_data,
    fingerprint_saliency_split_mask,
)
from XBrainLab.backend.training.record.eval import EvalRecord
from XBrainLab.backend.training.state import TrainingReadBoundary
from XBrainLab.backend.training.training_plan import to_holder


class _EpochData:
    def __init__(self) -> None:
        self.label_map = {769: "Left", 770: "Right"}
        self.event_id = {"Left": 769, "Right": 770}
        self.tmin = -0.2

    def get_channel_names(self) -> list[str]:
        return ["C3", "C4"]

    def get_montage_position(self) -> list[tuple[float, float, float]]:
        return [(-0.04, 0.0, 0.08), (0.04, 0.0, 0.08)]

    def get_model_args(self) -> dict[str, float]:
        return {"sfreq": 128.0}


class _EpochDataWithPartialBidsGeometry(_EpochData):
    def get_channel_names(self) -> list[str]:
        return ["C3", "C4", "Cz", "EOG"]

    def get_montage_position(self) -> list[tuple[float, float, float]]:
        return []


class _EpochDataWithManualGeometry(_EpochData):
    def __init__(
        self,
        positions: tuple[tuple[float, float, float], ...],
    ) -> None:
        super().__init__()
        self._positions = positions

    def get_channel_names(self) -> list[str]:
        return ["C3", "C4", "Cz", "Pz"]

    def get_montage_position(self) -> list[tuple[float, float, float]]:
        return list(self._positions)


class _Record:
    def __init__(
        self,
        values: tuple[np.ndarray, np.ndarray],
        *,
        split: str = "test",
        labels: tuple[int, ...] = (0, 1),
    ) -> None:
        self.evaluation_split = split
        self.label = np.asarray(labels)
        self.output = np.ones((len(labels), 2), dtype=np.float32)
        self.gradient = {0: values[0], 1: values[1]}
        self.gradient_input = {}
        self.smoothgrad = {}
        self.smoothgrad_sq = {}
        self.vargrad = {}
        self.saliency_method_parameters = {"Gradient": {}}
        self.saliency_context = SimpleNamespace(epoch_data_fingerprint="epoch-data")
        self._expected_producer: object | None = None
        self.validation_calls = 0

    def validate_sealed_saliency_render_snapshot(
        self,
        _epoch_data: object,
        *,
        producer_identity: object,
    ) -> object:
        self.validation_calls += 1
        assert producer_identity == self._expected_producer
        return SimpleNamespace(
            class_map=((769, "Left"), (770, "Right")),
            channel_names=("C3", "C4"),
            sampling_frequency_hz=128.0,
            epoch_start_seconds=-0.2,
            epoch_end_seconds=0.8,
            epoch_sample_count=3,
            montage_fingerprint="montage",
            epoch_data_fingerprint="epoch-data",
        )


class _Run:
    def __init__(self, record: _Record, *, repeat: int = 0) -> None:
        self.record = record
        self.repeat = repeat
        self.eval_record = record
        self.evaluation_records = {record.evaluation_split: record}
        self.dataset: object | None = None

    def get_saliency_eval_record(self) -> _Record:
        return self.record

    def get_evaluation_record_for_split(self, split: str) -> _Record | None:
        return self.record if self.record.evaluation_split == split else None

    def is_finished(self) -> bool:
        return True


class _Holder:
    def __init__(
        self,
        epoch_data: _EpochData,
        config: object,
        run: _Run,
        *,
        plan_index: int,
        test_mask: tuple[bool, ...],
        cross_validation_cohort_id: str = "cohort-1",
        training_round_id: str | None = None,
    ) -> None:
        self.dataset = SimpleNamespace(
            epoch_data=epoch_data,
            config=config,
            cross_validation_cohort_id=cross_validation_cohort_id,
            get_epoch_data=lambda: epoch_data,
            test_mask=np.asarray(test_mask),
        )
        self._run = run
        run.dataset = self.dataset
        self._plan_index = plan_index
        if training_round_id is not None:
            self.training_round_id = training_round_id

    def get_plans(self) -> list[_Run]:
        return [self._run]

    def get_dataset(self) -> object:
        return self.dataset

    def build_saliency_producer_identity(
        self,
        run: _Run,
        *,
        evaluation_split: str,
        sealed_epoch_data_fingerprint: str | None = None,
    ) -> tuple[int, int, str]:
        assert sealed_epoch_data_fingerprint == "epoch-data"
        producer = (self._plan_index, run.repeat, evaluation_split)
        run.record._expected_producer = producer
        return producer


def _fold_holders(
    *,
    second_split: str = "test",
    second_repeat: int = 0,
) -> tuple[_Holder, _Holder]:
    epoch_data = _EpochData()
    config = SimpleNamespace(is_cross_validation=True)
    first = _Record(
        (
            np.array([[[1.0, 1.0, 1.0]], [[3.0, 3.0, 3.0]]]),
            np.array([[[4.0, 4.0, 4.0]]]),
        ),
        labels=(0, 0, 1),
    )
    second = _Record(
        (
            np.array([[[10.0, 10.0, 10.0]]]),
            np.array([[[20.0, 20.0, 20.0]]]),
        ),
        split=second_split,
        labels=(0, 1),
    )
    return (
        _Holder(
            epoch_data,
            config,
            _Run(first),
            plan_index=0,
            test_mask=(True, True, True, False, False),
        ),
        _Holder(
            epoch_data,
            config,
            _Run(second, repeat=second_repeat),
            plan_index=1,
            test_mask=(False, False, False, True, True),
        ),
    )


def _publisher_for_holders(holders, *, montage_provider=None):
    boundary = TrainingReadBoundary.no_trainer()
    publication = SimpleNamespace(generation=4, usable=True, training_boundary=boundary)
    return SaliencyRenderPublisher(
        training_runtime=cast(
            TrainingRuntimePort,
            SimpleNamespace(
                has_trainer=lambda: True,
                training_plan_holders=lambda: holders,
            ),
        ),
        get_publication=lambda: cast(ApplicationViewPublication, publication),
        capture_training_boundary=lambda: boundary,
        effective_montage_provider=montage_provider,
    )


def _manual_geometry_publisher(
    positions: tuple[tuple[float, float, float], ...],
    *,
    values: tuple[np.ndarray, np.ndarray] | None = None,
) -> tuple[SaliencyRenderPublisher, SaliencyRunIdentity]:
    epoch_data = _EpochDataWithManualGeometry(positions)
    record = _Record(
        values
        if values is not None
        else (
            np.ones((1, 4, 4), dtype=np.float32),
            np.full((1, 4, 4), 2.0, dtype=np.float32),
        )
    )
    holder = _Holder(
        epoch_data,
        SimpleNamespace(is_cross_validation=False),
        _Run(record),
        plan_index=0,
        test_mask=(True,),
    )
    publisher = _publisher_for_holders((holder,))
    return publisher, SaliencyRunIdentity(SaliencyPlanIdentity(0), 0)


@pytest.mark.parametrize("normalize", [False, True])
@pytest.mark.parametrize("scale", [0.0, 2.0])
def test_single_run_render_preserves_values_and_detaches_source(
    normalize: bool,
    scale: float,
) -> None:
    values = (
        np.full((1, 4, 4), -scale, dtype=np.float32),
        np.full((1, 4, 4), scale / 2, dtype=np.float32),
    )
    publisher, identity = _manual_geometry_publisher((), values=values)
    render = publisher.publish(
        SaliencyRenderRequest(
            publication_generation=4,
            run=identity,
            method="Gradient",
            normalize=normalize,
        )
    )

    assert render.data.normalized is normalize
    for index, source in enumerate(values):
        result = render.data.saliency_by_class[index]
        expected = source / scale if normalize and scale else source
        np.testing.assert_array_equal(result, expected)
        assert result.dtype == np.float32
        assert not result.flags.writeable
        with pytest.raises(ValueError):
            result.setflags(write=True)
        assert not np.shares_memory(result, source)
        source.fill(999)
        assert not np.any(result == 999)


def _only_saliency_choice(holders):
    ((_, choice),) = visualization_cross_fold_choices(holders)
    assert choice is not None
    return choice


@pytest.mark.parametrize(
    ("second", "error"),
    [
        ((1, 0), "distinct folds"),
        ((0, 0), "canonical order"),
        ((2, 1), "one run index"),
    ],
)
def test_saliency_rejects_invalid_fold_cohorts(second, error):
    plan, run = second
    members = (
        SaliencyRunIdentity(SaliencyPlanIdentity(1), 0),
        SaliencyRunIdentity(SaliencyPlanIdentity(plan), run),
    )
    with pytest.raises(ValueError, match=error):
        SaliencyCrossFoldIdentity(members)


def test_cross_fold_choices_require_matching_verified_runs_and_split() -> None:
    choice = _only_saliency_choice(_fold_holders())
    assert choice.display_name == "All Folds"
    assert choice.run_label == "Run 1"
    assert choice.source_split == "test"
    assert choice.methods == ("Gradient",)
    assert [item.display_name for item in choice.classes] == ["Left", "Right"]

    for holders in (
        _fold_holders(second_split="validation"),
        _fold_holders(second_repeat=1),
    ):
        assert not any(
            choice for _, choice in visualization_cross_fold_choices(holders)
        )


def test_cross_fold_choices_exclude_only_retained_methods_with_differing_parameters() -> (
    None
):
    holders = _fold_holders()
    for holder, nt_samples in zip(holders, (2, 3), strict=True):
        record = holder.get_plans()[0].record
        record.smoothgrad = dict(record.gradient)
        record.saliency_method_parameters["SmoothGrad"] = {
            "nt_samples": nt_samples,
            "nt_samples_batch_size": None,
            "stdevs": 0.1,
        }

    assert _only_saliency_choice(holders).methods == ("Gradient",)


def test_cross_fold_saliency_keeps_appended_training_rounds_separate() -> None:
    first_round = _fold_holders()
    for holder in first_round:
        holder.training_round_id = "training-round-1"

    second_round = _fold_holders()
    for second, first in zip(second_round, first_round, strict=True):
        second.dataset.epoch_data = first.dataset.epoch_data
        second.dataset.config = first.dataset.config
        second.dataset.cross_validation_cohort_id = (
            first.dataset.cross_validation_cohort_id
        )
        second.training_round_id = "training-round-2"

    choices = [
        choice
        for _, choice in visualization_cross_fold_choices((*first_round, *second_round))
        if choice is not None
    ]

    assert [choice.display_name for choice in choices] == [
        "Fold Set 1",
        "Fold Set 2",
    ]
    assert [
        tuple(member.plan.plan_index for member in choice.identity.members)
        for choice in choices
    ] == [(0, 1), (2, 3)]


def test_bids_geometry_requires_full_coverage_without_subsetting() -> None:
    epoch_data = _EpochDataWithPartialBidsGeometry()
    record = _Record(
        (
            np.ones((1, 4, 4), dtype=np.float32),
            np.full((1, 4, 4), 2.0, dtype=np.float32),
        )
    )
    holder = _Holder(
        epoch_data,
        SimpleNamespace(is_cross_validation=False),
        _Run(record),
        plan_index=0,
        test_mask=(True,),
    )
    montage = SimpleNamespace(
        source="bids",
        channel_names=("C3", "C4", "Cz"),
        positions_m=(
            (-0.04, 0.0, 0.08),
            (0.04, 0.0, 0.08),
            (0.0, 0.04, 0.09),
        ),
        supports_topographic=True,
        supports_three_dimensional=False,
    )
    publisher = _publisher_for_holders((holder,), montage_provider=lambda: montage)
    identity = SaliencyRunIdentity(SaliencyPlanIdentity(0), 0)

    map_render = publisher.publish(
        SaliencyRenderRequest(
            publication_generation=4,
            run=identity,
            method="Gradient",
            view="channel_time",
        )
    )
    assert map_render.data.channel_names == ("C3", "C4", "Cz", "EOG")
    assert map_render.data.channel_positions == ()
    assert map_render.data.saliency_by_class[0].shape == (1, 4, 4)
    with pytest.raises(PreconditionError, match="compatible electrode positions"):
        publisher.publish(
            SaliencyRenderRequest(
                publication_generation=4,
                run=identity,
                method="Gradient",
                view="topographic_map",
            )
        )

    montage.channel_names = ("C3", "C4", "Cz", "EOG")
    montage.positions_m = (
        (-0.04, 0.0, 0.08),
        (0.04, 0.0, 0.08),
        (0.0, 0.04, 0.09),
        (0.0, -0.04, 0.1),
    )
    topographic_render = publisher.publish(
        SaliencyRenderRequest(
            publication_generation=4,
            run=identity,
            method="Gradient",
            view="topographic_map",
        )
    )
    assert topographic_render.data.channel_names == ("C3", "C4", "Cz", "EOG")
    assert topographic_render.data.channel_positions == montage.positions_m
    assert topographic_render.data.saliency_by_class[0].shape == (1, 4, 4)


@pytest.mark.parametrize(
    "positions",
    [
        (
            (-0.04, -0.04, 0.0),
            (0.04, -0.04, 0.0),
            (-0.04, 0.04, 0.0),
            (0.04, 0.04, 0.0),
        ),
        (
            (-0.04, 0.0, 0.0),
            (-0.01, 0.0, 0.0),
            (0.01, 0.0, 0.0),
            (0.04, 0.0, 0.0),
        ),
    ],
    ids=("planar", "degenerate"),
)
def test_direct_render_query_blocks_non_3d_manual_geometry(
    positions: tuple[tuple[float, float, float], ...],
) -> None:
    publisher, identity = _manual_geometry_publisher(positions)

    with pytest.raises(PreconditionError) as exc_info:
        publisher.publish(
            SaliencyRenderRequest(
                publication_generation=4,
                run=identity,
                method="Gradient",
                view="three_dimensional",
            )
        )

    assert str(exc_info.value) == (
        "The selected visualization requires compatible electrode positions."
    )
    assert exc_info.value.diagnostics == {
        "retryable": True,
        "view": "three_dimensional",
    }


def test_direct_render_query_allows_valid_2d_manual_geometry() -> None:
    positions = (
        (-0.04, -0.04, 0.0),
        (0.04, -0.04, 0.0),
        (-0.04, 0.04, 0.0),
        (0.04, 0.04, 0.0),
    )
    publisher, identity = _manual_geometry_publisher(positions)

    render = publisher.publish(
        SaliencyRenderRequest(
            publication_generation=4,
            run=identity,
            method="Gradient",
            view="topographic_map",
        )
    )

    assert render.data.channel_positions == positions


def test_direct_render_query_allows_true_3d_manual_geometry() -> None:
    positions = (
        (0.0, 0.0, 0.0),
        (0.04, 0.0, 0.0),
        (0.0, 0.04, 0.0),
        (0.0, 0.0, 0.04),
    )
    publisher, identity = _manual_geometry_publisher(positions)

    render = publisher.publish(
        SaliencyRenderRequest(
            publication_generation=4,
            run=identity,
            method="Gradient",
            view="three_dimensional",
        )
    )

    assert render.data.channel_positions == positions


def test_cross_fold_choices_reject_distinct_subject_cohorts() -> None:
    first, second = _fold_holders()
    first.dataset.cross_validation_cohort_id = "subject-1"
    second.dataset.cross_validation_cohort_id = "subject-2"

    assert list(visualization_cross_fold_choices((first, second))) == []


def test_cross_fold_render_pools_out_of_fold_epochs_and_normalizes_shared() -> None:
    holders = _fold_holders()
    choice = _only_saliency_choice(holders)
    publisher = _publisher_for_holders(holders)
    request = SaliencyRenderRequest(
        publication_generation=4,
        run=choice.identity,
        method="Gradient",
    )
    render = publisher.publish(request)

    left = render.data.saliency_by_class[0]
    assert left.shape == (3, 1, 3)
    np.testing.assert_allclose(left[:, 0, 0], [1.0, 3.0, 10.0])
    assert float(left.mean()) == pytest.approx(14.0 / 3.0)
    assert render.data.aggregation == "pooled out-of-fold epochs"
    assert render.data.fold_count == 2
    assert render.data.source_split == "test"

    normalized = publisher.publish(
        SaliencyRenderRequest(
            publication_generation=4,
            run=choice.identity,
            method="Gradient",
            normalize=True,
        )
    )
    assert {values.dtype for values in normalized.data.saliency_by_class.values()} == {
        np.dtype(np.float64)
    }
    np.testing.assert_allclose(
        normalized.data.saliency_by_class[0][:, 0, 0],
        [0.05, 0.15, 0.5],
    )
    np.testing.assert_allclose(
        normalized.data.saliency_by_class[1][:, 0, 0],
        [0.2, 1.0],
    )
    assert normalized.data.normalized is True
    assert float(holders[1]._run.record.gradient[1].max()) == 20.0


def test_cross_fold_render_validates_each_selected_fold_once() -> None:
    holders = _fold_holders()
    choice = _only_saliency_choice(holders)
    for holder in holders:
        holder._run.record.validation_calls = 0
    publisher = _publisher_for_holders(holders)
    publisher.publish(
        SaliencyRenderRequest(
            publication_generation=4,
            run=choice.identity,
            method="Gradient",
        )
    )

    assert [holder._run.record.validation_calls for holder in holders] == [1, 1]


@pytest.mark.parametrize(
    ("cross_fold", "target"),
    [(cross, part) for cross in (False, True) for part in ("holder", "run", "record")]
    + [(True, "test_split"), (False, "unselected")],
)
def test_render_checks_only_selected_targets_at_same_generation(
    monkeypatch, cross_fold, target
):
    holders = list(_fold_holders())
    publisher = _publisher_for_holders(holders)
    choice = _only_saliency_choice(holders)
    identity = choice.identity if cross_fold else choice.identity.members[0]
    index = int(cross_fold)
    run = holders[index]._run
    original = run.record
    original.validation_calls = 0

    def read_boundary():
        if original.validation_calls:
            if target == "holder":
                holders[index] = copy(holders[index])
            elif target == "run":
                holders[index]._run = copy(run)
            elif target == "test_split":
                monkeypatch.setattr(
                    run,
                    "get_evaluation_record_for_split",
                    lambda split: deepcopy(original),
                )
            elif target == "unselected":
                holders[1] = copy(holders[1])
            else:
                run.record = deepcopy(original)
                run.record.gradient[0] *= 99
        return TrainingReadBoundary.no_trainer()

    monkeypatch.setattr(publisher, "_capture_training_boundary", read_boundary)
    request = SaliencyRenderRequest(4, identity, "Gradient")
    if target == "unselected":
        data = publisher.publish(request).data
        np.testing.assert_array_equal(data.saliency_by_class[0], original.gradient[0])
    else:
        with pytest.raises(PreconditionError) as stale:
            publisher.publish(request)
        assert stale.value.diagnostics["saliency_render_stale"]
    assert original.validation_calls == 1


@pytest.mark.parametrize("test_has_saliency", [True, False])
def test_cross_fold_uses_admitted_test_sidecar_instead_of_primary(
    monkeypatch, test_has_saliency
):
    holders = _fold_holders()
    identity = _only_saliency_choice(holders).identity
    run = holders[0]._run
    primary = deepcopy(run.record)
    primary.gradient[0] *= 99
    monkeypatch.setattr(run, "get_saliency_eval_record", lambda: primary)
    if not test_has_saliency:
        run.record.gradient.clear()
    ((_, summary),) = visualization_cross_fold_choices(holders)
    publisher = _publisher_for_holders(holders)
    request = SaliencyRenderRequest(4, identity, "Gradient")
    if test_has_saliency:
        assert summary is not None
        data = publisher.publish(request).data
        np.testing.assert_array_equal(data.saliency_by_class[0][:, 0, 0], [1, 3, 10])
    else:
        assert summary is None
        with pytest.raises(PreconditionError) as stale:
            publisher.publish(request)
        assert stale.value.diagnostics["saliency_render_stale"]


def test_cross_fold_render_keeps_immutable_shared_storage() -> None:
    holders = _fold_holders()
    choice = _only_saliency_choice(holders)
    publisher = _publisher_for_holders(holders)
    render = publisher.publish(
        SaliencyRenderRequest(
            publication_generation=4,
            run=choice.identity,
            method="Gradient",
        )
    )

    for key, values in render.data.saliency_by_class.items():
        second_read = render.data.saliency_by_class[key]
        assert np.shares_memory(values, second_read)
        with pytest.raises(ValueError):
            values.setflags(write=True)
        original_shape = values.shape
        values.shape = (values.size,)
        assert render.data.saliency_by_class[key].shape == original_shape


def test_cross_fold_request_identity_requires_canonical_distinct_folds() -> None:
    identity = SaliencyCrossFoldIdentity(
        members=(
            SaliencyRunIdentity(SaliencyPlanIdentity(0), 0),
            SaliencyRunIdentity(SaliencyPlanIdentity(1), 0),
        )
    )

    assert identity.run_index == 0
    assert identity.to_dict() == {
        "members": [
            {"plan_index": 0, "run_index": 0},
            {"plan_index": 1, "run_index": 0},
        ]
    }


def test_normalize_saliency_store_keeps_all_zero_values_finite() -> None:
    source: dict[object, np.ndarray] = {0: np.zeros((2, 3, 4), dtype=np.float32)}

    normalized = _normalize_saliency_store(source)

    assert normalized[0] is not source[0]
    assert np.isfinite(normalized[0]).all()
    np.testing.assert_array_equal(normalized[0], source[0])


def test_normalize_saliency_store_preserves_float32_storage() -> None:
    source: dict[object, np.ndarray] = {
        0: np.array([[[-2.0, 1.0]]], dtype=np.float32),
        1: np.array([[[4.0, -1.0]]], dtype=np.float32),
    }

    normalized = _normalize_saliency_store(source)

    assert {values.dtype for values in normalized.values()} == {np.dtype(np.float32)}
    np.testing.assert_allclose(normalized[0], [[[-0.5, 0.25]]])
    np.testing.assert_allclose(normalized[1], [[[1.0, -0.25]]])


def test_normalizing_strided_signed_integer_extrema_preserves_scale_and_immutable_bytes():
    source = np.array([[-32768, 7, 16384, 8]], dtype=np.int16)[:, ::2]
    values = _normalize_saliency_store({0: source})[0]
    np.testing.assert_array_equal(values, [[-1.0, 0.5]])
    assert isinstance(values.base, bytes)
    with pytest.raises(ValueError):
        values.setflags(write=True)


def test_normalized_render_publication_preserves_source_and_global_scale() -> None:
    request = SaliencyRenderRequest(
        publication_generation=4,
        run=SaliencyRunIdentity(SaliencyPlanIdentity(0), 0),
        method="Gradient",
    )
    source = SaliencyRenderPublication(
        request=request,
        generation=4,
        training_generation=9,
        data=SaliencyRenderData(
            method="Gradient",
            saliency_by_class={
                0: np.array([[[-2.0, 1.0]]], dtype=np.float32),
                1: np.array([[[4.0, -1.0]]], dtype=np.float32),
            },
            class_map=((769, "Left"), (770, "Right")),
            event_ids={"Left": 769, "Right": 770},
            channel_names=("C3",),
            channel_positions=((-0.04, 0.0, 0.08),),
            sfreq=128.0,
            tmin=-0.2,
            source_split="test",
            aggregation="per-epoch",
            fold_count=1,
        ),
    )

    normalized = normalized_saliency_render_publication(source)

    assert normalized.request == replace(request, normalize=True)
    assert normalized.generation == source.generation
    assert normalized.training_generation == source.training_generation
    assert normalized.data.normalized is True
    assert normalized.data.source_split == source.data.source_split
    assert normalized.data.aggregation == source.data.aggregation
    np.testing.assert_allclose(
        normalized.data.saliency_by_class[0],
        [[[-0.5, 0.25]]],
    )
    np.testing.assert_allclose(
        normalized.data.saliency_by_class[1],
        [[[1.0, -0.25]]],
    )
    np.testing.assert_array_equal(
        source.data.saliency_by_class[0],
        [[[-2.0, 1.0]]],
    )


class _SubjectEpochData(_EpochData):
    def __init__(self):
        super().__init__()
        self.label = np.array([0, 1, 1, 0, 0, 1, 1])
        self.subject = np.array([10, 20, 10, 20, 10, 20, 30])
        self.subject_map = {10: "Alice", 20: "Bob", 30: "Not evaluated"}

    def get_label_list(self):
        return self.label

    def get_subject_list(self):
        return self.subject

    def get_subject_map(self):
        return self.subject_map


def _subject_publisher(*, split="test"):
    epoch = _SubjectEpochData()
    record = _Record(
        (
            np.array([1.0, 30.0, 4.0])[:, None, None],
            np.array([2.0, 50.0])[:, None, None],
        ),
        split=split,
        labels=(0, 1, 0, 0, 1),
    )
    holder = _Holder(
        epoch,
        SimpleNamespace(is_cross_validation=False),
        _Run(record),
        plan_index=0,
        test_mask=(True, False, True, True, True, True, False),
    )
    if split == "validation":
        holder.dataset.val_mask = holder.dataset.test_mask.copy()
        holder.dataset.test_mask = np.zeros(7, dtype=bool)
    return _publisher_for_holders((holder,)), holder, record


def _subject_request(subject_id=None, **kwargs):
    return SaliencyRenderRequest(
        publication_generation=4,
        run=SaliencyRunIdentity(SaliencyPlanIdentity(0), 0),
        method="Gradient",
        subject_id=subject_id,
        **kwargs,
    )


@pytest.mark.parametrize("split", ["test", "validation"])
def test_subject_render_preserves_split_and_class_order_without_mutating_source(split):
    publisher, _holder, record = _subject_publisher(split=split)
    before = {key: value.copy() for key, value in record.gradient.items()}
    all_data = publisher.publish(_subject_request()).data
    subject = publisher.publish(_subject_request(10)).data
    assert subject.subject_choices == ((10, "Alice"), (20, "Bob"))
    assert all_data.subject_choices == subject.subject_choices
    assert subject.selected_subject_id == 10
    assert all_data.selected_subject_id is None
    assert subject.source_split == split
    np.testing.assert_array_equal(subject.saliency_by_class[0][:, 0, 0], [1.0, 4.0])
    np.testing.assert_array_equal(subject.saliency_by_class[1][:, 0, 0], [2.0])
    for key, values in before.items():
        np.testing.assert_array_equal(record.gradient[key], values)
        np.testing.assert_array_equal(all_data.saliency_by_class[key], values)
        assert not subject.saliency_by_class[key].flags.writeable
        assert not np.shares_memory(
            subject.saliency_by_class[key], record.gradient[key]
        )


def test_subject_normalization_uses_filtered_values_and_preserves_metadata():
    publisher, _holder, _record = _subject_publisher()
    raw = publisher.publish(_subject_request(10))
    derived = normalized_saliency_render_publication(raw)
    direct = publisher.publish(_subject_request(10, normalize=True))
    for result in (derived, direct):
        assert result.data.subject_choices == raw.data.subject_choices
        assert result.data.selected_subject_id == 10
        assert result.request.subject_id == 10
        np.testing.assert_array_equal(
            result.data.saliency_by_class[0][:, 0, 0], [0.25, 1.0]
        )
        np.testing.assert_array_equal(result.data.saliency_by_class[1][:, 0, 0], [0.5])


@pytest.mark.parametrize(
    "keys",
    [("0", "1"), ("769", "770"), (np.int64(769), np.int64(770)), ("Left", "Right")],
)
def test_subject_uses_saved_keys_in_model_order(keys):
    publisher, _, record = _subject_publisher()
    record.gradient = {keys[i]: record.gradient[i] for i in (1, 0)}
    data = publisher.publish(_subject_request(10)).data
    np.testing.assert_array_equal(data.saliency_by_class[keys[0]][:, 0, 0], [1.0, 4.0])
    np.testing.assert_array_equal(data.saliency_by_class[keys[1]][:, 0, 0], [2.0])


@pytest.mark.parametrize("subject_id", [30, 999])
def test_subject_outside_evaluated_split_is_rejected(subject_id):
    publisher, _holder, _record = _subject_publisher()
    with pytest.raises(PreconditionError, match=r"[Ss]ubject"):
        publisher.publish(_subject_request(subject_id))


@pytest.mark.parametrize(
    "corruption", ["labels", "length", "class_rows", "mask", "subject_map"]
)
@pytest.mark.parametrize("subject_id", [None, 10])
def test_subject_render_rejects_inconsistent_mapping(corruption, subject_id):
    publisher, holder, record = _subject_publisher()
    epoch = holder.dataset.epoch_data
    if corruption == "labels":
        epoch.label[[0, 2]] = epoch.label[[2, 0]]
    elif corruption == "length":
        epoch.subject = epoch.subject[:-1]
    elif corruption == "class_rows":
        record.gradient[0] = record.gradient[0][:-1]
    elif corruption == "mask":
        holder.dataset.test_mask = holder.dataset.test_mask.astype(int)
    else:
        del epoch.subject_map[20]
    with pytest.raises(PreconditionError, match=r"[Ss]ubject|[Mm]apping"):
        publisher.publish(_subject_request(subject_id))


def test_subject_cross_fold_pools_only_selected_trials_in_fold_order():
    holders = _fold_holders()
    epoch = holders[0].dataset.epoch_data
    epoch.get_subject_list = lambda: np.array([10, 20, 10, 10, 20])
    epoch.get_label_list = lambda: np.array([0, 0, 1, 0, 1])
    epoch.get_subject_map = lambda: {10: "Alice", 20: "Bob"}
    publisher = _publisher_for_holders(holders)
    choice = _only_saliency_choice(holders)
    request = replace(_subject_request(10), run=choice.identity)
    result = publisher.publish(request).data
    assert result.subject_choices == ((10, "Alice"), (20, "Bob"))
    assert result.selected_subject_id == 10
    assert result.fold_count == 2
    np.testing.assert_array_equal(result.saliency_by_class[0][:, 0, 0], [1.0, 10.0])
    np.testing.assert_array_equal(result.saliency_by_class[1][:, 0, 0], [4.0])
    normalized = publisher.publish(replace(request, normalize=True)).data
    np.testing.assert_array_equal(normalized.saliency_by_class[0][:, 0, 0], [0.1, 1.0])
    np.testing.assert_array_equal(normalized.saliency_by_class[1][:, 0, 0], [0.4])


def test_subject_missing_class_keeps_empty_array_and_all_class_identity():
    publisher, holder, _record = _subject_publisher()
    holder.dataset.epoch_data.subject[[2, 5]] = 20
    result = publisher.publish(_subject_request(10)).data
    assert tuple(result.saliency_by_class) == (0, 1)
    assert result.saliency_by_class[1].shape == (0, 1, 1)
    assert result.class_map == ((769, "Left"), (770, "Right"))


@pytest.mark.parametrize("subject_id", [True, -1, "10", 10.5])
def test_subject_request_rejects_invalid_identifier(subject_id):
    with pytest.raises((TypeError, ValueError), match="subject_id"):
        _subject_request(subject_id)


def test_subject_render_rejects_stale_publication_generation():
    publisher, _holder, _record = _subject_publisher()
    with pytest.raises(PreconditionError):
        publisher.publish(replace(_subject_request(10), publication_generation=3))


def test_subject_request_requires_subject_metadata_but_all_remains_available():
    publisher, identity = _manual_geometry_publisher(())
    assert (
        publisher.publish(
            replace(_subject_request(), run=identity)
        ).data.subject_choices
        == ()
    )
    with pytest.raises(PreconditionError, match="Subject mapping"):
        publisher.publish(replace(_subject_request(10), run=identity))


@pytest.mark.parametrize("split", ["test", "validation"])
def test_real_evaluator_saved_subject_trials_reload_in_exact_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    split: str,
):
    publisher, holder, _record = _subject_publisher(split=split)
    epoch = holder.dataset.epoch_data
    epoch.data = np.broadcast_to(
        np.arange(1.0, 8.0, dtype=np.float32)[:, None, None], (7, 2, 3)
    ).copy()
    epoch.sfreq = 128.0
    epoch.get_model_args = lambda: {
        "sfreq": 128.0,
        "samples": 3,
        "channels": 2,
        "n_classes": 2,
    }
    mask = getattr(holder.dataset, "test_mask" if split == "test" else "val_mask")
    loader = to_holder(epoch.data, epoch.label, np.flatnonzero(mask), "cpu", 2, seed=17)
    assert loader is not None

    class SquaredSignal(torch.nn.Module):
        def forward(self, values):
            score = values.square().sum(dim=(1, 2))
            return torch.stack((score, -score), dim=1)

    record = attribution.evaluate_with_saliency(
        SquaredSignal(),
        loader,
        {"methods": ["Gradient"]},
        evaluation_split=split,
    )
    identity = SaliencyProducerIdentity.from_components(
        dataset={"epoch_data_fingerprint": fingerprint_saliency_epoch_data(epoch)},
        split={
            "mask": fingerprint_saliency_split_mask(mask),
            "evaluation_split": split,
        },
        run={"repeat": 0},
        model={"name": "squared-signal"},
    )
    record.bind_saliency_context(epoch, producer_identity=identity)
    record.export(str(tmp_path))
    loaded = EvalRecord.load(str(tmp_path), expected_producer_identity=identity)
    assert loaded is not None
    holder._run.record = loaded
    holder.build_saliency_producer_identity = lambda *_args, **_kwargs: identity

    def forbid_compute(*_args, **_kwargs):
        raise AssertionError("Subject display must reuse saved saliency")

    monkeypatch.setattr(attribution, "evaluate_with_saliency", forbid_compute)
    alice = publisher.publish(_subject_request(10)).data
    bob = publisher.publish(_subject_request(20)).data
    all_data = publisher.publish(_subject_request()).data
    # Analytic gradients of +/- sum(x**2), independent of publisher mapping.
    np.testing.assert_array_equal(alice.saliency_by_class[0][:, 0, 0], [2.0, 10.0])
    np.testing.assert_array_equal(alice.saliency_by_class[1][:, 0, 0], [-6.0])
    np.testing.assert_array_equal(bob.saliency_by_class[0][:, 0, 0], [8.0])
    np.testing.assert_array_equal(bob.saliency_by_class[1][:, 0, 0], [-12.0])
    np.testing.assert_array_equal(
        all_data.saliency_by_class[0][:, 0, 0], [2.0, 8.0, 10.0]
    )
    np.testing.assert_array_equal(all_data.saliency_by_class[1][:, 0, 0], [-6.0, -12.0])
    assert alice.subject_choices == ((10, "Alice"), (20, "Bob"))
    assert alice.source_split == split


def test_subject_cross_fold_accepts_subject_missing_from_one_admitted_fold():
    holders = _fold_holders()
    epoch = holders[0].dataset.epoch_data
    epoch.get_subject_list = lambda: np.array([10, 10, 10, 20, 20])
    epoch.get_label_list = lambda: np.array([0, 0, 1, 0, 1])
    epoch.get_subject_map = lambda: {10: "Alice", 20: "Bob"}
    publisher = _publisher_for_holders(holders)
    choice = _only_saliency_choice(holders)
    result = publisher.publish(replace(_subject_request(10), run=choice.identity)).data
    assert result.subject_choices == ((10, "Alice"), (20, "Bob"))
    np.testing.assert_array_equal(result.saliency_by_class[0][:, 0, 0], [1.0, 3.0])
    np.testing.assert_array_equal(result.saliency_by_class[1][:, 0, 0], [4.0])
