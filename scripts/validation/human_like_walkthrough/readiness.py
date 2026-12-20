"""Pixel-level readiness checks shared by product UI evidence captures."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

import numpy as np
from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat
from PIL.ImageFile import ImageFile

from scripts.dev.evidence_io import same_json

MAX_CHANGED_PIXEL_RATIO = 0.12


@contextmanager
def open_frame(source: Path | ImageFile) -> Iterator[ImageFile]:
    """Borrow a decoded frame for nested probes, or open one for standalone checks."""
    if isinstance(source, Path):
        with Image.open(source) as image:
            yield image
    else:
        yield source


def _frame_is_nonblank(image: Image.Image) -> bool:
    histogram = image.convert("L").histogram()
    visible_ratio = sum(histogram[90:]) / (image.width * image.height)
    contrast = float(ImageStat.Stat(histogram).stddev[0])
    return visible_ratio >= 0.001 and contrast >= 2.0


def is_nearly_black(path: Path | ImageFile) -> bool:
    """Check visible content in a freshly captured walkthrough frame."""
    with open_frame(path) as image:
        return not _frame_is_nonblank(image)


def png_frame_is_nonblank(image: Image.Image) -> bool:
    """Check the format and painted content of a decoded walkthrough PNG."""
    if image.format != "PNG":
        raise ValueError(f"expected PNG content, received {image.format or 'unknown'}")
    return _frame_is_nonblank(image)


def _capture_region(
    screenshot: Path | ImageFile, bounds: tuple[int, int, int, int]
) -> tuple[Image.Image, tuple[int, int, int, int], str]:
    """Reuse the same decoded frame across all control probes in a capture."""
    with open_frame(screenshot) as frame:
        clipped = _clamped_bounds(frame.size, bounds)
        return (
            frame.crop(clipped).convert("RGB"),
            clipped,
            Path(str(frame.filename)).name,
        )


def assert_region_has_no_unpainted_block(
    screenshot: Path | ImageFile,
    bounds: tuple[int, int, int, int],
    *,
    surface_name: str,
    max_black_ratio: float = 0.14,
) -> None:
    """Reject pure-black backing-store gaps inside a required product region."""
    region, _, filename = _capture_region(screenshot, bounds)
    if region.width <= 0 or region.height <= 0:
        raise RuntimeError(f"{surface_name} required region is outside {filename}.")

    dark = np.asarray(_brightest_channel(region)) <= 5
    size = max(min(24, region.width, region.height), 8)
    counts = _tile_counts(dark, size)
    black_ratio = int(counts.sum()) / (region.width * region.height)
    # Only complete tiles count as backing-store gaps. Include the fringe in the ratio.
    full = counts[: region.height // size, : region.width // size]
    if black_ratio > max_black_ratio or np.any(full >= size * size * 0.98):
        raise RuntimeError(
            f"{surface_name} contains an unpainted block in {filename} "
            f"({black_ratio:.1%} pure black)."
        )


_Observation = TypeVar("_Observation")


def capture_stable_pair(
    output: Path,
    capture: Callable[[Path, int], _Observation],
    *,
    on_failure: Callable[[], None] | None = None,
    attempts: int = 3,
) -> tuple[float, _Observation]:
    """Retry the whole pair and return only the retained frame's observations."""
    first = output.with_name(f".{output.stem}-frame-1.png")
    attempt = 0
    while True:
        try:
            capture(first, attempt)
            observed = capture(output, attempt)
            return assert_consecutive_complete_frames(first, output), observed
        except RuntimeError:
            if on_failure is not None:
                on_failure()
            attempt += 1
            if attempt >= attempts:
                raise
        finally:
            first.unlink(missing_ok=True)


def assert_consecutive_complete_frames(
    first: Path,
    second: Path,
    *,
    max_changed_pixel_ratio: float = MAX_CHANGED_PIXEL_RATIO,
) -> float:
    """Require two complete captures to settle without a large repaint transition."""
    with Image.open(first) as first_source, Image.open(second) as second_source:
        first_image = first_source.convert("RGB")
        second_image = second_source.convert("RGB")
        if first_image.size != second_image.size:
            raise RuntimeError(
                "Capture consecutive complete frames changed dimensions."
            )
        difference = ImageChops.difference(first_image, second_image)
        histogram = _brightest_channel(difference).histogram()
        changed = sum(histogram[19:])
        pixel_count = max(first_image.width * first_image.height, 1)
    changed_ratio = changed / pixel_count
    if changed_ratio > max_changed_pixel_ratio:
        raise RuntimeError(
            "Capture did not produce consecutive complete frames "
            f"({changed_ratio:.1%} of pixels changed)."
        )
    return changed_ratio


def assert_region_matches_reference(
    screenshot: Path | ImageFile,
    bounds: tuple[int, int, int, int],
    reference: Path | Image.Image,
    *,
    surface_name: str,
    minimum_edge_recall: float = 0.42,
    maximum_changed_pixel_ratio: float = 0.55,
    content_inset: int = 3,
) -> dict[str, object]:
    """Require a screenshot crop to retain a settled live reference render.

    The comparison is intentionally image-based. It checks spatial edge recall,
    local detail tiles, and broad pixel drift, so a theme-colored rectangle
    cannot replace labels, buttons, tables, or activity content.
    """
    observed, clipped, filename = _capture_region(screenshot, bounds)
    expected = _reference_image(reference)
    if observed.width <= 0 or observed.height <= 0:
        raise RuntimeError(f"{surface_name} reference region is outside {filename}.")
    if expected.width <= 0 or expected.height <= 0:
        raise RuntimeError(f"{surface_name} live reference render is empty.")
    if expected.size != observed.size:
        expected = expected.resize(observed.size, Image.Resampling.LANCZOS)

    inset = max(
        min(
            int(content_inset),
            (observed.width - 1) // 4,
            (observed.height - 1) // 4,
        ),
        0,
    )
    if inset:
        crop_box = (
            inset,
            inset,
            observed.width - inset,
            observed.height - inset,
        )
        observed = observed.crop(crop_box)
        expected = expected.crop(crop_box)

    minimum_reference_edge_pixels = 4
    metrics = _reference_match_metrics(expected, observed)
    if int(metrics["reference_edge_pixels"]) < minimum_reference_edge_pixels:
        raise RuntimeError(
            f"{surface_name} live reference render has no machine-checkable detail."
        )
    if (
        float(metrics["edge_recall"]) < minimum_edge_recall
        or float(metrics["missing_detail_tile_ratio"]) > 0.35
        or float(metrics["changed_pixel_ratio"]) > maximum_changed_pixel_ratio
    ):
        raise RuntimeError(
            f"{surface_name} does not match its settled live reference render in "
            f"{filename} (edge recall {metrics['edge_recall']:.1%}, "
            f"missing detail tiles {metrics['missing_detail_tile_ratio']:.1%}, "
            f"changed pixels {metrics['changed_pixel_ratio']:.1%})."
        )
    return {
        "surface_name": surface_name,
        "bounds": list(clipped),
        "minimum_required_edge_recall": float(minimum_edge_recall),
        "maximum_allowed_changed_pixel_ratio": float(maximum_changed_pixel_ratio),
        "maximum_allowed_missing_detail_tile_ratio": 0.35,
        "minimum_reference_edge_pixels": minimum_reference_edge_pixels,
        **metrics,
    }


def frame_readiness_payload(
    *,
    changed_pixel_ratio: float,
    required_regions: list[str],
    reference_matches: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, object]:
    """Return the machine-readable contract recorded beside one screenshot."""
    matches = [dict(match) for match in reference_matches or ()]
    edge_recalls = [
        float(match["edge_recall"]) for match in matches if "edge_recall" in match
    ]
    changed_ratios = [
        float(match["changed_pixel_ratio"])
        for match in matches
        if "changed_pixel_ratio" in match
    ]
    return {
        "consecutive_complete_frames": 2,
        "stable": True,
        "max_changed_pixel_ratio": round(float(changed_pixel_ratio), 6),
        "required_regions": list(dict.fromkeys(required_regions)),
        "reference_validated": bool(matches),
        "reference_comparison_count": len(matches),
        "minimum_reference_edge_recall": (
            round(min(edge_recalls), 6) if edge_recalls else 0.0
        ),
        "maximum_reference_changed_pixel_ratio": (
            round(max(changed_ratios), 6) if changed_ratios else 0.0
        ),
        "reference_regions": matches,
    }


def frame_readiness_failure(frame: object, *, references: bool) -> str:
    """Rebuild the frame summary from the saved measurements on both capture paths."""
    if not isinstance(frame, dict):
        return "frame readiness is missing"
    required = frame.get("required_regions")
    if (
        not isinstance(required, list)
        or not required
        or not all(isinstance(name, str) and name.strip() for name in required)
    ):
        return "frame readiness has no required regions"
    ratio = frame.get("max_changed_pixel_ratio")
    if type(ratio) not in (float, int) or not 0 <= ratio <= MAX_CHANGED_PIXEL_RATIO:
        return "frame readiness pixel ratio is out of bounds"

    regions = frame.get("reference_regions")
    if not isinstance(regions, list) or bool(regions) != references:
        return "frame readiness reference evidence does not match the capture method"
    if not all(isinstance(region, dict) for region in regions):
        return "frame readiness reference regions are invalid"
    try:
        expected = frame_readiness_payload(
            changed_pixel_ratio=ratio,
            required_regions=required,
            reference_matches=regions,
        )
    except (TypeError, ValueError, OverflowError):
        return "frame readiness reference region metrics are invalid"
    for key, value in expected.items():
        if not same_json(frame.get(key), value):
            return f"frame readiness summary disagrees with the measurements for {key}"
    return ""


def _tile_counts(mask: np.ndarray, size: int) -> np.ndarray:
    """Count white mask pixels per tile, retaining partial rows and columns."""
    height, width = mask.shape
    rows = np.add.reduceat(mask, np.arange(0, width, size), axis=1, dtype=np.int32)
    return np.add.reduceat(rows, np.arange(0, height, size), axis=0)


def _clamped_bounds(
    size: tuple[int, int],
    bounds: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    width, height = size
    left, top, right, bottom = bounds
    return (
        max(min(int(left), width), 0),
        max(min(int(top), height), 0),
        max(min(int(right), width), 0),
        max(min(int(bottom), height), 0),
    )


def _reference_image(reference: Path | Image.Image) -> Image.Image:
    if isinstance(reference, Path):
        with Image.open(reference) as source:
            return source.convert("RGB")
    return reference if reference.mode == "RGB" else reference.convert("RGB")


def _reference_match_metrics(
    expected: Image.Image,
    observed: Image.Image,
) -> dict[str, float | int]:
    expected_gray = ImageOps.grayscale(expected)
    observed_gray = ImageOps.grayscale(observed)
    expected_edges = _edge_mask(expected_gray)
    observed_edges = _edge_mask(observed_gray)
    observed_nearby = np.asarray(
        Image.fromarray(observed_edges).filter(ImageFilter.MaxFilter(5))
    )

    size = max(min(48, expected.width, expected.height), 12)
    reference = _tile_counts(expected_edges, size)
    matched = _tile_counts(expected_edges & observed_nearby, size)
    reference_edge_pixels = int(reference.sum())
    edge_recall = int(matched.sum()) / max(reference_edge_pixels, 1)
    detailed = reference >= 8
    detail_tiles = np.count_nonzero(detailed)
    missing_tiles = np.count_nonzero(detailed & (matched * 4 < reference))

    difference = ImageChops.difference(expected, observed).convert("L")
    changed_pixels = sum(difference.histogram()[25:])
    pixel_count = max(expected.width * expected.height, 1)
    changed_ratio = changed_pixels / pixel_count

    if detail_tiles == 0 and reference_edge_pixels:
        # A compact glyph (for example a Windows-rendered em dash) can have
        # fewer than eight edge pixels. Check its whole region as one detail
        # tile rather than returning a vacuous zero-tile success. The caller's
        # minimum edge count and global recall thresholds still apply.
        detail_tiles = 1
        missing_tiles = int(edge_recall < 0.25)
    missing_tile_ratio = missing_tiles / max(detail_tiles, 1)
    return {
        "edge_recall": float(edge_recall),
        "changed_pixel_ratio": float(changed_ratio),
        "reference_edge_pixels": int(reference_edge_pixels),
        "detail_tile_count": int(detail_tiles),
        "missing_detail_tile_ratio": float(missing_tile_ratio),
    }


def _edge_mask(image: Image.Image) -> np.ndarray:
    mask = np.asarray(image.filter(ImageFilter.FIND_EDGES)) >= 18
    if image.width > 4 and image.height > 4:
        mask[:2, :] = mask[-2:, :] = False
        mask[:, :2] = mask[:, -2:] = False
    return mask


def _brightest_channel(rgb: Image.Image) -> Image.Image:
    """Return max(R, G, B) for each pixel using Pillow's native image operations."""
    red, green, blue = rgb.split()
    return ImageChops.lighter(ImageChops.lighter(red, green), blue)
