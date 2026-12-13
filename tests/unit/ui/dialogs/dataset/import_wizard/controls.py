"""Shared Qt wizard fixtures and observable control queries."""

from PyQt6.QtWidgets import (
    QComboBox,
    QGroupBox,
    QLabel,
    QPushButton,
    QWidget,
)

from XBrainLab.backend.load_data.review import ValidationDecision
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)


def _visible_class_editors(dialog):
    """Find editable cells by the event code printed beside each one."""
    for name, column in (
        ("DataImportInternalLabelsTable", 3),
        ("DataImportClassMapTable", 1),
    ):
        table = dialog.event_group.findChild(QWidget, name)
        if table is not None:
            grid = table.layout()
            return {
                grid.itemAtPosition(row, 0).widget().text(): editor.widget()
                for row in range(1, grid.rowCount())
                if (editor := grid.itemAtPosition(row, column))
                and isinstance(editor.widget(), QComboBox)
            }
    return {}


def _metadata(file, *, subject, session="", task="", run=""):
    """Plain values have a safe decision. Pass a pair to model another decision."""

    def field(item):
        value, decision = item if isinstance(item, tuple) else (item, "safe")
        return {"value": value, "decision": decision}

    return {
        "file": file,
        "subject": field(subject),
        "session": field(session),
        "task": field(task),
        "run": field(run),
    }


def _show_wizard(qtbot, dialog, width=1040, height=760):
    dialog.resize(width, height)
    dialog.show()
    qtbot.wait(0)


def _make_dialog(qtbot, **options):
    dialog = DataInterpretationPreviewDialog(**options)
    qtbot.addWidget(dialog)
    return dialog


def _gdf_scan(label_path=None):
    scan = {"source_path": "/tmp/source", "eeg_files": ["/tmp/source/A01T.gdf"]}
    if label_path is not None:
        scan["label_carriers"] = [label_path]
    return scan


def _review_action(
    *,
    target_step: str,
    issue: str,
    severity: str,
    impact: str = "This choice affects the imported interpretation.",
    next_action: str = "Review this choice before importing.",
) -> dict[str, str]:
    return {
        "target_step": target_step,
        "issue": issue,
        "impact": impact,
        "next_action": next_action,
        "severity": severity,
    }


def _validation_decision(
    decision: str,
    action_items: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    return ValidationDecision(
        candidate_id="ui-test-candidate",
        decision=decision,
        action_items=action_items or [],
    ).to_dict()


def _group_text(dialog, title: str) -> str:
    if title in getattr(dialog, "_step_titles", []):
        panel = dialog.step_stack.widget(dialog._step_titles.index(title))
        if panel is not None:
            return "\n".join(
                label.text()
                for label in panel.findChildren(QLabel)
                if label.text().strip()
            )
    for group in dialog.findChildren(QGroupBox):
        if group.title() != title:
            continue
        return "\n".join(
            label.text() for label in group.findChildren(QLabel) if label.text().strip()
        )
    return ""


def _visible_step_text(dialog, title: str) -> str:
    panel = dialog.step_stack.widget(dialog._step_titles.index(title))
    return "\n".join(
        label.text()
        for label in panel.findChildren(QLabel)
        if label.text().strip() and label.isVisibleTo(panel)
    )


def _click_button(dialog, text: str, *, event_code: str | None = None) -> None:
    panel = dialog.step_stack.currentWidget()
    fallback: QPushButton | None = None
    for button in panel.findChildren(QPushButton):
        if button.text() == text:
            if event_code is not None and button.property("event_code") != event_code:
                continue
            if button.isVisibleTo(panel):
                button.click()
                return
            fallback = button
    if fallback is not None:
        fallback.click()
        return
    raise AssertionError(f"No visible button with text {text!r}")


def _visible_group_titles(dialog) -> list[str]:
    panel_titles = [
        label.text()
        for label in dialog.findChildren(QLabel)
        if (
            label.objectName() == "DataImportPanelTitle"
            and label.text().strip()
            and label.isVisible()
        )
    ]
    group_titles = [
        group.title()
        for group in dialog.findChildren(QGroupBox)
        if group.title() and group.isVisible()
    ]
    return [*panel_titles, *group_titles]


def _show_step(dialog, title: str) -> None:
    index = dialog._step_titles.index(title)
    dialog._go_to_step(index)


def _widget_left(widget, dialog) -> int:
    return widget.mapTo(dialog, widget.rect().topLeft()).x()
