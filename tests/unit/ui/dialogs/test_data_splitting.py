"""Observable split selection, viewport, and preview-canvas behavior."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFrame,
    QLabel,
    QTreeWidgetItem,
    QWidget,
)

from tests.unit.ui.data_split_test_support import (
    dialog_context_kwargs,
    split_context,
)
from XBrainLab.backend.splitting.config import DataSplitter
from XBrainLab.backend.study import Study


class TestPreviewCanvas:
    def test_adjacent_color_blocks_do_not_leave_background_gaps(self, qtbot):
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DrawColor,
            PreviewCanvas,
            _Region,
        )

        canvas = PreviewCanvas(None)
        qtbot.addWidget(canvas)
        canvas.subject_num = 1
        canvas.session_num = 1
        canvas.resize(463, 280)

        regions = []
        for start, end, color in (
            (0.0, 0.333, DrawColor.TRAIN),
            (0.333, 0.667, DrawColor.VAL),
            (0.667, 1.0, DrawColor.TEST),
        ):
            region = _Region(1, 1, start=start, end=end)
            regions.append((region, color))

        canvas.set_regions(regions)
        canvas.show()
        qtbot.wait(10)
        image = canvas.grab().toImage()
        expected_colors = {color.value.name() for color in DrawColor}
        row_colors = {
            image.pixelColor(x, 30).name() for x in range(51, canvas.width() - 51)
        }

        assert not image.isNull()
        assert row_colors <= expected_colors

    def test_large_grid_thins_lines_without_changing_exact_dimensions(self, qtbot):
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import PreviewCanvas

        canvas = PreviewCanvas(None)
        qtbot.addWidget(canvas)
        canvas.subject_num = 40
        canvas.session_num = 30
        canvas.show()
        qtbot.wait(10)

        assert len(canvas._grid_line_indices(canvas.subject_num)) <= 12
        assert len(canvas._grid_line_indices(canvas.session_num)) <= 12
        assert canvas.subject_num == 40
        assert canvas.session_num == 30
        assert not canvas.grab().toImage().isNull()


class TestDataSplittingDialog:
    def test_settings_hierarchy_fits_default_dialog_without_horizontal_clipping(
        self, qtbot, monkeypatch
    ):
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dialog = DataSplittingDialog(None, **dialog_context_kwargs())
        qtbot.addWidget(dialog)
        # Offscreen has a 800 px screen; exercise the normal desktop layout here.
        # Separate narrow-viewport tests retain BaseDialog's screen clamp.
        monkeypatch.setattr(dialog, "_fit_to_available_screen", lambda: None)
        dialog.resize(860, 460)
        dialog.show()
        qtbot.wait(20)
        titles = dialog.findChildren(QLabel, "DataSplitSectionTitle")
        assert len(titles) == 2
        assert (
            abs(
                titles[0].mapTo(dialog, QPoint()).y()
                - titles[1].mapTo(dialog, QPoint()).y()
            )
            <= 2
        )
        labels = [
            next(
                label for label in dialog.findChildren(QLabel) if label.buddy() is combo
            )
            for combo in (dialog.train_type_combo, dialog.test_combo, dialog.val_combo)
        ]
        assert (
            labels[0].mapTo(dialog, QPoint()).x()
            >= titles[1].mapTo(dialog, QPoint()).x() + 12
        )
        assert len({label.mapTo(dialog, QPoint()).x() for label in labels}) == 1
        assert (
            dialog.cv_check.mapTo(dialog, QPoint()).x()
            == labels[0].mapTo(dialog, QPoint()).x()
        )
        training_to_testing_gap = (
            dialog.test_combo.y() - dialog.train_type_combo.geometry().bottom() - 1
        )
        testing_to_validation_gap = (
            dialog.val_combo.y() - dialog.test_combo.geometry().bottom() - 1
        )
        assert training_to_testing_gap == testing_to_validation_gap == 10
        assert 800 <= dialog.width() <= 900
        assert dialog.height() <= 500
        for widget in (
            dialog.canvas,
            dialog.train_type_combo,
            dialog.test_combo,
            dialog.val_combo,
            dialog.cv_check,
            dialog.btn_confirm,
        ):
            assert widget.visibleRegion().contains(widget.rect())

    @pytest.mark.parametrize("name", ["train_type_combo", "test_combo", "val_combo"])
    def test_split_popup_has_no_white_bands_and_keeps_keyboard_selection(
        self, qtbot, name
    ):
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dialog = DataSplittingDialog(None, **dialog_context_kwargs())
        qtbot.addWidget(dialog)
        dialog.show()
        combo = getattr(dialog, name)
        dialog.content_scroll.ensureWidgetVisible(combo)
        combo.showPopup()
        QApplication.processEvents()
        image = combo.view().window().grab().toImage()
        for y in (2, image.height() - 3):
            near_white = sum(
                min(image.pixelColor(x, y).getRgb()[:3]) >= 220
                for x in range(3, image.width() - 3)
            )
            assert near_white / (image.width() - 6) < 0.1
        last = combo.count() - 1
        qtbot.keyClick(combo.view(), Qt.Key.Key_End)
        qtbot.keyClick(combo.view(), Qt.Key.Key_Return)
        assert combo.currentIndex() == last
        assert not combo.view().window().isVisible()

    @pytest.mark.parametrize(
        ("subject_count", "session_count"),
        [(1, 1), (3, 2), (5, 3), (15, 4)],
    )
    def test_step_one_uses_the_published_grid_dimensions_and_title(
        self,
        qtbot,
        subject_count,
        session_count,
    ):
        """The illustration must not invent a fixed five-by-five cohort."""
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dialog = DataSplittingDialog(
            None,
            **dialog_context_kwargs(
                context=split_context(
                    subject_count=subject_count,
                    session_count=session_count,
                )
            ),
        )
        qtbot.addWidget(dialog)

        assert dialog.subject_num == subject_count
        assert dialog.session_num == session_count
        assert dialog.canvas is not None
        assert dialog.canvas.subject_num == subject_count
        assert dialog.canvas.session_num == session_count
        dialog.show()
        qtbot.wait(10)
        assert not dialog.canvas.grab().toImage().isNull()
        title = dialog.findChild(QLabel, "DataSplitSectionTitle")
        assert title is not None
        assert title.text() == "Split strategy illustration"

    def test_step_one_projects_only_supported_strategies_for_individual_training(
        self,
        qtbot,
    ):
        """A user cannot select retired Independent/Subject test modes."""
        from XBrainLab.backend.splitting.options import TrainingType
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dialog = DataSplittingDialog(None, **dialog_context_kwargs())
        qtbot.addWidget(dialog)
        dialog.train_type_combo.setCurrentText(TrainingType.IND.value)

        assert {
            dialog.test_combo.itemText(index)
            for index in range(dialog.test_combo.count())
        } == {"By Trial", "By Session"}
        assert {
            dialog.val_combo.itemText(index)
            for index in range(dialog.val_combo.count())
        } == {"Disable", "By Trial"}

    @pytest.mark.parametrize("training_mode", ["Full Data", "Individual"])
    def test_validation_options_follow_test_coarseness_and_preserve_valid_selection(
        self, qtbot, training_mode
    ):
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dialog = DataSplittingDialog(None, **dialog_context_kwargs())
        qtbot.addWidget(dialog)
        dialog.train_type_combo.setCurrentText(training_mode)
        dialog.test_combo.setCurrentText("By Session")
        dialog.val_combo.setCurrentText("By Session")
        assert {
            dialog.val_combo.itemText(index)
            for index in range(dialog.val_combo.count())
        } == {"Disable", "By Trial", "By Session"}

        dialog.test_combo.setCurrentText("By Trial")
        assert {
            dialog.val_combo.itemText(index)
            for index in range(dialog.val_combo.count())
        } == {"Disable", "By Trial"}
        assert dialog.val_combo.currentText() == "Disable"

        dialog.val_combo.setCurrentText("By Trial")
        dialog.test_combo.setCurrentText("By Session")
        assert dialog.val_combo.currentText() == "By Trial"
        if training_mode == "Full Data":
            dialog.test_combo.setCurrentText("By Subject")
            assert {
                dialog.val_combo.itemText(index)
                for index in range(dialog.val_combo.count())
            } == {"Disable", "By Trial", "By Session", "By Subject"}
            assert dialog.val_combo.currentText() == "By Trial"
            dialog.val_combo.setCurrentText("By Subject")
            dialog.train_type_combo.setCurrentText("Individual")
            assert dialog.test_combo.currentText() == "By Trial"
            assert dialog.val_combo.currentText() == "Disable"

    def test_step_one_projects_backend_strategies_after_training_mode_toggle(
        self,
        qtbot,
    ):
        from XBrainLab.backend.splitting.options import TrainingType
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        context = split_context()
        dialog = DataSplittingDialog(
            None,
            **dialog_context_kwargs(context=context),
        )
        qtbot.addWidget(dialog)

        assert [
            dialog.test_combo.itemText(index)
            for index in range(dialog.test_combo.count())
        ] == list(context.full_test_strategies)
        assert [
            dialog.val_combo.itemText(index)
            for index in range(dialog.val_combo.count())
        ] == list(
            context.validation_strategies_for("Full Data", test_strategy="By Trial")
        )

        dialog.train_type_combo.setCurrentText(TrainingType.IND.value)

        assert [
            dialog.test_combo.itemText(index)
            for index in range(dialog.test_combo.count())
        ] == list(context.individual_test_strategies)
        assert [
            dialog.val_combo.itemText(index)
            for index in range(dialog.val_combo.count())
        ] == list(
            context.validation_strategies_for("Individual", test_strategy="By Trial")
        )
        assert dialog.test_combo.currentText() in context.individual_test_strategies
        assert (
            dialog.val_combo.currentText() in context.individual_validation_strategies
        )

    @pytest.mark.parametrize(
        ("mode", "strategy", "expected_mode", "expected_strategy"),
        [
            ("IND", "SESSION", "Individual", "By Session"),
            ("FULL", "SUBJECT", "Full Data", "By Subject"),
            ("TrainingType.FULL", "SplitByType.SUBJECT", "Full Data", "By Subject"),
            ("Full Data", "By Subject", "Full Data", "By Subject"),
        ],
    )
    def test_reopen_saved_split_keeps_strategy_and_preview_fingerprint(
        self, qtbot, mode, strategy, expected_mode, expected_strategy
    ):
        from XBrainLab.backend.splitting.specification import DatasetSplitSpecification
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
            DataSplittingPreviewDialog,
        )

        saved = DatasetSplitSpecification.from_payload(
            {
                "train_type": mode,
                "is_cross_validation": False,
                "seed": 91,
                "test_splitters": [
                    {"split_type": strategy, "split_unit": "NUMBER", "value": "2"}
                ],
                "val_splitters": []
                if mode == "IND"
                else [
                    {
                        "split_type": "ValSplitByType.SESSION",
                        "split_unit": "SplitUnit.RATIO",
                        "value": "0.3",
                    }
                ],
            }
        )
        fingerprint = saved.fingerprint
        dialog = DataSplittingDialog(
            None, initial_specification=saved, **dialog_context_kwargs()
        )
        qtbot.addWidget(dialog)
        assert dialog.train_type_combo.currentText() == expected_mode
        assert dialog.test_combo.currentText() == expected_strategy
        assert dialog.val_combo.currentText() == (
            "Disable" if mode == "IND" else "By Session"
        )
        with patch.object(DataSplittingPreviewDialog, "exec", return_value=False):
            dialog.confirm()
        preview = dialog.step2_window
        qtbot.addWidget(preview)
        preview.preview_worker.join(timeout=1)
        unit, amount = preview.test_widgets[0]
        assert (unit.currentText(), amount.text()) == ("Number", "2")
        if mode != "IND":
            val_unit, val_amount = preview.val_widgets[0]
            assert (val_unit.currentText(), val_amount.text()) == ("Ratio", "0.3")
        assert preview.get_preview_receipt().specification_fingerprint == fingerprint
        assert preview.get_result() == saved.to_payload()
        assert dialog.initial_specification == saved
        amount.clear()
        assert preview.get_preview_receipt() is None
        assert preview.get_current_specification().test_splitters[0].value == ""
        assert saved.fingerprint == fingerprint

    def test_reopen_keeps_saved_split_over_conflicting_assistant_hints(
        self,
        qtbot,
    ):
        """Application-owned state wins when a dialog is reopened from a draft."""
        from XBrainLab.backend.splitting.specification import DatasetSplitSpecification
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        specification = DatasetSplitSpecification.from_payload(
            {
                "train_type": "Full Data",
                "is_cross_validation": False,
                "seed": 91,
                "val_splitters": [
                    {
                        "split_type": "By Session",
                        "split_unit": "Ratio",
                        "value": "0.2",
                        "is_option": True,
                    }
                ],
                "test_splitters": [
                    {
                        "split_type": "By Subject",
                        "split_unit": "Ratio",
                        "value": "0.3",
                        "is_option": True,
                    }
                ],
            }
        )
        dialog = DataSplittingDialog(
            None,
            initial_specification=specification,
            initial_values={
                "training_mode": "individual",
                "split_strategy": "subject",
                "test_ratio": "0.9",
            },
            **dialog_context_kwargs(),
        )
        qtbot.addWidget(dialog)

        assert dialog.train_type_combo.currentText() == "Full Data"
        assert dialog.test_combo.currentText() == "By Subject"
        assert dialog.val_combo.currentText() == "By Session"

        with patch(
            "XBrainLab.ui.dialogs.dataset.data_splitting_dialog."
            "DataSplittingPreviewDialog"
        ) as preview_dialog:
            preview_dialog.return_value.exec.return_value = False
            dialog.confirm()

        step_two = preview_dialog.call_args.kwargs["initial_specification"]
        assert step_two is specification
        assert step_two.test_splitters[0].value == "0.3"
        assert step_two.val_splitters[0].value == "0.2"

    def test_back_preserves_the_unconfirmed_step_two_draft(self, qtbot):
        from XBrainLab.backend.splitting.specification import DatasetSplitSpecification
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        original = DatasetSplitSpecification.from_payload(
            {
                "train_type": "Full Data",
                "is_cross_validation": False,
                "val_splitters": [
                    {"split_type": "By Trial", "split_unit": "Ratio", "value": "0.2"}
                ],
                "test_splitters": [
                    {"split_type": "By Trial", "split_unit": "Ratio", "value": "0.2"}
                ],
            }
        )
        revised = DatasetSplitSpecification.from_payload(
            {
                **original.to_payload(),
                "test_splitters": [
                    {"split_type": "By Trial", "split_unit": "Ratio", "value": "0.3"}
                ],
            }
        )
        dialog = DataSplittingDialog(
            None,
            initial_specification=original,
            **dialog_context_kwargs(),
        )
        qtbot.addWidget(dialog)

        with patch(
            "XBrainLab.ui.dialogs.dataset.data_splitting_dialog.DataSplittingPreviewDialog"
        ) as preview_dialog:
            preview_dialog.return_value.exec.return_value = False
            preview_dialog.return_value.get_current_specification.return_value = revised
            dialog.confirm()

        assert dialog.initial_specification is revised

    def test_assistant_handoff_prefills_explicit_split_choices(
        self,
        qtbot,
    ):
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dialog = DataSplittingDialog(
            None,
            **dialog_context_kwargs(),
            initial_values={
                "training_mode": "individual",
                "split_strategy": "subject",
                "test_ratio": "0.3",
            },
        )
        qtbot.addWidget(dialog)

        assert dialog.train_type_combo.currentText() == "Individual"
        assert dialog.test_combo.currentText() == "By Trial"
        assert dialog.val_combo.currentText() == "Disable"
        assert dialog.initial_values["test_ratio"] == "0.3"

    @pytest.mark.parametrize("available_width", [752, 760])
    def test_narrow_geometry_reflows_and_keeps_confirm_visible(
        self,
        qtbot,
        available_width,
    ):
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dlg = DataSplittingDialog(None, **dialog_context_kwargs())
        qtbot.addWidget(dlg)
        dlg.resize(available_width, 700)
        dlg.show()
        qtbot.wait(10)

        preview = dlg.findChild(QFrame, "DataSplitPreviewGroup")
        settings = dlg.findChild(QFrame, "DataSplitOptionsGroup")
        assert preview is not None
        assert settings is not None
        assert dlg.btn_confirm is not None
        assert dlg.minimumSizeHint().width() <= available_width
        assert settings.geometry().top() >= preview.geometry().bottom()
        assert abs(settings.geometry().left() - preview.geometry().left()) <= 2
        assert settings.geometry().width() >= preview.geometry().width() - 4
        assert dlg.btn_confirm.isVisible()

        confirm_bottom_right = dlg.btn_confirm.mapTo(
            dlg,
            dlg.btn_confirm.rect().bottomRight(),
        )
        assert confirm_bottom_right.x() < dlg.width()
        assert confirm_bottom_right.y() < dlg.height()

        image = dlg.grab().toImage()
        confirm_center = dlg.btn_confirm.mapTo(dlg, dlg.btn_confirm.rect().center())
        assert not image.isNull()
        assert image.pixelColor(confirm_center).name() != "#1b1b1d"

    @pytest.mark.parametrize(
        ("width", "height", "expected_direction"),
        (
            (752, 470, QBoxLayout.Direction.TopToBottom),
            (920, 700, QBoxLayout.Direction.LeftToRight),
        ),
        ids=("short-narrow", "wide"),
    )
    def test_split_setting_inputs_are_reachable_in_the_content_viewport(
        self,
        qtbot,
        monkeypatch,
        width,
        height,
        expected_direction,
    ):
        """Every editable Step 1 control is reachable in its real viewport."""
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dialog = DataSplittingDialog(None, **dialog_context_kwargs())
        qtbot.addWidget(dialog)
        if width >= 920:
            # Offscreen test displays may be narrower than the normal desktop
            # geometry. Isolate that BaseDialog clamp so this remains a real
            # wide-layout viewport assertion rather than another narrow case.
            monkeypatch.setattr(dialog, "_fit_to_available_screen", lambda: None)
        dialog.resize(width, height)
        dialog.show()
        qtbot.wait(10)

        assert dialog.width() == width
        assert dialog.height() == height
        assert dialog.content_layout is not None
        assert dialog.content_scroll is not None
        assert dialog.options_group is not None
        if expected_direction == QBoxLayout.Direction.TopToBottom:
            dialog.content_scroll.verticalScrollBar().setValue(
                dialog.content_scroll.verticalScrollBar().maximum()
            )
        qtbot.wait(10)
        viewport = dialog.content_scroll.viewport()
        assert viewport is not None
        for control in (
            dialog.train_type_combo,
            dialog.test_combo,
            dialog.val_combo,
            dialog.cv_check,
        ):
            assert control is not None
            control_rect = control.rect()
            assert viewport.rect().contains(
                control.mapTo(viewport, control_rect.topLeft())
            )
            assert viewport.rect().contains(
                control.mapTo(viewport, control_rect.bottomRight())
            )
        assert dialog.content_layout.direction() == expected_direction

    def test_real_study_requires_explicit_service_context(self, qtbot):
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        class RealStudyParent(QWidget):
            def __init__(self) -> None:
                super().__init__()
                self.study = Study()

        parent = RealStudyParent()
        qtbot.addWidget(parent)

        dlg = DataSplittingDialog(parent)
        qtbot.addWidget(dlg)

        assert dlg.split_context is None
        assert not hasattr(dlg, "epoch_data")
        assert not hasattr(dlg, "dataset_generator")
        assert dlg.btn_confirm is not None
        assert not dlg.btn_confirm.isEnabled()
        assert dlg.blocked_label is not None
        assert "context is unavailable" in dlg.blocked_label.text()

    def test_confirm_without_epoch_data_does_not_open_preview(
        self,
        qtbot,
    ):
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dlg = DataSplittingDialog(
            None,
            **dialog_context_kwargs(context=split_context(epoch_available=False)),
        )
        qtbot.addWidget(dlg)

        with patch(
            "XBrainLab.ui.dialogs.dataset.data_splitting_dialog."
            "DataSplittingPreviewDialog"
        ) as MockPreview:
            dlg.confirm()

        MockPreview.assert_not_called()
        assert dlg.get_result() is None

    def test_preview_dialog_rejects_missing_epoch_data(self, qtbot):
        from XBrainLab.backend.splitting.config import DataSplittingConfig
        from XBrainLab.backend.splitting.options import TrainingType
        from XBrainLab.ui.dialogs.dataset.data_splitting_preview_dialog import (
            DataSplittingPreviewDialog,
        )

        config = DataSplittingConfig(
            train_type=TrainingType.FULL,
            is_cross_validation=False,
            val_splitter_list=[],
            test_splitter_list=[],
        )

        kwargs = dialog_context_kwargs(
            context=split_context(epoch_available=False),
        )
        with pytest.raises(ValueError, match="Create EEG epochs"):
            DataSplittingPreviewDialog(
                None,
                "Data Splitting Step 2",
                config=config,
                **kwargs,
            )

    def test_preview_dialog_uses_frameless_summary_cards(self, qtbot):
        from XBrainLab.backend.splitting.config import DataSplittingConfig
        from XBrainLab.backend.splitting.options import (
            SplitByType,
            TrainingType,
            ValSplitByType,
        )
        from XBrainLab.ui.dialogs.dataset.data_splitting_preview_dialog import (
            DataSplittingPreviewDialog,
        )

        config = DataSplittingConfig(
            train_type=TrainingType.FULL,
            is_cross_validation=True,
            val_splitter_list=[DataSplitter(ValSplitByType.TRIAL)],
            test_splitter_list=[DataSplitter(SplitByType.TRIAL)],
        )

        with patch("threading.Thread") as mock_thread:
            mock_thread.return_value.is_alive.return_value = False
            dlg = DataSplittingPreviewDialog(
                None,
                "Data Splitting Step 2",
                config=config,
                **dialog_context_kwargs(),
            )

        qtbot.addWidget(dlg)
        if dlg.timer is not None:
            dlg.timer.stop()
        if dlg.preview_debounce_timer is not None:
            dlg.preview_debounce_timer.stop()

        summary_panels = [
            frame
            for frame in dlg.findChildren(QFrame)
            if frame.objectName() == "SplitPreviewSummaryPanel"
        ]
        assert len(summary_panels) == 3
        assert all(
            panel.frameShape() == QFrame.Shape.NoFrame for panel in summary_panels
        )
        assert dlg.tree is not None
        assert dlg.tree.frameShape() == QFrame.Shape.NoFrame
        results_panel = dlg.findChild(QFrame, "SplitPreviewPanel")
        assert results_panel is not None
        assert results_panel.frameShape() == QFrame.Shape.NoFrame
        assert "QFrame#SplitPreviewSummaryPanel" in dlg.styleSheet()
        assert "QFrame#SplitPreviewPanel" in dlg.styleSheet()
        assert "QFrame#SplitPreviewSummaryPanel QLabel" in dlg.styleSheet()
        summary_label_style = dlg.styleSheet().split(
            "QFrame#SplitPreviewSummaryPanel QLabel",
            1,
        )[1]
        summary_label_style = summary_label_style.split("}", 1)[0]
        assert "background: transparent;" in summary_label_style
        split_panel_style = dlg.styleSheet().split("QFrame#SplitPreviewPanel", 1)[1]
        split_panel_style = split_panel_style.split("}", 1)[0]
        assert "border: none;" in split_panel_style
        assert "border: none;" in dlg.styleSheet()

        dlg.tree.clear()
        rows = []
        for name in ("Fold_0", "Fold_1"):
            row = QTreeWidgetItem(dlg.tree)
            row.setText(0, name)
            rows.append(row)
        dlg._resize_tree_to_rows()
        dlg.show()
        qtbot.wait(10)

        last_row = dlg.tree.visualItemRect(rows[-1])
        viewport = dlg.tree.viewport()
        assert viewport is not None
        unused_viewport_height = viewport.height() - last_row.bottom()
        assert unused_viewport_height <= 12
        assert (
            dlg.tree.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        assert "gridline-color: transparent;" in dlg.tree.styleSheet()

    def test_data_splitting_cards_do_not_draw_internal_vertical_frame_lines(
        self,
        qtbot,
    ):
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dlg = DataSplittingDialog(None, **dialog_context_kwargs())
        qtbot.addWidget(dlg)

        for object_name in ("DataSplitPreviewGroup", "DataSplitOptionsGroup"):
            frame = dlg.findChild(QFrame, object_name)
            assert frame is not None
            assert frame.frameShape() == QFrame.Shape.NoFrame
        assert (
            "QFrame#DataSplitPreviewGroup,\n        QFrame#DataSplitOptionsGroup"
            in (dlg.styleSheet())
        )
        assert "border: none;" in dlg.styleSheet()

    def test_data_splitting_buttons_do_not_render_enter_glyphs(
        self,
        qtbot,
    ):
        from XBrainLab.backend.splitting.config import DataSplittingConfig
        from XBrainLab.backend.splitting.options import (
            SplitByType,
            TrainingType,
            ValSplitByType,
        )
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )
        from XBrainLab.ui.dialogs.dataset.data_splitting_preview_dialog import (
            DataSplittingPreviewDialog,
        )

        dialog = DataSplittingDialog(None, **dialog_context_kwargs())
        qtbot.addWidget(dialog)

        config = DataSplittingConfig(
            train_type=TrainingType.FULL,
            is_cross_validation=True,
            val_splitter_list=[DataSplitter(ValSplitByType.TRIAL)],
            test_splitter_list=[DataSplitter(SplitByType.TRIAL)],
        )
        with patch("threading.Thread") as mock_thread:
            mock_thread.return_value.is_alive.return_value = False
            preview = DataSplittingPreviewDialog(
                None,
                "Data Splitting Step 2",
                config=config,
                **dialog_context_kwargs(),
            )
        qtbot.addWidget(preview)
        if preview.timer is not None:
            preview.timer.stop()
        if preview.preview_debounce_timer is not None:
            preview.preview_debounce_timer.stop()

        for button in (dialog.btn_confirm, preview.btn_confirm):
            assert button is not None
            assert button.text() == "Confirm"
            assert not button.autoDefault()
            assert not button.isDefault()
            assert button.icon().isNull()

    def test_default_split_config_uses_trainable_trial_test_and_disabled_validation(
        self,
        qtbot,
    ):
        from XBrainLab.backend.splitting.options import SplitByType
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dlg = DataSplittingDialog(None, **dialog_context_kwargs())
        qtbot.addWidget(dlg)

        with patch(
            "XBrainLab.ui.dialogs.dataset.data_splitting_dialog."
            "DataSplittingPreviewDialog"
        ) as MockPreview:
            MockPreview.return_value.exec.return_value = False

            dlg.confirm()

        config = MockPreview.call_args.kwargs["config"]
        assert config.test_splitter_list[0].split_type == SplitByType.TRIAL
        assert config.val_splitter_list == []

    def test_validation_disable_passes_an_empty_validation_rule_to_step_two(
        self,
        qtbot,
    ):
        """Disable is canonical absence, not a truthy disabled splitter."""
        from XBrainLab.backend.splitting.options import ValSplitByType
        from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
            DataSplittingDialog,
        )

        dialog = DataSplittingDialog(None, **dialog_context_kwargs())
        qtbot.addWidget(dialog)
        dialog.val_combo.setCurrentText(ValSplitByType.DISABLE.value)

        with patch(
            "XBrainLab.ui.dialogs.dataset.data_splitting_dialog."
            "DataSplittingPreviewDialog"
        ) as preview_dialog:
            preview_dialog.return_value.exec.return_value = False
            dialog.confirm()

        config = preview_dialog.call_args.kwargs["config"]
        assert config.val_splitter_list == []
