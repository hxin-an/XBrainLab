"""Raw data loader implementations for various EEG file formats.

Selects an MNE reader by file suffix for supported
formats including EEGLAB (.set), BIOSIG (.gdf), MNE (.fif), EDF (.edf),
BioSemi (.bdf), Neuroscan (.cnt), and BrainVision (.vhdr).
"""

import os
import re
import warnings

import mne

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.exceptions import FileCorruptedError, UnsupportedFormatError
from XBrainLab.backend.utils.logger import logger

_DUPLICATE_GDF_CHANNEL_WARNING = "Channel names are not unique"
_RUNNING_NUMBER_SUFFIX = re.compile(r"^(?P<base>.+)-(?P<index>\d+)$")
_GRAZ_2A_AUTO_RENAMED_CHANNELS = [
    "EEG-Fz",
    "EEG-0",
    "EEG-1",
    "EEG-2",
    "EEG-3",
    "EEG-4",
    "EEG-5",
    "EEG-C3",
    "EEG-6",
    "EEG-Cz",
    "EEG-7",
    "EEG-C4",
    "EEG-8",
    "EEG-9",
    "EEG-10",
    "EEG-11",
    "EEG-12",
    "EEG-13",
    "EEG-14",
    "EEG-Pz",
    "EEG-15",
    "EEG-16",
    "EOG-left",
    "EOG-central",
    "EOG-right",
]
_GRAZ_2A_CANONICAL_CHANNELS = [
    "EEG-Fz",
    "EEG-FC3",
    "EEG-FC1",
    "EEG-FCz",
    "EEG-FC2",
    "EEG-FC4",
    "EEG-C5",
    "EEG-C3",
    "EEG-C1",
    "EEG-Cz",
    "EEG-C2",
    "EEG-C4",
    "EEG-C6",
    "EEG-CP3",
    "EEG-CP1",
    "EEG-CPz",
    "EEG-CP2",
    "EEG-CP4",
    "EEG-P1",
    "EEG-Pz",
    "EEG-P2",
    "EEG-POz",
    "EOG-left",
    "EOG-central",
    "EOG-right",
]


def _reemit_captured_warnings(
    caught_warnings,
    *,
    suppress_duplicate_channel_warning: bool = False,
):
    """Re-emit warnings captured around a loader call.

    This lets the loader inspect runtime warnings for richer repo-specific
    diagnostics without suppressing the original MNE warning surface.
    """

    for caught_warning in caught_warnings:
        if suppress_duplicate_channel_warning and _DUPLICATE_GDF_CHANNEL_WARNING in str(
            caught_warning.message
        ):
            continue
        warnings.warn_explicit(
            message=caught_warning.message,
            category=caught_warning.category,
            filename=caught_warning.filename,
            lineno=caught_warning.lineno,
        )


def _normalize_known_graz_2a_channel_names(selected_data):
    """Normalize the known BCI Competition IV 2a auto-renamed GDF pattern.

    The official Graz 2a description documents a fixed 22-channel montage.
    In these fixtures MNE receives many generic ``EEG`` labels and auto-renames
    them to ``EEG-0``, ``EEG-1``, ... . When the resulting full 25-channel
    pattern matches the published montage order exactly, we can deterministically
    restore the canonical labels instead of leaving downstream code to reason
    about generated placeholder names.
    """

    channel_names = list(selected_data.info.get("ch_names", []))
    if channel_names != _GRAZ_2A_AUTO_RENAMED_CHANNELS:
        return None

    rename_map = {
        original: normalized
        for original, normalized in zip(
            _GRAZ_2A_AUTO_RENAMED_CHANNELS,
            _GRAZ_2A_CANONICAL_CHANNELS,
            strict=True,
        )
        if original != normalized
    }
    if not rename_map:
        return None

    selected_data.rename_channels(rename_map)
    return {
        "resolved": True,
        "normalization_name": "graz_2a_canonical_22",
        "normalized_channels": [
            rename_map[original]
            for original in _GRAZ_2A_AUTO_RENAMED_CHANNELS
            if original in rename_map
        ],
    }


def _get_running_number_bases(channel_names: list[str]) -> list[str]:
    """Return bases that look auto-renamed via ``name-0``, ``name-1`` patterns."""

    suffixes_by_base: dict[str, set[int]] = {}
    for channel_name in channel_names:
        match = _RUNNING_NUMBER_SUFFIX.match(channel_name)
        if not match:
            continue
        suffixes_by_base.setdefault(match.group("base"), set()).add(
            int(match.group("index")),
        )

    return sorted(
        base
        for base, suffixes in suffixes_by_base.items()
        if len(suffixes) >= 2 and min(suffixes) == 0
    )


def _get_generated_channel_names(
    channel_names: list[str],
    generated_bases: list[str],
) -> list[str]:
    """Return generated channel names derived from auto-renamed duplicate bases."""

    if not generated_bases:
        return []

    generated_base_set = set(generated_bases)
    generated_names = []
    for channel_name in channel_names:
        match = _RUNNING_NUMBER_SUFFIX.match(channel_name)
        if match and match.group("base") in generated_base_set:
            generated_names.append(channel_name)
    return generated_names


def _build_gdf_channel_name_detail(filepath, selected_data, caught_warnings):
    """Return repo-specific context when MNE auto-renames duplicate GDF channels."""

    if not any(
        _DUPLICATE_GDF_CHANNEL_WARNING in str(caught_warning.message)
        for caught_warning in caught_warnings
    ):
        return None

    channel_names = selected_data.info.get("ch_names", [])
    generated_bases = _get_running_number_bases(channel_names)
    generated_channels = _get_generated_channel_names(channel_names, generated_bases)
    if generated_bases:
        message = (
            f"GDF import for {filepath} relied on MNE auto-renaming duplicate "
            f"channel names for base names {generated_bases}; channel-sensitive "
            "workflows may be unreliable until names are normalized or handled "
            "explicitly."
        )
    else:
        message = (
            f"GDF import for {filepath} relied on MNE auto-renaming duplicate "
            "channel names; channel-sensitive workflows may be unreliable until "
            "names are normalized or handled explicitly."
        )

    return {
        "kind": "gdf_duplicate_channel_names",
        "filepath": filepath,
        "generated_bases": generated_bases,
        "generated_channels": generated_channels,
        "message": message,
    }


def load_set_file(filepath):
    """Load an EEGLAB ``.set`` file and return a Raw wrapper.

    Attempts to load as continuous raw data first, falling back to epochs
    if the raw loader fails.

    Args:
        filepath: Path to the ``.set`` file.

    Returns:
        Raw object wrapping the loaded data, or None on failure.

    Raises:
        FileCorruptedError: If the file cannot be loaded as raw or epochs.

    """
    selected_data = None

    # Try loading as Raw first (default assumption for now)
    try:
        selected_data = mne.io.read_raw_eeglab(
            filepath,
            uint16_codec="latin1",
            preload=False,
        )
    except TypeError:
        # Fallback to Epochs
        try:
            selected_data = mne.io.read_epochs_eeglab(filepath, uint16_codec="latin1")
        except Exception as e:
            logger.warning("Failed to load as Epochs: %s", e)
            raise FileCorruptedError(filepath, f"Failed to load as Epochs: {e}") from e
    except Exception as e:
        logger.debug("Failed to load as Raw; trying epochs: %s", e)
        # Try Epochs if Raw failed due to other reasons (e.g. ValueError)
        try:
            selected_data = mne.io.read_epochs_eeglab(filepath, uint16_codec="latin1")
        except Exception:
            raise FileCorruptedError(
                filepath,
                f"Failed to load as Raw or Epochs: {e}",
            ) from e

    if selected_data:
        # Wrap in XBrainLab Raw object
        raw_wrapper = Raw(filepath, selected_data)
        return raw_wrapper

    return None


def load_gdf_file(filepath):
    """Load a BIOSIG ``.gdf`` file and return a Raw wrapper.

    Args:
        filepath: Path to the ``.gdf`` file.

    Returns:
        Raw object wrapping the loaded data, or None on failure.

    Raises:
        FileCorruptedError: If loading fails.

    """
    try:
        # GDF is typically loaded as Raw
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            selected_data = mne.io.read_raw_gdf(filepath, preload=False)

        channel_name_detail = _build_gdf_channel_name_detail(
            filepath,
            selected_data,
            caught_warnings,
        )
        normalized_channel_names = False
        if channel_name_detail:
            normalization_detail = _normalize_known_graz_2a_channel_names(selected_data)
            if normalization_detail:
                channel_name_detail.update(normalization_detail)
                channel_name_detail["message"] = (
                    f"GDF import for {filepath} matched the known Graz 2a "
                    "duplicate-name pattern; XBrainLab restored canonical EEG "
                    "channel labels after MNE auto-rename."
                )
                normalized_channel_names = True

        _reemit_captured_warnings(
            caught_warnings,
            suppress_duplicate_channel_warning=normalized_channel_names,
        )
        if channel_name_detail:
            if normalized_channel_names:
                logger.info("%s", channel_name_detail["message"])
            else:
                logger.warning("%s", channel_name_detail["message"])

        if selected_data:
            # Wrap in XBrainLab Raw object
            raw_wrapper = Raw(filepath, selected_data)
            if channel_name_detail:
                raw_wrapper.set_runtime_detail(
                    "gdf_duplicate_channel_names",
                    channel_name_detail,
                )
                if not normalized_channel_names:
                    raw_wrapper.add_runtime_signal(channel_name_detail["message"])
            return raw_wrapper

    except Exception as e:
        logger.error("Failed to load GDF file %s: %s", filepath, e, exc_info=True)
        raise FileCorruptedError(filepath, str(e)) from e

    return None


def load_fif_file(filepath):
    """Load an MNE-Python native ``.fif`` file and return a Raw wrapper.

    Attempts to load as continuous raw data first, falling back to epochs
    if the raw loader fails.

    Args:
        filepath: Path to the ``.fif`` file.

    Returns:
        Raw object wrapping the loaded data, or None on failure.

    Raises:
        FileCorruptedError: If loading fails as both raw and epochs.

    """
    selected_data = None

    try:
        selected_data = mne.io.read_raw_fif(filepath, preload=False)
    except TypeError:
        try:
            selected_data = mne.read_epochs(filepath, preload=False)
        except Exception as e:
            logger.warning("Failed to load FIF as Epochs: %s", e)
            raise FileCorruptedError(
                filepath,
                f"Failed to load FIF as Epochs: {e}",
            ) from e
    except Exception as e:
        logger.debug("Failed to load FIF as Raw; trying epochs: %s", e)
        try:
            selected_data = mne.read_epochs(filepath, preload=False)
        except Exception:
            logger.error("Failed to load FIF file %s: %s", filepath, e, exc_info=True)
            raise FileCorruptedError(
                filepath,
                f"Failed to load FIF as Raw or Epochs: {e}",
            ) from e

    if selected_data:
        return Raw(filepath, selected_data)
    return None


def load_edf_file(filepath):
    """Load a European Data Format ``.edf`` file and return a Raw wrapper.

    Args:
        filepath: Path to the ``.edf`` file.

    Returns:
        Raw object wrapping the loaded data, or None on failure.

    Raises:
        FileCorruptedError: If loading fails.

    """
    try:
        selected_data = mne.io.read_raw_edf(filepath, preload=False)
        if selected_data:
            inference_detail = _apply_mne_edf_channel_type_inference(
                filepath,
                selected_data,
            )
            raw_wrapper = Raw(filepath, selected_data)
            raw_wrapper.set_runtime_detail(
                "edf_channel_type_inference",
                inference_detail,
            )
            return raw_wrapper
    except Exception as e:
        logger.error("Failed to load EDF file %s: %s", filepath, e, exc_info=True)
        raise FileCorruptedError(filepath, str(e)) from e
    return None


def _apply_mne_edf_channel_type_inference(filepath, selected_data):
    """Transfer MNE's standard EDF type inference without changing channel names."""
    preserved_names = list(selected_data.ch_names)
    inferred_data = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            inferred_data = mne.io.read_raw_edf(
                filepath,
                preload=False,
                infer_types=True,
                verbose="ERROR",
            )
        inferred_names = list(inferred_data.ch_names)
        inferred_types = list(inferred_data.get_channel_types())
        if len(inferred_names) != len(preserved_names):
            reason = "MNE EDF type inference returned a different channel count."
            logger.warning(
                "MNE EDF channel-type inference was unavailable for %s: %s",
                filepath,
                reason,
            )
            return _edf_inference_unavailable_detail(
                selected_data,
                preserved_names,
                reason=reason,
            )
        selected_data.set_channel_types(
            dict(zip(preserved_names, inferred_types, strict=True)),
            on_unit_change="ignore",
        )
        recognized_prefix_channels = [
            preserved
            for preserved, inferred in zip(
                preserved_names,
                inferred_names,
                strict=True,
            )
            if preserved != inferred
        ]
        defaulted_to_eeg_channels = [
            preserved
            for preserved, inferred, channel_type in zip(
                preserved_names,
                inferred_names,
                inferred_types,
                strict=True,
            )
            if preserved == inferred and channel_type == "eeg"
        ]
        return {
            "status": "applied",
            "method": "mne_edf_infer_types",
            "channel_names_preserved": True,
            "inferred_channel_types": dict(
                zip(preserved_names, inferred_types, strict=True)
            ),
            "recognized_prefix_channels": recognized_prefix_channels,
            "defaulted_to_eeg_channels": defaulted_to_eeg_channels,
            "claim_boundary": (
                "Channels without an MNE-recognized EDF type prefix retain the "
                "reader's default EEG type; XBrainLab does not guess from names."
            ),
        }
    except Exception as exc:
        logger.warning(
            "MNE EDF channel-type inference was unavailable for %s: %s",
            filepath,
            exc,
        )
        return _edf_inference_unavailable_detail(
            selected_data,
            preserved_names,
            reason=f"{type(exc).__name__}: {exc}",
        )
    finally:
        if inferred_data is not None:
            close = getattr(inferred_data, "close", None)
            if callable(close):
                close()


def _edf_inference_unavailable_detail(selected_data, preserved_names, *, reason):
    channel_types = list(selected_data.get_channel_types())
    return {
        "status": "unavailable",
        "method": "mne_edf_infer_types",
        "channel_names_preserved": True,
        "inferred_channel_types": dict(
            zip(preserved_names, channel_types, strict=True)
        ),
        "recognized_prefix_channels": [],
        "defaulted_to_eeg_channels": [
            name
            for name, channel_type in zip(
                preserved_names,
                channel_types,
                strict=True,
            )
            if channel_type == "eeg"
        ],
        "claim_boundary": (
            "MNE EDF type inference could not be aligned safely; existing "
            "reader types and channel names were retained."
        ),
        "reason": reason,
    }


def load_bdf_file(filepath):
    """Load a BioSemi ``.bdf`` file and return a Raw wrapper.

    Args:
        filepath: Path to the ``.bdf`` file.

    Returns:
        Raw object wrapping the loaded data, or None on failure.

    Raises:
        FileCorruptedError: If loading fails.

    """
    try:
        selected_data = mne.io.read_raw_bdf(filepath, preload=False)
        if selected_data:
            return Raw(filepath, selected_data)
    except Exception as e:
        logger.error("Failed to load BDF file %s: %s", filepath, e, exc_info=True)
        raise FileCorruptedError(filepath, str(e)) from e
    return None


def load_cnt_file(filepath):
    """Load a Neuroscan ``.cnt`` file and return a Raw wrapper.

    Args:
        filepath: Path to the ``.cnt`` file.

    Returns:
        Raw object wrapping the loaded data, or None on failure.

    Raises:
        FileCorruptedError: If loading fails.

    """
    try:
        selected_data = mne.io.read_raw_cnt(filepath, preload=False)
        if selected_data:
            return Raw(filepath, selected_data)
    except Exception as e:
        logger.error("Failed to load CNT file %s: %s", filepath, e, exc_info=True)
        raise FileCorruptedError(filepath, str(e)) from e
    return None


def load_brainvision_file(filepath):
    """Load a BrainVision ``.vhdr`` file and return a Raw wrapper.

    Args:
        filepath: Path to the ``.vhdr`` file.

    Returns:
        Raw object wrapping the loaded data, or None on failure.

    Raises:
        FileCorruptedError: If loading fails.

    """
    try:
        selected_data = mne.io.read_raw_brainvision(filepath, preload=False)
        if selected_data:
            return Raw(filepath, selected_data)
    except Exception as e:
        logger.error(
            "Failed to load BrainVision file %s: %s",
            filepath,
            e,
            exc_info=True,
        )
        raise FileCorruptedError(filepath, str(e)) from e
    return None


_READERS = {
    ".set": load_set_file,
    ".gdf": load_gdf_file,
    ".fif": load_fif_file,
    ".fif.gz": load_fif_file,
    ".edf": load_edf_file,
    ".bdf": load_bdf_file,
    ".cnt": load_cnt_file,
    ".vhdr": load_brainvision_file,
}


def read_recording(filepath: str) -> Raw | None:
    """Read one recording using the supported file suffixes."""
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"File not found: {filepath}")
    normalized = filepath.lower()
    suffix = (
        ".fif.gz" if normalized.endswith(".fif.gz") else os.path.splitext(normalized)[1]
    )
    reader = _READERS.get(suffix)
    if reader is None:
        raise UnsupportedFormatError(os.path.splitext(filepath)[1])
    try:
        return reader(filepath)
    except Exception as exc:
        logger.error("Error loading file %s: %s", filepath, exc, exc_info=True)
        raise FileCorruptedError(filepath, str(exc)) from exc


def load_raw_data(filepath: str) -> Raw:
    """Load raw EEG data from file using its format reader.

    Args:
        filepath: Path to the data file.

    Returns:
        Raw wrapper containing the loaded data.

    Raises:
        ValueError: If loading returns None.
        UnsupportedFormatError: If the file format is not registered.
        FileCorruptedError: If the file is corrupted or unreadable.

    """
    raw = read_recording(filepath)
    if raw is None:
        raise ValueError(f"Failed to load raw data from {filepath}")
    return raw
