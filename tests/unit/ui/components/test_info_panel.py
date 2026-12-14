import ast
from dataclasses import replace
from pathlib import Path

import pytest
from PyQt6.QtCore import QRect, Qt
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QVBoxLayout, QWidget

from tests.summary_data import EXPECTED_SUMMARY_LABELS
from tests.unit.ui.panel_support import table_item
from tests.unit.ui.publication_support import detached_publication
from XBrainLab.ui.components.info_panel import AggregateInfoPanel, SidebarScrollArea
from XBrainLab.ui.components.info_panel_service import InfoPanelService, summary_values
from XBrainLab.ui.styles.theme import Theme


def test_sidebar_scroll_surface_keeps_the_shared_sidebar_background(qtbot):
    area = SidebarScrollArea()
    qtbot.addWidget(area)

    expected = Theme.BACKGROUND_MID.lower()
    viewport = area.viewport()
    assert viewport is not None
    assert expected in viewport.styleSheet().lower()
    assert expected in area.content.styleSheet().lower()


def _detached_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "subject": "Sub1",
        "session": "Ses1",
        "epochs_length": 0,
        "is_raw": True,
        "event": {"labels": ["EventA"], "count": 7},
        "n_channels": 32,
        "sampling_frequency": 250.0,
        "epoch_duration_samples": None,
        "tmin": None,
        "highpass": 0.5,
        "lowpass": 40.0,
    }
    row.update(overrides)
    return row


@pytest.fixture
def panel(qtbot):
    panel = AggregateInfoPanel(None)
    qtbot.addWidget(panel)
    return panel


def _viewport(table):
    viewport = table.viewport()
    assert viewport is not None
    return viewport


def _assert_no_horizontal_scroll(area):
    scrollbar = area.horizontalScrollBar()
    assert scrollbar is not None and scrollbar.maximum() == 0


def _column(panel, column):
    return tuple(
        table_item(panel.table, row, column).text()
        for row in range(panel.table.rowCount())
    )


def _value(panel, name):
    return table_item(panel.table, panel.row_map[name], 1).text()


def test_init(panel):
    assert panel.title() == "Data Summary"
    assert panel.table.rowCount() == 13  # 13 keys
    assert panel.table.isHidden() is False
    assert _column(panel, 1) == ("-",) * panel.table.rowCount()
    assert panel.table.textElideMode() is Qt.TextElideMode.ElideRight
    assert panel.table.wordWrap() is True
    assert _column(panel, 0) == EXPECTED_SUMMARY_LABELS


def test_empty_summary_keeps_fixed_table_skeleton_at_compact_high_dpi_width(
    qtbot, panel
):
    font = panel.font()
    font.setPointSize(max(14, font.pointSize() + 4))
    panel.setFont(font)
    panel.resize(220, 180)
    panel.show()
    qtbot.wait(0)

    assert panel.table.isVisibleTo(panel)
    assert all(
        not panel.table.isRowHidden(row) for row in range(panel.table.rowCount())
    )
    vertical_scrollbar = panel.table.verticalScrollBar()
    assert vertical_scrollbar is not None
    assert vertical_scrollbar.maximum() == 0


def test_info_panel_rows_fit_without_vertical_clipping(qtbot, panel):
    data = _detached_row(
        epochs_length=10,
        is_raw=False,
        event={"labels": ["left", "right"], "count": 10},
        n_channels=8,
        sampling_frequency=100.0,
        epoch_duration_samples=100,
        tmin=-0.2,
    )
    panel.render_summary(summary_values([data]))

    panel.resize(240, 340)
    panel.show()
    qtbot.wait(0)

    scrollbar = panel.table.verticalScrollBar()
    assert scrollbar is not None
    assert scrollbar.maximum() == 0
    last_row = panel.row_map["Training classes"]
    item = table_item(panel.table, last_row, 0)
    viewport = _viewport(panel.table)
    assert panel.table.visualItemRect(item).bottom() <= viewport.height()


def _epoch_summary(session: str | None):
    row = _detached_row(
        subject="subject-01",
        session=session,
        epochs_length=288,
        is_raw=False,
        event={"labels": ["left", "right"], "count": 288},
        n_channels=22,
        epoch_duration_samples=300,
        tmin=-0.2,
        highpass=1.0,
    )
    return summary_values([row])


def test_info_panel_balances_key_and_value_columns_at_sidebar_width(qtbot, panel):
    panel.render_summary(_epoch_summary("session-01"))

    panel.resize(240, 340)
    panel.show()
    qtbot.wait(0)

    key_items = [
        table_item(panel.table, row, 0) for row in range(panel.table.rowCount())
    ]
    minimum_value_width = max(
        panel.table.fontMetrics().horizontalAdvance(
            table_item(panel.table, row, 1).text()
        )
        for row in range(panel.table.rowCount())
        if not panel.table.isRowHidden(row)
    )
    minimum_value_width += 16
    viewport = _viewport(panel.table)
    assert panel.table.columnWidth(0) <= viewport.width() - minimum_value_width
    assert all(item.toolTip() == item.text() for item in key_items)
    epoch_length_item = table_item(panel.table, panel.row_map["EEG epoch duration"], 0)
    epoch_rect = panel.table.visualItemRect(epoch_length_item)
    assert viewport.rect().contains(epoch_rect)
    assert epoch_length_item.toolTip() == epoch_length_item.text()


def test_info_panel_prioritizes_readable_keys_when_both_columns_fit(qtbot, panel):
    font = panel.font()
    font.setPointSize(10)
    panel.setFont(font)
    panel.table.setFont(font)
    panel.render_summary(
        summary_values(
            [
                {
                    "subject": "subject-01",
                    "session": "session-01",
                    "epochs_length": 10,
                    "is_raw": False,
                    "event": {"labels": ["left", "right"], "count": 10},
                    "n_channels": 4,
                    "sampling_frequency": 128.0,
                    "epoch_duration_samples": 66,
                    "tmin": 0.0,
                    "highpass": 4.0,
                    "lowpass": 40.0,
                }
            ]
        )
    )
    panel.resize(197, 340)
    panel.show()
    qtbot.wait(0)

    row = panel.row_map["EEG epoch duration"]
    key_item = table_item(panel.table, row, 0)
    value_item = table_item(panel.table, row, 1)
    viewport = _viewport(panel.table)
    assert viewport.rect().contains(panel.table.visualItemRect(key_item))
    assert viewport.rect().contains(panel.table.visualItemRect(value_item))
    assert key_item.toolTip() == key_item.text()
    assert value_item.toolTip() == value_item.text()


@pytest.mark.parametrize(
    ("width", "height", "wide"), [(230, 520, False), (240, 720, True)]
)
def test_fixed_sidebar_fits_both_columns(qtbot, panel, width, height, wide):
    font = QFont(panel.table.font()) if wide else panel.font()
    if wide:
        font.setPointSizeF(max(font.pointSizeF(), 14.0))
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3.0)
    else:
        font.setPointSizeF(15.0)
    panel.setFont(font)
    panel.table.setFont(font)
    panel.render_summary(
        summary_values(
            [
                _detached_row(
                    epochs_length=120,
                    is_raw=False,
                    event={"labels": ["left", "right"], "count": 120},
                    n_channels=64,
                    sampling_frequency=250.0,
                    epoch_duration_samples=250,
                    tmin=-0.2,
                )
            ]
        )
    )
    panel.resize(width, height)
    panel.show()
    qtbot.wait(0)

    viewport = _viewport(panel.table)
    assert panel.table.columnWidth(0) > 0
    assert panel.table.columnWidth(1) > 0
    assert panel.table.columnWidth(0) + panel.table.columnWidth(1) == viewport.width()
    _assert_no_horizontal_scroll(panel.table)
    for row in range(panel.table.rowCount()):
        for column in range(panel.table.columnCount()):
            item = table_item(panel.table, row, column)
            assert item.toolTip() == item.text()


def test_info_panel_recomputes_columns_when_a_hidden_page_is_shown_again(qtbot):
    host = QWidget()
    qtbot.addWidget(host)
    host.resize(260, 720)
    layout = QVBoxLayout(host)
    layout.setContentsMargins(10, 10, 10, 10)

    panel = AggregateInfoPanel(host)
    layout.addWidget(panel)
    host.show()
    qtbot.wait(0)

    host.hide()
    panel.table.setColumnWidth(0, 20)
    host.show()
    qtbot.waitUntil(lambda: panel.table.columnWidth(0) > 20, timeout=1_000)

    assert _column(panel, 0) == EXPECTED_SUMMARY_LABELS
    viewport = _viewport(panel.table)
    assert panel.table.columnWidth(0) + panel.table.columnWidth(1) == viewport.width()
    _assert_no_horizontal_scroll(panel.table)


@pytest.mark.parametrize("host_kind", ["direct", "scroll"])
@pytest.mark.parametrize("sidebar_width", [250, 260, 320])
@pytest.mark.parametrize("font_scale", [1.0, 1.25, 1.5])
def test_info_panel_text_fits_shared_narrow_sidebar_layouts(
    qtbot,
    host_kind,
    sidebar_width,
    font_scale,
):
    host = QWidget()
    qtbot.addWidget(host)
    host.resize(sidebar_width, 720)
    host_layout = QVBoxLayout(host)
    host_layout.setContentsMargins(0, 0, 0, 0)

    panel = AggregateInfoPanel(None)
    font = panel.font()
    font.setPointSizeF(font.pointSizeF() * font_scale)
    panel.setFont(font)
    panel.table.setFont(font)

    scroll_area = None
    if host_kind == "scroll":
        scroll_area = SidebarScrollArea(host)
        scroll_area.content_layout.setContentsMargins(10, 10, 10, 10)
        scroll_area.content_layout.addWidget(panel)
        host_layout.addWidget(scroll_area)
    else:
        host_layout.setContentsMargins(10, 10, 10, 10)
        host_layout.addWidget(panel)

    panel.render_summary(_epoch_summary(None))
    host.show()
    qtbot.wait(0)

    assert not panel.table.isRowHidden(panel.row_map["Sessions"])
    assert _value(panel, "Sessions") == "-"
    _assert_no_horizontal_scroll(panel.table)
    if scroll_area is not None:
        _assert_no_horizontal_scroll(scroll_area)

    viewport = _viewport(panel.table)
    metrics = panel.table.fontMetrics()
    wrap_flags = (
        int(Qt.AlignmentFlag.AlignLeft)
        | int(Qt.AlignmentFlag.AlignTop)
        | int(Qt.TextFlag.TextWordWrap)
    )
    for row in range(panel.table.rowCount()):
        if panel.table.isRowHidden(row):
            continue
        for column in range(panel.table.columnCount()):
            item = table_item(panel.table, row, column)
            cell_rect = panel.table.visualItemRect(item)
            assert cell_rect.left() >= 0
            assert cell_rect.right() < viewport.width()
            text_rect = metrics.boundingRect(
                QRect(0, 0, max(1, cell_rect.width() - 8), 10_000),
                wrap_flags,
                item.text(),
            )
            available_width = max(1, cell_rect.width() - 8)
            if text_rect.width() > available_width:
                longest_token = max(
                    (metrics.horizontalAdvance(token) for token in item.text().split()),
                    default=0,
                )
                assert longest_token > available_width
                assert panel.table.textElideMode() is Qt.TextElideMode.ElideRight
                assert item.toolTip() == item.text()
            assert cell_rect.height() >= text_rect.height() + 2


def test_info_panel_visible_value_is_not_clipped_by_hidden_long_keys(qtbot, panel):
    data = _detached_row(
        event={"labels": ["left", "right"], "count": 10},
        n_channels=4,
        sampling_frequency=128.0,
        highpass=0.0,
        lowpass=64.0,
    )

    panel.resize(240, 340)
    panel.render_summary(summary_values([data]))
    panel.show()
    qtbot.wait(0)

    row = panel.row_map["Type"]
    item = table_item(panel.table, row, 1)
    visual_rect = panel.table.visualItemRect(item)
    viewport = _viewport(panel.table)
    assert viewport.rect().contains(visual_rect)
    assert item.toolTip() == item.text()
    assert panel.table.textElideMode() is Qt.TextElideMode.ElideRight


def test_info_panel_row_height_tracks_larger_application_font(qtbot, panel):
    font = panel.font()
    font.setPointSize(max(font.pointSize() + 6, 16))

    panel.table.setRowHidden(0, False)
    panel.table.setFont(font)
    panel.show()
    qtbot.wait(0)

    required_height = panel.table.fontMetrics().height() + 2
    assert panel.table.rowHeight(0) >= required_height


def test_update_info_no_data(panel):
    panel.render_summary(summary_values([]))
    assert panel.has_data is False
    assert panel.table.isHidden() is False
    assert all(
        not panel.table.isRowHidden(row) for row in range(panel.table.rowCount())
    )
    assert _column(panel, 1) == ("-",) * panel.table.rowCount()


def test_update_info_fails_closed_for_live_domain_objects_without_scanning(panel):
    accessed = []

    class LiveEegDomainObject:
        def __getattr__(self, name):
            accessed.append(name)
            raise AssertionError(f"live EEG domain access is forbidden: {name}")

    service = InfoPanelService()
    service.register(panel)
    publication = replace(
        detached_publication(),
        data_summary_rows=(
            {
                "subject": "subject-01",
                "is_raw": True,
                "n_channels": 22,
                "sampling_frequency": 250.0,
            },
        ),
    )
    assert service.render_publication(publication)
    assert panel.has_data is True

    # Corrupt the next publication at the service boundary. Projection must
    # explicitly reject the row, not clear the table through exception handling.
    malformed = replace(
        publication,
        revision=publication.revision + 1,
        data_summary_rows=(LiveEegDomainObject(),),
    )
    assert service.render_publication(malformed)
    assert not accessed
    assert panel.has_data is False
    assert _column(panel, 1) == ("-",) * panel.table.rowCount()


def test_product_info_panel_has_no_live_eeg_domain_reader_calls():
    components = Path(__file__).resolve().parents[4] / "XBrainLab/ui/components"
    tree = ast.parse(
        "\n".join(
            (components / name).read_text(encoding="utf-8")
            for name in ("info_panel.py", "info_panel_service.py")
        )
    )
    forbidden_readers = {
        "get_epoch_duration",
        "get_epochs_length",
        "get_event_list",
        "get_event_summary",
        "get_filter_range",
        "get_nchan",
        "get_session_name",
        "get_sfreq",
        "get_subject_name",
        "get_tmin",
        "is_raw",
    }
    attribute_calls = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    dynamic_getattr_names = {
        node.args[1].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    }

    assert forbidden_readers.isdisjoint(attribute_calls | dynamic_getattr_names)


def test_update_info_loaded_rows(panel):
    row = _detached_row()
    panel.render_summary(summary_values([row]))

    assert _value(panel, "Type") == "Continuous EEG"
    assert _value(panel, "EEG files") == "1"
    assert _value(panel, "Subjects") == "1"
    assert _value(panel, "Sampling rate") == "250 Hz"
    assert _value(panel, "EEG epochs") == "-"
    assert panel.has_data is True


def test_update_info_uses_detached_event_summary(panel):
    row = _detached_row(
        event={"count": 7, "labels": ["EventA", "EventB"]},
    )

    panel.render_summary(summary_values([row]))

    assert _value(panel, "EEG events") == "7"
    assert _value(panel, "Training classes") == "2"


def test_summary_displays_active_preprocessed_recording(panel):
    preprocessed_row = _detached_row(
        subject="Preprocessed",
        is_raw=False,
        epochs_length=100,
        event={"labels": ["EventB"], "count": 100},
        n_channels=16,
        sampling_frequency=100.0,
        epoch_duration_samples=100,
        tmin=-0.2,
        highpass=1.0,
        lowpass=50.0,
    )
    panel.render_summary(summary_values([preprocessed_row]))

    assert _value(panel, "Type") == "Epochs"
    assert _value(panel, "Channels") == "16"
    assert _value(panel, "EEG epochs") == "100"
    assert not panel.table.isRowHidden(panel.row_map["EEG epoch start"])
    assert not panel.table.isRowHidden(panel.row_map["EEG epoch duration"])


def test_summary_counts_loaded_subject_without_session(panel):
    loaded_row = _detached_row(
        subject="SubFallback",
        session="",
        event={"labels": [], "count": 0},
        n_channels=1,
        sampling_frequency=1.0,
        highpass=0.0,
        lowpass=0.0,
    )
    panel.render_summary(summary_values([loaded_row]))

    assert _value(panel, "Subjects") == "1"


def test_update_info_missing_detached_duration_inputs_show_placeholder(panel):
    row = _detached_row(
        subject="",
        session="",
        epochs_length=0,
        is_raw=False,
        event={"labels": [], "count": 0},
        n_channels=0,
        sampling_frequency=1.0,
        epoch_duration_samples=None,
        highpass=0.0,
        lowpass=0.0,
    )

    panel.render_summary(summary_values([row]))

    assert _value(panel, "EEG epoch duration") == "-"
