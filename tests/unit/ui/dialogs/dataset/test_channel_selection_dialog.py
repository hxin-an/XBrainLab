from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialogButtonBox

from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.dialogs.dataset.channel_selection_dialog import (
    ChannelSelectionDialog,
)


def _channels(count: int) -> list[str]:
    return [
        f"EEG channel with a long display name {index:03d}" for index in range(count)
    ]


def _buttons(dialog: ChannelSelectionDialog):
    box = dialog.findChild(QDialogButtonBox)
    assert box is not None
    ok = box.button(QDialogButtonBox.StandardButton.Ok)
    cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
    assert ok is not None and cancel is not None
    return box, ok, cancel


def test_channel_selection_dialog_uses_current_dialog_hierarchy(qtbot) -> None:
    dialog = ChannelSelectionDialog(None, _channels(64))
    qtbot.addWidget(dialog)
    dialog.show()

    layout = dialog.layout()
    assert layout is not None and dialog.list_widget is not None
    assert dialog.btn_all is not None and dialog.btn_none is not None
    margins = layout.contentsMargins()
    button_box, ok_button, cancel_button = _buttons(dialog)

    assert dialog.objectName() == "ChannelSelectionDialog"
    assert dialog.width() >= 460
    assert dialog.height() >= 480
    assert (margins.left(), margins.top(), margins.right(), margins.bottom()) == (
        20,
        18,
        20,
        16,
    )
    assert layout.spacing() == 10
    assert dialog.search_bar.objectName() == "ChannelSearchInput"
    assert dialog.list_widget.objectName() == "ChannelSelectionList"
    assert dialog.btn_all.objectName() == "SecondaryDialogButton"
    assert dialog.btn_none.objectName() == "SecondaryDialogButton"
    assert ok_button.objectName() == "PrimaryConfirmButton"
    assert cancel_button.objectName() == "SecondaryDialogButton"
    assert button_box.layoutDirection() is Qt.LayoutDirection.LeftToRight
    assert cancel_button.geometry().right() < ok_button.geometry().left()
    assert button_box.geometry().right() == (
        dialog.contentsRect().right() - margins.right()
    )


def test_channel_selection_dialog_keeps_footer_and_list_usable_when_narrow(
    qtbot,
) -> None:
    dialog = ChannelSelectionDialog(None, _channels(128))
    qtbot.addWidget(dialog)
    dialog.resize(432, 552)
    dialog.show()
    channels = dialog.list_widget
    assert channels is not None
    vertical, horizontal = channels.verticalScrollBar(), channels.horizontalScrollBar()
    assert vertical is not None and horizontal is not None
    qtbot.waitUntil(lambda: vertical.maximum() > 0)
    button_box, ok_button, cancel_button = _buttons(dialog)
    assert dialog.minimumSizeHint().width() <= 432
    assert channels.horizontalScrollBarPolicy() is (
        Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    )
    assert horizontal.maximum() == 0
    assert button_box.isVisible()
    assert button_box.geometry().bottom() <= dialog.contentsRect().bottom()
    assert cancel_button.geometry().right() < ok_button.geometry().left()


def test_channel_selection_behavior_and_copy_are_unchanged(qtbot, modal_alerts) -> None:
    dialog = ChannelSelectionDialog(None, ["C3", "C4", "Cz"])
    qtbot.addWidget(dialog)
    _, ok, cancel = _buttons(dialog)
    channels = dialog.list_widget
    assert channels is not None and channels.count() == 3
    assert dialog.btn_all is not None and dialog.btn_none is not None
    assert dialog.search_bar.placeholderText() == "Search channels..."
    assert ok.text() == "OK"
    assert cancel.text() == "Cancel"

    items = []
    for index in range(channels.count()):
        item = channels.item(index)
        assert item is not None and item.checkState() is Qt.CheckState.Checked
        items.append(item)
    dialog.search_bar.setText("c3")
    assert [item.isHidden() for item in items] == [False, True, True]

    dialog.btn_none.click()
    assert all(item.checkState() is Qt.CheckState.Unchecked for item in items)
    ok.click()
    assert modal_alerts == [
        (
            dialog,
            AlertSeverity.WARNING,
            "Warning",
            "Please select at least one channel.",
        )
    ]

    dialog.btn_all.click()
    ok.click()
    assert dialog.result() == dialog.DialogCode.Accepted
    assert dialog.get_result() == ["C3", "C4", "Cz"]
