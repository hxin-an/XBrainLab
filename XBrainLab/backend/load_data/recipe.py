"""Import recipe serialization for Data Interpretation."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from dataclasses import field as dc_field
from pathlib import Path
from typing import Any, BinaryIO

from .applied import AppliedInterpretation, serialize_interpretation
from .choices import CARRIER_CHOICE_FIELDS, nested_string_mapping, string_mapping
from .event_values import external_label_decisions
from .metadata import (
    RECORDING_ENTITIES,
    FileMetadataResolution,
    file_metadata_from_dict,
)
from .path_identity import file_choice_keys
from .public_projection import (
    project_bids_review,
    project_label_carrier_plan,
)

IMPORT_RECIPE_MAX_BYTES = 1_048_576


class ImportRecipeTooLargeError(ValueError):
    """Raised when the authoritative recipe reader reaches its byte cap."""

    def __init__(self, *, path: Path, file_bytes_at_least: int) -> None:
        self.path = path
        self.file_bytes_at_least = file_bytes_at_least
        super().__init__(
            "Import recipe exceeds the bounded "
            f"{IMPORT_RECIPE_MAX_BYTES}-byte input limit: {path}.",
        )


@dataclass(frozen=True)
class ImportRecipe:
    """Serializable recipe for replaying a data interpretation."""

    recipe_id: str
    interpretation_id: str
    source_path: str
    source_kind: str
    selected_eeg_files: list[str] = dc_field(default_factory=list)
    label_sources: list[str] = dc_field(default_factory=list)
    label_carriers: list[str] = dc_field(default_factory=list)
    bids: dict[str, Any] = dc_field(default_factory=dict)
    label_carrier_plan: list[dict[str, Any]] = dc_field(default_factory=list)
    metadata: list[FileMetadataResolution] = dc_field(default_factory=list)
    format_capabilities: list[dict[str, Any]] = dc_field(default_factory=list)
    skip_labels: bool = False
    label_carrier: str = ""
    excluded_label_carriers: list[str] = dc_field(default_factory=list)
    validation_decision: str = "safe"
    confirmations: list[str] = dc_field(default_factory=list)
    event_roles: dict[str, str] = dc_field(default_factory=dict)
    class_map: dict[str, str] = dc_field(default_factory=dict)
    internal_event_selection: dict[str, Any] = dc_field(default_factory=dict)
    run_event_mappings: dict[str, dict[str, str]] = dc_field(default_factory=dict)
    label_imports: list[dict[str, Any]] = dc_field(default_factory=list)
    content_identity: dict[str, Any] = dc_field(default_factory=dict)
    warnings: list[str] = dc_field(default_factory=list)
    recipe_trace: list[str] = dc_field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return all recipe fields, including complete in-memory review evidence."""
        return serialize_interpretation(self)

    def to_public_dict(self) -> dict[str, Any]:
        """Return a bounded representation for command diagnostics and clients."""
        return self._project(project_label_carrier_plan(self.label_carrier_plan))

    def _project(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """Bound derived evidence before traversing the replay payload."""
        return replace(
            self, label_carrier_plan=rows, bids=_persisted_bids_review(self.bids)
        ).to_dict()

    def write_json(self, path: str) -> None:
        """Persist replay inputs plus a bounded snapshot of derived review evidence."""
        target = Path(path).expanduser()
        payload = self._project(_persisted_label_carrier_plan(self.label_carrier_plan))
        encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode(
            "utf-8",
        )
        if len(encoded) > IMPORT_RECIPE_MAX_BYTES:
            raise ImportRecipeTooLargeError(
                path=target,
                file_bytes_at_least=len(encoded),
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(encoded)


def _persisted_label_carrier_plan(
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Bound only known derived review sections; preserve replay choices verbatim."""
    persisted: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        # This top-level count map is preview-only.  Do not project the whole
        # row: arbitrary raw label values can legitimately equal this key.
        item.pop("event_code_label_counts", None)
        for key in (
            "placement_reviews",
            "bids_event_review",
            "bids_event_review_by_target",
            "selected_anchor_stats",
            "selected_duration_stats",
        ):
            evidence = item.get(key)
            if isinstance(evidence, dict):
                [projected] = project_label_carrier_plan([{key: evidence}])
                item[key] = projected[key]
        persisted.append(item)
    return persisted


def _persisted_bids_review(bids: dict[str, Any]) -> dict[str, Any]:
    """Bound BIDS event-validation evidence without changing BIDS admission data."""
    persisted = dict(bids)
    event_validation = persisted.get("event_validation")
    if isinstance(event_validation, dict):
        persisted["event_validation"] = project_bids_review(
            {"event_validation": event_validation},
        )["event_validation"]
    return persisted


def load_import_recipe(path: str) -> ImportRecipe:
    """Load one recipe through a single bounded binary read."""
    target = Path(path).expanduser()
    with target.open("rb") as handle:
        encoded = read_import_recipe_bytes(target, handle)
    return parse_import_recipe(encoded)


def read_import_recipe_bytes(target: Path, handle: BinaryIO) -> bytes:
    """Read at most one byte beyond the limit from the already opened file."""
    encoded = handle.read(IMPORT_RECIPE_MAX_BYTES + 1)
    if len(encoded) > IMPORT_RECIPE_MAX_BYTES:
        raise ImportRecipeTooLargeError(
            path=target,
            file_bytes_at_least=len(encoded),
        )
    return encoded


def parse_import_recipe(encoded: bytes) -> ImportRecipe:
    """Parse the same bounded bytes used to identify the recipe."""
    payload = json.loads(encoded.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Import recipe JSON must contain an object.")
    return import_recipe_from_dict(payload)


def import_recipe_from_dict(payload: dict[str, Any]) -> ImportRecipe:
    """Build an import recipe from a serialized payload."""
    skip_labels = bool(payload.get("skip_labels", False))
    # Older recipes can retain stale or malformed label fields after opting out.
    labels = {} if skip_labels else payload
    return ImportRecipe(
        recipe_id=str(payload.get("recipe_id", "recipe-reloaded")),
        interpretation_id=str(payload.get("interpretation_id", "")),
        source_path=str(payload.get("source_path", "")),
        source_kind=str(payload.get("source_kind", "unknown")),
        selected_eeg_files=[
            str(item) for item in payload.get("selected_eeg_files", [])
        ],
        bids=_mapping_copy(payload.get("bids")),
        metadata=[
            file_metadata_from_dict(item) for item in payload.get("metadata", [])
        ],
        format_capabilities=_mapping_rows(payload.get("format_capabilities", [])),
        validation_decision=str(payload.get("validation_decision", "safe")),
        confirmations=[str(item) for item in payload.get("confirmations", [])],
        warnings=[str(item) for item in payload.get("warnings", [])],
        recipe_trace=[str(item) for item in payload.get("recipe_trace", [])],
        skip_labels=skip_labels,
        label_sources=[str(item) for item in labels.get("label_sources", [])],
        label_carriers=[str(item) for item in labels.get("label_carriers", [])],
        label_carrier_plan=_mapping_rows(labels.get("label_carrier_plan", [])),
        label_carrier=str(labels.get("label_carrier", "")),
        excluded_label_carriers=[
            str(item) for item in labels.get("excluded_label_carriers", [])
        ],
        event_roles=string_mapping(labels.get("event_roles")),
        class_map=string_mapping(labels.get("class_map")),
        internal_event_selection=_mapping_copy(labels.get("internal_event_selection")),
        run_event_mappings=nested_string_mapping(labels.get("run_event_mappings")),
        label_imports=_mapping_rows(labels.get("label_imports", [])),
        content_identity=_mapping_copy(labels.get("content_identity")),
    )


def _mapping_rows(rows: list[Any]) -> list[dict[str, Any]]:
    return [dict(item) for item in rows if isinstance(item, dict)]


def _mapping_copy(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def build_import_recipe(
    *,
    recipe_id: str,
    applied: AppliedInterpretation,
    warnings: list[str],
    content_identity: dict[str, Any] | None = None,
) -> ImportRecipe:
    """Snapshot replay inputs independently of any subsequent label changes."""
    recipe = ImportRecipe(
        recipe_id=recipe_id,
        interpretation_id=applied.interpretation_id,
        source_path=applied.source_path,
        source_kind=applied.source_kind,
        selected_eeg_files=list(applied.loaded_files),
        bids=dict(applied.bids),
        metadata=list(applied.metadata),
        format_capabilities=[dict(item) for item in applied.format_capabilities],
        skip_labels=applied.skip_labels,
        validation_decision=applied.validation_decision,
        confirmations=list(applied.confirmations),
        warnings=list(warnings),
        recipe_trace=[*applied.recipe_trace, f"recipe:{recipe_id}"],
    )
    if applied.skip_labels:
        return recipe
    return replace(
        recipe,
        label_sources=list(applied.label_sources),
        label_carriers=list(applied.label_carriers),
        label_carrier_plan=[dict(item) for item in applied.label_carrier_plan],
        label_carrier=applied.label_carrier,
        excluded_label_carriers=list(applied.excluded_label_carriers),
        event_roles=dict(applied.event_roles),
        class_map=dict(applied.class_map),
        internal_event_selection=dict(applied.internal_event_selection),
        run_event_mappings={
            str(key): dict(value) for key, value in applied.run_event_mappings.items()
        },
        label_imports=[dict(item) for item in applied.label_imports],
        content_identity=dict(content_identity or {}),
    )


def choices_from_import_recipe(recipe: ImportRecipe) -> dict[str, Any]:
    """Rebuild candidate choices from a saved import recipe."""
    choices: dict[str, Any] = {"recipe_id": recipe.recipe_id}
    if recipe.selected_eeg_files:
        choices["selected_eeg_files"] = list(recipe.selected_eeg_files)
    metadata_overrides = _metadata_overrides_from_recipe(recipe.metadata)
    if metadata_overrides:
        choices["metadata_overrides"] = metadata_overrides
    if recipe.skip_labels:
        choices["skip_labels"] = True
        return choices
    if recipe.label_sources:
        choices["label_sources"] = list(recipe.label_sources)
    if recipe.label_carrier:
        choices["label_carrier"] = recipe.label_carrier
    if recipe.excluded_label_carriers:
        choices["excluded_label_carriers"] = list(recipe.excluded_label_carriers)
    required_label_carriers = required_label_carriers_from_recipe(recipe)
    if required_label_carriers:
        choices["required_label_carriers"] = required_label_carriers
    label_carrier_choices = _label_carrier_choices_from_recipe(
        recipe.label_carrier_plan,
        legacy_class_map=recipe.class_map,
        label_imports=recipe.label_imports,
    )
    if label_carrier_choices:
        choices["label_carrier_choices"] = label_carrier_choices
    if recipe.event_roles:
        choices["event_roles"] = dict(recipe.event_roles)
    internal_event_recipe = bool(recipe.internal_event_selection) or (
        recipe.label_carrier == "embedded_events"
    )
    if recipe.class_map and internal_event_recipe:
        choices["class_map"] = dict(recipe.class_map)
    if recipe.internal_event_selection:
        choices["internal_event_selection"] = dict(recipe.internal_event_selection)
    if recipe.run_event_mappings:
        choices["run_event_mappings"] = {
            str(key): dict(value) for key, value in recipe.run_event_mappings.items()
        }
    return choices


def required_label_carriers_from_recipe(recipe: ImportRecipe | None) -> list[str]:
    """Read persisted carrier and plan identities together for replay and review."""
    if recipe is None or recipe.skip_labels:
        return []
    paths = list(recipe.label_carriers)
    paths.extend(
        row.get("path", "")
        for row in recipe.label_carrier_plan
        if isinstance(row, dict)
    )
    normalized = (str(value or "").strip() for value in paths)
    return list(dict.fromkeys(path for path in normalized if path))


def _metadata_overrides_from_recipe(
    metadata: list[FileMetadataResolution],
) -> dict[str, dict[str, str]]:
    overrides: dict[str, dict[str, str]] = {}
    keys = file_choice_keys(item.file for item in metadata)
    for item in metadata:
        file_key = keys[item.file]
        fields: dict[str, str] = {}
        for field_name in RECORDING_ENTITIES:
            field_value = getattr(item, field_name)
            value = field_value.override
            if value is None and field_value.source == "user_override":
                value = field_value.value
            if value not in (None, ""):
                fields[field_name] = str(value)
        if fields:
            overrides[file_key] = fields
    return overrides


def _label_carrier_choices_from_recipe(
    label_carrier_plan: list[dict[str, Any]],
    *,
    legacy_class_map: dict[str, str] | None = None,
    label_imports: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    choices: dict[str, dict[str, Any]] = {}
    for carrier in label_carrier_plan:
        path = str(carrier.get("path") or "").strip()
        if not path:
            continue
        carrier_choices: dict[str, Any] = {
            choice_key: str(carrier.get(recipe_key) or "").strip()
            for choice_key, recipe_key in CARRIER_CHOICE_FIELDS.items()
            if str(carrier.get(recipe_key) or "").strip()
        }
        target_files = [
            str(item).strip()
            for item in carrier.get("selected_target_files", [])
            if str(item).strip()
        ]
        if target_files:
            carrier_choices["target_files"] = list(dict.fromkeys(target_files))
        target_event_codes = [
            str(item).strip()
            for item in carrier.get("selected_target_event_codes", [])
            if str(item).strip()
        ]
        if target_event_codes:
            carrier_choices["target_event_codes"] = target_event_codes
        raw_value_decisions = carrier.get("value_decisions")
        value_decisions = (
            {
                str(raw_value): dict(decision)
                for raw_value, decision in raw_value_decisions.items()
                if isinstance(decision, dict)
            }
            if isinstance(raw_value_decisions, dict)
            else {}
        )
        if value_decisions:
            carrier_choices["value_decisions"] = value_decisions
        elif legacy_class_map:
            carrier_choices["value_decisions"] = {
                str(raw_value): {
                    "suggested_name": str(class_name),
                    "decision_source": "legacy_recipe_class_map_suggestion",
                    "provenance": "legacy_recipe:class_map",
                }
                for raw_value, class_name in legacy_class_map.items()
                if str(raw_value).strip() and str(class_name).strip()
            }
        if carrier_choices:
            choices[path] = carrier_choices
    _merge_label_import_audit_choices(choices, label_imports or [])
    return choices


def _merge_label_import_audit_choices(
    choices: dict[str, dict[str, Any]],
    label_imports: list[dict[str, Any]],
) -> None:
    """Replay complete legacy label-import choices retained in recipe audit rows."""
    reviewed_targets = {
        path for path, fields in choices.items() if fields.get("target_event_codes")
    }
    for record in label_imports:
        if not isinstance(record, dict):
            continue
        raw_file_mapping = record.get("file_mapping")
        file_mapping = (
            {
                str(target).strip(): str(carrier).strip()
                for target, carrier in raw_file_mapping.items()
                if str(target).strip() and str(carrier).strip()
            }
            if isinstance(raw_file_mapping, dict)
            else {}
        )
        raw_configs = record.get("label_configs")
        label_configs = (
            {
                str(carrier).strip(): config
                for carrier, config in raw_configs.items()
                if str(carrier).strip() and isinstance(config, dict)
            }
            if isinstance(raw_configs, dict)
            else {}
        )
        carriers = list(
            dict.fromkeys(
                [
                    str(item).strip()
                    for item in record.get("label_carriers", [])
                    if str(item).strip()
                ]
                + list(file_mapping.values())
                + list(label_configs)
            )
        )
        selected_events = sorted(
            {
                str(item).strip()
                for item in record.get("selected_event_names", [])
                if str(item).strip()
            }
        )
        raw_class_map = record.get("class_map")
        class_map = (
            {
                str(raw_value): str(class_name)
                for raw_value, class_name in raw_class_map.items()
                if str(raw_value).strip() and str(class_name).strip()
            }
            if isinstance(raw_class_map, dict)
            else {}
        )
        for carrier in carriers:
            carrier_choices = choices.setdefault(carrier, {})
            config = label_configs.get(carrier, {})
            for source_key, choice_key in (
                ("label_field", "label_field"),
                ("anchor", "anchor"),
                ("duration_field", "duration_field"),
            ):
                value = str(config.get(source_key) or "").strip()
                if value:
                    carrier_choices[choice_key] = value
            targets = sorted(
                target
                for target, mapped_carrier in file_mapping.items()
                if mapped_carrier == carrier
            )
            if targets:
                carrier_choices["target_files"] = targets
                if len(targets) == 1:
                    carrier_choices["target_file"] = targets[0]
                else:
                    carrier_choices.pop("target_file", None)
            # The audit summary is a union. A per-file selection takes precedence.
            own_codes = config.get("target_event_codes")
            if isinstance(own_codes, list) and own_codes:
                carrier_choices["target_event_codes"] = list(own_codes)
            elif carrier not in reviewed_targets and "selected_event_names" in record:
                if selected_events:
                    carrier_choices["target_event_codes"] = selected_events
                else:
                    carrier_choices.pop("target_event_codes", None)
            if class_map:
                reviewed_decisions = carrier_choices.get("value_decisions")
                carrier_choices["value_decisions"] = {
                    **external_label_decisions(class_map),
                    **(
                        reviewed_decisions
                        if isinstance(reviewed_decisions, dict)
                        else {}
                    ),
                }
