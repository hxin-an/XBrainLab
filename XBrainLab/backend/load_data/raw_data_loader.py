"""Raw data loader implementations for various EEG file formats.

Selects an MNE reader by file suffix for supported
formats including EEGLAB (.set), BIOSIG (.gdf), MNE (.fif), EDF (.edf),
BioSemi (.bdf), Neuroscan (.cnt), and BrainVision (.vhdr).
"""

import os
import re
import warnings
from typing import Any, Literal

import mne

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.exceptions import FileCorruptedError, UnsupportedFormatError
from XBrainLab.backend.utils.logger import logger

_DUPLICATE_GDF_CHANNEL_WARNING = "Channel names are not unique"
_RUNNING_NUMBER_SUFFIX = re.compile(r"^(?P<base>.+)-(?P<index>\d+)$")
# The unchanged labels also identify the montage. Match all 25 in this order.
_GRAZ_2A_CHANNELS = {
    "EEG-Fz": "EEG-Fz",
    "EEG-0": "EEG-FC3",
    "EEG-1": "EEG-FC1",
    "EEG-2": "EEG-FCz",
    "EEG-3": "EEG-FC2",
    "EEG-4": "EEG-FC4",
    "EEG-5": "EEG-C5",
    "EEG-C3": "EEG-C3",
    "EEG-6": "EEG-C1",
    "EEG-Cz": "EEG-Cz",
    "EEG-7": "EEG-C2",
    "EEG-C4": "EEG-C4",
    "EEG-8": "EEG-C6",
    "EEG-9": "EEG-CP3",
    "EEG-10": "EEG-CP1",
    "EEG-11": "EEG-CPz",
    "EEG-12": "EEG-CP2",
    "EEG-13": "EEG-CP4",
    "EEG-14": "EEG-P1",
    "EEG-Pz": "EEG-Pz",
    "EEG-15": "EEG-P2",
    "EEG-16": "EEG-POz",
    "EOG-left": "EOG-left",
    "EOG-central": "EOG-central",
    "EOG-right": "EOG-right",
}


def _gdf_duplicate_detail(filepath, selected_data):
    """Describe generated names before restoring an exact Graz 2a montage."""
    names = list(selected_data.info.get("ch_names", []))
    indices: dict[str, set[int]] = {}
    numbered = []
    for name in names:
        if match := _RUNNING_NUMBER_SUFFIX.match(name):
            base = match["base"]
            indices.setdefault(base, set()).add(int(match["index"]))
            numbered.append((name, base))

    bases = {
        base for base, values in indices.items() if 0 in values and len(values) >= 2
    }
    detail: dict[str, Any] = {
        "kind": "gdf_duplicate_channel_names",
        "filepath": filepath,
        "generated_bases": sorted(bases),
        "generated_channels": [name for name, base in numbered if base in bases],
    }
    if names == list(_GRAZ_2A_CHANNELS):
        changes = {old: new for old, new in _GRAZ_2A_CHANNELS.items() if old != new}
        selected_data.rename_channels(changes)
        detail.update(
            message=(
                f"GDF import for {filepath} matched the known Graz 2a "
                "duplicate-name pattern; XBrainLab restored canonical EEG "
                "channel labels after MNE auto-rename."
            ),
            resolved=True,
            normalization_name="graz_2a_canonical_22",
            normalized_channels=list(changes.values()),
        )
    else:
        suffix = f" for base names {detail['generated_bases']}" if bases else ""
        detail["message"] = (
            f"GDF import for {filepath} relied on MNE auto-renaming duplicate "
            f"channel names{suffix}; channel-sensitive workflows may be unreliable "
            "until names are normalized or handled explicitly."
        )
    return detail


def _load_raw_or_epochs(
    filepath: str, file_format: Literal["SET", "FIF"]
) -> Raw | None:
    """Try the continuous reader first and preserve the useful failure cause."""
    fif = file_format == "FIF"
    prefix = "Failed to load FIF" if fif else "Failed to load"
    try:
        if fif:
            selected_data = mne.io.read_raw_fif(filepath, preload=False)
        else:
            selected_data = mne.io.read_raw_eeglab(
                filepath, uint16_codec="latin1", preload=False
            )
    except Exception as raw_error:
        # TypeError signals an epoched source. Other failures retain the
        # original reader error if the fallback also fails.
        epoched = isinstance(raw_error, TypeError)
        if not epoched:
            logger.debug("%s as Raw; trying epochs: %s", prefix, raw_error)
        try:
            if fif:
                selected_data = mne.read_epochs(filepath, preload=False)
            else:
                selected_data = mne.io.read_epochs_eeglab(
                    filepath, uint16_codec="latin1"
                )
        except Exception as epoch_error:
            if epoched:
                logger.warning("%s as Epochs: %s", prefix, epoch_error)
                raise FileCorruptedError(
                    filepath, f"{prefix} as Epochs: {epoch_error}"
                ) from epoch_error
            if fif:
                logger.error(
                    "Failed to load FIF file %s: %s", filepath, raw_error, exc_info=True
                )
            raise FileCorruptedError(
                filepath, f"{prefix} as Raw or Epochs: {raw_error}"
            ) from raw_error

    return Raw(filepath, selected_data) if selected_data else None


def load_set_file(filepath):
    """Load a continuous or epoched EEGLAB recording using the Latin-1 codec."""
    return _load_raw_or_epochs(filepath, "SET")


def load_fif_file(filepath):
    """Load an MNE-native recording as continuous data or saved epochs."""
    return _load_raw_or_epochs(filepath, "FIF")


def load_gdf_file(filepath) -> Raw | None:
    """Only suppress MNE's duplicate warning when we restored all channel names."""
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            data = mne.io.read_raw_gdf(filepath, preload=False)

        duplicates = {
            item
            for item in caught
            if _DUPLICATE_GDF_CHANNEL_WARNING in str(item.message)
        }
        detail = _gdf_duplicate_detail(filepath, data) if duplicates else None
        resolved = detail is not None and detail.get("resolved", False)
        for item in caught:
            if resolved and item in duplicates:
                continue
            warnings.warn_explicit(
                item.message, item.category, item.filename, item.lineno
            )

        if detail:
            log = logger.info if resolved else logger.warning
            log("%s", detail["message"])
        if not data:
            return None
        raw = Raw(filepath, data)
        if detail:
            raw.set_runtime_detail(detail["kind"], detail)
            if not resolved:
                raw.add_runtime_signal(detail["message"])
    except Exception as exc:
        logger.error("Failed to load GDF file %s: %s", filepath, exc, exc_info=True)
        raise FileCorruptedError(filepath, str(exc)) from exc
    return raw


def load_edf_file(filepath) -> Raw | None:
    """Keep original channel names even when MNE recognizes a type prefix."""
    try:
        data = mne.io.read_raw_edf(filepath, preload=False)
        if not data:
            return None
        detail = _apply_mne_edf_channel_type_inference(filepath, data)
        raw = Raw(filepath, data)
        raw.set_runtime_detail("edf_channel_type_inference", detail)
    except Exception as exc:
        logger.error("Failed to load EDF file %s: %s", filepath, exc, exc_info=True)
        raise FileCorruptedError(filepath, str(exc)) from exc
    return raw


def _apply_mne_edf_channel_type_inference(filepath, selected_data):
    """Align a temporary inference read by position, never by stripped name."""
    names = list(selected_data.ch_names)
    inferred = None
    failure: str | Exception | None = None
    inferred_names = names
    types: list[str] = []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            inferred = mne.io.read_raw_edf(
                filepath, preload=False, infer_types=True, verbose="ERROR"
            )
        inferred_names = list(inferred.ch_names)
        types = list(inferred.get_channel_types())
        if len(inferred_names) != len(names):
            failure = "MNE EDF type inference returned a different channel count."
        else:
            mapping = dict(zip(names, types, strict=True))
            selected_data.set_channel_types(mapping, on_unit_change="ignore")
    except Exception as exc:
        failure = exc
    finally:
        close = getattr(inferred, "close", None)
        if callable(close):
            close()

    if failure is not None:
        logger.warning(
            "MNE EDF channel-type inference was unavailable for %s: %s",
            filepath,
            failure,
        )
        inferred_names = names
        types = selected_data.get_channel_types()

    recognized = []
    defaulted = []
    for name, inferred_name, channel_type in zip(
        names, inferred_names, types, strict=True
    ):
        if name != inferred_name:
            recognized.append(name)
        elif channel_type == "eeg":
            defaulted.append(name)

    detail: dict[str, object] = {
        "status": "unavailable" if failure is not None else "applied",
        "method": "mne_edf_infer_types",
        "channel_names_preserved": True,
        "inferred_channel_types": dict(zip(names, types, strict=True)),
        "recognized_prefix_channels": recognized,
        "defaulted_to_eeg_channels": defaulted,
        "claim_boundary": (
            "MNE EDF type inference could not be aligned safely; existing "
            "reader types and channel names were retained."
            if failure is not None
            else "Channels without an MNE-recognized EDF type prefix retain the "
            "reader's default EEG type; XBrainLab does not guess from names."
        ),
    }
    if failure is not None:
        detail["reason"] = (
            f"{type(failure).__name__}: {failure}"
            if isinstance(failure, Exception)
            else failure
        )
    return detail


def _load_continuous_recording(
    filepath, reader_name: str, format_name: str
) -> Raw | None:
    """Wrap formats with a single lazy MNE reader and no channel conversion."""
    try:
        # MNE resolves reader modules lazily, so lookup itself can fail.
        reader = getattr(mne.io, reader_name)
        selected_data = reader(filepath, preload=False)
        return Raw(filepath, selected_data) if selected_data else None
    except Exception as e:
        logger.error(
            "Failed to load %s file %s: %s", format_name, filepath, e, exc_info=True
        )
        raise FileCorruptedError(filepath, str(e)) from e


def load_bdf_file(filepath):
    """Load a BioSemi ``.bdf`` recording."""
    return _load_continuous_recording(filepath, "read_raw_bdf", "BDF")


def load_cnt_file(filepath):
    """Load a Neuroscan ``.cnt`` recording."""
    return _load_continuous_recording(filepath, "read_raw_cnt", "CNT")


def load_brainvision_file(filepath):
    """Load a BrainVision ``.vhdr`` recording."""
    return _load_continuous_recording(filepath, "read_raw_brainvision", "BrainVision")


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
