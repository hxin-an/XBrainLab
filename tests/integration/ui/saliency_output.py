"""Inspect the numeric data on a real Matplotlib or VTK saliency view."""

import numpy as np


def has_finite_saliency(view) -> bool:
    scene = getattr(view, "_saliency_scene", None)
    if scene is not None and view.scene_ready:
        arrays = [scene.engine.saliency_cap["scalars"]]
    else:
        figure = getattr(view, "fig", None)
        if figure is None:
            return False
        # Every saliency plot uses an image for EEG values. A colorbar alone
        # must not pass. MNE legitimately masks pixels outside the scalp.
        arrays = [image.get_array() for axis in figure.axes for image in axis.images]
    return bool(arrays) and all(
        values.size > 0 and np.isfinite(values).all()
        for values in (np.ma.compressed(array) for array in arrays)
    )
