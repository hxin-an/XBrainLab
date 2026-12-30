"""Event requirements shared by the two EEG epoching operations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from ..dataset.recording import Raw


def epoch_sample_offsets(tmin: float, tmax: float, sfreq: float) -> tuple[int, int]:
    """MNE rounds both inclusive endpoints independently on the recording grid."""
    return round(float(tmin) * sfreq), round(float(tmax) * sfreq)


def reviewed_event_targets(
    defaults: Sequence[str], aliases: Mapping[str, str]
) -> dict[str, list[str]]:
    """Exact codes take priority. Other display names can select several codes."""
    # Keep exact names separate from added aliases so multiple codes may
    # share a display label without repeatedly scanning the reviewed list.
    exact = dict.fromkeys(defaults)
    targets = {name: [name] for name in exact}
    for code in exact:
        label = aliases.get(code)
        if label and label not in exact:
            targets.setdefault(label, []).append(code)
    return targets


def epoch_event_selection(
    events: np.ndarray,
    event_id: dict[str, int],
    names: Mapping[str, int] | Sequence[str] | None,
) -> tuple[np.ndarray, dict[str, int]]:
    """Keep source event codes in requested name order, without copying events."""
    selected = (
        event_id.copy()
        if names is None
        else {name: event_id[name] for name in names if name in event_id}
    )
    if not len(events):
        return np.zeros(0, dtype=bool), selected
    return np.isin(events[:, -1], list(selected.values())), selected


def validate_epoch_events(recordings: list[Raw], *, windowed: bool) -> None:
    """Inspect detached recordings because event detection can populate their cache."""
    # The resource estimator imports selection helpers without loading MNE.
    from .base import checked_recordings  # noqa: PLC0415

    message = (
        "Validating sliding-window EEG recordings"
        if windowed
        else "Validating EEG epoch recordings"
    )
    for recording in checked_recordings(recordings, message):
        if not recording.is_raw():
            raise ValueError("Only raw data can be epoched, got epochs")
        events, event_ids = recording.get_event_list()
        if not event_ids:
            raise ValueError(f"No event markers found for {recording.get_filename()}")
        if windowed and (len(events) != 1 or len(event_ids) != 1):
            raise ValueError(
                "Should only contain single event label, "
                f"found events={len(events)}, event_id={len(event_ids)}"
            )
