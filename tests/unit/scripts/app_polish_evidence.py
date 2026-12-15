"""App-polish capture fixtures shared by UI and CI consumer tests."""


def stable_frame_readiness(region: str) -> dict[str, object]:
    return {
        "consecutive_complete_frames": 2,
        "stable": True,
        "max_changed_pixel_ratio": 0.0,
        "required_regions": [region],
        "reference_validated": True,
        "reference_comparison_count": 1,
        "minimum_reference_edge_recall": 1.0,
        "maximum_reference_changed_pixel_ratio": 0.0,
        "reference_regions": [
            {
                "surface_name": region,
                "bounds": [0, 0, 12, 10],
                "minimum_required_edge_recall": 0.42,
                "maximum_allowed_changed_pixel_ratio": 0.55,
                "maximum_allowed_missing_detail_tile_ratio": 0.35,
                "minimum_reference_edge_pixels": 4,
                "edge_recall": 1.0,
                "changed_pixel_ratio": 0.0,
                "reference_edge_pixels": 12,
                "detail_tile_count": 1,
                "missing_detail_tile_ratio": 0.0,
            }
        ],
        "capture_method": "QWidget.grab",
    }
