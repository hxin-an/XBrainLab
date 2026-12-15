"""Check how the illustration partitions the visible grid after selection."""

import pytest

from tests.unit.ui.data_split_test_support import dialog_context_kwargs, split_context
from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
    DataSplittingDialog,
    DrawColor,
)


@pytest.mark.parametrize(
    ("training", "test", "validation", "expected"),
    [
        ("Full Data", "By Trial", "By Trial", ["TVX TVX TVX"] * 3),
        ("Full Data", "By Session", "By Trial", ["TTV TTV XXX"] * 3),
        (
            "Full Data",
            "By Subject",
            "By Session",
            ["TTT TTT VVV"] * 2 + ["XXX XXX XXX"],
        ),
        (
            "Full Data",
            "By Subject",
            "By Subject",
            ["TTT TTT TTT", "VVV VVV VVV", "XXX XXX XXX"],
        ),
        (
            "Individual",
            "By Session",
            "By Session",
            ["TTT VVV XXX", "... ... ...", "... ... ..."],
        ),
        (
            "Individual",
            "By Trial",
            "Disable",
            ["TTX TTX TTX", "... ... ...", "... ... ..."],
        ),
    ],
)
def test_split_grid_colors(qtbot, training, test, validation, expected):
    dialog = DataSplittingDialog(
        None,
        **dialog_context_kwargs(
            context=split_context(subject_count=3, session_count=3)
        ),
    )
    qtbot.addWidget(dialog)
    for combo, choice in (
        (dialog.train_type_combo, training),
        (dialog.test_combo, test),
        (dialog.val_combo, validation),
    ):
        assert combo is not None
        combo.setCurrentText(choice)
        assert combo.currentText() == choice
    canvas = dialog.canvas
    assert canvas is not None
    canvas.resize(463, 290)
    image = canvas.grab().toImage()
    scale = image.devicePixelRatio()
    width = (canvas.width() - 100) / 3
    height = (canvas.height() - 50) / 3
    colors = {
        "T": DrawColor.TRAIN.value.name(),
        "V": DrawColor.VAL.value.name(),
        "X": DrawColor.TEST.value.name(),
        ".": "#181a1d",
    }
    for y, row in enumerate(expected):
        for x, cell in enumerate(row.split()):
            for offset, symbol in zip((0.5, 0.72, 0.9), cell, strict=True):
                pixel = image.pixelColor(
                    round((50 + (x + offset) * width) * scale),
                    round((20 + (y + 0.5) * height) * scale),
                )
                assert pixel.name() == colors[symbol]
