from pathlib import Path
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QRect, QSignalBlocker, Qt
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QDockWidget,
    QFrame,
    QHeaderView,
    QMainWindow,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tests.summary_data import detached_summary_row
from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.study import Study
from XBrainLab.ui.application_capabilities import (
    ApplicationUiRuntime,
    application_ui_runtime,
)
from XBrainLab.ui.chat.panel import ChatPanel
from XBrainLab.ui.components.info_panel_service import InfoPanelService, summary_values
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.panels.dataset.actions import (
    DatasetActionHandler,
)
from XBrainLab.ui.panels.dataset.panel import DatasetPanel
from XBrainLab.ui.panels.dataset.sidebar import _ACTION_TEXT_HORIZONTAL_PADDING
from XBrainLab.ui.styles.stylesheets import Stylesheets
from XBrainLab.ui.styles.theme import Theme

FIXED_SUMMARY_SIDEBAR_WIDTH = 260
NARROW_FIXED_SIDEBAR_SHELL_WIDTH = 840


class _SummaryWindow(QMainWindow):
    def __init__(self, study: Study | None):
        super().__init__()
        self.study = study
        self.application_runtime = ApplicationUiRuntime.for_study(study)
        self.info_service = InfoPanelService()


def dataset_shell_with_assistant(
    qtbot,
    *,
    study: Study | None = None,
    shell_width: int = NARROW_FIXED_SIDEBAR_SHELL_WIDTH,
    shell_height: int = 800,
    assistant_width: int = 320,
) -> tuple[_SummaryWindow, DatasetPanel, QDockWidget]:
    window = _SummaryWindow(study)
    qtbot.addWidget(window)

    central_widget = QWidget(window)
    central_layout = QVBoxLayout(central_widget)
    central_layout.setContentsMargins(0, 0, 0, 0)
    central_layout.setSpacing(0)
    top_bar = QWidget(central_widget)
    top_bar.setObjectName("TopBar")
    top_bar.setFixedHeight(50)
    central_layout.addWidget(top_bar)
    panel = DatasetPanel(parent=window)
    central_layout.addWidget(panel)
    window.setCentralWidget(central_widget)
    status_bar = window.statusBar()
    assert status_bar is not None
    status_bar.show()
    assistant_dock = QDockWidget("XBrainLab Assistant", window)
    chat_panel = ChatPanel()
    chat_panel.set_runtime_state("ready")
    assistant_dock.setWidget(chat_panel)
    assistant_dock.setFixedWidth(assistant_width)
    window.addDockWidget(
        Qt.DockWidgetArea.RightDockWidgetArea,
        assistant_dock,
    )
    window.setFixedSize(shell_width, shell_height)
    window.show()
    window.resizeDocks([assistant_dock], [assistant_width], Qt.Orientation.Horizontal)
    qtbot.wait(10)
    return window, panel, assistant_dock


def assert_widget_fits_panel(widget: QWidget, panel: DatasetPanel) -> None:
    top_left = widget.mapTo(panel, widget.rect().topLeft())
    bottom_right = widget.mapTo(panel, widget.rect().bottomRight())
    assert top_left.x() >= panel.contentsRect().left()
    assert top_left.y() >= panel.contentsRect().top()
    assert bottom_right.x() <= panel.contentsRect().right()
    assert bottom_right.y() <= panel.contentsRect().bottom()


def assert_dataset_horizontal_scroll_is_absent(panel: DatasetPanel) -> None:
    scroll_areas = (
        ("dataset table", panel.table),
        ("dataset sidebar", panel.sidebar.scroll_area),
        ("data summary", panel.sidebar.info_panel.table),
    )
    for name, area in scroll_areas:
        scrollbar = area.horizontalScrollBar()
        assert scrollbar is not None
        assert scrollbar.maximum() == 0, name


def assert_widget_fits_scroll_viewport(widget: QWidget, scroll_area) -> None:
    viewport = scroll_area.viewport()
    top_left = widget.mapTo(viewport, widget.rect().topLeft())
    bottom_right = widget.mapTo(viewport, widget.rect().bottomRight())
    assert top_left.x() >= viewport.contentsRect().left()
    assert top_left.y() >= viewport.contentsRect().top()
    assert bottom_right.x() <= viewport.contentsRect().right()
    assert bottom_right.y() <= viewport.contentsRect().bottom()


def assert_widget_fits_scroll_width(widget: QWidget, scroll_area) -> None:
    viewport = scroll_area.viewport()
    top_left = widget.mapTo(viewport, widget.rect().topLeft())
    bottom_right = widget.mapTo(viewport, widget.rect().bottomRight())
    assert top_left.x() >= viewport.contentsRect().left()
    assert bottom_right.x() <= viewport.contentsRect().right()


def assert_info_cells_fit(info_panel) -> None:
    wrap_flags = (
        int(Qt.AlignmentFlag.AlignLeft)
        | int(Qt.AlignmentFlag.AlignTop)
        | int(Qt.TextFlag.TextWordWrap)
    )
    for row in range(info_panel.table.rowCount()):
        if info_panel.table.isRowHidden(row):
            continue
        for column in range(info_panel.table.columnCount()):
            item = info_panel.table.item(row, column)
            assert item is not None
            item_rect = info_panel.table.visualItemRect(item)
            text_rect = info_panel.table.fontMetrics().boundingRect(
                QRect(0, 0, max(1, item_rect.width() - 8), 10_000),
                wrap_flags,
                item.text(),
            )
            available_width = max(1, item_rect.width() - 8)
            column_widths = tuple(
                info_panel.table.columnWidth(index)
                for index in range(info_panel.table.columnCount())
            )
            if text_rect.width() > available_width:
                longest_token = max(
                    (
                        info_panel.table.fontMetrics().horizontalAdvance(token)
                        for token in item.text().split()
                    ),
                    default=0,
                )
                assert longest_token > available_width, (
                    f"row={row} column={column} text={item.text()!r} "
                    f"text_width={text_rect.width()} available={available_width} "
                    f"panel={info_panel.width()} table={info_panel.table.width()} "
                    f"viewport={info_panel.table.viewport().width()} "
                    f"columns={column_widths}"
                )
                assert info_panel.table.textElideMode() is Qt.TextElideMode.ElideRight
                assert item.toolTip() == item.text()
            assert text_rect.height() + 2 <= item_rect.height(), (
                row,
                column,
                item.text(),
                text_rect.height(),
                item_rect.height(),
            )


def assert_wrapped_label_fits(label) -> None:
    text_rect = label.fontMetrics().boundingRect(
        QRect(0, 0, max(1, label.contentsRect().width()), 10_000),
        int(Qt.AlignmentFlag.AlignCenter) | int(Qt.TextFlag.TextWordWrap),
        label.text(),
    )
    assert text_rect.height() <= label.contentsRect().height() + 1


def assert_fixed_summary_sidebar(panel: DatasetPanel) -> None:
    assert panel.sidebar.width() == FIXED_SUMMARY_SIDEBAR_WIDTH
    assert panel.sidebar.info_panel.isVisibleTo(panel)
    assert (
        panel.sidebar.scroll_area.content_layout.indexOf(panel.sidebar.info_panel) == 0
    )


@pytest.mark.parametrize(
    ("shell_width", "assistant_width"),
    [(840, 320), (960, 320), (1024, 420), (1280, 320), (1280, 420)],
)
@pytest.mark.parametrize("shell_height", [520, 800])
@pytest.mark.parametrize("logical_scale", [1.0, 1.25, 1.5])
@pytest.mark.parametrize("loaded", [False, True], ids=["empty", "loaded"])
def test_dataset_panel_empty_and_loaded_summary_scale_matrix(
    qtbot, shell_width, assistant_width, shell_height, logical_scale, loaded
):
    """Exercise the dock, table and summary with an actual Study publication."""
    import mne
    import numpy as np

    study = Study()
    filename = "sub-01_task-mi_run-01_eeg.fif"
    if loaded:
        epochs = mne.EpochsArray(
            np.zeros((2, 2, 100)),
            mne.create_info(["C3", "C4"], 250.0, ch_types="eeg"),
            events=np.array([[100, 0, 1], [200, 0, 2]]),
            event_id={"left": 1, "right": 2},
            tmin=-0.2,
            verbose="ERROR",
        )
        recording = Raw(filename, epochs)
        recording.set_subject_name("S01")
        recording.set_session_name("session-01")
        study.set_loaded_data_list([recording], force_update=True)

    app = QApplication.instance()
    assert isinstance(app, QApplication)
    original_font = QFont(app.font())
    scaled_font = QFont(original_font)
    scaled_font.setPointSizeF(original_font.pointSizeF() * logical_scale)
    app.setFont(scaled_font)
    window = runtime = None
    try:
        window, panel, assistant_dock = dataset_shell_with_assistant(
            qtbot,
            study=study,
            shell_width=shell_width,
            shell_height=shell_height,
            assistant_width=assistant_width,
        )
        runtime = application_ui_runtime(window)
        assert runtime is not None
        assert window.info_service.render_publication(runtime.get_view_publication())
        panel.update_panel()
        assert assistant_dock.isVisible()
        assert assistant_dock.width() == assistant_width
        chat = assistant_dock.widget()
        assert isinstance(chat, ChatPanel)
        scrollbar = chat.transcript_view.horizontalScrollBar()
        assert scrollbar is not None and scrollbar.maximum() == 0
        assert_fixed_summary_sidebar(panel)
        assert_widget_fits_panel(panel.content_column, panel)
        assert_widget_fits_panel(panel.sidebar, panel)
        assert panel.content_column.geometry().right() < panel.sidebar.geometry().left()
        if loaded:
            assert panel.data_surface.currentWidget() is panel.table
            assert panel.table.rowCount() == 1
            file_item = panel.table.item(0, 0)
            assert file_item is not None and file_item.text() == filename
            assert not panel.table.isColumnHidden(0)
            viewport = panel.table.viewport()
            header = panel.table.horizontalHeader()
            assert header is not None and viewport is not None
            qtbot.waitUntil(lambda: abs(header.length() - viewport.width()) <= 2)
            for column in range(panel.table.columnCount()):
                if panel.table.isColumnHidden(column):
                    continue
                item = panel.table.item(0, column)
                assert item is not None
                cell = panel.table.visualItemRect(item)
                assert viewport.rect().contains(cell)
                if (
                    panel.table.fontMetrics().horizontalAdvance(item.text()) + 12
                    > cell.width()
                ):
                    assert panel.table.textElideMode() == Qt.TextElideMode.ElideRight
            summary = panel.sidebar.info_panel
            summary_type = summary.table.item(summary.row_map["Type"], 1)
            assert summary_type is not None and summary_type.text() == "Epochs"
            assert_info_cells_fit(summary)
        else:
            assert panel.data_surface.currentWidget() is panel.empty_state
            assert_widget_fits_panel(panel.empty_state_title, panel)
            assert_wrapped_label_fits(panel.empty_state_title)

        for button in (
            panel.sidebar.import_btn,
            panel.sidebar.reload_recipe_btn,
            panel.sidebar.chan_select_btn,
        ):
            assert button.isVisibleTo(panel)
            assert_widget_fits_scroll_width(button, panel.sidebar.scroll_area)
            assert (
                button.fontMetrics().horizontalAdvance(button.text())
                + _ACTION_TEXT_HORIZONTAL_PADDING
                <= button.contentsRect().width()
            )
        vertical_scrollbar = panel.sidebar.scroll_area.verticalScrollBar()
        assert vertical_scrollbar is not None
        if vertical_scrollbar.maximum() > 0:
            vertical_scrollbar.setValue(vertical_scrollbar.maximum())
            qtbot.wait(0)
            assert_widget_fits_scroll_viewport(
                panel.sidebar.chan_select_btn, panel.sidebar.scroll_area
            )
        assert_dataset_horizontal_scroll_is_absent(panel)
    finally:
        if window is not None:
            window.close()
        if runtime is not None:
            runtime.close()
        app.setFont(original_font)
        app.processEvents()


def test_dataset_fixed_sidebar_ignores_wide_native_font_minimum_hints(qtbot):
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    original_font = QFont(app.font())
    wide_font = QFont(original_font)
    wide_font.setPointSizeF(original_font.pointSizeF() * 1.5)
    wide_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 7.0)
    app.setFont(wide_font)
    window = None
    try:
        window, panel, _assistant_dock = dataset_shell_with_assistant(qtbot)
        qtbot.wait(10)

        assert_widget_fits_panel(panel.content_column, panel)
        assert_widget_fits_panel(panel.sidebar, panel)
        assert_dataset_horizontal_scroll_is_absent(panel)
        for button in (
            panel.sidebar.import_btn,
            panel.sidebar.reload_recipe_btn,
            panel.sidebar.chan_select_btn,
        ):
            full_label = button.property("datasetFullLabel")
            assert isinstance(full_label, str)
            assert (
                button.fontMetrics().horizontalAdvance(button.text())
                + _ACTION_TEXT_HORIZONTAL_PADDING
                <= button.contentsRect().width()
            )
            if button.text() != full_label:
                assert "…" in button.text()
                assert full_label in button.toolTip()
    finally:
        if window is not None:
            window.close()
        app.setFont(original_font)
        app.processEvents()


@pytest.fixture
def loaded_window(dataset_window):
    import numpy as np

    raw = _minimal_raw(
        Path("/path/sub-01_task-mi_raw.fif"),
        sfreq=128,
        duration_seconds=1,
        channel_names=("C3", "C4", "Cz", "Pz"),
    )
    raw.set_subject_name("S01")
    raw.set_session_name("session-01")
    raw.set_event(
        np.array([[10, 0, 1], [30, 0, 1], [50, 0, 1], [70, 0, 1]]), {"left": 1}
    )
    dataset_window.study.set_loaded_data_list([raw], force_update=True)
    return dataset_window


def test_update_panel_uses_typed_runtime_rows_without_compatibility_controller(
    qtbot, loaded_window
):
    runtime = application_ui_runtime(loaded_window)
    assert runtime is not None
    panel = DatasetPanel(parent=loaded_window, publication_port=runtime)
    qtbot.addWidget(panel)

    panel.update_panel()

    assert panel.table.rowCount() == 1
    assert panel.data_surface.currentWidget() is panel.table
    file_item = panel.table.item(0, 0)
    assert file_item is not None
    assert file_item.text() == "sub-01_task-mi_raw.fif"


def test_update_panel_refuses_real_study_query_none_controller_fallback(
    qtbot, loaded_window
):
    panel = DatasetPanel(parent=loaded_window)
    qtbot.addWidget(panel)

    with patch(
        "XBrainLab.ui.panels.dataset.panel.execute_application_command",
        return_value=None,
    ):
        rendered = panel.update_panel()

    assert panel.table.rowCount() == 0
    assert rendered is False
    assert panel.data_surface.currentWidget() is panel.empty_state
    assert panel.empty_state_title.text() == "Dataset view unavailable"
    assert panel.empty_state_import_btn.isHidden()


def test_deferred_runtime_uses_actionable_empty_state(dataset_panel):
    panel = dataset_panel
    panel.table.setRowCount(1)
    panel.data_surface.setCurrentWidget(panel.table)
    panel.empty_state_title.setText("Stale dataset state")
    panel.empty_state_detail.setText("Stale detail")

    with (
        patch(
            "XBrainLab.ui.panels.dataset.panel.is_application_runtime_deferred",
            return_value=True,
        ),
        patch.object(panel.sidebar, "update_sidebar") as update_sidebar,
    ):
        panel.update_panel()

    update_sidebar.assert_not_called()
    assert panel.table.rowCount() == 0
    assert panel.data_surface.currentWidget() is panel.empty_state
    assert panel.empty_state_title.text() == "No EEG data loaded"
    assert (
        panel.empty_state_detail.text()
        == "Import a file, folder, or BIDS folder to begin."
    )
    assert not panel.empty_state_import_btn.isHidden()


def test_dataset_panel_uses_product_empty_state_instead_of_blank_table(
    dataset_panel, qtbot
):
    panel = dataset_panel
    panel.resize(980, 520)
    panel.show()

    panel.update_panel()
    qtbot.wait(0)

    assert panel.table.rowCount() == 0
    assert panel.empty_state.isVisibleTo(panel)
    assert not panel.table.isVisibleTo(panel)
    assert panel.empty_state_title.text() == "No EEG data loaded"
    assert "Import a file, folder, or BIDS folder" in panel.empty_state_detail.text()
    assert panel.empty_state_import_btn.isVisibleTo(panel)
    assert panel.empty_state_import_btn.text() == "Import EEG Data"
    assert panel.empty_state_import_btn.styleSheet() == Stylesheets.BTN_PRIMARY


def test_dataset_empty_state_primary_action_opens_import_flow(
    dataset_window,
    qtbot,
):
    with patch.object(DatasetActionHandler, "import_data") as import_data:
        panel = DatasetPanel(parent=dataset_window)
        qtbot.addWidget(panel)
        panel.resize(980, 520)
        panel.show()
        panel.update_panel()

        qtbot.mouseClick(
            panel.empty_state_import_btn,
            Qt.MouseButton.LeftButton,
        )

    import_data.assert_called_once()


@pytest.mark.parametrize(
    ("width", "height", "columns"),
    [
        pytest.param(1280, 480, None, id="all"),
        pytest.param(620, 420, DatasetPanel._COMPACT_COLUMNS, id="compact"),
        pytest.param(425, 420, (0,), id="file-only-with-assistant"),
    ],
)
def test_dataset_panel_table_columns_fill_available_width(
    dataset_panel, qtbot, width, height, columns
):
    panel = dataset_panel
    panel.resize(width, height)
    panel.show()
    table = panel.table
    header = table.horizontalHeader()
    viewport = table.viewport()
    assert header is not None and viewport is not None
    all_columns = tuple(range(table.columnCount()))

    def assert_fit():
        visible = tuple(i for i in all_columns if not table.isColumnHidden(i))
        assert visible == (all_columns if columns is None else columns)
        assert abs(header.length() - viewport.width()) <= 2
        if columns is None:
            assert all(
                table.columnWidth(i) > DatasetPanel._TABLE_MIN_WIDTH for i in visible
            )

    qtbot.waitUntil(assert_fit, timeout=1_000)
    if columns is None:
        assert not header.stretchLastSection()
        for column in all_columns:
            assert (
                header.sectionResizeMode(column) == QHeaderView.ResizeMode.Interactive
            )
        assert table.textElideMode() == Qt.TextElideMode.ElideRight
    else:
        scrollbar = table.horizontalScrollBar()
        assert scrollbar is not None and scrollbar.maximum() == 0


def test_dataset_panel_refits_table_after_loaded_rows_settle(
    dataset_window,
    qtbot,
    monkeypatch,
):
    import numpy as np

    study = dataset_window.study
    rows = [
        _minimal_raw(Path(filename), duration_seconds=1, channel_names=("C3", "C4"))
        for filename in ("internal_raw.fif", "labelled_raw.fif")
    ]
    for raw in rows:
        raw.set_event(np.array([[10, 0, 1], [30, 0, 2]]), {"left": 1, "right": 2})
    rows[1].set_labels_imported(True)
    study.set_loaded_data_list(rows, force_update=True)
    runtime = application_ui_runtime(dataset_window)
    assert runtime is not None

    # The initial state snapshot populates the event cache. Only the subsequent
    # table query and render must avoid reading the event arrays again.
    assert runtime.get_view_publication().usable

    def unexpected_event_read():
        pytest.fail("Table must use cached event metadata")

    for raw in rows:
        monkeypatch.setattr(raw, "get_event_list", unexpected_event_read)
    panel = DatasetPanel(parent=dataset_window)
    qtbot.addWidget(panel)
    panel.resize(760, 420)
    panel.show()

    panel.update_panel()
    assert panel.table.rowCount() == 2
    events = panel.table.item(0, 6)
    labels = panel.table.item(1, 6)
    assert events is not None and labels is not None
    assert events.text() == "Events (2)"
    assert events.toolTip() == "Events detected in the recording."
    assert labels.text() == "Labels (2)"
    assert labels.toolTip() == "External labels are attached to this recording."
    assert labels.foreground().color().name().lower() == Theme.TEXT_MUTED.lower()
    header = panel.table.horizontalHeader()
    viewport = panel.table.viewport()
    scrollbar = panel.table.horizontalScrollBar()
    assert header is not None
    assert viewport is not None
    assert scrollbar is not None
    qtbot.waitUntil(
        lambda: abs(header.length() - viewport.width()) <= 2
        and scrollbar.maximum() == 0,
        timeout=1_000,
    )


def test_dataset_panel_keeps_data_summary_at_sidebar_top_across_widths(
    dataset_window,
    qtbot,
):
    panel = DatasetPanel(parent=dataset_window)
    dataset_window.setCentralWidget(panel)
    dataset_window.resize(620, 520)
    dataset_window.show()
    qtbot.wait(10)

    panel.sidebar.info_panel.render_summary(
        summary_values(
            [
                detached_summary_row(
                    epochs_length=0,
                    is_raw=True,
                    epoch_duration_samples=None,
                    tmin=None,
                )
            ]
        )
    )
    for width in (620, 1100):
        dataset_window.resize(width, 520)
        qtbot.wait(10 if width == 620 else 20)
        assert panel.main_layout.direction() == QBoxLayout.Direction.LeftToRight
        assert panel.sidebar.info_panel.isVisibleTo(panel)
        assert (
            panel.sidebar.scroll_area.content_layout.indexOf(panel.sidebar.info_panel)
            == 0
        )


def test_dataset_summary_uses_one_vertical_scroll_owner_at_short_high_dpi_shell(
    qtbot,
):
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    original_font = QFont(app.font())
    scaled_font = QFont(original_font)
    scaled_font.setPointSizeF(original_font.pointSizeF() * 1.5)
    app.setFont(scaled_font)
    window = None
    try:
        window, panel, _assistant_dock = dataset_shell_with_assistant(
            qtbot,
            shell_width=NARROW_FIXED_SIDEBAR_SHELL_WIDTH,
            shell_height=520,
        )
        panel.sidebar.info_panel.render_summary(
            summary_values([detached_summary_row()])
        )
        qtbot.wait(10)

        summary_vertical = panel.sidebar.scroll_area.verticalScrollBar()
        summary_horizontal = panel.sidebar.scroll_area.horizontalScrollBar()
        table_vertical = panel.sidebar.info_panel.table.verticalScrollBar()
        table_horizontal = panel.sidebar.info_panel.table.horizontalScrollBar()
        assert summary_vertical is not None
        assert summary_horizontal is not None
        assert table_vertical is not None
        assert table_horizontal is not None
        assert summary_vertical.maximum() > 0
        assert summary_horizontal.maximum() == 0
        assert table_vertical.maximum() == 0
        assert table_horizontal.maximum() == 0
        assert panel.sidebar.info_panel.isVisibleTo(panel)
        assert_info_cells_fit(panel.sidebar.info_panel)
    finally:
        if window is not None:
            window.close()
        app.setFont(original_font)


def test_dataset_panel_has_no_post_import_interruption_bar(dataset_panel):
    assert dataset_panel.findChild(QFrame, "DatasetPostImportAction") is None


def _edit_subject(panel, subject_item):
    panel._capture_metadata_edit(0, 1)
    with QSignalBlocker(panel.table):
        subject_item.setText("S02")


def test_dataset_panel_metadata_edit_commits_through_real_application(
    qtbot, dataset_window
):
    """An inline edit changes the actual row through the reviewed command boundary."""
    study = dataset_window.study
    raw = _minimal_raw(
        Path("recording_raw.fif"), duration_seconds=1, channel_names=("C3", "C4")
    )
    study.set_loaded_data_list([raw], force_update=True)
    runtime = application_ui_runtime(dataset_window)
    assert runtime is not None
    panel = DatasetPanel(parent=dataset_window, publication_port=runtime)
    qtbot.addWidget(panel)
    panel.update_panel()
    subject_item = panel.table.item(0, 1)
    assert subject_item is not None
    assert subject_item.flags() & Qt.ItemFlag.ItemIsEditable
    _edit_subject(panel, subject_item)
    panel.on_item_changed(subject_item)
    assert study.loaded_data_list[0].get_subject_name() == "S02"
    assert raw.get_subject_name() != "S02"  # Mutation used a detached row.
    assert runtime.get_view_publication().state.raw.metadata[0]["subject"] == "S02"


def test_dataset_panel_metadata_edit_refuses_real_study_controller_fallback(
    dataset_panel, modal_alerts
):
    """Inline metadata edits should block instead of falling back in real Study."""

    panel = dataset_panel
    with QSignalBlocker(panel.table):
        panel.table.setRowCount(1)
        panel.table.setColumnCount(7)
        name_item = QTableWidgetItem("file.set")
        name_item.setData(
            panel._ROW_IDENTITY_ROLE,
            "/data/file.set",
        )
        panel.table.setItem(0, 0, name_item)
        subject_item = QTableWidgetItem("S02")
        panel.table.setItem(0, 1, subject_item)

    with (
        patch.object(panel, "update_panel") as mock_update,
        patch(
            "XBrainLab.ui.panels.dataset.panel.execute_application_command",
            return_value=None,
        ),
    ):
        panel.on_item_changed(subject_item)

    assert modal_alerts == [
        (
            panel,
            AlertSeverity.WARNING,
            "Metadata blocked",
            "Metadata editing availability is unavailable right now.",
        )
    ]
    mock_update.assert_called_once()


def _readonly_metadata_items(panel):
    subject = panel.table.item(0, 1)
    session = panel.table.item(0, 2)
    assert subject is not None
    assert session is not None
    assert not subject.flags() & Qt.ItemFlag.ItemIsEditable
    assert not session.flags() & Qt.ItemFlag.ItemIsEditable
    return subject, session


def test_dataset_panel_metadata_cells_use_backend_update_capability(
    qtbot, dataset_window
):
    """Locked real Study paths should show metadata as read-only."""

    from tests.unit.backend.application.application_test_support import (
        _positive_epoch_data,
    )

    study = dataset_window.study
    study.set_loaded_data_list(
        [_minimal_raw(Path("/path/test.set"))], force_update=True
    )
    study.data_manager.epoch_data = _positive_epoch_data()

    panel = DatasetPanel(parent=dataset_window)
    qtbot.addWidget(panel)
    panel.update_panel()
    subject_item, session_item = _readonly_metadata_items(panel)
    assert "Reset the session before changing raw files" in subject_item.toolTip()
    assert subject_item.toolTip() == session_item.toolTip()


def test_dataset_panel_clears_state_when_product_publication_is_missing(dataset_panel):
    """Real Study state is not reconstructed from a controller fallback."""
    panel = dataset_panel

    with (
        patch.object(panel.sidebar, "update_sidebar"),
        patch.object(panel, "_read_panel_publication", return_value=None),
        patch.object(panel, "_query_loaded_data_list_for_render") as query_rows,
    ):
        panel.update_panel()

    query_rows.assert_not_called()
    assert panel.table.rowCount() == 0
    assert panel.data_surface.currentWidget() is panel.empty_state


def test_dataset_panel_metadata_cells_and_edits_fail_closed_without_product_capability(
    qtbot,
    dataset_window,
    modal_alerts,
):
    """Real Study metadata cells stay read-only when capability truth is absent."""
    from dataclasses import replace

    from tests.unit.ui.publication_support import PublicationPort
    from XBrainLab.backend.application.capabilities import CapabilityPolicy

    study = dataset_window.study
    study.set_loaded_data_list(
        [_minimal_raw(Path("sub-01_task-mi_raw.fif"))], force_update=True
    )
    runtime = application_ui_runtime(dataset_window)
    assert runtime is not None
    publication = replace(
        runtime.get_view_publication(), capabilities=CapabilityPolicy({})
    )
    panel = DatasetPanel(
        parent=dataset_window, publication_port=PublicationPort(publication)
    )
    qtbot.addWidget(panel)
    panel.update_panel()

    subject_item, session_item = _readonly_metadata_items(panel)
    assert subject_item.toolTip() == (
        "Metadata editing availability is unavailable right now."
    )
    assert session_item.toolTip() == subject_item.toolTip()

    # A direct edit signal must not bypass the missing capability either.
    _edit_subject(panel, subject_item)

    with (
        patch.object(
            panel,
            "resolve_table_selection",
            lambda *a, **kw: pytest.fail("unexpected selection resolution"),
        ),
        patch(
            "XBrainLab.ui.panels.dataset.panel.execute_application_command",
        ) as execute,
        patch.object(panel, "update_panel"),
    ):
        panel.on_item_changed(subject_item)

    execute.assert_not_called()
    assert modal_alerts == [
        (
            panel,
            AlertSeverity.WARNING,
            "Metadata blocked",
            "Metadata editing availability is unavailable right now.",
        )
    ]
