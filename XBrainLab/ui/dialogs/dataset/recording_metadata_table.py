"""Editable recording metadata used by the import wizard and its review step."""

from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QStyledItemDelegate,
    QTreeWidget,
    QTreeWidgetItem,
)

from XBrainLab.backend.load_data.metadata import RECORDING_ENTITIES
from XBrainLab.backend.load_data.path_identity import (
    bind_file_choices,
    file_choice_keys,
    path_basename,
)


class _FileColumnDelegate(QStyledItemDelegate):
    """Qt edit flags apply to the entire row. Only metadata has an editor."""

    def createEditor(self, parent, option, index):  # noqa: N802
        return None


class RecordingMetadataTable(QTreeWidget):
    """Keep edits attached to recording identities when filenames are identical."""

    def __init__(self, preview: Any, files: list[str], overrides: Any) -> None:
        super().__init__()
        self.setHeaderLabels(["File", *(field.title() for field in RECORDING_ENTITIES)])
        self.setItemDelegateForColumn(0, _FileColumnDelegate(self))
        self.setMinimumHeight(160)
        self.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        rows = (
            [r for r in preview if isinstance(r, dict)]
            if isinstance(preview, list)
            else []
        )
        if not rows:
            rows = [{"file": str(path)} for path in files]
        # Recipes and older previews may use the short unambiguous recording key.
        by_key = {
            key: path
            for path, key in file_choice_keys(str(path) for path in files).items()
        }
        paths = [str(row.get("file") or "") for row in rows]
        paths = [by_key.get(path, path) for path in paths]
        export_keys = file_choice_keys(paths)
        overrides = overrides if isinstance(overrides, dict) else {}
        existing_keys = bind_file_choices({key: key for key in overrides}, paths)
        self._rows: list[tuple[QTreeWidgetItem, str, str, dict[str, str]]] = []
        for row, path in zip(rows, paths, strict=True):
            key = existing_keys.get(path, export_keys[path])
            edits = overrides.get(key)
            item = QTreeWidgetItem([path_basename(path)])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
            original = {}
            for column, field in enumerate(RECORDING_ENTITIES, 1):
                value = row.get(field)
                original[field] = ""
                if isinstance(value, dict):
                    resolved = value.get("override") or value.get("value")
                    original[field] = "" if resolved is None else str(resolved)
                    parts = (
                        value.get("source") or "unknown",
                        value.get("decision") or "unknown",
                        value.get("reason"),
                    )
                    item.setToolTip(
                        column, " - ".join(str(part) for part in parts if part)
                    )
                edited = (
                    str(edits.get(field) or "").strip()
                    if isinstance(edits, dict)
                    else ""
                )
                item.setText(column, edited or original[field])
            self.addTopLevelItem(item)
            self._rows.append((item, path, key, original))

    def recording_paths(self) -> list[str]:
        return [path for _, path, _, _ in self._rows if path]

    def apply_parsed_values(
        self, results: dict[str, tuple[str, str, str, str]]
    ) -> None:
        values_by_path = bind_file_choices(results, self.recording_paths())
        for item, path, _, _ in self._rows:
            values = values_by_path.get(path, ())
            for column, value in enumerate(values, 1):
                text = str(value or "").strip()
                if text and text != "-":
                    item.setText(column, text)

    def edited_fields(self) -> dict[str, dict[str, str]]:
        result = {}
        for item, _, key, original in self._rows:
            edits = {}
            for column, field in enumerate(RECORDING_ENTITIES, 1):
                value = item.text(column).strip()
                if value and value != original[field]:
                    edits[field] = value
            if edits and key:
                result[key] = edits
        return result

    def has_missing_subject(self) -> bool:
        column = tuple(RECORDING_ENTITIES).index("subject") + 1
        return any(not item.text(column).strip() for item, *_ in self._rows)

    def _missing_by_recording(self) -> list[set[str]]:
        return [
            {
                field
                for col, field in enumerate(RECORDING_ENTITIES, 1)
                if not item.text(col).strip()
            }
            for item, *_ in self._rows
        ]

    def metadata_caption(self) -> str:
        missing = self._missing_by_recording()
        count = len(missing)
        label = f"{count} {'file' if count == 1 else 'files'}"
        if not any("subject" in row for row in missing):
            return f"{label} · Metadata complete"
        complete = f" · {sum(not row for row in missing)} complete" if count > 1 else ""
        return f"{label}{complete} · Missing subject"

    def review_status(self, *, bids: bool) -> tuple[str, str, str]:
        missing = self._missing_by_recording()
        count = len(missing)
        missing_subjects = sum("subject" in row for row in missing)
        if missing_subjects:
            label = "file" if missing_subjects == 1 else "files"
            return (
                "Needs review",
                f"Missing: subject · {missing_subjects} {label} affected",
                "Edit Metadata",
            )
        optional = [
            field
            for field in RECORDING_ENTITIES
            if any(field in row for row in missing)
        ]
        if optional:
            label = "field" if len(optional) == 1 else "fields"
            summary = f"Optional {label} missing: {', '.join(optional)}"
            affected = sum(bool(row) for row in missing)
            if affected > 1:
                summary += f" · {affected} files affected"
            return "Ready with notes", summary, "Edit Metadata"
        label = f"{count} {'file' if count == 1 else 'files'}"
        if not count:
            return "Ready", "No metadata rows detected.", ""
        return (
            "Ready",
            (
                f"BIDS entities reviewed · {label}"
                if bids
                else f"{label} · Metadata complete"
            ),
            "",
        )
