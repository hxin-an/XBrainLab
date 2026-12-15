from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import mne
import numpy as np
import pytest
from PyQt6.QtCore import QPersistentModelIndex, QTimer

from tests.unit.ui.panel_support import StudyWindow
from XBrainLab.backend.application import (
    PreprocessCommand,
    PreprocessOperation,
    get_application_service,
)
from XBrainLab.backend.application.owned_work import OwnedWorkKind
from XBrainLab.backend.application.preprocess_render import (
    PreprocessRenderData,
    PreprocessRenderPublication,
    PreprocessRenderRequest,
    PreprocessSignalState,
    SignalSeries,
)
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.preprocessor import Filtering
from XBrainLab.backend.study import Study
from XBrainLab.ui.application_capabilities import (
    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
)
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.dialogs.preprocess import RereferenceDialog
from XBrainLab.ui.panels.preprocess.data_query import (
    PreprocessRenderDataUnavailableError,
)
from XBrainLab.ui.panels.preprocess.panel import PreprocessPanel


def _render_publication() -> PreprocessRenderPublication:
    return PreprocessRenderPublication(
        request=PreprocessRenderRequest(publication_generation=3),
        generation=3,
        data=PreprocessRenderData(
            state=PreprocessSignalState.RAW,
            channels=("C3", "C4"),
            sampling_frequency=100.0,
            cursor_max_seconds=1.0,
            selected_channel_index=0,
            selected_channel_name="C3",
            current=SignalSeries(
                time_seconds=np.array([0.0, 0.01]),
                values_volts=np.array([0.0, 1e-6]),
                sampling_frequency=100.0,
            ),
        ),
    )


def _locked_publication():
    return PreprocessRenderPublication(
        request=PreprocessRenderRequest(publication_generation=3),
        generation=3,
        data=PreprocessRenderData(state=PreprocessSignalState.LOCKED),
    )


@pytest.fixture
def panel(qtbot):
    widget = PreprocessPanel()
    qtbot.addWidget(widget)
    return widget


@pytest.fixture
def render_query(panel):
    with patch("XBrainLab.ui.panels.preprocess.panel.query_preprocess_render") as query:
        yield query


@contextmanager
def _study_panel(qtbot, study):
    window = StudyWindow(study)
    qtbot.addWidget(window)
    with (
        closing(get_application_service(study)) as service,
        closing(window),
        closing(PreprocessPanel(parent=window)) as widget,
    ):
        yield widget, service


@pytest.fixture
def service_panel(qtbot):
    with (
        closing(get_application_service(Study())) as service,
        closing(PreprocessPanel(publication_port=service)) as panel,
    ):
        qtbot.addWidget(panel)
        yield panel, service


def test_preprocess_render_uses_same_generation_as_sidebar(service_panel):
    panel, service = service_panel
    view = service.get_view_publication()
    with patch(
        "XBrainLab.ui.panels.preprocess.data_query.get_preprocess_render_publication",
        return_value=None,
    ) as read:
        panel.update_panel()
    assert read.call_args.args[1].publication_generation == view.generation


def test_preprocess_panel_renders_only_application_query_publication(
    panel, render_query
) -> None:
    panel.plotter.plot_sample_data = MagicMock()
    publication = _render_publication()

    render_query.return_value = publication
    panel.update_panel()

    panel.plotter.plot_sample_data.assert_called_once_with(publication)
    assert panel.preview_widget.chan_combo.count() == 2


def test_plot_refresh_reuses_channels_until_their_order_changes(panel, render_query):
    publication = _render_publication()
    combo = panel.preview_widget.chan_combo
    render_query.return_value = publication
    panel.update_panel()
    model = combo.model()
    assert model is not None
    first = QPersistentModelIndex(model.index(0, 0))
    panel.update_plot_only()
    assert first.isValid()
    assert first.data() == "C3"
    render_query.return_value = replace(
        publication,
        data=replace(publication.data, channels=("C4", "C3"), selected_channel_index=1),
    )
    panel.update_plot_only()
    assert [combo.itemText(i) for i in range(combo.count())] == ["C4", "C3"]
    assert combo.currentIndex() == 1 and combo.currentText() == "C3"


@contextmanager
def _import_review(service):
    review = service.owned_work.begin(OwnedWorkKind.IMPORT_REVIEW, cancellable=True)
    try:
        yield
    finally:
        service.owned_work.complete(review.operation_id)


@pytest.mark.parametrize(
    "active_kind, expected", [(OwnedWorkKind.IMPORT_REVIEW, True), (None, False)]
)
def test_preprocess_import_finishing_reads_publication_owned_work(
    service_panel, active_kind: OwnedWorkKind | None, expected: bool
) -> None:
    panel, service = service_panel
    with _import_review(service) if active_kind is not None else nullcontext():
        assert panel.import_is_finishing() is expected


def test_preprocess_import_finishing_fails_closed_when_owned_work_is_unavailable(
    service_panel,
) -> None:
    panel, service = service_panel
    with patch.object(
        service,
        "get_active_owned_operation",
        side_effect=RuntimeError("registry unavailable"),
    ):
        assert panel.import_is_finishing() is True


@pytest.fixture
def loaded_panel(qtbot):
    study = Study()
    raw = Raw(
        "memory.fif",
        mne.io.RawArray(
            np.zeros((1, 100)), mne.create_info(["Cz"], 100.0, "eeg"), verbose="ERROR"
        ),
    )
    study.data_manager.loaded_data_list = [raw]
    study.data_manager.preprocessed_data_list = [raw]
    with _study_panel(qtbot, study) as (panel, service):
        panel.sidebar.update_sidebar(publication=service.get_view_publication())
        assert panel.sidebar.btn_filter.isEnabled()
        yield panel, service


def test_preprocess_sidebar_fences_real_import_operations_until_terminal_refresh(
    loaded_panel, modal_alerts
) -> None:
    panel, service = loaded_panel
    sidebar = panel.sidebar
    with _import_review(service):
        sidebar.update_sidebar(publication=service.get_view_publication())
        assert not sidebar.btn_filter.isEnabled()
        sidebar.btn_filter.click()
        assert not modal_alerts
    sidebar.update_sidebar(publication=service.get_view_publication())
    assert sidebar.btn_filter.isEnabled()


def test_preprocess_sidebar_fails_closed_without_publication(
    panel, monkeypatch
) -> None:
    warning = MagicMock()
    monkeypatch.setattr("XBrainLab.ui.panels.preprocess.sidebar.show_warning", warning)
    panel.sidebar.open_filtering()
    assert warning.called


@pytest.mark.usefixtures("allow_real_modals")
@pytest.mark.parametrize("choice", ["cancel", "average", "selected", "stale"])
def test_rereference_button_uses_real_query_dialog_and_command(
    qtbot, monkeypatch, choice
) -> None:
    """Exercise the UI adapter signature and numerical result, not a command fake."""
    study = Study()
    samples = np.arange(300, dtype=float).reshape(3, 100) * 1e-6
    samples *= np.array([1, 2, 4])[:, None]
    raw = Raw(
        "reference.fif",
        mne.io.RawArray(
            samples.copy(),
            mne.create_info(["C3", "Cz", "C4"], 100.0, "eeg"),
            verbose="ERROR",
        ),
    )
    study.set_loaded_data_list([raw])
    with _study_panel(qtbot, study) as (panel, service):
        _choose_reference(qtbot, monkeypatch, panel.sidebar, service, choice)
        actual = study.preprocessed_data_list[0].get_mne().get_data()
        expected = samples
        if choice == "stale":
            assert study.preprocessed_data_list[0].get_sfreq() == 50.0
            resampled = raw.get_mne().copy()
            resampled.resample(50.0)
            expected = resampled.get_data()
        elif choice == "average":
            expected = samples - samples.mean(axis=0)
        elif choice == "selected":
            expected = samples - samples[1]
        np.testing.assert_allclose(actual, expected, atol=1e-15)
        np.testing.assert_array_equal(
            study.loaded_data_list[0].get_mne().get_data(), samples
        )
        assert panel.sidebar.btn_rereference.isEnabled()


def _choose_reference(qtbot, monkeypatch, sidebar, service, choice):
    warnings = []
    errors = []
    monkeypatch.setattr(
        "XBrainLab.ui.panels.preprocess.sidebar.show_warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    monkeypatch.setattr(
        "XBrainLab.ui.panels.preprocess.sidebar.show_error",
        lambda _parent, title, message: errors.append((title, message)),
    )
    monkeypatch.setattr(
        "XBrainLab.ui.panels.preprocess.sidebar.present_unexpected_error",
        lambda *_args, **kwargs: errors.append(kwargs),
    )
    observed_channels = []
    concurrent_results = []
    timer = QTimer(sidebar)

    def choose_reference():
        dialog = sidebar.findChild(RereferenceDialog)
        if dialog is None or not dialog.isVisible():
            return
        timer.stop()
        try:
            select_channels(dialog)
        except Exception:
            dialog.reject()
            raise

    def select_channels(dialog: RereferenceDialog):
        channels = []
        for index in range(dialog.chan_list.count()):
            item = dialog.chan_list.item(index)
            assert item is not None
            channels.append(item)
        observed_channels.append([item.text() for item in channels])
        if choice == "cancel":
            dialog.reject()
            return
        if choice == "stale":
            # A real intervening command invalidates the open dialog's review.
            concurrent_results.append(
                service.execute(
                    PreprocessCommand(operation=PreprocessOperation.RESAMPLE, rate=50.0)
                )
            )
        if choice == "selected":
            dialog.selected_channels_radio.click()
            channels[1].setSelected(True)
        dialog.ok_button.click()

    timer.timeout.connect(choose_reference)
    try:
        sidebar.update_sidebar(publication=service.get_view_publication())
        assert sidebar.btn_rereference.isEnabled()
        timer.start(10)
        sidebar.btn_rereference.click()
    finally:
        timer.stop()
        qtbot.waitUntil(
            lambda: application_command_registry().active_count(sidebar) == 0,
            timeout=5_000,
        )
    assert observed_channels == [["C3", "Cz", "C4"]]
    assert errors == []
    if choice == "stale":
        assert len(concurrent_results) == 1 and concurrent_results[0].ok
        assert [title for title, _ in warnings] == ["Review Re-reference Again"]
    else:
        assert warnings == []


def test_preprocess_panel_cancels_pending_plot_for_locked_publication(
    panel, render_query
) -> None:
    panel.plotter.plot_sample_data = MagicMock()
    publication = _locked_publication()
    panel.preview_widget.plot_timer.start(1000)
    render_query.return_value = publication
    panel.update_panel()
    assert not panel.preview_widget.plot_timer.isActive()
    panel.plotter.plot_sample_data.assert_not_called()


def test_signal_preview_distinguishes_empty_raw_locked_and_unavailable(
    panel, render_query
) -> None:
    panel.preview_widget.reset_view()
    assert panel.preview_widget.empty_state_title.text() == "No EEG data loaded"
    render_query.side_effect = [_render_publication(), _locked_publication()]
    panel.update_panel()
    assert panel.preview_widget.empty_state.isHidden()
    panel.update_panel()
    assert panel.preview_widget.locked_state_title.text() == "Preprocessing locked"
    panel.preview_widget.show_unavailable_message(
        "Published preprocess objects are stale."
    )
    assert (
        panel.preview_widget.unavailable_state_title.text()
        == "Signal preview unavailable"
    )


@pytest.mark.parametrize("refresh", ["update_panel", "update_plot_only"])
def test_preview_query_failure_stays_unavailable_and_recovers(
    panel, render_query, refresh
) -> None:
    preview = panel.preview_widget
    render_query.side_effect = [
        PreprocessRenderDataUnavailableError("Signal read failed."),
        _render_publication(),
        None,
    ]
    refresh_panel = getattr(panel, refresh)
    refresh_panel()
    assert preview.preview_stack.currentWidget() is preview.unavailable_state
    assert preview.unavailable_state_detail.text() == "Signal read failed."
    refresh_panel()
    assert preview.preview_stack.currentWidget() is not preview.unavailable_state
    panel.update_panel()
    assert preview.preview_stack.currentWidget() is preview.empty_state


def test_preprocess_panel_close_quiesces_native_plots(panel, qtbot) -> None:
    panel.show()
    panel.preview_widget.plot_timer.start(1000)
    panel.close()
    qtbot.wait(0)
    preview = panel.preview_widget
    assert preview._native_plot_shutdown is True
    assert preview._native_plot_finalized is True
    assert not preview.plot_timer.isActive()
    assert preview.proxy_time.slot is None
    assert preview.proxy_freq.slot is None


def test_preprocess_history_has_stable_locked_row_layout(panel) -> None:
    history = panel.history_widget
    initial_height = history.minimumHeight()
    history.update_history([f"Step {index}" for index in range(12)], True)
    assert history.minimumHeight() == initial_height == history.maximumHeight()
    item = history.history_list.item(12)
    assert item is not None
    assert item.text() == "EEG epochs created. Preprocessing is now locked."


@pytest.mark.parametrize(
    "frequencies, expected",
    [
        (50.0, "Notch 50 Hz"),
        ([50.0], "Notch 50 Hz"),
        ((50.0, 100.0), "Notch 50, 100 Hz"),
        (np.array([60.25, 120.5]), "Notch 60.25, 120.5 Hz"),
    ],
)
def test_history_renders_notch_values_without_container_brackets(
    panel, frequencies, expected
) -> None:
    raw = Raw(
        "history.fif",
        mne.io.RawArray(
            np.zeros((1, 5000)),
            mne.create_info(["Cz"], 500.0, "eeg"),
        ),
    )
    processed = Filtering([raw]).data_preprocess(None, None, frequencies)[0]
    panel.history_widget.update_history(processed.get_preprocess_history(), False)
    item = panel.history_widget.history_list.item(0)
    assert item is not None and item.text() == expected


def test_filtering_dialog_uses_lowest_published_sampling_rate(panel) -> None:
    with (
        patch(
            "XBrainLab.ui.panels.preprocess.data_query.execute_application_command",
            return_value=SimpleNamespace(
                failed=False,
                diagnostics={
                    "preprocessed_rows": [
                        {"sampling_frequency": 512.0},
                        {"sampling_frequency": 128.0},
                    ],
                    "raw_rows": [],
                },
            ),
        ) as query,
        patch(
            "XBrainLab.ui.panels.preprocess.sidebar.get_command_review_context",
            return_value=SimpleNamespace(
                publication_generation=3, capability=SimpleNamespace(enabled=True)
            ),
        ),
        patch("XBrainLab.ui.panels.preprocess.sidebar.FilteringDialog") as dialog,
    ):
        dialog.return_value.exec.return_value = False
        panel.sidebar.open_filtering()
    assert dialog.call_args.kwargs["sampling_rate_hz"] == 128.0
    assert query.call_args.args[0] is panel
    assert query.call_args.kwargs["expected_publication_generation"] == 3


def test_preprocess_async_schedule_failure_never_uses_sync_command(
    loaded_panel, modal_alerts
) -> None:
    panel, service = loaded_panel
    generation = service.get_view_publication().generation
    with (
        patch("XBrainLab.ui.panels.preprocess.sidebar.FilteringDialog") as dialog,
        patch(
            "XBrainLab.ui.panels.preprocess.sidebar.execute_application_command_async",
            return_value=False,
        ) as submit,
        patch(
            "XBrainLab.ui.panels.preprocess.sidebar.execute_application_command"
        ) as sync_command,
    ):
        dialog.return_value.exec.return_value = True
        dialog.return_value.get_result.return_value = (1.0, 40.0, [50.0])
        panel.sidebar.open_filtering()
    submit.assert_called_once()
    assert submit.call_args.kwargs["expected_publication_generation"] == generation
    sync_command.assert_not_called()
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING
    assert alert[3] == CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE


def test_unusable_publication_overrides_stale_epoch_state(panel) -> None:
    publication = SimpleNamespace(
        usable=False,
        effective_capabilities={},
        state=SimpleNamespace(active_dataset=SimpleNamespace(has_epoch_data=True)),
    )
    panel.sidebar.update_sidebar(publication=publication)
    assert not panel.sidebar.btn_epoch.isEnabled()
    assert panel.sidebar.btn_epoch.text() == "Create EEG Epochs"
