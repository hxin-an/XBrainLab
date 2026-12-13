"""Preprocessor for segmenting continuous EEG using a sliding window."""

from contextlib import suppress

import mne

from XBrainLab.backend.dataset.recording import Raw

from ..dataset.epochs import mark_xbrainlab_raw_event_source_epochs
from .base import PreprocessBase
from .epoch_validation import validate_epoch_events
from .normalize import Normalize


class WindowEpoch(PreprocessBase):
    """Segments continuous (raw) EEG data into fixed-length sliding-window epochs.

    Creates epochs of a given duration with optional overlap. The data must
    be raw (not already epoched) and must contain exactly one event label.
    """

    def __init__(
        self, preprocessed_data_list: list[Raw], *, _reuse_detached: bool = False
    ):
        super().__init__(preprocessed_data_list, _reuse_detached=_reuse_detached)
        validate_epoch_events(self.preprocessed_data_list, windowed=True)

    def get_preprocess_desc(self, duration: float, overlap: float):
        """Returns a description of the window-epoch step.

        Args:
            duration: Window duration in seconds.
            overlap: Overlap between consecutive windows in seconds.

        Returns:
            A string describing the sliding-window epoching parameters.

        """
        return f"Epoching {duration}s ({overlap}s overlap) by sliding window"

    def data_preprocess(
        self,
        duration: float,
        overlap: float | str,
    ) -> list[Raw]:
        """Create windows, then apply any leakage-safe normalization request."""
        return Normalize.apply_pending_to_epochs(
            super().data_preprocess(duration, overlap)
        )

    def _data_preprocess(
        self,
        preprocessed_data: Raw,
        duration: float,
        overlap: float | str,
    ):
        """Segments a single raw data instance into sliding-window epochs.

        Args:
            preprocessed_data: The raw data instance to epoch.
            duration: Window duration in seconds.
            overlap: Overlap between consecutive windows in seconds.
                An empty string is treated as ``0.0``.

        """
        mne_data = preprocessed_data.get_mne()
        duration = float(duration)
        overlap = 0.0 if overlap == "" else float(overlap)
        fixed_id = 0
        epoch = mne.make_fixed_length_epochs(
            mne_data,
            duration=duration,
            overlap=overlap,
            preload=True,
            id=fixed_id,
        )
        if len(epoch) == 0:
            raise ValueError(
                "No usable epochs remain after MNE rejected the sliding windows. "
                "Review bad annotations before creating epochs."
            )
        _, event_id = preprocessed_data.get_event_list()
        epoch.event_id = {next(iter(event_id.keys())): fixed_id}
        preprocessed_data.set_mne_and_wipe_events(epoch)
        # Missing or malformed source identity remains unverified for split audit.
        with suppress(TypeError, ValueError):
            mark_xbrainlab_raw_event_source_epochs(preprocessed_data)
