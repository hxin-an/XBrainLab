"""Observable split selection, viewport, and preview-canvas behavior."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QComboBox,
    QFrame,
    QLabel,
    QTreeWidgetItem,
    QWidget,
)

from tests.unit.ui.data_split_test_support import (
    dialog_context_kwargs,
    split_context,
)
from XBrainLab.backend.splitting.config import DataSplitter, DataSplittingConfig
from XBrainLab.backend.splitting.options import (
    SplitByType,
    TrainingType,
    ValSplitByType,
)
from XBrainLab.backend.splitting.specification import (
    DatasetSplitRule,
    DatasetSplitSpecification,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
    DataSplittingDialog,
    DrawColor,
    PreviewCanvas,
    _Region,
)
from XBrainLab.ui.dialogs.dataset.data_splitting_preview_dialog import (
    DataSplittingPreviewDialog,
)


@pytest.fixture
def dialog(qtbot) -> DataSplittingDialog:
    step_one = DataSplittingDialog(None, **dialog_context_kwargs())
    qtbot.addWidget(step_one)
    return step_one


def _choices(dialog: DataSplittingDialog) -> tuple[QComboBox, QComboBox, QComboBox]:
    assert dialog.train_type_combo is not None
    assert dialog.test_combo is not None
    assert dialog.val_combo is not None
    return dialog.train_type_combo, dialog.test_combo, dialog.val_combo


def _items(combo: QComboBox) -> list[str]:
    return [combo.itemText(index) for index in range(combo.count())]


def _open_preview(qtbot, dialog: DataSplittingDialog) -> DataSplittingPreviewDialog:
    """Exercise the real Step 2 handoff without entering a modal event loop."""
    with patch.object(DataSplittingPreviewDialog, "exec", return_value=False):
        dialog.confirm()
    preview = dialog.step2_window
    assert preview is not None
    qtbot.addWidget(preview)
    assert preview.preview_worker is not None
    preview.preview_worker.join(timeout=1)
    assert not preview.preview_worker.is_alive()
    return preview


class TestPreviewCanvas:
    def test_adjacent_color_blocks_do_not_leave_background_gaps(self, qtbot):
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
        self, qtbot, dialog: DataSplittingDialog, monkeypatch
    ):
        # Offscreen has a 800 px screen; exercise the normal desktop layout here.
        # Separate narrow-viewport tests retain BaseDialog's screen clamp.
        monkeypatch.setattr(dialog, "_fit_to_available_screen", lambda: None)
        dialog.resize(860, 460)
        dialog.show()
        qtbot.wait(20)
        titles = dialog.findChildren(QLabel, "DataSplitSectionTitle")
        assert len(titles) == 2
        left, right = (title.mapTo(dialog, QPoint()) for title in titles)
        assert abs(left.y() - right.y()) <= 2
        training, testing, validation = _choices(dialog)
        labels = dialog.findChildren(QLabel)
        assert dialog.cv_check is not None
        column = dialog.cv_check.mapTo(dialog, QPoint()).x()
        assert column >= right.x() + 12
        for combo in (training, testing, validation):
            label = next(label for label in labels if label.buddy() is combo)
            assert label.mapTo(dialog, QPoint()).x() == column
        training_to_testing_gap = testing.y() - training.geometry().bottom() - 1
        testing_to_validation_gap = validation.y() - testing.geometry().bottom() - 1
        assert training_to_testing_gap == testing_to_validation_gap == 10
        assert 800 <= dialog.width() <= 900
        assert dialog.height() <= 500
        for widget in (
            dialog.canvas,
            training,
            testing,
            validation,
            dialog.cv_check,
            dialog.btn_confirm,
        ):
            assert widget is not None
            assert widget.visibleRegion().contains(widget.rect())

    @pytest.mark.parametrize("name", ["train_type_combo", "test_combo", "val_combo"])
    def test_split_popup_has_no_white_bands_and_keeps_keyboard_selection(
        self, qtbot, dialog: DataSplittingDialog, name
    ):
        dialog.show()
        combo = getattr(dialog, name)
        assert isinstance(combo, QComboBox)
        assert dialog.content_scroll is not None
        dialog.content_scroll.ensureWidgetVisible(combo)
        combo.showPopup()
        QApplication.processEvents()
        view = combo.view()
        assert view is not None
        popup = view.window()
        assert popup is not None
        image = popup.grab().toImage()
        for y in (2, image.height() - 3):
            pixels = (image.pixelColor(x, y) for x in range(3, image.width() - 3))
            near_white = sum(
                min(pixel.red(), pixel.green(), pixel.blue()) >= 220 for pixel in pixels
            )
            assert near_white / (image.width() - 6) < 0.1
        last = combo.count() - 1
        qtbot.keyClick(view, Qt.Key.Key_End)
        qtbot.keyClick(view, Qt.Key.Key_Return)
        assert combo.currentIndex() == last
        assert not popup.isVisible()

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
        dialog: DataSplittingDialog,
    ):
        """A user cannot select retired Independent/Subject test modes."""

        training, testing, validation = _choices(dialog)
        training.setCurrentText(TrainingType.IND.value)

        assert set(_items(testing)) == {"By Trial", "By Session"}
        assert set(_items(validation)) == {"Disable", "By Trial"}

    @pytest.mark.parametrize("training_mode", ["Full Data", "Individual"])
    def test_validation_options_follow_test_coarseness_and_preserve_valid_selection(
        self, dialog: DataSplittingDialog, training_mode
    ):
        training, testing, validation = _choices(dialog)
        training.setCurrentText(training_mode)
        testing.setCurrentText("By Session")
        validation.setCurrentText("By Session")
        assert set(_items(validation)) == {"Disable", "By Trial", "By Session"}

        testing.setCurrentText("By Trial")
        assert set(_items(validation)) == {"Disable", "By Trial"}
        assert validation.currentText() == "Disable"

        validation.setCurrentText("By Trial")
        testing.setCurrentText("By Session")
        assert validation.currentText() == "By Trial"
        if training_mode == "Full Data":
            testing.setCurrentText("By Subject")
            assert set(_items(validation)) == {
                "Disable",
                "By Trial",
                "By Session",
                "By Subject",
            }
            assert validation.currentText() == "By Trial"
            validation.setCurrentText("By Subject")
            training.setCurrentText("Individual")
            assert testing.currentText() == "By Trial"
            assert validation.currentText() == "Disable"

    def test_step_one_projects_backend_strategies_after_training_mode_toggle(
        self,
        qtbot,
    ):
        context = split_context()
        dialog = DataSplittingDialog(None, **dialog_context_kwargs(context=context))
        qtbot.addWidget(dialog)

        training, testing, validation = _choices(dialog)
        assert _items(testing) == list(context.full_test_strategies)
        assert _items(validation) == list(
            context.validation_strategies_for("Full Data", test_strategy="By Trial")
        )

        training.setCurrentText(TrainingType.IND.value)

        assert _items(testing) == list(context.individual_test_strategies)
        assert _items(validation) == list(
            context.validation_strategies_for("Individual", test_strategy="By Trial")
        )
        assert testing.currentText() in context.individual_test_strategies
        assert validation.currentText() in context.individual_validation_strategies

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
        training, testing, validation = _choices(dialog)
        assert training.currentText() == expected_mode
        assert testing.currentText() == expected_strategy
        assert validation.currentText() == (
            "Disable" if mode == "IND" else "By Session"
        )
        preview = _open_preview(qtbot, dialog)
        unit, amount = preview.test_widgets[0]
        assert (unit.currentText(), amount.text()) == ("Number", "2")
        if mode != "IND":
            val_unit, val_amount = preview.val_widgets[0]
            assert (val_unit.currentText(), val_amount.text()) == ("Ratio", "0.3")
        receipt = preview.get_preview_receipt()
        assert receipt is not None
        assert receipt.specification_fingerprint == fingerprint
        assert preview.get_result() == saved.to_payload()
        assert dialog.initial_specification == saved
        amount.clear()
        assert preview.get_preview_receipt() is None
        draft = preview.get_current_specification()
        assert draft is not None
        assert draft.test_splitters[0].value == ""
        assert saved.fingerprint == fingerprint

    def test_reopen_keeps_saved_split_over_conflicting_assistant_hints(
        self,
        qtbot,
    ):
        """Application-owned state wins when a dialog is reopened from a draft."""

        specification = DatasetSplitSpecification(
            train_type="Full Data",
            is_cross_validation=False,
            seed=91,
            val_splitters=(DatasetSplitRule("By Session", "Ratio", "0.2"),),
            test_splitters=(DatasetSplitRule("By Subject", "Ratio", "0.3"),),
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

        training, testing, validation = _choices(dialog)
        assert training.currentText() == "Full Data"
        assert testing.currentText() == "By Subject"
        assert validation.currentText() == "By Session"

        step_two = _open_preview(qtbot, dialog).initial_specification
        assert step_two is not None and step_two is specification
        assert step_two.test_splitters[0].value == "0.3"
        assert step_two.val_splitters[0].value == "0.2"

    def test_back_preserves_the_unconfirmed_step_two_draft(self, qtbot):
        original = DatasetSplitSpecification(
            train_type="Full Data",
            is_cross_validation=False,
            val_splitters=(DatasetSplitRule("By Trial", "Ratio", "0.2"),),
            test_splitters=(DatasetSplitRule("By Trial", "Ratio", "0.2"),),
        )
        revised = replace(
            original, test_splitters=(DatasetSplitRule("By Trial", "Ratio", "0.3"),)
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

        training, testing, validation = _choices(dialog)
        assert training.currentText() == "Individual"
        assert testing.currentText() == "By Trial"
        assert validation.currentText() == "Disable"
        assert dialog.initial_values["test_ratio"] == "0.3"

    @pytest.mark.parametrize("available_width", [752, 760])
    def test_narrow_geometry_reflows_and_keeps_confirm_visible(
        self,
        qtbot,
        dialog: DataSplittingDialog,
        available_width,
    ):
        dialog.resize(available_width, 700)
        dialog.show()
        qtbot.wait(10)

        preview = dialog.findChild(QFrame, "DataSplitPreviewGroup")
        settings = dialog.findChild(QFrame, "DataSplitOptionsGroup")
        assert preview is not None
        assert settings is not None
        assert dialog.btn_confirm is not None
        assert dialog.minimumSizeHint().width() <= available_width
        assert settings.geometry().top() >= preview.geometry().bottom()
        assert abs(settings.geometry().left() - preview.geometry().left()) <= 2
        assert settings.geometry().width() >= preview.geometry().width() - 4
        assert dialog.btn_confirm.isVisible()

        confirm_bottom_right = dialog.btn_confirm.mapTo(
            dialog,
            dialog.btn_confirm.rect().bottomRight(),
        )
        assert confirm_bottom_right.x() < dialog.width()
        assert confirm_bottom_right.y() < dialog.height()

        image = dialog.grab().toImage()
        confirm_center = dialog.btn_confirm.mapTo(
            dialog, dialog.btn_confirm.rect().center()
        )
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
        dialog: DataSplittingDialog,
        monkeypatch,
        width,
        height,
        expected_direction,
    ):
        """Every editable Step 1 control is reachable in its real viewport."""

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
            scrollbar = dialog.content_scroll.verticalScrollBar()
            assert scrollbar is not None
            scrollbar.setValue(scrollbar.maximum())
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

    @pytest.fixture
    def trial_preview(self, qtbot):
        config = DataSplittingConfig(
            train_type=TrainingType.FULL,
            is_cross_validation=True,
            val_splitter_list=[DataSplitter(ValSplitByType.TRIAL)],
            test_splitter_list=[DataSplitter(SplitByType.TRIAL)],
        )
        dialog = DataSplittingPreviewDialog(
            None, "Data Splitting Step 2", config=config, **dialog_context_kwargs()
        )
        qtbot.addWidget(dialog)
        if dialog.timer is not None:
            dialog.timer.stop()
        if dialog.preview_debounce_timer is not None:
            dialog.preview_debounce_timer.stop()
        return dialog

    def test_preview_dialog_uses_frameless_summary_cards(self, qtbot, trial_preview):
        dlg = trial_preview
        summary_panels = dlg.findChildren(QFrame, "SplitPreviewSummaryPanel")
        assert len(summary_panels) == 3
        assert all(
            panel.frameShape() == QFrame.Shape.NoFrame for panel in summary_panels
        )
        assert dlg.tree is not None
        assert dlg.tree.frameShape() == QFrame.Shape.NoFrame
        results_panel = dlg.findChild(QFrame, "SplitPreviewPanel")
        assert results_panel is not None
        assert results_panel.frameShape() == QFrame.Shape.NoFrame
        style = dlg.styleSheet()
        for selector, declaration in (
            ("QFrame#SplitPreviewSummaryPanel QLabel", "background: transparent;"),
            ("QFrame#SplitPreviewPanel", "border: none;"),
        ):
            assert selector in style
            assert declaration in style.split(selector, 1)[1].split("}", 1)[0]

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
        dialog: DataSplittingDialog,
    ):
        for object_name in ("DataSplitPreviewGroup", "DataSplitOptionsGroup"):
            frame = dialog.findChild(QFrame, object_name)
            assert frame is not None
            assert frame.frameShape() == QFrame.Shape.NoFrame
        assert (
            "QFrame#DataSplitPreviewGroup,\n        QFrame#DataSplitOptionsGroup"
            in (dialog.styleSheet())
        )
        assert "border: none;" in dialog.styleSheet()

    def test_data_splitting_buttons_do_not_render_enter_glyphs(
        self,
        dialog: DataSplittingDialog,
        trial_preview,
    ):
        for button in (dialog.btn_confirm, trial_preview.btn_confirm):
            assert button is not None
            assert button.text() == "Confirm"
            assert not button.autoDefault()
            assert not button.isDefault()
            assert button.icon().isNull()

    def test_default_split_config_uses_trainable_trial_test_and_disabled_validation(
        self,
        qtbot,
        dialog: DataSplittingDialog,
    ):
        config = _open_preview(qtbot, dialog).config
        assert config.test_splitter_list[0].split_type == SplitByType.TRIAL
        assert config.val_splitter_list == []

    def test_validation_disable_passes_an_empty_validation_rule_to_step_two(
        self,
        qtbot,
        dialog: DataSplittingDialog,
    ):
        """Disable is canonical absence, not a truthy disabled splitter."""

        assert dialog.val_combo is not None
        dialog.val_combo.setCurrentText(ValSplitByType.TRIAL.value)
        assert dialog.val_combo.currentText() == ValSplitByType.TRIAL.value
        dialog.val_combo.setCurrentText(ValSplitByType.DISABLE.value)

        config = _open_preview(qtbot, dialog).config
        assert config.val_splitter_list == []
