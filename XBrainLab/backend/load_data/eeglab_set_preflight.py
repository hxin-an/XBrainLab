"""Bounded EEGLAB ``.set`` signal-header inspection.

The inspector reads MATLAB element metadata and small scalar/string values only.
Numeric EEG payloads are never read. Compressed streams have a hard decoded-byte
budget so a signal hidden behind a large field fails closed instead of forcing
decompression of the recording.
"""

from __future__ import annotations

import math
import os
import struct
import zlib
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath
from typing import BinaryIO

from XBrainLab.backend.utils.filesystem_identity import dependency_links

from .bids_dataset_index import current_bids_dataset_index_for_path
from .path_identity import match_dependency_path

MAT_FILE_HEADER_BYTES = 128
MAT_COMPRESSED_HEADER_BUDGET_BYTES = 1_048_576
MAT_UNCOMPRESSED_METADATA_ELEMENTS_LIMIT = 256
MAT_REFERENCE_MAX_BYTES = 4_096
MAT_STREAM_CHUNK_BYTES = 65_536
EEGLAB_EXTERNAL_DTYPE = "float32"
EEGLAB_EXTERNAL_DTYPE_BYTES = 4

_MI_INT8 = 1
_MI_UINT8 = 2
_MI_INT16 = 3
_MI_UINT16 = 4
_MI_INT32 = 5
_MI_UINT32 = 6
_MI_SINGLE = 7
_MI_DOUBLE = 9
_MI_INT64 = 12
_MI_UINT64 = 13
_MI_MATRIX = 14
_MI_COMPRESSED = 15
_MI_UTF8 = 16
_MI_UTF16 = 17
_MI_UTF32 = 18

_MX_STRUCT = 2
_MX_CHAR = 4
_MAT_ARRAY_FLAG_COMPLEX = 0x0800
_NUMERIC_DTYPES: dict[int, tuple[str, int, str]] = {
    _MI_INT8: ("int8", 1, "b"),
    _MI_UINT8: ("uint8", 1, "B"),
    _MI_INT16: ("int16", 2, "h"),
    _MI_UINT16: ("uint16", 2, "H"),
    _MI_INT32: ("int32", 4, "i"),
    _MI_UINT32: ("uint32", 4, "I"),
    _MI_SINGLE: ("float32", 4, "f"),
    _MI_DOUBLE: ("float64", 8, "d"),
    _MI_INT64: ("int64", 8, "q"),
    _MI_UINT64: ("uint64", 8, "Q"),
}
_STRUCT_FIELDS = frozenset({"data", "datfile", "nbchan", "pnts", "trials", "srate"})
_TOP_LEVEL_FIELDS = _STRUCT_FIELDS | {"EEG"}


@dataclass(frozen=True, slots=True)
class EeglabSetHeaderInspection:
    """Signal storage metadata discovered without reading EEG samples."""

    path: str
    bound_known: bool
    storage_mode: str
    reason_code: str
    reason: str
    source_shape: tuple[int, ...] | None = None
    source_dtype: str | None = None
    data_reference: str | None = None
    external_data_file: str | None = None
    external_data_file_bytes: int | None = None
    channels: int | None = None
    time_samples: int | None = None
    trials: int | None = None
    sampling_rate_hz: float | None = None
    mat_format: str = "mat_v5"
    compressed_header: bool = False
    header_bytes_read: int = 0
    decoded_header_bytes: int = 0


@dataclass(frozen=True, slots=True)
class _Tag:
    type_code: int
    nbytes: int
    inline_data: bytes | None = None


@dataclass(slots=True)
class _HeaderAccumulator:
    source_shape: tuple[int, ...] | None = None
    source_dtype: str | None = None
    data_reference: str | None = None
    datfile_reference: str | None = None
    channels: int | None = None
    time_samples: int | None = None
    trials: int | None = None
    sampling_rate_hz: float | None = None

    @property
    def external_shape(self) -> tuple[int, int, int] | None:
        # store_scalar accepts only positive integral dimensions.
        if self.channels is None or self.time_samples is None or self.trials is None:
            return None
        return self.channels, self.time_samples, self.trials

    def store_scalar(self, name: str, value: float) -> None:
        if name == "srate":
            if math.isfinite(value) and value > 0:
                self.sampling_rate_hz = value
            return
        normalized = _positive_integral_scalar(value)
        if name == "nbchan":
            self.channels = normalized
        elif name == "pnts":
            self.time_samples = normalized
        elif name == "trials":
            self.trials = normalized

    def store_reference(self, name: str, value: str) -> None:
        # MNE joins EEG.data literally, including leading spaces.
        text = value.strip("\x00")
        if not text:
            return
        if name == "data":
            self.data_reference = text
        elif name == "datfile":
            self.datfile_reference = text


class _MatHeaderError(RuntimeError):
    reason_code = "mat_header_invalid"


class _MatHeaderBudgetError(_MatHeaderError):
    reason_code = "mat_header_budget_exceeded"


class _MatHeaderUnsupportedError(_MatHeaderError):
    reason_code = "mat_header_unsupported"


class _FileReader:
    def __init__(self, handle: BinaryIO) -> None:
        self.handle = handle
        self.bytes_read = 0
        self.decoded_header_bytes = 0

    def tell(self) -> int:
        return int(self.handle.tell())

    def read(self, size: int) -> bytes:
        if size < 0:
            raise _MatHeaderError("Negative MAT read size.")
        data = self.handle.read(size)
        self.bytes_read += len(data)
        if len(data) != size:
            raise _MatHeaderError("Unexpected end of MATLAB file.")
        return data

    def skip(self, size: int) -> None:
        if size < 0:
            raise _MatHeaderError("Negative MAT skip size.")
        self.handle.seek(size, os.SEEK_CUR)

    def require_payload_extent(self, size: int) -> None:
        """Verify a declared payload exists without reading its sample bytes."""
        if size < 0:
            raise _MatHeaderError("Negative MAT payload size.")
        current = self.tell()
        self.handle.seek(0, os.SEEK_END)
        end = int(self.handle.tell())
        self.handle.seek(current, os.SEEK_SET)
        if current + size > end:
            raise _MatHeaderError("MATLAB numeric payload is truncated.")


class _ZlibReader:
    def __init__(
        self,
        handle: BinaryIO,
        *,
        compressed_bytes: int,
        decoded_limit: int = MAT_COMPRESSED_HEADER_BUDGET_BYTES,
    ) -> None:
        self.handle = handle
        self.remaining_compressed_bytes = compressed_bytes
        self.total_compressed_bytes = compressed_bytes
        self.decoded_limit = decoded_limit
        self.position = 0
        self._decompressor = zlib.decompressobj()
        self._pending = b""
        self._buffer = bytearray()

    def tell(self) -> int:
        return self.position

    def read(self, size: int) -> bytes:
        if size < 0:
            raise _MatHeaderError("Negative compressed MAT read size.")
        if self.position + size > self.decoded_limit:
            raise _MatHeaderBudgetError(
                "Compressed EEGLAB header exceeds the bounded decode budget."
            )
        self._fill(size)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        self.position += size
        return data

    def skip(self, size: int) -> None:
        remaining = size
        while remaining:
            chunk = min(remaining, MAT_STREAM_CHUNK_BYTES)
            self.read(chunk)
            remaining -= chunk

    def require_payload_extent(self, size: int) -> None:
        """Fail closed when a compressed numeric payload is not reachable.

        Fully decoding a large embedded EEG array would defeat bounded RAM
        preflight. Peeking one decoded byte proves that the stream did not end at
        the data tag; a conservative DEFLATE lower bound rejects declarations
        that cannot physically encode the advertised payload.
        """
        if size < 0:
            raise _MatHeaderError("Negative compressed MAT payload size.")
        if size == 0:
            return
        self._fill(1)
        minimum_payload_bytes = math.ceil(math.ceil(size / 258) * 2 / 8)
        if self.total_compressed_bytes < minimum_payload_bytes:
            raise _MatHeaderError(
                "Compressed MATLAB element cannot contain its declared numeric payload."
            )

    def _fill(self, target_size: int) -> None:
        while len(self._buffer) < target_size:
            needed = target_size - len(self._buffer)
            if self._pending:
                chunk = self._pending
                self._pending = b""
            elif self.remaining_compressed_bytes:
                read_size = min(
                    MAT_STREAM_CHUNK_BYTES,
                    self.remaining_compressed_bytes,
                )
                chunk = self.handle.read(read_size)
                if len(chunk) != read_size:
                    raise _MatHeaderError("Truncated compressed MATLAB element.")
                self.remaining_compressed_bytes -= read_size
            else:
                flushed = self._decompressor.flush(needed)
                if flushed:
                    self._buffer.extend(flushed)
                    continue
                raise _MatHeaderError("Truncated decoded MATLAB element.")

            output = self._decompressor.decompress(chunk, needed)
            self._buffer.extend(output)
            self._pending = self._decompressor.unconsumed_tail
            if not output and not self._pending and not self.remaining_compressed_bytes:
                flushed = self._decompressor.flush(needed)
                if flushed:
                    self._buffer.extend(flushed)
                    continue
                raise _MatHeaderError("Compressed MATLAB element ended early.")


def inspect_eeglab_set_header(path: str | Path) -> EeglabSetHeaderInspection:
    """Inspect one EEGLAB signal header without materializing signal samples."""
    set_path = Path(path).expanduser()
    try:
        with set_path.open("rb") as handle:
            reader = _FileReader(handle)
            header = reader.read(MAT_FILE_HEADER_BYTES)
            if header.startswith(b"MATLAB 7.3 MAT-file"):
                return EeglabSetHeaderInspection(
                    path=str(set_path),
                    bound_known=False,
                    storage_mode="unknown",
                    reason_code="mat_v73_not_bounded",
                    reason=(
                        "MATLAB 7.3 EEGLAB signal storage is not bounded by the "
                        "MAT v5 header inspector."
                    ),
                    mat_format="mat_v7.3",
                    header_bytes_read=reader.bytes_read,
                )
            metadata = _read_signal_metadata(set_path, reader, _mat_v5_endian(header))
            return _inspect_signal(set_path, metadata, reader)
    except _MatHeaderError as exc:
        code, reason = exc.reason_code, str(exc)
    except (OSError, OverflowError, ValueError, struct.error, zlib.error) as exc:
        code = "eeglab_header_unavailable"
        reason = (
            f"EEGLAB MAT header could not be inspected safely: {type(exc).__name__}."
        )
    return EeglabSetHeaderInspection(
        path=str(set_path),
        bound_known=False,
        storage_mode="unknown",
        reason_code=code,
        reason=reason,
    )


def _read_signal_metadata(
    path: Path, reader: _FileReader, endian: str
) -> _HeaderAccumulator:
    metadata = _HeaderAccumulator()
    remaining = MAT_UNCOMPRESSED_METADATA_ELEMENTS_LIMIT
    while reader.tell() < path.stat().st_size:
        tag = _read_tag(reader, endian)
        if tag.inline_data is not None:
            raise _MatHeaderUnsupportedError(
                "Top-level small MATLAB elements are unsupported."
            )
        next_offset = reader.tell() + tag.nbytes + _padding(tag.nbytes)
        had_data = metadata.source_shape is not None
        if tag.type_code == _MI_COMPRESSED:
            decoded = _ZlibReader(reader.handle, compressed_bytes=tag.nbytes)
            inner = _read_tag(decoded, endian)
            _require_matrix_tag(inner)
            is_struct = _parse_matrix(decoded, inner.nbytes, endian, metadata)
            reader.decoded_header_bytes = max(
                reader.decoded_header_bytes, decoded.tell()
            )
        elif tag.type_code == _MI_MATRIX:
            is_struct = _parse_matrix(reader, tag.nbytes, endian, metadata)
        else:
            reader.handle.seek(next_offset)
            continue
        reader.handle.seek(next_offset)

        if metadata.source_shape is not None:
            if reader.decoded_header_bytes or metadata.sampling_rate_hz is not None:
                break
            # A struct's nested data is known when its outer tag completes.
            # A top-level data array itself does not spend the continuation budget.
            if had_data or is_struct:
                remaining -= 1
                if remaining <= 0:
                    break
        elif metadata.data_reference and metadata.external_shape is not None:
            break
    return metadata


def eeglab_external_data_dependency(path: str | Path) -> str | None:
    """Return the exact existing external data path named by a ``.set`` header."""
    inspection = inspect_eeglab_set_header(path)
    return inspection.external_data_file


def eeglab_dependency_links(
    header: Path, reviewed: list[str]
) -> dict[str, tuple[int, int, int]]:
    """Bind the literal FDT path used for loading to its reviewed target."""
    # MNE may silently substitute a sibling .fdt when the literal reference
    # does not exist. Discovery can match case-insensitively, loading cannot.
    reference = inspect_eeglab_set_header(header).data_reference
    if not reference:
        raise ValueError("Missing external EEGLAB data reference.")
    relative = Path(reference)
    if relative.anchor or ".." in relative.parts:
        raise ValueError("Unsafe EEGLAB data reference.")
    links = dependency_links(header.parent, relative)
    if [str((header.parent / relative).resolve(strict=True))] != reviewed:
        raise ValueError("EEGLAB data reference changed after review.")
    return links


def _parse_matrix(
    reader: _FileReader | _ZlibReader,
    matrix_bytes: int,
    endian: str,
    accumulator: _HeaderAccumulator,
    *,
    field_name: str | None = None,
) -> bool:
    """Consume one matrix header, reporting whether it contained an EEG struct."""
    matrix_end = reader.tell() + matrix_bytes
    flags = _read_small_element(reader, endian, maximum=16)
    if len(flags) < 4:
        raise _MatHeaderError("MATLAB array flags are truncated.")
    array_flags = struct.unpack(f"{endian}I", flags[:4])[0]
    class_id = array_flags & 0xFF
    dimensions = _read_dimensions(reader, endian)
    encoded_name = _decode_name(_read_small_element(reader, endian, maximum=1_024))
    name = field_name or encoded_name
    if field_name is None and encoded_name not in _TOP_LEVEL_FIELDS:
        return False
    if class_id == _MX_STRUCT:
        if encoded_name != "EEG":
            return False
        _parse_eeg_struct(
            reader,
            matrix_end=matrix_end,
            dimensions=dimensions,
            endian=endian,
            accumulator=accumulator,
        )
        return True
    if array_flags & _MAT_ARRAY_FLAG_COMPLEX:
        raise _MatHeaderUnsupportedError(
            f"Complex MATLAB array {name or 'data'} cannot be bounded safely."
        )
    tag = _read_tag(reader, endian)
    if class_id == _MX_CHAR:
        text = _read_char_payload(reader, tag, endian=endian)
        _skip_to(reader, matrix_end)
        accumulator.store_reference(name, text)
    else:
        _parse_numeric(reader, tag, endian, accumulator, name, dimensions)
        if name != "data" or isinstance(reader, _FileReader):
            _skip_to(reader, matrix_end)
    return False


def _parse_numeric(
    reader: _FileReader | _ZlibReader,
    tag: _Tag,
    endian: str,
    accumulator: _HeaderAccumulator,
    name: str,
    dimensions: tuple[int, ...],
) -> None:
    if tag.type_code not in _NUMERIC_DTYPES:
        raise _MatHeaderUnsupportedError(
            f"Unsupported MATLAB data type {tag.type_code} for {name or 'data'}."
        )
    dtype, dtype_bytes, format_code = _NUMERIC_DTYPES[tag.type_code]
    expected_bytes = math.prod(dimensions) * dtype_bytes
    if expected_bytes != tag.nbytes:
        raise _MatHeaderError(
            f"MATLAB numeric shape does not match payload bytes for {name or 'data'}."
        )
    reader.require_payload_extent(tag.nbytes)
    if name == "data":
        accumulator.source_shape = dimensions
        accumulator.source_dtype = dtype
        return
    if expected_bytes > 8:
        raise _MatHeaderUnsupportedError(f"EEGLAB scalar field {name} is not scalar.")
    payload = _read_payload(reader, tag, maximum=8)
    if len(payload) != dtype_bytes:
        raise _MatHeaderError("MATLAB scalar payload size is invalid.")
    accumulator.store_scalar(
        name, float(struct.unpack(f"{endian}{format_code}", payload)[0])
    )


def _parse_eeg_struct(
    reader: _FileReader | _ZlibReader,
    *,
    matrix_end: int,
    dimensions: tuple[int, ...],
    endian: str,
    accumulator: _HeaderAccumulator,
) -> None:
    if math.prod(dimensions) != 1:
        raise _MatHeaderUnsupportedError(
            "Only scalar EEGLAB EEG structs are supported."
        )
    field_length_payload = _read_small_element(reader, endian, maximum=8)
    if len(field_length_payload) < 4:
        raise _MatHeaderError("MATLAB struct field-name length is truncated.")
    field_name_length = int(struct.unpack(f"{endian}i", field_length_payload[:4])[0])
    if field_name_length <= 0 or field_name_length > 256:
        raise _MatHeaderError("MATLAB struct field-name length is invalid.")
    field_payload = _read_small_element(
        reader,
        endian,
        maximum=field_name_length * 4_096,
    )
    if len(field_payload) % field_name_length:
        raise _MatHeaderError("MATLAB struct field-name table is malformed.")
    field_names = [
        _decode_name(field_payload[index : index + field_name_length])
        for index in range(0, len(field_payload), field_name_length)
    ]
    for field_name in field_names:
        field_tag = _read_tag(reader, endian)
        if field_tag.type_code != _MI_MATRIX or field_tag.inline_data is not None:
            raise _MatHeaderError(
                f"EEGLAB struct field {field_name} is not a MATLAB matrix."
            )
        if field_name not in _STRUCT_FIELDS:
            reader.skip(field_tag.nbytes + _padding(field_tag.nbytes))
            continue
        _parse_matrix(
            reader, field_tag.nbytes, endian, accumulator, field_name=field_name
        )
        if (
            isinstance(reader, _ZlibReader) and accumulator.source_shape is not None
        ) or (accumulator.data_reference and accumulator.external_shape is not None):
            return
    _skip_to(reader, matrix_end)


def _inspect_signal(
    set_path: Path, metadata: _HeaderAccumulator, reader: _FileReader
) -> EeglabSetHeaderInspection:
    result = EeglabSetHeaderInspection(
        path=str(set_path),
        bound_known=False,
        storage_mode="unknown",
        reason_code="eeglab_data_header_missing",
        reason="EEGLAB data storage metadata was not found in the MAT header.",
        compressed_header=reader.decoded_header_bytes > 0,
        header_bytes_read=reader.bytes_read,
        decoded_header_bytes=reader.decoded_header_bytes,
    )
    shape = metadata.source_shape
    if shape is not None:
        if not shape or any(dimension <= 0 for dimension in shape):
            return replace(
                result,
                reason_code="eeglab_embedded_shape_invalid",
                reason="Embedded EEGLAB signal shape is missing or invalid.",
            )
        return replace(
            result,
            bound_known=True,
            storage_mode="embedded",
            reason_code="eeglab_embedded_header_bounded",
            reason=(
                "Embedded EEGLAB signal shape and dtype were read from MAT metadata."
            ),
            source_shape=shape,
            source_dtype=metadata.source_dtype,
            channels=shape[0],
            time_samples=shape[1] if len(shape) >= 2 else None,
            trials=math.prod(shape[2:]),
            sampling_rate_hz=metadata.sampling_rate_hz,
        )

    # datfile is metadata. Only use it when the header has no EEG.data.
    reference = metadata.data_reference or metadata.datfile_reference
    if not reference:
        return result
    external_path, path_reason = _resolve_external_reference(set_path, reference)
    external = replace(
        result,
        storage_mode="external",
        reason_code="eeglab_external_reference_unsafe",
        reason=path_reason,
        source_shape=metadata.external_shape,
        source_dtype=EEGLAB_EXTERNAL_DTYPE,
        data_reference=reference,
        external_data_file=str(external_path) if external_path is not None else None,
        channels=metadata.channels,
        time_samples=metadata.time_samples,
        trials=metadata.trials,
        sampling_rate_hz=metadata.sampling_rate_hz,
    )
    if external_path is None:
        return external
    return _inspect_external_size(external, external_path)


def _inspect_external_size(
    inspection: EeglabSetHeaderInspection, external_path: Path
) -> EeglabSetHeaderInspection:
    external_shape = inspection.source_shape
    try:
        external_bytes = int(external_path.stat().st_size)
    except OSError:
        external_bytes = -1
    if external_bytes < 0:
        return replace(
            inspection,
            reason_code="eeglab_external_data_unavailable",
            reason="The external EEGLAB data file could not be inspected.",
        )
    inspection = replace(inspection, external_data_file_bytes=external_bytes)
    if external_shape is not None:
        expected_bytes = math.prod(external_shape) * EEGLAB_EXTERNAL_DTYPE_BYTES
        if external_bytes != expected_bytes:
            return replace(
                inspection,
                reason_code="eeglab_external_shape_size_mismatch",
                reason=(
                    "The referenced EEGLAB data file size does not match the "
                    "nbchan/pnts/trials header shape."
                ),
            )
    elif external_bytes % EEGLAB_EXTERNAL_DTYPE_BYTES:
        # Partial dimensions cannot be used for a misaligned payload.
        return replace(
            inspection,
            channels=None,
            time_samples=None,
            trials=None,
            sampling_rate_hz=None,
            reason_code="eeglab_external_size_invalid",
            reason=(
                "The referenced EEGLAB data file size is not aligned to "
                "float32 samples."
            ),
        )
    return replace(
        inspection,
        bound_known=True,
        reason_code="eeglab_external_header_bounded",
        reason=(
            "External EEGLAB signal reference, dtype, and shape/size were "
            "bounded from MAT metadata and the referenced data file."
        ),
    )


def _resolve_external_reference(
    set_path: Path,
    reference: str,
) -> tuple[Path | None, str]:
    normalized = reference.strip().strip("\x00").replace("\\", "/")
    windows_path = PureWindowsPath(normalized)
    relative = Path(normalized)
    if not normalized or windows_path.drive or relative.is_absolute():
        return None, "The external EEGLAB data reference must be a relative path."
    if relative.suffix.casefold() != ".fdt":
        return None, "The external EEGLAB data reference is not an .fdt file."
    if not {"", ".", ".."}.isdisjoint(relative.parts):
        return None, "The external EEGLAB data reference contains an unsafe path."

    root = set_path.parent.resolve()
    bids_index = current_bids_dataset_index_for_path(set_path)
    if bids_index is not None and bids_index.contains_recording(set_path):
        if len(relative.parts) != 1:
            return (
                None,
                "The indexed BIDS external EEGLAB data reference must be in the "
                "recording directory.",
            )
        indexed = bids_index.indexed_file_in_recording_directory(set_path, relative)
        if indexed is None:
            return (
                None,
                "The external EEGLAB data reference was not listed in the BIDS "
                "dataset index.",
            )
        return Path(indexed), ""
    return _resolve_local_fdt(root, relative)


def _resolve_local_fdt(root: Path, relative: Path) -> tuple[Path | None, str]:
    """Outside indexed recordings, allow nested files but reject leaf symlinks."""
    try:
        current = match_dependency_path(root, relative, use_native_lookup=False)
    except OSError:
        return None, "The external EEGLAB data reference could not be resolved."
    if current is None:
        return None, "The external EEGLAB data reference was not found uniquely."
    try:
        resolved = current.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError):
        return None, "The external EEGLAB data reference escapes the SET folder."
    if current.is_symlink() or not resolved.is_file():
        return None, "The external EEGLAB data reference is not a regular file."
    return resolved, ""


def _mat_v5_endian(header: bytes) -> str:
    if len(header) != MAT_FILE_HEADER_BYTES:
        raise _MatHeaderError("MATLAB file header is truncated.")
    marker = header[126:128]
    if marker == b"IM":
        return "<"
    if marker == b"MI":
        return ">"
    raise _MatHeaderUnsupportedError("The EEGLAB file is not a supported MAT v5 file.")


def _read_tag(reader: _FileReader | _ZlibReader, endian: str) -> _Tag:
    raw = reader.read(8)
    small_type, small_nbytes = struct.unpack(f"{endian}HH", raw[:4])
    if small_nbytes:
        if small_nbytes > 4:
            raise _MatHeaderError("Invalid MATLAB small-data element size.")
        return _Tag(
            type_code=int(small_type),
            nbytes=int(small_nbytes),
            inline_data=raw[4 : 4 + small_nbytes],
        )
    type_code, nbytes = struct.unpack(f"{endian}II", raw)
    if type_code <= 0 or nbytes < 0:
        raise _MatHeaderError("Invalid MATLAB element tag.")
    return _Tag(type_code=int(type_code), nbytes=int(nbytes))


def _require_matrix_tag(tag: _Tag) -> None:
    if tag.type_code != _MI_MATRIX or tag.inline_data is not None:
        raise _MatHeaderError("Compressed MATLAB element does not contain a matrix.")


def _read_small_element(
    reader: _FileReader | _ZlibReader,
    endian: str,
    *,
    maximum: int,
) -> bytes:
    tag = _read_tag(reader, endian)
    return _read_payload(reader, tag, maximum=maximum)


def _read_payload(
    reader: _FileReader | _ZlibReader,
    tag: _Tag,
    *,
    maximum: int,
) -> bytes:
    if tag.nbytes > maximum:
        raise _MatHeaderBudgetError(
            f"MATLAB header value exceeds the {maximum}-byte read limit."
        )
    if tag.inline_data is not None:
        return tag.inline_data
    payload = reader.read(tag.nbytes)
    reader.skip(_padding(tag.nbytes))
    return payload


def _read_dimensions(
    reader: _FileReader | _ZlibReader,
    endian: str,
) -> tuple[int, ...]:
    payload = _read_small_element(reader, endian, maximum=128)
    if not payload or len(payload) % 4:
        raise _MatHeaderError("MATLAB dimensions are malformed.")
    values = struct.unpack(f"{endian}{len(payload) // 4}i", payload)
    if any(value < 0 for value in values):
        raise _MatHeaderError("MATLAB dimensions contain a negative size.")
    return tuple(int(value) for value in values)


def _read_char_payload(
    reader: _FileReader | _ZlibReader,
    tag: _Tag,
    *,
    endian: str,
) -> str:
    payload = _read_payload(reader, tag, maximum=MAT_REFERENCE_MAX_BYTES)
    if tag.type_code in {_MI_INT8, _MI_UINT8, _MI_UTF8}:
        return payload.decode("utf-8", errors="strict")
    if tag.type_code in {_MI_INT16, _MI_UINT16, _MI_UTF16}:
        encoding = "utf-16-le" if endian == "<" else "utf-16-be"
        return payload.decode(encoding, errors="strict")
    if tag.type_code in {_MI_INT32, _MI_UINT32, _MI_UTF32}:
        encoding = "utf-32-le" if endian == "<" else "utf-32-be"
        return payload.decode(encoding, errors="strict")
    raise _MatHeaderUnsupportedError(
        f"Unsupported MATLAB character encoding type {tag.type_code}."
    )


def _positive_integral_scalar(value: float) -> int | None:
    if not math.isfinite(value) or value <= 0 or not value.is_integer():
        return None
    return int(value)


def _decode_name(payload: bytes) -> str:
    return payload.split(b"\x00", 1)[0].decode("latin1", errors="strict").strip()


def _skip_to(reader: _FileReader | _ZlibReader, end: int) -> None:
    remaining = end - reader.tell()
    if remaining < 0:
        raise _MatHeaderError("MATLAB matrix parser exceeded its declared size.")
    reader.skip(remaining)


def _padding(nbytes: int) -> int:
    return (-nbytes) % 8
