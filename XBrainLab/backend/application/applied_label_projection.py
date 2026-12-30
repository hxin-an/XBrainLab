"""Derive replay data for completed label placement without mutating a session."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from functools import cache
from typing import Any, cast

from XBrainLab.backend.load_data.applied import AppliedInterpretation
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
    external_event_roles,
)
from XBrainLab.backend.load_data.choices import reviewed_carrier_fields
from XBrainLab.backend.load_data.content_identity import rebuild_review_content_identity
from XBrainLab.backend.load_data.event_values import (
    class_map_from_value_decisions,
    external_label_decisions,
)
from XBrainLab.backend.load_data.path_identity import (
    deduplicate_resolved_paths,
    lexical_path_identity,
    resolved_path_identity,
)
from XBrainLab.backend.load_data.placement import (
    annotate_label_carrier_placements,
    event_counts_for_recordings,
    placement_messages,
)

from .commands import LabelImportPlan
from .errors import PreconditionError

logger = logging.getLogger(__name__)


def project_applied_labels(
    applied: AppliedInterpretation,
    candidate: InterpretationCandidate,
    plan: LabelImportPlan,
    targets: list[Any],
    data_filepath: Callable[[Any], str],
) -> tuple[AppliedInterpretation, InterpretationCandidate]:
    """Bind measured counts to the reviewed files and rebuild their replay identity."""
    carriers = _label_path_values(plan.file_mapping.values())
    carrier_ids = {lexical_path_identity(path) for path in carriers}
    configs = _label_configs_for_recipe(plan, carriers)
    class_map = _label_mapping_for_recipe(plan.mapping)
    record = {
        "mode": plan.mode,
        "label_carriers": carriers,
        "label_configs": configs,
        "target_files": [data_filepath(item) for item in targets],
        "file_mapping": dict(plan.file_mapping),
        "selected_event_names": sorted(plan.selected_event_names or []),
        "class_map": class_map,
        "success_count": len(targets),
    }
    trace = f"label_import:{plan.mode}:{len(targets)}"
    enriched = applied_carriers(candidate, plan, targets, class_map, configs)
    placements = annotate_label_carrier_placements(
        enriched, candidate.internal_event_preview, candidate.selected_eeg_files
    )
    draft = replace(
        applied,
        label_sources=_label_path_values([*applied.label_sources, *carriers]),
        label_carriers=_label_path_values([*applied.label_carriers, *carriers]),
        label_carrier_plan=placements,
        label_carrier="external_files",
        excluded_label_carriers=_label_path_values(
            path
            for path in applied.excluded_label_carriers
            if resolved_path_identity(path) not in carrier_ids
        ),
        event_roles={
            **applied.event_roles,
            **external_event_roles(
                candidate.selected_eeg_files,
                is_bids=bool(candidate.bids.get("is_bids")),
            ),
        },
        class_map=class_map or dict(applied.class_map),
        label_imports=[*applied.label_imports, record],
        recipe_trace=[*applied.recipe_trace, trace],
    )
    blockers, prompts = placement_messages(placements)
    updated = replace(
        candidate,
        label_sources=list(draft.label_sources),
        label_carriers=list(draft.label_carriers),
        label_carrier_plan=[dict(item) for item in placements],
        event_roles=dict(draft.event_roles),
        class_map=dict(draft.class_map),
        class_map_source="label_import",
        confirmation_items=prompts,
        blocked_reasons=blockers,
        choices=_post_load_label_choices(candidate.choices, applied=draft),
        content_identity=_post_load_content_identity(
            candidate=candidate, applied=draft
        ),
        recipe_trace=[*candidate.recipe_trace, trace],
    )
    return draft, updated


def _label_mapping_for_recipe(mapping: Any) -> dict[str, str]:
    if not isinstance(mapping, dict):
        return {}
    return {str(key): str(value) for key, value in mapping.items()}


def _label_configs_for_recipe(
    plan: LabelImportPlan,
    label_carriers: list[str],
) -> dict[str, dict[str, Any]]:
    allowed_fields = {
        "label_field",
        "anchor",
        "duration_field",
        "sequence_only",
        "target_event_codes",
    }
    result: dict[str, dict[str, Any]] = {}
    raw_configs = plan.label_configs if isinstance(plan.label_configs, dict) else {}
    configs_by_path = {
        resolved_path_identity(path): config
        for path, config in raw_configs.items()
        if isinstance(config, dict)
    }
    for carrier in label_carriers:
        raw_config = configs_by_path.get(lexical_path_identity(carrier))
        if not isinstance(raw_config, dict):
            continue
        config = {
            str(key): value
            for key, value in raw_config.items()
            if str(key) in allowed_fields and value not in (None, "")
        }
        if config:
            result[carrier] = config
    return result


def _label_path_values(paths: Iterable[Any]) -> list[str]:
    return sorted(
        deduplicate_resolved_paths(paths),
        key=lexical_path_identity,
    )


def applied_carriers(
    candidate: InterpretationCandidate,
    plan: LabelImportPlan,
    target_files: list[Any],
    class_map: dict[str, str],
    configs: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Enrich reviewed run decisions with measured application facts."""
    path_key = cache(resolved_path_identity)
    counts = _class_counts_by_target(target_files, path_key)
    targets_by_carrier: dict[str, list[str]] = {}
    for target, mapped in plan.file_mapping.items():
        targets_by_carrier.setdefault(path_key(mapped), []).append(target)
    codes_by_carrier = {
        lexical_path_identity(path): config["target_event_codes"]
        for path, config in configs.items()
        if "target_event_codes" in config
    }
    shared_codes = sorted(plan.selected_event_names or [])
    result = []
    for reviewed in candidate.label_carrier_plan:
        item = dict(reviewed)
        result.append(item)
        key = path_key(reviewed["path"])
        targets = sorted(targets_by_carrier.pop(key, []))
        if not targets:
            continue
        distributions = {target: counts.get(path_key(target)) for target in targets}
        shared = distributions[targets[0]]
        if not all(value == shared for value in distributions.values()):
            shared = None
        codes = codes_by_carrier.get(key, shared_codes)
        # Timestamp and event-code anchors are column names, even when
        # the number of embedded events happens to equal the label count.
        if plan.mode == "sequence":
            if not codes and shared:
                codes = _inferred_target_events(
                    candidate, targets, sum(shared.values())
                )
            if codes:
                item["selected_anchor"] = codes[0]
        item.update(
            selected_target_file=targets[0] if len(targets) == 1 else "",
            selected_target_files=targets,
            selected_target_event_codes=list(codes),
            applied_event_counts_by_target={
                target: sum(value.values())
                for target, value in distributions.items()
                if value is not None
            },
        )
        _complete_carrier_choices(item, class_map, shared, plan.mode)

    if targets_by_carrier:
        raise PreconditionError("Applied labels do not match the reviewed carriers.")
    return result


def _complete_carrier_choices(
    item: dict[str, Any],
    class_map: dict[str, str],
    shared: dict[str, int] | None,
    mode: str,
) -> None:
    # Cross-recording summaries cannot supply extra decisions to a reviewed run.
    if not item.get("value_decisions"):
        item["value_decisions"] = external_label_decisions(class_map, counts=shared)
    if not item.get("run_class_map"):
        item["run_class_map"] = class_map_from_value_decisions(item["value_decisions"])
    if mode != "timestamp" and not item.get("selected_anchor"):
        item["selected_anchor"] = "trial order"
    if shared and item.get("label_row_count") is None:
        item["label_row_count"] = sum(shared.values())


def _inferred_target_events(
    candidate: InterpretationCandidate, targets: list[str], label_rows: int
) -> list[str]:
    """Infer codes only if events cover every row on each recording."""
    if label_rows <= 0:
        return []
    preview = candidate.internal_event_preview
    scanned_files = preview.get("scanned_files") or candidate.selected_eeg_files
    totals = dict.fromkeys(targets, 0)
    codes = []
    for row in preview.get("candidate_label_events", []):
        if not isinstance(row, Mapping):
            continue
        code = str(row.get("event_code") or row.get("code") or "").strip()
        if not code:
            continue
        counts = event_counts_for_recordings(dict(row), targets, scanned_files)
        if (
            "file_counts" not in row
            and len(targets) == 1
            and (not scanned_files or scanned_files == targets)
            and isinstance(row.get("event_count"), int)
        ):
            counts = {targets[0]: row["event_count"]}
        if any(counts.values()):
            codes.append(code)
            for target, count in counts.items():
                totals[target] += count
    return codes if all(value == label_rows for value in totals.values()) else []


def _post_load_label_choices(
    existing: dict[str, Any],
    *,
    applied: AppliedInterpretation,
) -> dict[str, Any]:
    choices = dict(existing)
    choices.pop("class_map", None)
    choices.update(
        {
            "skip_labels": False,
            "label_sources": list(applied.label_sources),
            "label_carrier": "external_files",
            "required_label_carriers": list(applied.label_carriers),
            "excluded_label_carriers": list(applied.excluded_label_carriers),
            "label_carrier_choices": {
                str(item.get("path") or ""): {
                    **reviewed_carrier_fields(item),
                    "target_files": list(item.get("selected_target_files") or []),
                    "target_event_codes": list(
                        item.get("selected_target_event_codes") or []
                    ),
                    "value_decisions": dict(item.get("value_decisions") or {}),
                }
                for item in applied.label_carrier_plan
                if str(item.get("path") or "").strip()
            },
        }
    )
    return choices


def _post_load_content_identity(
    *,
    candidate: InterpretationCandidate,
    applied: AppliedInterpretation,
) -> dict[str, Any]:
    if not candidate.content_identity:
        return {}
    files = [
        row
        for row in candidate.content_identity.get("files", [])
        if isinstance(row, dict) and row.get("path") and row.get("role")
    ]
    return rebuild_review_content_identity(
        candidate.content_identity,
        files=files,
        label_carrier_plan=applied.label_carrier_plan,
        selected_eeg_files=candidate.selected_eeg_files,
        admitted_file_identities={row["path"]: row for row in files},
        class_map=applied.class_map,
        event_roles=applied.event_roles,
        run_event_mappings=applied.run_event_mappings,
    )


def _class_counts_by_target(
    target_files: list[Any],
    path_key: Callable[[str], str],
) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    for target in target_files:
        get_event_list = getattr(target, "get_event_list", None)
        get_filepath = getattr(target, "get_filepath", None)
        if not callable(get_event_list) or not callable(get_filepath):
            continue
        try:
            events, event_id = cast(
                Callable[
                    [],
                    tuple[Iterable[Sequence[Any]], Mapping[str, int]],
                ],
                get_event_list,
            )()
        except Exception:
            logger.debug(
                "Could not derive post-load class counts for recipe identity.",
                exc_info=True,
            )
            continue
        if not isinstance(event_id, Mapping):
            continue
        event_counts = Counter(int(row[-1]) for row in events if len(row) >= 1)
        result[path_key(str(get_filepath()))] = {
            str(class_name): int(event_counts.get(int(event_code), 0))
            for class_name, event_code in event_id.items()
        }
    return result
