"""Shared geometry projection and render capability policy."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from XBrainLab.backend.utils.logger import logger

MontageCoordinateDimension = Literal[2, 3]
MontagePosition = tuple[float, float, float]
_Issues = tuple[tuple[str | None, str], ...]


def montage_position(row: Any) -> MontagePosition | None:
    """Parse a single finite XYZ row for review, publication or rendering."""
    if isinstance(row, (str, bytes)) or not isinstance(row, Iterable):
        return None
    try:
        coordinates = tuple(float(value) for value in row)
    except (TypeError, ValueError, OverflowError):
        return None
    if len(coordinates) != 3 or not all(map(math.isfinite, coordinates)):
        return None
    return coordinates


def review_montage_layout(
    selected_channels: Iterable[str],
    mapped_channels: Iterable[str],
    electrode_names: Iterable[str],
    positions: Iterable[Any],
    *,
    valid_electrodes: Iterable[str] | None = None,
) -> tuple[tuple[MontagePosition, ...], _Issues]:
    """Return the exact rows used for rank validation or the problems to correct."""
    selected = tuple(str(channel) for channel in selected_channels)
    mapped = tuple(str(channel) for channel in mapped_channels)
    electrodes = tuple(str(electrode) for electrode in electrode_names)
    coordinate_rows = tuple(positions)
    if (
        not selected
        or len(set(selected)) != len(selected)
        or any(not channel for channel in selected)
    ):
        return (), ((None, "Selected channels must be non-empty and unique."),)
    if len(mapped) != len(electrodes) or len(mapped) != len(coordinate_rows):
        return (), ((None, "Each selected channel needs one electrode position."),)

    issues = _mapping_issues(selected, mapped, electrodes, valid_electrodes)
    if issues:
        return (), issues
    rows = []
    invalid = []
    for channel, row in zip(mapped, coordinate_rows, strict=True):
        position = montage_position(row)
        if position is None:
            invalid.append((channel, "This electrode position is not usable."))
        else:
            rows.append(position)
    if invalid:
        return (), tuple(invalid)
    validated = tuple(rows)
    topographic, _ = montage_geometry_capabilities(validated, coordinate_dimension=2)
    if not topographic:
        return (), ((None, "Mapped positions do not support a topographic map."),)
    return validated, ()


def _mapping_issues(
    selected: tuple[str, ...],
    mapped: tuple[str, ...],
    electrodes: tuple[str, ...],
    valid_electrodes: Iterable[str] | None,
) -> _Issues:
    """Keep the first mapping per channel and preserve the feedback order."""
    issues: dict[str | None, str] = {}
    selected_set = set(selected)
    mapping = {}
    for channel, electrode in zip(mapped, electrodes, strict=True):
        if channel not in selected_set:
            issues[None] = "Mapped channels must match the selected channels."
        elif channel in mapping:
            issues[channel] = "Each selected channel can be mapped once."
        else:
            mapping[channel] = electrode
    for channel in selected:
        if channel not in mapping:
            issues[channel] = "Choose an electrode."

    allowed = None if valid_electrodes is None else set(valid_electrodes)
    electrode_rows: dict[str, list[str]] = {}
    for channel, electrode in mapping.items():
        if not electrode:
            issues[channel] = "Choose an electrode."
        elif allowed is not None and electrode not in allowed:
            issues[channel] = "Choose an electrode from this layout."
        else:
            electrode_rows.setdefault(electrode, []).append(channel)
    for channels in electrode_rows.values():
        if len(channels) > 1:
            for channel in channels:
                issues[channel] = "Each electrode can be used once."
    return tuple(issues.items())


def montage_geometry_capabilities(
    positions: tuple[MontagePosition, ...],
    *,
    coordinate_dimension: MontageCoordinateDimension | None,
) -> tuple[bool, bool]:
    """Return view support without treating sparse or 2-D geometry as 3-D."""
    if coordinate_dimension not in {2, 3} or not positions:
        return False, False
    values = np.asarray(positions, dtype=float)
    centered_xy = values[:, :2] - values[:, :2].mean(axis=0, keepdims=True)
    topographic = len(values) >= 3 and np.linalg.matrix_rank(centered_xy) >= 2
    three_dimensional = (
        coordinate_dimension == 3
        and len(values) >= 4
        and np.linalg.matrix_rank(values - values.mean(axis=0)) >= 3
    )
    return bool(topographic), bool(three_dimensional)


@dataclass(frozen=True, slots=True)
class MontageGeometryProjection:
    """Normalized finite geometry and the views admitted by its spatial rank."""

    positions: tuple[MontagePosition, ...]
    channels: tuple[str, ...]
    source: str | None
    positioned_count: int
    supports_topographic: bool
    supports_three_dimensional: bool

    def supports_view(self, view: str) -> bool:
        """Return whether this geometry supports a position-dependent view."""
        if view == "topographic_map":
            return self.supports_topographic
        if view == "three_dimensional":
            return self.supports_three_dimensional
        return False


def read_effective_montage(provider: Callable[[], Any] | None) -> Any | None:
    """Read the active study layout once, independently of epoch projection."""
    if provider is None:
        return None
    try:
        return provider()
    except Exception:
        logger.debug("Effective montage lookup failed", exc_info=True)
        return None


def _aligned_positions(
    montage: Any, channels: tuple[str, ...]
) -> dict[str, MontagePosition]:
    """Keep partial named layouts, but never guess ambiguous source rows."""
    names = tuple(str(name) for name in getattr(montage, "channel_names", ()))
    rows = tuple(getattr(montage, "positions_m", ()))
    if len(names) != len(rows) or len(set(names)) != len(names):
        return {}
    by_name = dict(zip(names, rows, strict=True))
    return {
        name: position
        for name in channels
        if (position := montage_position(by_name.get(name))) is not None
    }


def epoch_montage_rows(
    positions: Any, names: tuple[str, ...]
) -> tuple[MontagePosition, ...]:
    """An ordered layout must cover the entire axis without shifting any rows."""
    if isinstance(positions, dict):
        positions = [positions.get(name) for name in names]
    if not isinstance(positions, (list, tuple)) or len(positions) != len(names):
        return ()
    rows = []
    for position in positions:
        row = montage_position(position)
        if row is None:
            return ()
        rows.append(row)
    return tuple(rows)


def project_montage_geometry(
    channels: Iterable[str], epoch_positions: Any, effective: Any
) -> MontageGeometryProjection:
    """Select the same EEG axis and usable views for both state and rendering."""
    names = tuple(str(name) for name in channels)
    aligned = _aligned_positions(effective, names)
    rows = tuple(aligned.values())
    source = str(getattr(effective, "source", "bids")) if rows else None
    dimension = getattr(effective, "coordinate_dimension", 3)

    # Epochs may carry an exact copy of the active BIDS layout. Only distinct
    # complete coordinates can override the source's restrictions.
    manual = epoch_montage_rows(epoch_positions, names)
    if manual and manual != rows:
        rows = manual
        source, dimension = "manual", 3

    topo, spatial = False, False
    complete = len(rows) == len(names) and len(set(names)) == len(names)
    if complete and dimension in (2, 3):
        topo, spatial = montage_geometry_capabilities(
            rows, coordinate_dimension=dimension
        )
        if source == "bids":
            topo = topo and bool(getattr(effective, "supports_topographic", True))
            spatial = spatial and bool(
                getattr(effective, "supports_three_dimensional", True)
            )
    return MontageGeometryProjection(
        positions=rows,
        channels=names if complete else tuple(aligned),
        source=source,
        positioned_count=len(aligned),
        supports_topographic=topo,
        supports_three_dimensional=spatial,
    )


__all__ = [
    "MontageCoordinateDimension",
    "MontageGeometryProjection",
    "epoch_montage_rows",
    "montage_geometry_capabilities",
    "project_montage_geometry",
    "read_effective_montage",
    "review_montage_layout",
]
