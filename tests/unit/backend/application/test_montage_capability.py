from __future__ import annotations

import inspect

from XBrainLab.backend.application import montage_capability
from XBrainLab.backend.application.montage_capability import (
    montage_geometry_capabilities,
    project_montage_geometry,
    review_montage_layout,
)


def test_generic_montage_policy_does_not_depend_on_bids_parser() -> None:
    source = inspect.getsource(montage_capability)

    assert "bids_montage_preparation" not in source


def test_rank_policy_distinguishes_topographic_and_three_dimensional_geometry() -> None:
    planar = ((-1.0, 1.0, 0.0), (1.0, 1.0, 0.0), (0.0, -1.0, 0.0))
    spatial = (*planar, (0.0, 0.0, 1.0))

    assert montage_geometry_capabilities(
        planar,
        coordinate_dimension=2,
    ) == (True, False)
    assert montage_geometry_capabilities(
        spatial,
        coordinate_dimension=3,
    ) == (True, True)

    projection = project_montage_geometry(
        spatial,
        coordinate_dimension=3,
    )
    assert projection.positions == spatial
    assert projection.supports_view("topographic_map") is True
    assert projection.supports_view("three_dimensional") is True


def test_layout_policy_requires_complete_unique_mapping_and_topographic_geometry() -> (
    None
):
    selected = ("C3", "Cz", "C4")
    positions = ((-1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (1.0, 0.0, 0.0))

    def review(channels=selected, electrodes=selected, rows=positions):
        return review_montage_layout(
            selected, channels, electrodes, rows, valid_electrodes=selected
        )

    partial = ("C3", "C4")
    assert review(partial, partial, positions[::2]) == (
        (),
        (("Cz", "Choose an electrode."),),
    )
    assert review(electrodes=("C3", "C3", "C4")) == (
        (),
        (
            ("C3", "Each electrode can be used once."),
            ("Cz", "Each electrode can be used once."),
        ),
    )
    assert review(rows=(positions[0], (0, 0, 0), positions[2])) == (
        (),
        ((None, "Mapped positions do not support a topographic map."),),
    )
    assert review(rows=map(iter, positions)) == (positions, ())
