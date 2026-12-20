"""Dataset workflow and saliency-view behavior at public UI boundaries."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from PyQt6.QtWidgets import QFileDialog, QWidget

from XBrainLab.backend.application import (
    ReviewInterpretationCommand,
    ScanSourceCommand,
)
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
from XBrainLab.backend.study import Study
from XBrainLab.ui import application_capabilities
from XBrainLab.ui.interaction_outcome import InteractionOutcome, InteractionStatus
from XBrainLab.ui.panels.dataset.actions import (
    DatasetActionHandler,
    DatasetTableSelection,
)
from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
    _dataset_dialog_start_directory,
)
from XBrainLab.ui.panels.visualization.saliency_views.topomap_view import (
    SaliencyTopographicMapWidget,
)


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


def _classify_source(handler, path, **classification):
    commands = []

    def fake_async(_panel, command, *, on_result, **_kwargs):
        commands.append(command)
        on_result(
            _command_result(payload_type="source_classification", **classification)
        )
        return True

    with patch(
        "XBrainLab.ui.application_capabilities.execute_application_command_async",
        side_effect=fake_async,
    ):
        outcome = handler._data_interpretation._start_source_classification_async(path)

    assert outcome is not None
    assert outcome.status is InteractionStatus.ACCEPTED
    assert len(commands) == 1
    assert isinstance(commands[0], ScanSourceCommand)
    assert commands[0].source_path == path
    assert commands[0].source_hint == "auto"
    assert commands[0].catalog_only is True


class TestDatasetActionHandler:
    @pytest.fixture
    def handler(self, qtbot):
        panel = QWidget()
        qtbot.addWidget(panel)
        return DatasetActionHandler(panel)

    @pytest.fixture
    def chooser(self, monkeypatch):
        from tests.integration.ui.data_import_wizard_harness import choose_eeg_source
        from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (
            EegSourceChooserDialog,
        )

        choices = []

        def select(dialog):
            choices.append(dialog)
            choose_eeg_source(dialog, "files")
            return dialog.result()

        monkeypatch.setattr(EegSourceChooserDialog, "exec", select)
        monkeypatch.setattr(
            QFileDialog,
            "getOpenFileNames",
            lambda *_args, **_kwargs: (["/tmp/sub-01_task-mi_raw.fif"], ""),
        )
        return choices

    def test_typed_generic_folder_classification_enters_existing_review(
        self,
        handler,
    ):
        with patch.object(
            handler._data_interpretation,
            "_run_data_interpretation_import",
            return_value=InteractionOutcome.accepted("review scheduled"),
        ) as review:
            _classify_source(handler, "/data/eeg", source_kind="folder")

        review.assert_called_once_with(["/data/eeg"], source_hint="folder")

    def test_typed_bids_classification_reuses_subject_selector(
        self,
        handler,
    ):
        catalog = {
            "eeg_file_count": 1,
            "subjects": [{"subject": "01", "eeg_file_count": 1}],
        }

        with patch.object(
            handler._data_interpretation,
            "_present_bids_subject_catalog",
            return_value=InteractionOutcome.accepted("subjects scheduled"),
        ) as subjects:
            _classify_source(
                handler, "/data/bids", source_kind="bids", bids_subject_catalog=catalog
            )

        subjects.assert_called_once_with("/data/bids", catalog)

    def test_dataset_picker_uses_existing_canonical_datasets_root(
        self,
        tmp_path,
        monkeypatch,
    ):
        (tmp_path / "datasets" / "bids").mkdir(parents=True)
        monkeypatch.setenv("XBRAINLAB_DATA_DIR", str(tmp_path))

        assert _dataset_dialog_start_directory() == str(tmp_path / "datasets")

    def test_import_data_real_study_does_not_sync_review_when_worker_unavailable(
        self, chooser, handler, modal_alerts
    ):
        handler.panel.application_runtime = (
            application_capabilities.ApplicationUiRuntime(Study())
        )
        with (
            patch.object(
                application_capabilities,
                "execute_application_command_async",
                return_value=False,
            ) as dispatch,
            patch.object(
                application_capabilities.ApplicationUiRuntime, "execute"
            ) as execute,
        ):
            outcome = handler.import_data()

        assert outcome.status is InteractionStatus.BLOCKED
        dispatch.assert_called_once()
        assert isinstance(dispatch.call_args.args[1], ReviewInterpretationCommand)
        execute.assert_not_called()
        [alert] = modal_alerts
        assert alert[2] == "Interpretation Blocked"
        assert "could not safely complete" in alert[3]

    def test_import_data_uses_interpretation_review_result(
        self,
        chooser,
        handler,
        modal_alerts,
    ):
        handler.panel.application_runtime = (
            application_capabilities.ApplicationUiRuntime(Study())
        )

        with patch.object(
            handler._data_interpretation,
            "_run_data_interpretation_import",
            return_value=InteractionOutcome.accepted(
                "Data interpretation review started."
            ),
        ) as mock_interpret:
            outcome = handler.import_data()

        assert outcome.status is InteractionStatus.ACCEPTED
        assert len(chooser) == 1
        mock_interpret.assert_called_once_with(
            ["/tmp/sub-01_task-mi_raw.fif"],
            source_hint="file",
        )
        assert not modal_alerts

    @pytest.mark.parametrize("real_study", [False, True])
    def test_import_data_blocks_before_choosing_without_scan_capability(
        self,
        chooser,
        handler,
        real_study,
        modal_alerts,
    ):
        if real_study:
            handler.panel.application_runtime = (
                application_capabilities.ApplicationUiRuntime(Study())
            )

        with patch.object(
            application_capabilities, "get_command_capability", return_value=None
        ):
            outcome = handler.import_data()

        assert not chooser
        assert outcome.status is InteractionStatus.BLOCKED
        [alert] = modal_alerts
        assert alert[0] is handler.panel
        assert alert[2:] == (
            "Interpretation Blocked",
            "Data interpretation availability is unavailable right now.",
        )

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

    def test_remove_files_uses_backend_capability_before_confirm(self, handler):
        handler.panel.application_runtime = (
            application_capabilities.ApplicationUiRuntime(Study())
        )

        with (
            patch("XBrainLab.ui.panels.dataset.actions.show_warning") as mock_mb,
            patch(
                "XBrainLab.ui.panels.dataset.actions.ask_confirmation"
            ) as mock_confirmation,
        ):
            handler._remove_files(
                DatasetTableSelection(
                    publication_generation=1,
                    canonical_paths=(
                        "/data/row-0.fif",
                        "/data/row-1.fif",
                    ),
                )
            )

        mock_confirmation.assert_not_called()
        mock_mb.assert_called_once()
        assert "Load raw data before removing files." in mock_mb.call_args.args[2]

    def test_batch_set_uses_backend_capability_before_prompt(self, handler):
        handler.panel.application_runtime = (
            application_capabilities.ApplicationUiRuntime(Study())
        )

        with (
            patch("XBrainLab.ui.panels.dataset.actions.QInputDialog") as mock_input,
            patch("XBrainLab.ui.panels.dataset.actions.show_warning") as mock_mb,
        ):
            handler._batch_set(
                DatasetTableSelection(
                    publication_generation=1,
                    canonical_paths=("/data/row-0.fif",),
                ),
                "Session",
            )

        mock_input.getText.assert_not_called()
        mock_mb.assert_called_once()
        assert "Load raw data before updating metadata." in (mock_mb.call_args.args[2])


def test_topographic_view_without_montage_explains_missing_positions(qtbot):
    widget = SaliencyTopographicMapWidget()
    qtbot.addWidget(widget)
    widget.set_saliency_coverage(_complete_saliency_coverage("Gradient"))
    widget.update_plot(_saliency_render_publication(with_montage=False), False)
    assert "Montage" in widget.error_label.text()
    assert widget.canvas is not None
    assert widget.canvas.isHidden()


@pytest.mark.parametrize("view", ["map", "topography", "spectrogram"])
def test_saliency_view_installs_figure_from_publication(qtbot, view):
    from XBrainLab.ui.panels.visualization.saliency_views.map_view import (
        SaliencyMapWidget,
    )
    from XBrainLab.ui.panels.visualization.saliency_views.spectrogram_view import (
        SaliencySpectrogramWidget,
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
    assert widget.canvas is not None
    axes = [axis for axis in widget.canvas.figure.axes if axis.get_title() == "class 0"]
    assert len(axes) == 1
    image = axes[0].images[0].get_array()
    assert image is not None
    assert np.isfinite(image).all()
    assert image.size > 1
