"""Editable event role and class name cells shared by both label modes."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QComboBox, QTreeWidget, QTreeWidgetItem, QWidget

from XBrainLab.backend.event_semantics import nonblank_class_map
from XBrainLab.backend.load_data.choices import selected_event_roles
from XBrainLab.ui.dialogs.dataset.wizard_widgets import (
    combo_current_data,
    event_grid,
    grid_text,
    label_choice_display,
    prepare_table_combo,
    rule_combo,
)


def _nonblank_mapping(values: Any) -> dict[str, str]:
    return nonblank_class_map(values) if isinstance(values, dict) else {}


def staged_roles(
    choices: dict[str, Any],
) -> dict[str, str]:
    raw_selection = choices.get("internal_event_selection")
    selection = raw_selection if isinstance(raw_selection, dict) else {}
    roles = selected_event_roles(
        {
            key: [
                text for code in selection.get(key) or [] if (text := str(code).strip())
            ]
            for key in ("label_event_codes", "not_label_event_codes")
        }
    )
    raw_roles = choices.get("event_roles")
    if isinstance(raw_roles, dict):
        for code, role in raw_roles.items():
            code_text = str(code).strip()
            role_text = str(role).strip().lower()
            if code_text and role_text in {"class label", "not a label"}:
                roles[code_text] = role_text
    return roles


class EventEditors:
    """Keep entered names when the internal event table is re-created."""

    def __init__(
        self,
        preview: dict[str, Any],
        choices: dict[str, Any],
        changed: Callable[[], None],
    ) -> None:
        self.preview = preview
        self._saved_class_names = _nonblank_mapping(choices.get("class_map"))
        self._saved_roles = _nonblank_mapping(choices.get("event_roles"))
        self._changed = changed
        self._internal_class_name_edits: dict[str, str] = {}
        self.roles: list[tuple[QComboBox, str, str]] = []
        self.names: dict[str, str] = {}
        self._class_editors: dict[str, QComboBox] = {}

    def reset(self, tree: QTreeWidget, *, internal: bool) -> None:
        # Drop Python references before clear() can emit callbacks for old cells.
        self.roles.clear()
        self.names.clear()
        self._class_editors.clear()
        self._internal = internal
        tree.clear()

    def populate_roles(self, tree: QTreeWidget, *, has_carriers: bool) -> None:
        event_roles = self.preview.get("event_roles") or {}
        if isinstance(event_roles, dict):
            staged_roles = self._saved_roles
            for name, role in event_roles.items():
                staged_role = staged_roles.get(str(name), str(role))
                tree_item = QTreeWidgetItem(
                    [self._event_role_display_name(str(name)), "event use", str(role)]
                )
                tree_item.setToolTip(0, f"Source event field: {name}")
                tree.addTopLevelItem(tree_item)
                selector = self._install_event_role_selector(
                    tree, tree_item, staged_role
                )
                self.roles.append((selector, str(name), str(role)))

        if tree.topLevelItemCount() == 0:
            item_text = (
                "No additional event choices"
                if has_carriers
                else "No label/event carrier detected"
            )
            meaning = (
                "Label files are already matched above."
                if has_carriers
                else "Supervised labels require events or a later label import."
            )
            tree.addTopLevelItem(
                QTreeWidgetItem(
                    [
                        item_text,
                        "recording only",
                        meaning,
                    ],
                ),
            )

    def class_map(self) -> dict[str, str]:
        class_map = self.preview.get("class_map") or {}
        if not isinstance(class_map, dict) or not class_map:
            return {}
        class_map_source = str(self.preview.get("class_map_source") or "").strip()
        if self._internal and class_map_source in {"label_carriers", "value_decisions"}:
            return {}
        return _nonblank_mapping(class_map)

    def class_table(self) -> QWidget:
        container, grid = event_grid("DataImportClassMapTable", ["Code", "Class name"])
        container.setMinimumHeight(34 + max(len(self.names), 1) * 30)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(6)
        for index, code in enumerate(self.names, start=1):
            grid_text(grid, index, 0, code)
            selector = self.editor(code, container)
            selector.setMinimumHeight(24)
            grid.addWidget(selector, index, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 6)
        return container

    def class_overrides(self) -> dict[str, str]:
        names = self.current_names()
        if names == self.names:
            return {}
        return {code: name for code, name in names.items() if name}

    def editor(self, code: str, parent: QWidget) -> QComboBox:
        current_value = self._initial_class_name(code)
        selector = QComboBox(parent)
        prepare_table_combo(selector)
        selector.setEditable(True)
        selector.setPlaceholderText("Optional class name")
        selector.setToolTip("Edit the class label used for training and recipe replay.")
        if not current_value:
            selector.addItem("", "")
        for display, value in self._class_label_choices(current_value):
            selector.addItem(display, value)
        current_index = selector.findData(current_value)
        if current_index >= 0:
            selector.setCurrentIndex(current_index)
        elif current_value:
            selector.setEditText(label_choice_display(current_value))
        self._class_editors[code] = selector
        if self._internal:
            # Restore the text over the original choices. Creating a new suggestion
            # from a draft would lowercase custom names when switching sources.
            if code in self._internal_class_name_edits:
                selector.setEditText(self._internal_class_name_edits[code])
            selector.currentTextChanged.connect(
                lambda text: self._internal_class_name_edits.update({code: text})
            )
        selector.currentTextChanged.connect(self._changed)
        return selector

    def _initial_class_name(self, code: str) -> str:
        return self._saved_class_names.get(code, self.names[code])

    def current_names(self) -> dict[str, str]:
        return {code: self._class_name(code) for code in self.names}

    def _class_name(self, code: str) -> str:
        selector = self._class_editors.get(code)
        if selector is None:
            return self._initial_class_name(code).strip()
        current_text = selector.currentText().strip()
        original_text = self.names[code].strip()
        if current_text == original_text:
            return original_text
        matching_index = selector.findText(
            current_text,
            Qt.MatchFlag.MatchFixedString,
        )
        if matching_index >= 0:
            data = selector.itemData(matching_index)
            if isinstance(data, str) and data.strip():
                return data.strip()
        return current_text.replace("_", " ").strip()

    def role_overrides(self) -> dict[str, str]:
        current = {
            name: role
            for selector, name, _original in self.roles
            if (role := combo_current_data(selector))
        }
        if any(current.get(name, "") != original for _, name, original in self.roles):
            return current
        return {}

    def _install_event_role_selector(
        self,
        tree: QTreeWidget,
        item: QTreeWidgetItem,
        current_value: str,
    ) -> QComboBox:
        choices = [
            ("Class cue", "class cue"),
            ("Class label candidate", "class label candidate"),
            ("Time anchor", "time anchor"),
            ("Trial start", "trial start"),
            ("Response", "response"),
            ("Artifact", "artifact"),
            ("Boundary", "boundary"),
            ("Run marker", "run marker"),
            ("Ignored", "ignored"),
        ]
        selector = rule_combo(
            tree,
            choices,
            current_value,
            "Choose how this event should be used in the recipe.",
        )
        tree.setItemWidget(item, 2, selector)
        return selector

    @staticmethod
    def _class_label_choices(current_value: str) -> list[tuple[str, str]]:
        common_values = [
            "left",
            "left hand",
            "right hand",
            "feet",
            "tongue",
            "rest",
            "target",
            "non-target",
        ]
        normalized_current = current_value.replace("_", " ").strip().lower()
        values = (
            [normalized_current, *common_values]
            if normalized_current and normalized_current not in common_values
            else common_values
        )
        return [(label_choice_display(value), value) for value in values if value]

    @staticmethod
    def _event_role_display_name(value: str) -> str:
        if value == "label_carrier":
            return "External label source"
        if value == "internal_events":
            return "Internal EEG events"
        return label_choice_display(value)

    def edits(self, selection: dict[str, Any] | None) -> dict[str, Any]:
        """Replace both role buckets so an earlier selection cannot survive merge."""
        event_roles = self.role_overrides()
        choices: dict[str, Any] = {}
        if selection is not None:
            choices["internal_event_selection"] = selection
            class_map = dict(selection["class_map"])
            event_roles.update(selected_event_roles(selection))
        else:
            class_map = self.class_overrides()
        if class_map:
            choices["class_map"] = class_map
        if event_roles:
            choices["event_roles"] = event_roles
        return choices
