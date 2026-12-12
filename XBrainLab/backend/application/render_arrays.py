"""Read-only numeric array storage for application render publications."""

from __future__ import annotations

from typing import Any

import numpy as np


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
