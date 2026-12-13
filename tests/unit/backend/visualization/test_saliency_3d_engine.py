from __future__ import annotations

from collections import OrderedDict
from typing import ClassVar
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

import XBrainLab.backend.visualization.saliency_3d_engine as saliency_3d_module
from XBrainLab.backend.application.saliency_render import SaliencyRenderData
from XBrainLab.backend.visualization.saliency_3d_engine import Saliency3DEngine


class _EpochData:
    event_id: ClassVar[dict[str, int]] = {"left": 0, "right": 1}


class _OneBasedEpochData:
    event_id: ClassVar[dict[str, int]] = {"left": 1, "right": 2}


class _ChannelEpochData:
    event_id: ClassVar[dict[str, int]] = {"left": 0}

    def __init__(self, *, names_count: int, positions_count: int) -> None:
        self._names = [f"EEG{index}" for index in range(names_count)]
        self._positions = np.zeros((positions_count, 3), dtype=float)

    def get_channel_names(self) -> list[str]:
        return self._names

    def get_montage_position(self) -> np.ndarray:
        return self._positions


class _TimedEpochData(_ChannelEpochData):
    def __init__(
        self,
        *,
        sample_count: int,
        sfreq: float,
        tmin: float,
    ) -> None:
        super().__init__(names_count=1, positions_count=1)
        self._sample_count = sample_count
        self._sfreq = sfreq
        self.tmin = tmin

    def get_model_args(self) -> dict[str, float | int]:
        return {
            "n_classes": 1,
            "channels": 1,
            "samples": self._sample_count,
            "sfreq": self._sfreq,
        }


def _process_timed_saliency(
    monkeypatch: pytest.MonkeyPatch,
    *,
    values: np.ndarray,
    sfreq: float,
    tmin: float,
) -> Saliency3DEngine:
    monkeypatch.setattr(Saliency3DEngine, "_load_models", lambda _self: None)
    saliency_cap = MagicMock()
    saliency_cap.scale.return_value = saliency_cap
    saliency_cap.n_points = 1
    saliency_cap.points = np.array([[0.0, 0.0, 0.0]], dtype=float)
    monkeypatch.setattr(
        saliency_3d_module,
        "channel_convex_hull",
        lambda _positions: saliency_cap,
    )

    engine = Saliency3DEngine()
    engine.head_mesh = MagicMock()
    engine.head_mesh.bounds = (0.0, 1.0, 0.0, 1.0, 0.0, 1.0)
    engine.brain_mesh = MagicMock()
    epoch_data = _TimedEpochData(
        sample_count=values.shape[-1],
        sfreq=sfreq,
        tmin=tmin,
    )

    data = _render_data(epoch_data, values)
    engine.process_data(data, "left")
    return engine


def _render_data(epoch_data, values):
    return SaliencyRenderData(
        method="Gradient",
        saliency_by_class={0: values},
        class_map=((0, "left"),),
        event_ids=epoch_data.event_id,
        channel_names=tuple(epoch_data.get_channel_names()),
        channel_positions=tuple(map(tuple, epoch_data.get_montage_position())),
        sfreq=epoch_data.get_model_args()["sfreq"]
        if isinstance(epoch_data, _TimedEpochData)
        else 100.0,
        tmin=getattr(epoch_data, "tmin", 0.0),
    )


def test_3d_assets_share_exact_geometry_and_reload_when_files_change(
    monkeypatch, tmp_path
):
    pv = saliency_3d_module.pv
    monkeypatch.setattr(Saliency3DEngine, "_load_models", lambda _self: None)
    monkeypatch.setattr(Saliency3DEngine, "_mesh_cache", OrderedDict())
    head_path = tmp_path / "head.ply"
    head, brain = pv.Cube(), pv.Sphere()
    assert head is not None and brain is not None
    head.save(head_path)
    brain.save(tmp_path / "brain.ply")

    first = Saliency3DEngine(mesh_scale_scalar=0.8)
    first._init_meshes(str(tmp_path))
    second = Saliency3DEngine(mesh_scale_scalar=0.8)
    second._init_meshes(str(tmp_path))
    assert first.head_mesh is not None and first.brain_mesh is not None
    assert first.head_scaled is not None and first.brain_scaled is not None
    assert first.head_mesh is second.head_mesh
    assert first.head_scaled is second.head_scaled
    assert first.brain_scaled is second.brain_scaled
    loaded_head = pv.read(head_path)
    assert loaded_head is not None
    np.testing.assert_allclose(first.head_scaled.points, loaded_head.points * 0.8)
    np.testing.assert_allclose(
        first.brain_scaled.points, first.brain_mesh.points * 0.0008, atol=1e-9
    )

    replacement = pv.Sphere(theta_resolution=8)
    assert replacement is not None
    replacement.save(head_path)
    second._init_meshes(str(tmp_path))
    assert second.head_mesh is not None and first.head_mesh is not second.head_mesh
    assert first.head_mesh.n_points != second.head_mesh.n_points
    assert len(Saliency3DEngine._mesh_cache) == 1


def test_3d_saliency_key_resolution_does_not_confuse_one_based_event_codes_with_class_keys() -> (
    None
):
    saliency_store = {
        0: np.ones((2, 4, 32)),
        1: np.ones((2, 4, 32)) * 2,
    }

    left_key = Saliency3DEngine._resolve_saliency_label_key(
        saliency_store,
        _OneBasedEpochData(),
        "left",
    )
    right_key = Saliency3DEngine._resolve_saliency_label_key(
        saliency_store,
        _OneBasedEpochData(),
        "right",
    )

    assert left_key == 0
    assert right_key == 1


def test_3d_saliency_key_resolution_preserves_raw_event_code_keys() -> None:
    saliency_store = {
        1: np.ones((2, 4, 32)),
        2: np.ones((2, 4, 32)) * 2,
    }

    left_key = Saliency3DEngine._resolve_saliency_label_key(
        saliency_store,
        _OneBasedEpochData(),
        "left",
    )
    right_key = Saliency3DEngine._resolve_saliency_label_key(
        saliency_store,
        _OneBasedEpochData(),
        "right",
    )

    assert left_key == 1
    assert right_key == 2


def test_3d_saliency_key_resolution_does_not_substitute_another_class() -> None:
    saliency_store = {
        0: np.empty((0, 4, 32)),
        1: np.ones((2, 4, 32)),
    }

    with pytest.raises(KeyError, match="No saliency for selected class 'left'"):
        Saliency3DEngine._resolve_saliency_label_key(
            saliency_store,
            _EpochData(),
            "left",
        )


def test_3d_saliency_key_resolution_requires_nonempty_saliency_data() -> None:
    saliency_store = {0: np.empty((0, 4, 32))}

    with pytest.raises(KeyError, match="No saliency for selected class 'left'"):
        Saliency3DEngine._resolve_saliency_label_key(
            saliency_store,
            _EpochData(),
            "left",
        )


def test_3d_saliency_key_resolution_preserves_stringified_class_keys() -> None:
    saliency_store = {
        "0": np.ones((2, 4, 32)),
        "1": np.ones((2, 4, 32)) * 2,
    }

    key = Saliency3DEngine._resolve_saliency_label_key(
        saliency_store,
        _EpochData(),
        "right",
    )

    assert key == "1"


@pytest.mark.parametrize(
    ("names_count", "positions_count", "saliency_channels"),
    [
        (4, 3, 4),
        (3, 4, 4),
        (4, 4, 3),
    ],
)
def test_3d_process_data_rejects_channel_identity_count_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    names_count: int,
    positions_count: int,
    saliency_channels: int,
) -> None:
    monkeypatch.setattr(Saliency3DEngine, "_load_models", lambda _self: None)
    engine = Saliency3DEngine()
    epoch_data = _ChannelEpochData(
        names_count=names_count,
        positions_count=positions_count,
    )

    data = _render_data(epoch_data, np.ones((2, saliency_channels, 32)))
    with pytest.raises(ValueError, match="3D channel identity mismatch"):
        engine.process_data(data, "left")

    assert engine.saliency is None


def test_3d_time_axis_uses_epoch_tmin_and_sampling_frequency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _process_timed_saliency(
        monkeypatch,
        values=np.ones((2, 1, 4)),
        sfreq=8.0,
        tmin=-0.25,
    )

    np.testing.assert_allclose(
        engine.time_axis_seconds,
        np.array([-0.25, -0.125, 0.0, 0.125]),
    )
    assert engine.time_range_seconds == pytest.approx((-0.25, 0.125))
    assert engine.sample_index_for_time(-10.0) == 0
    assert engine.sample_index_for_time(-0.13) == 1
    assert engine.sample_index_for_time(-0.06) == 2
    assert engine.sample_index_for_time(10.0) == 3


def test_3d_process_data_prepares_default_interpolation_before_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _process_timed_saliency(
        monkeypatch,
        values=np.ones((2, 1, 4)),
        sfreq=8.0,
        tmin=-0.25,
    )

    assert engine._prepared_interpolation is not None
    assert engine._prepared_interpolation.nearest_indices.shape == (1, 1)


def test_failed_geometry_update_keeps_the_previous_scalars_and_time_axis(monkeypatch):
    engine = _process_timed_saliency(
        monkeypatch, values=np.ones((2, 1, 4)), sfreq=8.0, tmin=-0.25
    )
    previous = engine.update_scalars(0)
    cap, channels = engine.saliency_cap, engine.pos_on_3d
    times = engine.time_axis_seconds.copy()
    data = _TimedEpochData(sample_count=3, sfreq=10.0, tmin=0.0)
    invalid_cap = MagicMock(points=np.zeros((1, 2)))
    invalid_cap.scale.return_value = invalid_cap
    monkeypatch.setattr(
        saliency_3d_module, "channel_convex_hull", lambda _: invalid_cap
    )
    with pytest.raises(ValueError, match="cap points"):
        engine.process_data(_render_data(data, np.zeros((2, 1, 3))), "left")
    assert engine.saliency_cap is cap and engine.pos_on_3d is channels
    np.testing.assert_array_equal(engine.update_scalars(0), previous)
    np.testing.assert_array_equal(engine.time_axis_seconds, times)


def test_3d_time_axis_supports_single_sample_negative_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _process_timed_saliency(
        monkeypatch,
        values=np.ones((2, 1, 1)),
        sfreq=256.0,
        tmin=-0.75,
    )

    np.testing.assert_allclose(engine.time_axis_seconds, np.array([-0.75]))
    assert engine.time_range_seconds == pytest.approx((-0.75, -0.75))
    assert engine.sample_index_for_time(-100.0) == 0
    assert engine.sample_index_for_time(100.0) == 0


def test_3d_trial_aggregation_uses_float64_accumulator_without_input_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _process_timed_saliency(
        monkeypatch,
        values=np.ones((2, 1, 8), dtype=np.float32),
        sfreq=128.0,
        tmin=-0.2,
    )

    assert engine.saliency is not None
    assert engine.saliency.dtype == np.float64


def test_3d_trial_aggregation_preserves_cancellation_sensitive_mean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = np.array([1e8, 1.0, -1e8], dtype=np.float32).reshape(3, 1, 1)
    engine = _process_timed_saliency(monkeypatch, values=values, sfreq=128.0, tmin=0.0)

    assert engine.saliency is not None
    assert engine.saliency[0, 0] == pytest.approx(1.0 / 3.0)


def _engine_with_interpolation_geometry(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cap_points: np.ndarray,
    channel_positions: np.ndarray,
    saliency: np.ndarray,
) -> Saliency3DEngine:
    monkeypatch.setattr(Saliency3DEngine, "_load_models", lambda _self: None)
    engine = Saliency3DEngine(mesh_scale_scalar=0.8)
    engine._prepared_interpolation = engine._prepare_interpolation_weights(
        cap_points, channel_positions
    )
    engine.saliency = np.asarray(saliency, dtype=float)
    return engine


def test_3d_interpolation_weights_are_reused_for_exact_geometry_and_stay_correct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap_points = np.array(
        [
            [0.00, 0.00, 0.00],
            [0.20, 0.10, 0.00],
            [0.30, 0.30, 0.10],
        ],
        dtype=float,
    )
    channel_positions = np.array(
        [
            [0.00, 0.00, 0.00],
            [0.25, 0.00, 0.00],
            [0.00, 0.25, 0.00],
            [0.25, 0.25, 0.10],
        ],
        dtype=float,
    )
    first_saliency = np.array(
        [
            [1.0, -1.0],
            [2.0, -2.0],
            [4.0, -4.0],
            [8.0, -8.0],
        ],
        dtype=float,
    )
    second_saliency = first_saliency * 0.25

    monkeypatch.setattr(Saliency3DEngine, "_interpolation_cache", OrderedDict())
    original_norm = np.linalg.norm
    norm_calls = 0

    def tracked_norm(*args, **kwargs):
        nonlocal norm_calls
        norm_calls += 1
        return original_norm(*args, **kwargs)

    monkeypatch.setattr(saliency_3d_module.np.linalg, "norm", tracked_norm)

    first = _engine_with_interpolation_geometry(
        monkeypatch,
        cap_points=cap_points,
        channel_positions=channel_positions,
        saliency=first_saliency,
    )
    second = _engine_with_interpolation_geometry(
        monkeypatch,
        cap_points=cap_points.copy(),
        channel_positions=channel_positions.copy(),
        saliency=second_saliency,
    )
    first_output = first.update_scalars(0)
    second_output = second.update_scalars(1)

    scaled_channels = channel_positions * first.mesh_scale_scalar
    distances = original_norm(
        cap_points[:, None, :] - scaled_channels[None, :, :],
        axis=2,
    )
    nearest = np.argpartition(distances, 2, axis=1)[:, :3]
    nearest_distances = np.take_along_axis(distances, nearest, axis=1)
    expected_weights = 1 / (nearest_distances + 1e-8)
    expected_weights /= expected_weights.sum(axis=1, keepdims=True)
    expected_first = (expected_weights * first_saliency[:, 0][nearest]).sum(axis=1)
    expected_second = (expected_weights * second_saliency[:, 1][nearest]).sum(axis=1)

    assert norm_calls == 1
    assert first_output is not None and second_output is not None
    np.testing.assert_allclose(first_output, expected_first)
    np.testing.assert_allclose(second_output, expected_second)


def test_3d_interpolation_cache_distinguishes_geometry_and_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Saliency3DEngine, "_interpolation_cache", OrderedDict())
    monkeypatch.setattr(Saliency3DEngine, "_load_models", lambda _self: None)
    engine = Saliency3DEngine()
    channels = np.eye(3)
    for offset in range(Saliency3DEngine._MAX_INTERPOLATION_CACHE_ENTRIES + 2):
        engine._prepare_interpolation_weights(np.array([[offset, 0, 0]]), channels)

    assert len(Saliency3DEngine._interpolation_cache) == (
        Saliency3DEngine._MAX_INTERPOLATION_CACHE_ENTRIES
    )

    with patch.object(
        saliency_3d_module.np.linalg,
        "norm",
        wraps=np.linalg.norm,
    ) as norm:
        engine._prepare_interpolation_weights(np.array([[999, 0, 0]]), channels)

    norm.assert_called_once()
