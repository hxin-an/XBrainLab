"""Dataset workflow and saliency-view behavior at public UI boundaries."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from PyQt6.QtWidgets import QMainWindow, QWidget

from XBrainLab.backend.application.saliency_render import (
    SaliencyPlanIdentity,
    SaliencyRenderData,
    SaliencyRenderPublication,
    SaliencyRenderRequest,
    SaliencyRunIdentity,
)
from XBrainLab.backend.application.state import (
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
)
from XBrainLab.backend.application.view_publication import InterpretationReviewIdentity
from XBrainLab.ui.interaction_outcome import InteractionOutcome, InteractionStatus


def _command_result(**diagnostics):
    return SimpleNamespace(
        ok=True,
        failed=False,
        message="ok",
        diagnostics=diagnostics,
    )


def _complete_saliency_coverage(method: str) -> SaliencyMethodCoverageSnapshot:
    return SaliencyMethodCoverageSnapshot(
        method=method,
        available=True,
        complete=True,
        classes=[
            SaliencyClassCoverageSnapshot(
                class_index=0,
                display_name="class 0",
                available=True,
            )
        ],
    )


def _saliency_render_publication(
    *,
    with_montage: bool = True,
) -> SaliencyRenderPublication:
    from mne.channels import make_standard_montage

    names = ("C3", "C4", "Cz", "Fz", "Pz")
    positions = make_standard_montage("standard_1020").get_positions()["ch_pos"]
    samples = np.arange(128) / 64
    signal = (1 + np.arange(len(names))[:, None]) * (
        1 + np.sin(2 * np.pi * 8 * samples)
    )
    method = "Gradient"
    request = SaliencyRenderRequest(
        publication_generation=2,
        run=SaliencyRunIdentity(
            plan=SaliencyPlanIdentity(plan_index=0),
            run_index=0,
        ),
        method=method,
    )
    return SaliencyRenderPublication(
        request=request,
        generation=2,
        training_generation=3,
        data=SaliencyRenderData(
            method=method,
            saliency_by_class={0: signal[None]},
            class_map=((0, "class 0"),),
            event_ids={"class 0": 0},
            channel_names=names,
            channel_positions=tuple(tuple(positions[n]) for n in names)
            if with_montage
            else (),
            sfreq=64.0,
            tmin=0.0,
        ),
    )


# ====================================================================
# DatasetActionHandler
# ====================================================================


class TestDatasetActionHandler:
    @pytest.fixture
    def handler(self, qtbot):
        from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (
            EegSourceSelection,
        )
        from XBrainLab.ui.panels.dataset.actions import DatasetActionHandler

        del qtbot  # Ensure QApplication exists even when this fixture runs alone.
        panel = MagicMock()
        panel.table = MagicMock()
        panel.table.selectedIndexes.return_value = []
        panel.table.rowCount.return_value = 3
        panel.table.mapToGlobal.return_value = MagicMock()
        # This unit fixture has no real top-level QWidget. Mirror QWidget.window()
        # returning the panel itself so the coordinator correctly chooses an
        # unparented loading dialog instead of passing a MagicMock into Qt.
        panel.window.return_value = panel
        h = DatasetActionHandler(panel)

        chooser = MagicMock()
        chooser.return_value.get_result.return_value = EegSourceSelection(
            kind="files", paths=("/tmp/sub-01_task-mi_raw.fif",)
        )
        h._data_interpretation._source_chooser_dialog_class = lambda: chooser
        return h

    def test_typed_generic_folder_classification_enters_existing_review(
        self,
        handler,
    ):
        from XBrainLab.backend.application import ScanSourceCommand

        commands = []

        def fake_async(_panel, command, *, on_result, **_kwargs):
            commands.append(command)
            on_result(
                _command_result(
                    payload_type="source_classification",
                    source_kind="folder",
                )
            )
            return True

        with (
            patch(
                "XBrainLab.ui.application_capabilities.execute_application_command_async",
                side_effect=fake_async,
            ),
            patch.object(
                handler._data_interpretation,
                "_run_data_interpretation_import",
                return_value=InteractionOutcome.accepted("review scheduled"),
            ) as review,
        ):
            outcome = handler._data_interpretation._start_source_classification_async(
                "/data/eeg"
            )

        assert outcome is not None
        assert outcome.status is InteractionStatus.ACCEPTED
        assert len(commands) == 1
        assert isinstance(commands[0], ScanSourceCommand)
        assert commands[0].source_hint == "auto"
        assert commands[0].catalog_only is True
        review.assert_called_once_with(["/data/eeg"], source_hint="folder")

    def test_typed_bids_classification_reuses_subject_selector(
        self,
        handler,
    ):
        catalog = {
            "eeg_file_count": 1,
            "subjects": [{"subject": "01", "eeg_file_count": 1}],
        }

        def fake_async(_panel, _command, *, on_result, **_kwargs):
            on_result(
                _command_result(
                    payload_type="source_classification",
                    source_kind="bids",
                    bids_subject_catalog=catalog,
                )
            )
            return True

        with (
            patch(
                "XBrainLab.ui.application_capabilities.execute_application_command_async",
                side_effect=fake_async,
            ),
            patch.object(
                handler._data_interpretation,
                "_present_bids_subject_catalog",
                return_value=InteractionOutcome.accepted("subjects scheduled"),
            ) as subjects,
        ):
            outcome = handler._data_interpretation._start_source_classification_async(
                "/data/bids"
            )

        assert outcome is not None
        assert outcome.status is InteractionStatus.ACCEPTED
        subjects.assert_called_once_with("/data/bids", catalog)

    def test_dataset_picker_uses_existing_canonical_datasets_root(
        self,
        tmp_path,
        monkeypatch,
    ):
        from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
            _dataset_dialog_start_directory,
        )

        (tmp_path / "datasets" / "bids").mkdir(parents=True)
        monkeypatch.setenv("XBRAINLAB_DATA_DIR", str(tmp_path))

        assert _dataset_dialog_start_directory() == str(tmp_path / "datasets")

    @patch("XBrainLab.ui.components.modal_presentation.show_error")
    def test_import_data_does_not_bypass_interpretation_when_command_surface_exists(
        self,
        mock_mb,
        handler,
    ):
        from XBrainLab.backend.application import CommandName
        from XBrainLab.backend.application.capabilities import CommandCapability

        with (
            patch.object(
                handler._data_interpretation,
                "_run_data_interpretation_import",
                return_value=None,
            ),
            patch(
                "XBrainLab.ui.application_capabilities.get_command_capability",
                return_value=CommandCapability(
                    command_name=CommandName.SCAN_SOURCE.value,
                    enabled=True,
                ),
            ),
            patch(
                "XBrainLab.ui.panels.dataset.actions.execute_application_command",
            ) as mock_execute,
        ):
            handler.import_data()

        mock_execute.assert_not_called()
        mock_mb.assert_called_once_with(
            handler.panel,
            "Interpretation unavailable",
            "Data Interpretation command service is unavailable.",
        )

    @patch("XBrainLab.ui.components.modal_presentation.show_warning")
    def test_import_data_real_study_does_not_sync_review_when_worker_unavailable(
        self,
        mock_mb,
        handler,
        qtbot,
    ):
        from XBrainLab.backend.study import Study

        main_window = cast(Any, QMainWindow())
        qtbot.addWidget(main_window)
        main_window.study = Study()
        handler.panel.main_window = main_window
        handler.panel.study = main_window.study

        with (
            patch(
                "XBrainLab.ui.application_capabilities.get_command_capability",
                return_value=SimpleNamespace(enabled=True, reasons=[]),
            ),
            patch(
                "XBrainLab.ui.application_capabilities.execute_application_command_async",
                return_value=False,
            ),
            patch(
                "XBrainLab.ui.panels.dataset.actions.execute_application_command",
                side_effect=AssertionError(
                    "real Study review must not fall back to sync",
                ),
            ) as mock_execute,
        ):
            handler.import_data()

        mock_execute.assert_not_called()
        mock_mb.assert_called_once()
        assert mock_mb.call_args.args[1] == "Interpretation Blocked"
        assert "could not safely complete" in mock_mb.call_args.args[2]

    def test_import_data_uses_interpretation_review_result(
        self,
        handler,
    ):
        from XBrainLab.backend.study import Study

        handler.panel.study = Study()

        with (
            patch.object(
                handler._data_interpretation,
                "_run_data_interpretation_import",
                return_value=InteractionOutcome.accepted(
                    "Data interpretation review started."
                ),
            ) as mock_interpret,
            patch("XBrainLab.ui.components.modal_presentation.show_warning") as mock_mb,
        ):
            outcome = handler.import_data()

        assert outcome.status is InteractionStatus.ACCEPTED
        handler._data_interpretation._source_chooser_dialog_class().assert_called_once()
        mock_interpret.assert_called_once_with(
            ["/tmp/sub-01_task-mi_raw.fif"],
            source_hint="file",
        )
        mock_mb.assert_not_called()

    @pytest.mark.parametrize("real_study", [False, True])
    def test_import_data_blocks_before_choosing_without_scan_capability(
        self,
        handler,
        real_study,
    ):
        from XBrainLab.backend.study import Study

        if real_study:
            handler.panel.study = Study()

        with (
            patch(
                "XBrainLab.ui.application_capabilities.get_command_capability",
                return_value=None,
            ),
            patch("XBrainLab.ui.components.modal_presentation.show_warning") as mock_mb,
        ):
            outcome = handler.import_data()

        handler._data_interpretation._source_chooser_dialog_class().assert_not_called()
        assert outcome.status is InteractionStatus.BLOCKED
        mock_mb.assert_called_once_with(
            handler.panel,
            "Interpretation Blocked",
            "Data interpretation availability is unavailable right now.",
        )

    @pytest.mark.parametrize(
        ("has_publication", "expected_reason"),
        [
            (True, "Recipe reload is unavailable."),
            (False, "Data interpretation availability is unavailable right now."),
        ],
    )
    def test_blocked_recipe_reload_explains_reason_before_file_selection(
        self, handler, has_publication, expected_reason
    ):
        from XBrainLab.backend.application import CommandName
        from XBrainLab.backend.application.capabilities import CommandCapability

        name = CommandName.RELOAD_INTERPRETATION_RECIPE
        publication = (
            SimpleNamespace(
                generation=3,
                effective_capabilities={
                    name: CommandCapability(
                        name, enabled=False, reasons=[expected_reason]
                    )
                },
            )
            if has_publication
            else None
        )
        with (
            patch(
                "XBrainLab.ui.application_capabilities.get_application_view_publication",
                return_value=publication,
            ),
            patch("PyQt6.QtWidgets.QFileDialog.getOpenFileName") as select_file,
            patch(
                "XBrainLab.ui.components.modal_presentation.show_warning"
            ) as show_warning,
        ):
            handler.reload_interpretation_recipe()

        show_warning.assert_called_once_with(
            handler.panel, "Recipe Reload Blocked", expected_reason
        )
        select_file.assert_not_called()

    def test_apply_interpretation_real_study_keeps_qt_event_loop_responsive(
        self,
        qtbot,
        monkeypatch,
    ):
        import threading

        from PyQt6.QtCore import QTimer

        from XBrainLab.backend.application import (
            ApplyInterpretationCommand,
            ChangedState,
            CommandResult,
        )
        from XBrainLab.backend.application.state import ApplicationStateSnapshot
        from XBrainLab.backend.study import Study
        from XBrainLab.ui import application_capabilities
        from XBrainLab.ui.panels.dataset.actions import DatasetActionHandler
        from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
            _InterpretationReviewState,
        )

        panel = QWidget()
        qtbot.addWidget(panel)
        panel_context = cast(Any, panel)
        panel_context.study = Study()
        panel_context.set_busy = MagicMock()
        handler = DatasetActionHandler(panel)
        dialog = MagicMock()
        dialog.exec.return_value = True
        dialog.get_result.return_value = {
            "confirmed": False,
            "save_recipe": False,
        }
        worker_started = threading.Event()
        worker_release = threading.Event()
        worker_threads: list[int] = []
        result = CommandResult.success_result(
            command_name="apply_interpretation",
            message="Applied.",
            state=ApplicationStateSnapshot.empty(),
            changed_state=ChangedState(interpretation_changed=True),
            diagnostics={"applied_interpretation": {}},
        )

        class _ApplicationRuntimeFake:
            def __init__(self):
                self.commands = []

            def get_view_publication(self):
                raise AssertionError("this test does not read capability publication")

            def execute(self, command, *, expected_publication_generation):
                assert expected_publication_generation == 0
                assert isinstance(command, ApplyInterpretationCommand)
                self.commands.append(command)
                worker_threads.append(threading.get_ident())
                worker_started.set()
                assert worker_release.wait(timeout=2.0)
                return result

            def request_shutdown_fence(self):
                raise AssertionError("this test does not request shutdown")

            def release_shutdown_fence(self):
                raise AssertionError("this test does not release shutdown")

        runtime = _ApplicationRuntimeFake()

        monkeypatch.setattr(
            "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.DataInterpretationPreviewDialog",
            lambda *_a, **_k: dialog,
        )
        monkeypatch.setattr(
            application_capabilities,
            "application_ui_runtime",
            lambda _context: runtime,
        )
        review_state = _InterpretationReviewState(
            scan={"scan_id": "scan-1"},
            preview={},
            candidate={"candidate_id": "candidate-1"},
            identity=InterpretationReviewIdentity(0, "scan-1", "candidate-1"),
            decision={
                "candidate_id": "candidate-1",
                "decision": "safe",
                "required_confirmations": [],
                "blocked_reasons": [],
            },
        )

        with (
            patch.object(handler._data_interpretation, "_show_status") as show_status,
            patch(
                "XBrainLab.ui.panels.dataset.actions.execute_application_command",
                side_effect=AssertionError("apply must not run on the GUI thread"),
            ),
        ):
            handled = handler._data_interpretation._continue_data_interpretation_import(
                source_path="/tmp/sub-01_task-mi.fif",
                source_hint="auto",
                choices={},
                label_sources=[],
                review_state=review_state,
            )
            assert handled.status is InteractionStatus.ACCEPTED
            qtbot.waitUntil(worker_started.is_set, timeout=1000)

            heartbeat: list[bool] = []
            QTimer.singleShot(0, lambda: heartbeat.append(True))
            qtbot.waitUntil(lambda: bool(heartbeat), timeout=1000)
            assert worker_threads != [threading.get_ident()]

            worker_release.set()
            qtbot.waitUntil(
                lambda: panel_context.set_busy.call_count == 2,
                timeout=1000,
            )

        assert panel_context.set_busy.call_args_list == [((True,),), ((False,),)]
        assert [record.args for record in show_status.call_args_list] == [
            ("Applied.",),
        ]
        assert runtime.commands[0].resource_preflight_confirmed is False
        assert runtime.commands[0].resource_preflight_token is None

    def test_interpretation_source_avoids_common_root_scan(self, handler):
        source_path, choices = (
            handler._data_interpretation._interpretation_source_and_choices(
                ["/mnt/a/sub-01.fif", "/tmp/b/sub-02.fif"],
            )
        )

        assert source_path == "/mnt/a/sub-01.fif"
        assert choices == {
            "selected_eeg_files": ["/mnt/a/sub-01.fif", "/tmp/b/sub-02.fif"],
        }

    def test_remove_files_real_study_requires_fresh_review(self, handler):
        from XBrainLab.backend.study import Study
        from XBrainLab.ui.panels.dataset.actions import (
            DatasetTableRowIdentity,
            DatasetTableSelection,
        )

        study = Study()
        study.data_manager.loaded_data_list = [MagicMock()]
        handler.panel.study = study

        with (
            patch("XBrainLab.ui.panels.dataset.actions.show_warning") as mock_mb,
            patch(
                "XBrainLab.ui.panels.dataset.actions.ask_confirmation",
                return_value=True,
            ),
            patch(
                "XBrainLab.ui.panels.dataset.actions.execute_application_command",
                return_value=None,
            ),
        ):
            handler._remove_files(
                DatasetTableSelection(
                    publication_generation=1,
                    rows=(
                        DatasetTableRowIdentity(
                            canonical_filepath="/data/row-0.fif",
                            rendered_row=0,
                        ),
                    ),
                )
            )

        mock_mb.assert_called_once()
        assert mock_mb.call_args.args[1] == "Review File Removal Again"
        assert "Refresh Dataset" in mock_mb.call_args.args[2]

    def test_remove_files_uses_backend_capability_before_confirm(self, handler):
        from XBrainLab.backend.study import Study
        from XBrainLab.ui.panels.dataset.actions import (
            DatasetTableRowIdentity,
            DatasetTableSelection,
        )

        handler.panel.study = Study()

        with (
            patch("XBrainLab.ui.panels.dataset.actions.show_warning") as mock_mb,
            patch(
                "XBrainLab.ui.panels.dataset.actions.ask_confirmation"
            ) as mock_confirmation,
        ):
            handler._remove_files(
                DatasetTableSelection(
                    publication_generation=1,
                    rows=(
                        DatasetTableRowIdentity("/data/row-0.fif", 0),
                        DatasetTableRowIdentity("/data/row-1.fif", 1),
                    ),
                )
            )

        mock_confirmation.assert_not_called()
        mock_mb.assert_called_once()
        assert "Load raw data before removing files." in mock_mb.call_args.args[2]

    def test_batch_set_uses_backend_capability_before_prompt(self, handler):
        from XBrainLab.backend.study import Study
        from XBrainLab.ui.panels.dataset.actions import (
            DatasetTableRowIdentity,
            DatasetTableSelection,
        )

        handler.panel.study = Study()

        with (
            patch("XBrainLab.ui.panels.dataset.actions.QInputDialog") as mock_input,
            patch("XBrainLab.ui.panels.dataset.actions.show_warning") as mock_mb,
        ):
            handler._batch_set(
                DatasetTableSelection(
                    publication_generation=1,
                    rows=(DatasetTableRowIdentity("/data/row-0.fif", 0),),
                ),
                "Session",
            )

        mock_input.getText.assert_not_called()
        mock_mb.assert_called_once()
        assert "Load raw data before updating metadata." in (mock_mb.call_args.args[2])

    def test_batch_set_real_study_requires_fresh_review(self, handler):
        from XBrainLab.backend.study import Study
        from XBrainLab.ui.panels.dataset.actions import (
            DatasetTableRowIdentity,
            DatasetTableSelection,
        )

        study = Study()
        study.data_manager.loaded_data_list = [MagicMock()]
        handler.panel.study = study

        with (
            patch("XBrainLab.ui.panels.dataset.actions.QInputDialog") as mock_input,
            patch("XBrainLab.ui.panels.dataset.actions.show_warning") as mock_mb,
            patch(
                "XBrainLab.ui.panels.dataset.actions.ask_confirmation",
                return_value=True,
            ),
            patch(
                "XBrainLab.ui.panels.dataset.actions.execute_application_command",
                return_value=None,
            ),
        ):
            mock_input.getText.return_value = ("session-01", True)
            handler._batch_set(
                DatasetTableSelection(
                    publication_generation=1,
                    rows=(DatasetTableRowIdentity("/data/row-0.fif", 0),),
                ),
                "Session",
            )

        mock_mb.assert_called_once()
        assert mock_mb.call_args.args[1] == "Review Metadata Again"
        assert "Refresh Dataset" in mock_mb.call_args.args[2]


def test_topographic_view_without_montage_explains_missing_positions(qtbot):
    from XBrainLab.ui.panels.visualization.saliency_views.topomap_view import (
        SaliencyTopographicMapWidget,
    )

    widget = SaliencyTopographicMapWidget()
    qtbot.addWidget(widget)
    widget.set_saliency_coverage(_complete_saliency_coverage("Gradient"))
    widget.update_plot(_saliency_render_publication(with_montage=False), False)
    assert "Montage" in widget.error_label.text()
    assert widget.canvas.isHidden()


@pytest.mark.parametrize("view", ["map", "topography", "spectrogram"])
def test_saliency_view_installs_figure_from_publication(qtbot, view):
    from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
        SaliencyMapWidget,
    )
    from XBrainLab.ui.panels.visualization.saliency_views.spectrogram_view import (
        SaliencySpectrogramWidget,
    )
    from XBrainLab.ui.panels.visualization.saliency_views.topomap_view import (
        SaliencyTopographicMapWidget,
    )

    widget = {
        "map": SaliencyMapWidget,
        "topography": SaliencyTopographicMapWidget,
        "spectrogram": SaliencySpectrogramWidget,
    }[view]()
    qtbot.addWidget(widget)
    widget.show()
    initial_canvas = widget.canvas
    widget.set_saliency_coverage(_complete_saliency_coverage("Gradient"))
    widget.update_plot(_saliency_render_publication(), False)

    qtbot.waitUntil(
        lambda: widget.canvas is not initial_canvas and widget.canvas is not None,
        timeout=15_000,
    )
    axes = [axis for axis in widget.canvas.figure.axes if axis.get_title() == "class 0"]
    assert len(axes) == 1
    image = axes[0].images[0].get_array()
    assert np.isfinite(image).all()
    assert image.size > 1
