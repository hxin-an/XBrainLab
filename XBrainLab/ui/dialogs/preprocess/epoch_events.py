"""Project reviewed import choices onto the editable epoch event table."""

from contextlib import suppress
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QTableWidget,
    QTableWidgetItem,
)

from XBrainLab.backend.application.epoch_context import (
    EpochContextAvailability,
    EpochContextAvailabilityCode,
    epoch_handoff_matches_context,
    epoch_placement_label,
)
from XBrainLab.backend.event_semantics import event_code_sort_key
from XBrainLab.ui.components.presentation import fit_table_to_all_rows
from XBrainLab.ui.dialogs.common import configure_dark_table


def _label_source_display(value: object) -> str:
    text = str(value or "").strip()
    return {
        "bids_events": "BIDS events",
        "loaded_label_files": "loaded label files",
        "external_files": "loaded label files",
        "embedded_events": "labels inside EEG files",
        "internal_events": "labels inside EEG files",
    }.get(text, text.replace("_", " ") if text else "import")


def _placement_mode_display(values: list[str]) -> str:
    displayed = [
        epoch_placement_label(value, fallback=value.replace("_", " "))
        for value in values
    ]
    return ", ".join(displayed) if displayed else "Manual event selection"


def epoch_draft(
    epoch_context: dict[str, Any],
    epoch_handoff: dict[str, Any] | None,
    assistant_suggestions: dict[str, str] | None,
) -> dict[str, Any]:
    context = dict(epoch_context)
    handoff = dict(epoch_handoff or {})
    if handoff:
        if not epoch_handoff_matches_context(context, handoff):
            reason = (
                "The import handoff does not match this EEG epoch setup. "
                "Reopen Time Epoching from the current dataset."
            )
            context["context_availability"] = EpochContextAvailability.unavailable(
                EpochContextAvailabilityCode.INVALID_CONTEXT,
                reason,
            ).to_payload()
            context.update(
                {
                    "recommended_events": [],
                    "epoch_handoff": handoff,
                    "handoff_ready": False,
                    "handoff_blockers": [reason],
                }
            )
            return context
        blockers = [str(item) for item in handoff.get("supervised_blockers", [])]
        ready = bool(handoff.get("ready")) and not blockers

        def handoff_values(key: str) -> list[str]:
            return [
                text for item in handoff.get(key) or [] if (text := str(item).strip())
            ]

        placement_modes = handoff_values("placement_modes")
        context.update(
            {
                "source": _label_source_display(handoff.get("label_source")),
                "placement_method": (
                    placement_modes[0] if placement_modes else "manual"
                ),
                "placement_label": _placement_mode_display(placement_modes),
                "recommended_events": handoff_values("default_epoch_events")
                if ready
                else [],
                "has_import_hint": True,
                "epoch_handoff": handoff,
                "handoff_ready": ready,
                "handoff_blockers": blockers,
            }
        )

    suggestions = dict(assistant_suggestions or {})
    target_event = str(suggestions.get("target_event") or "").strip()
    if target_event:
        context["recommended_events"] = [target_event]
    with suppress(KeyError, TypeError, ValueError):
        context["suggested_t_min"] = float(suggestions["t_min"])
    with suppress(KeyError, TypeError, ValueError):
        context["suggested_t_max"] = float(suggestions["t_max"])
    return context


def _event_catalog(handoff: object) -> list[dict[str, object]]:
    """Merge source paths only when every recording agrees on the event meaning."""
    if not isinstance(handoff, dict):
        return []
    catalog = handoff.get("event_catalog")
    if not isinstance(catalog, list):
        return []
    grouped: dict[str, dict[str, object]] = {}
    sources: dict[str, dict[str, None]] = {}
    for row in catalog:
        if not isinstance(row, dict):
            return []
        event_value = str(row.get("raw_value") or "").strip()
        event_role = str(row.get("role") or "").strip()
        keep_event = row.get("keep_event")
        use_as_class = row.get("use_as_class")
        class_name = str(row.get("class_name") or "").strip()
        source = str(row.get("target_file") or row.get("carrier") or "").strip()
        if (
            not event_value
            or not event_role
            or not isinstance(keep_event, bool)
            or not isinstance(use_as_class, bool)
            or (use_as_class and not class_name)
            or not source
        ):
            return []
        current = {
            "event_value": event_value,
            "event_role": event_role,
            "keep_event": keep_event,
            "use_as_class": use_as_class,
            "class_name": class_name,
        }
        # A value can only collapse to one row when all recordings agree.
        if grouped.setdefault(event_value, current) != current:
            return []
        sources.setdefault(event_value, {})[source] = None
    return [
        {**grouped[key], "sources": list(sources[key])}
        for key in sorted(grouped, key=str.casefold)
    ]


def _event_item_sort_key(item: dict) -> tuple[int, int | str]:
    text = str(item.get("name") or "").strip()
    return event_code_sort_key(text)


def event_table(context: dict[str, Any]) -> QTableWidget:
    event_list = QTableWidget()
    event_list.setColumnCount(4)
    event_list.setHorizontalHeaderLabels(["Use", "Event", "Type", "Count"])
    configure_dark_table(event_list, object_name="EpochEventTable")
    event_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    event_list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    event_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    event_list.setShowGrid(False)
    # Kept non-class events remain available independently of checked rows.
    event_list.setProperty(
        "appliedEventCatalog",
        _event_catalog(context.get("epoch_handoff")),
    )
    event_vertical_header = event_list.verticalHeader()
    if event_vertical_header is not None:
        event_vertical_header.setDefaultSectionSize(25)
        event_vertical_header.setMinimumSectionSize(24)

    available_events = context.get("available_events") or []

    recommended_events = set(context.get("recommended_events") or [])
    rows = []
    for event in sorted(available_events, key=_event_item_sort_key):
        event_name = str(event.get("name") or "").strip()
        if not event_name:
            continue
        rows.append((event_name, event))

    event_list.setRowCount(len(rows))
    for row, (event_name, event) in enumerate(rows):
        _set_event_row(
            event_list,
            row,
            event_name,
            event.get("count"),
            event_name in recommended_events,
        )

    event_header = event_list.horizontalHeader()
    if event_header is not None:
        event_header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        event_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
    fit_table_to_all_rows(event_list)
    return event_list


def _set_event_row(
    event_list: QTableWidget,
    row: int,
    event_name: str,
    count: int | None,
    recommended: bool,
) -> None:
    use_item = QTableWidgetItem("")
    use_item.setFlags(
        Qt.ItemFlag.ItemIsEnabled
        | Qt.ItemFlag.ItemIsUserCheckable
        | Qt.ItemFlag.ItemIsSelectable
    )
    use_item.setCheckState(
        Qt.CheckState.Checked if recommended else Qt.CheckState.Unchecked
    )
    event_list.setItem(row, 0, use_item)

    fields = (
        event_name,
        "Training label" if recommended else "Available event",
        f"{count} events" if count is not None else "-",
    )
    tooltip = f"{event_name}: {count} event(s)" if count is not None else ""
    if tooltip:
        use_item.setToolTip(tooltip)
    for column, text in enumerate(fields, 1):
        item = QTableWidgetItem(text)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        if tooltip:
            item.setToolTip(tooltip)
        event_list.setItem(row, column, item)
