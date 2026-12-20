from __future__ import annotations

from copy import copy, deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import torch

from tests.unit.backend.application.analysis_data import (
    saliency_publisher,
    saved_saliency_holder,
)
from tests.unit.backend.training.plan_fixtures import prediction_record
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
    def __init__(self, labels, channels, samples, positions=()):
        self.label_map = {769: "Left", 770: "Right"}
        self.event_id = {"Left": 769, "Right": 770}
        self.tmin = -0.2
        self.label = np.array(labels)
        self.channels = channels
        self.positions = positions
        self.data = np.broadcast_to(
            np.arange(1, len(labels) + 1, dtype=np.float32)[:, None, None],
            (len(labels), len(channels), samples),
        ).copy()

    def get_channel_names(self):
        return list(self.channels)

    def get_montage_position(self):
        return list(self.positions)

    def get_model_args(self):
        return {
            "sfreq": 128.0,
            "samples": self.data.shape[2],
            "channels": len(self.channels),
            "n_classes": 2,
        }

    def get_label_list(self):
        return self.label


class _FoldRecord(EvalRecord):
    validation_calls = 0

    def validate_sealed_saliency_render_snapshot(
        self, epoch_data, *, producer_identity
    ):
        self.validation_calls += 1
        return super().validate_sealed_saliency_render_snapshot(
            epoch_data, producer_identity=producer_identity
        )


class _Run:
    def __init__(self, record: EvalRecord, *, repeat: int = 0) -> None:
        self.record = record
        self.repeat = repeat
        self.eval_record = record
        self.evaluation_records = {record.evaluation_split: record}
        self.dataset: object | None = None

    def get_saliency_eval_record(self) -> EvalRecord:
        return self.record

    def get_evaluation_record_for_split(self, split: str) -> EvalRecord | None:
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
    ) -> None:
        self.dataset = SimpleNamespace(
            epoch_data=epoch_data,
            config=config,
            cross_validation_cohort_id="cohort-1",
            get_epoch_data=lambda: epoch_data,
            test_mask=np.asarray(test_mask),
        )
        self._run = run
        run.dataset = self.dataset
        self._plan_index = plan_index
        split = run.record.evaluation_split
        if split == "validation":
            self.dataset.val_mask = self.dataset.test_mask
            self.dataset.test_mask = np.zeros_like(self.dataset.val_mask)
        producer = self.build_saliency_producer_identity(
            run,
            evaluation_split=split,
            sealed_epoch_data_fingerprint=fingerprint_saliency_epoch_data(epoch_data),
        )
        run.record.bind_saliency_context(epoch_data, producer_identity=producer)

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
    ) -> SaliencyProducerIdentity:
        mask = (
            self.dataset.test_mask
            if evaluation_split == "test"
            else self.dataset.val_mask
        )
        return SaliencyProducerIdentity.from_components(
            dataset={"epoch_data_fingerprint": sealed_epoch_data_fingerprint},
            split={
                "mask": fingerprint_saliency_split_mask(mask),
                "evaluation_split": evaluation_split,
            },
            run={"repeat": run.repeat},
            model={"fold": self._plan_index},
        )


def _fold_holders(
    *,
    second_split: str = "test",
    second_repeat: int = 0,
    smoothgrad: bool = False,
    subjects: tuple[int, ...] | None = None,
) -> tuple[_Holder, _Holder]:
    epoch_data = _EpochData([0, 0, 1, 0, 1], ["C3"], 3, [(-0.04, 0.0, 0.08)])
    if subjects is not None:
        epoch_data.get_subject_list = lambda: np.array(subjects)
        epoch_data.get_subject_map = lambda: {10: "Alice", 20: "Bob"}
    config = SimpleNamespace(is_cross_validation=True)
    values = np.array([1.0, 3.0, 4.0, 10.0, 20.0])[:, None, None]
    gradients = np.repeat(values, 3, axis=2)

    def fold(index, split, repeat):
        mask = np.array([0, 0, 0, 1, 1]) == index
        labels = epoch_data.label[mask]
        maps = {i: gradients[mask][labels == i] for i in (0, 1)}
        parameters = {"Gradient": {}}
        if smoothgrad:
            parameters["SmoothGrad"] = {
                "nt_samples": 2 + index,
                "nt_samples_batch_size": None,
                "stdevs": 0.1,
            }
        record = _FoldRecord(
            label=labels,
            output=np.eye(2)[labels],
            gradient=maps,
            gradient_input={},
            smoothgrad=maps if smoothgrad else {},
            smoothgrad_sq={},
            vargrad={},
            evaluation_split=split,
            saliency_method_parameters=parameters,
            saliency_noise_seeds={"SmoothGrad": 0} if smoothgrad else {},
        )
        return _Holder(
            epoch_data,
            config,
            _Run(record, repeat=repeat),
            plan_index=index,
            test_mask=tuple(mask),
        )

    return fold(0, "test", 0), fold(1, second_split, second_repeat)


def _geometry_holder(
    epoch_data: _EpochData, values: tuple[np.ndarray, np.ndarray] | None = None
) -> _Holder:
    if values is None:
        values = (
            np.ones((1, 4, 4), dtype=np.float32),
            np.full((1, 4, 4), 2.0, dtype=np.float32),
        )
    record = prediction_record(epoch_data.label, np.eye(2), split="test")
    record.gradient = dict(enumerate(values))
    record.saliency_method_parameters = {"Gradient": {}}
    return _Holder(
        epoch_data,
        SimpleNamespace(is_cross_validation=False),
        _Run(record),
        plan_index=0,
        test_mask=(True, True),
    )


def _manual_geometry_publisher(
    positions: tuple[tuple[float, float, float], ...],
    *,
    values: tuple[np.ndarray, np.ndarray] | None = None,
) -> tuple[SaliencyRenderPublisher, SaliencyRunIdentity]:
    epoch_data = _EpochData([0, 1], ["C3", "C4", "Cz", "Pz"], 4, positions)
    holder = _geometry_holder(epoch_data, values)
    publisher = saliency_publisher((holder,))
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
    holders = _fold_holders(smoothgrad=True)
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
    holder = _geometry_holder(_EpochData([0, 1], ["C3", "C4", "Cz", "EOG"], 4))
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
    publisher = saliency_publisher((holder,), montage_provider=lambda: montage)
    identity = SaliencyRunIdentity(SaliencyPlanIdentity(0), 0)

    def render(view):
        return publisher.publish(
            SaliencyRenderRequest(
                publication_generation=4, run=identity, method="Gradient", view=view
            )
        )

    map_render = render("channel_time")
    assert map_render.data.channel_names == ("C3", "C4", "Cz", "EOG")
    assert map_render.data.channel_positions == ()
    assert map_render.data.saliency_by_class[0].shape == (1, 4, 4)
    with pytest.raises(PreconditionError, match="compatible electrode positions"):
        render("topographic_map")

    montage.channel_names += ("EOG",)
    montage.positions_m += ((0.0, -0.04, 0.1),)
    topographic_render = render("topographic_map")
    assert topographic_render.data.channel_names == ("C3", "C4", "Cz", "EOG")
    assert topographic_render.data.channel_positions == montage.positions_m
    assert topographic_render.data.saliency_by_class[0].shape == (1, 4, 4)


PLANAR = (
    (-0.04, -0.04, 0.0),
    (0.04, -0.04, 0.0),
    (-0.04, 0.04, 0.0),
    (0.04, 0.04, 0.0),
)
COLLINEAR = ((-0.04, 0.0, 0.0), (-0.01, 0.0, 0.0), (0.01, 0.0, 0.0), (0.04, 0.0, 0.0))
SPATIAL = ((0.0, 0.0, 0.0), (0.04, 0.0, 0.0), (0.0, 0.04, 0.0), (0.0, 0.0, 0.04))


@pytest.mark.parametrize("projected", [True, False])
def test_projected_bids_geometry_keeps_source_restrictions(projected):
    names = ("C3", "C4", "Cz", "Pz")
    epoch = _EpochData([0, 1], names, 4, SPATIAL if projected else ())
    montage = SimpleNamespace(
        source="bids",
        channel_names=names[::-1],
        positions_m=SPATIAL[::-1],
        supports_three_dimensional=False,
    )
    publisher = saliency_publisher(
        (_geometry_holder(epoch),), montage_provider=lambda: montage
    )
    request = SaliencyRenderRequest(
        publication_generation=4,
        run=SaliencyRunIdentity(SaliencyPlanIdentity(0), 0),
        method="Gradient",
        view="three_dimensional",
    )
    with pytest.raises(PreconditionError, match="compatible electrode positions"):
        publisher.publish(request)
    montage.supports_three_dimensional = True
    assert publisher.publish(request).data.channel_positions == SPATIAL

    # The active manual layout is valid before it has been copied to Epochs.
    # Distinct epoch coordinates also supersede a restricted BIDS layout.
    montage.supports_three_dimensional = False
    if projected:
        montage.positions_m = PLANAR[::-1]
    else:
        montage.source = "manual"
    assert publisher.publish(request).data.channel_positions == SPATIAL


@pytest.mark.parametrize(
    ("positions", "view", "accepted"),
    [
        (PLANAR, "topographic_map", True),
        (PLANAR, "three_dimensional", False),
        (COLLINEAR, "three_dimensional", False),
        (SPATIAL, "three_dimensional", True),
    ],
    ids=["planar-map", "planar-3d", "degenerate-3d", "spatial-3d"],
)
def test_manual_geometry_must_support_selected_view(positions, view, accepted):
    publisher, identity = _manual_geometry_publisher(positions)
    request = SaliencyRenderRequest(
        publication_generation=4, run=identity, method="Gradient", view=view
    )
    if accepted:
        assert publisher.publish(request).data.channel_positions == positions
        return
    with pytest.raises(PreconditionError) as exc_info:
        publisher.publish(request)
    assert (
        str(exc_info.value)
        == "The selected visualization requires compatible electrode positions."
    )
    assert exc_info.value.diagnostics == {
        "retryable": True,
        "view": "three_dimensional",
    }


def test_cross_fold_choices_reject_distinct_subject_cohorts() -> None:
    first, second = _fold_holders()
    first.dataset.cross_validation_cohort_id = "subject-1"
    second.dataset.cross_validation_cohort_id = "subject-2"

    assert list(visualization_cross_fold_choices((first, second))) == []


def test_cross_fold_render_pools_out_of_fold_epochs_and_normalizes_shared() -> None:
    holders = _fold_holders()
    choice = _only_saliency_choice(holders)
    publisher = saliency_publisher(holders)
    request = SaliencyRenderRequest(
        publication_generation=4,
        run=choice.identity,
        method="Gradient",
    )
    render = publisher.publish(request)

    left = render.data.saliency_by_class[0]
    assert render.data.channel_names == ("C3",)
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


def test_cross_fold_rejects_replaced_second_producer():
    holders = _fold_holders()
    choice = _only_saliency_choice(holders)
    holders[1]._plan_index = 0
    assert not any(choice for _, choice in visualization_cross_fold_choices(holders))
    with pytest.raises(PreconditionError) as stale:
        saliency_publisher(holders).publish(
            SaliencyRenderRequest(4, choice.identity, "Gradient")
        )
    assert stale.value.diagnostics["saliency_render_stale"]


def test_cross_fold_render_validates_each_selected_fold_once(monkeypatch) -> None:
    holders = _fold_holders()
    choice = _only_saliency_choice(holders)
    for holder in holders:
        holder._run.record.validation_calls = 0
        # Subject filtering must use the dataset whose axes were verified.
        datasets = iter((holder.dataset,))
        monkeypatch.setattr(holder, "get_dataset", datasets.__next__)
    publisher = saliency_publisher(holders)
    publisher.publish(
        SaliencyRenderRequest(
            publication_generation=4,
            run=choice.identity,
            method="Gradient",
        )
    )

    assert [holder._run.record.validation_calls for holder in holders] == [1, 1]


def _replacement_record(record):
    return EvalRecord(
        label=record.label,
        output=record.output,
        gradient={0: record.gradient[0] * 99, 1: record.gradient[1]},
        gradient_input={},
        smoothgrad={},
        smoothgrad_sq={},
        vargrad={},
        evaluation_split="test",
        saliency_context=record.saliency_context,
    )


@pytest.mark.parametrize(
    ("cross_fold", "target"),
    [(cross, part) for cross in (False, True) for part in ("holder", "run", "record")]
    + [(True, "test_split"), (False, "unselected")],
)
def test_render_checks_only_selected_targets_at_same_generation(
    monkeypatch, cross_fold, target
):
    holders = list(_fold_holders())
    publisher = saliency_publisher(holders)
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
                run.record = _replacement_record(original)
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
    primary = _replacement_record(run.record)
    monkeypatch.setattr(run, "get_saliency_eval_record", lambda: primary)
    if not test_has_saliency:
        run.record = prediction_record(
            run.record.label, run.record.output, split="test"
        )
    ((_, summary),) = visualization_cross_fold_choices(holders)
    publisher = saliency_publisher(holders)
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
    publisher = saliency_publisher(holders)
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
    def __init__(self, channels=("C3", "C4"), samples=3):
        super().__init__([0, 1, 1, 0, 0, 1, 1], channels, samples)
        self.subject = np.array([10, 20, 10, 20, 10, 20, 30])
        self.subject_map = {10: "Alice", 20: "Bob", 30: "Not evaluated"}

    def get_subject_list(self):
        return self.subject

    def get_subject_map(self):
        return self.subject_map


_SUBJECT_MASK = (True, False, True, True, True, True, False)


def _subject_publisher(*, split="test"):
    epoch = _SubjectEpochData(("C3",), 1)
    labels = epoch.label[np.array(_SUBJECT_MASK)]
    record = prediction_record(labels, np.eye(2)[labels], split=split)
    record.gradient = {
        0: np.array([1.0, 30.0, 4.0])[:, None, None],
        1: np.array([2.0, 50.0])[:, None, None],
    }
    record.saliency_method_parameters = {"Gradient": {}}
    holder = _Holder(
        epoch,
        SimpleNamespace(is_cross_validation=False),
        _Run(record),
        plan_index=0,
        test_mask=_SUBJECT_MASK,
    )
    # Keep the saved producer fixed to isolate subject mapping from live mask admission.
    saved = saved_saliency_holder(
        holder.dataset, record, record.saliency_context.producer_identity
    )
    return saliency_publisher((saved,)), holder, record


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
def test_subject_uses_saved_keys_in_model_order(keys, monkeypatch):
    publisher, _, record = _subject_publisher()
    legacy = {keys[i]: record.gradient[i] for i in (1, 0)}
    monkeypatch.setattr(EvalRecord, "gradient", property(lambda _: legacy))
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
def test_subject_render_rejects_inconsistent_mapping(
    corruption, subject_id, monkeypatch
):
    publisher, holder, record = _subject_publisher()
    epoch = holder.dataset.epoch_data
    if corruption == "labels":
        epoch.label[[0, 2]] = epoch.label[[2, 0]]
    elif corruption == "length":
        epoch.subject = epoch.subject[:-1]
    elif corruption == "class_rows":
        incomplete = {**record.gradient, 0: record.gradient[0][:-1]}
        monkeypatch.setattr(EvalRecord, "gradient", property(lambda _: incomplete))
    elif corruption == "mask":
        holder.dataset.test_mask = holder.dataset.test_mask.astype(int)
    else:
        del epoch.subject_map[20]
    with pytest.raises(PreconditionError, match=r"[Ss]ubject|[Mm]apping"):
        publisher.publish(_subject_request(subject_id))


def test_subject_cross_fold_pools_only_selected_trials_in_fold_order():
    holders = _fold_holders(subjects=(10, 20, 10, 10, 20))
    publisher = saliency_publisher(holders)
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
    epoch = _SubjectEpochData()
    mask = np.array(_SUBJECT_MASK)
    dataset = SimpleNamespace(
        get_epoch_data=lambda: epoch,
        test_mask=mask if split == "test" else np.zeros_like(mask),
        val_mask=mask if split == "validation" else np.zeros_like(mask),
    )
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
    holder = saved_saliency_holder(dataset, loaded, identity)
    publisher = saliency_publisher((holder,))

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
    holders = _fold_holders(subjects=(10, 10, 10, 20, 20))
    publisher = saliency_publisher(holders)
    choice = _only_saliency_choice(holders)
    result = publisher.publish(replace(_subject_request(10), run=choice.identity)).data
    assert result.subject_choices == ((10, "Alice"), (20, "Bob"))
    np.testing.assert_array_equal(result.saliency_by_class[0][:, 0, 0], [1.0, 3.0])
    np.testing.assert_array_equal(result.saliency_by_class[1][:, 0, 0], [4.0])
