"""Read-only numeric array storage for application render publications."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from io import BytesIO
from math import prod
from typing import Any

import numpy as np

from .owned_work import owned_work_checkpoint


def readonly_array(value: Any, *, field_name: str = "Render array") -> np.ndarray:
    """Return a new array header over immutable C-order bytes."""
    array = np.asarray(value)
    if array.dtype.hasobject:
        raise TypeError(f"{field_name} must not contain Python objects")
    base = array.base
    if type(base) is bytes and array.flags.c_contiguous and array.nbytes == len(base):
        backing = base
    else:
        backing = array.tobytes(order="C")
    return np.ndarray(array.shape, dtype=array.dtype, buffer=backing)


def immutable_blocks(
    shape: tuple[int, ...], dtype: np.dtype, blocks: Iterable[np.ndarray]
) -> np.ndarray:
    """Write contiguous numeric blocks directly into final read-only storage."""
    if dtype.hasobject:
        raise TypeError("Saliency arrays must not contain Python objects")
    with BytesIO() as storage:
        byte_count = prod(shape) * dtype.itemsize
        if byte_count:
            storage.seek(byte_count - 1)
            storage.write(b"\0")
            storage.seek(0)
        for block in blocks:
            storage.write(np.ascontiguousarray(block, dtype=dtype).data)
        if storage.tell() != byte_count:
            raise ValueError("Saliency values do not match the expected shape")
        return np.ndarray(shape, dtype=dtype, buffer=storage.getvalue())


def readonly_concatenate(
    arrays: tuple[np.ndarray, ...], *, scale: float | None = None, fold_stage: str = ""
) -> np.ndarray:
    """Pool or normalize rows without a second full-size payload."""
    dtype = np.result_type(*(array.dtype for array in arrays))
    if scale is not None and not np.issubdtype(dtype, np.floating):
        dtype = np.dtype(np.float64)
    shape = arrays[0].shape
    if scale is None or len(arrays) > 1:
        if not shape or any(a.shape[1:] != shape[1:] or not a.ndim for a in arrays):
            raise ValueError(
                "Cross-fold saliency arrays must share channel and time axes"
            )
        shape = (sum(array.shape[0] for array in arrays), *shape[1:])

    divisor = None if scale is None else np.asarray(scale, dtype=dtype)

    def blocks() -> Iterator[np.ndarray]:
        for index, array in enumerate(arrays):
            if fold_stage:
                owned_work_checkpoint(fold_stage, completed=index, total=len(arrays))
            for block in np.nditer(
                array,
                flags=["external_loop", "buffered", "zerosize_ok"],
                order="C",
                op_dtypes=[dtype],
                casting="safe",
                buffersize=65536,
            ):
                yield (
                    np.asarray(block) if divisor is None else np.divide(block, divisor)
                )
            if fold_stage:
                owned_work_checkpoint(
                    fold_stage, completed=index + 1, total=len(arrays)
                )

    return immutable_blocks(shape, dtype, blocks())
