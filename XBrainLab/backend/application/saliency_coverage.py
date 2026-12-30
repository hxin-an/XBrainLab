"""Project saliency artifacts into the application state coverage contract."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from typing import Any, cast

from XBrainLab.backend.saliency.methods import (
    SALIENCY_METHOD_STORE_NAMES,
    has_saliency_data,
    saliency_class_token,
)

from .state import (
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
    SaliencyRunCoverageSnapshot,
)


class SaliencyCoverageProjector:
    """Apply one class/method/run coverage policy to saliency artifacts."""

    def project_eval_record(
        self,
        eval_record: Any,
        *,
        label_items: Iterable[tuple[object, object]] | None = None,
    ) -> list[SaliencyMethodCoverageSnapshot]:
        """Return method/class coverage for one evaluation record."""
        context, record_reason, payloads_verified = _saliency_record_contract(
            eval_record,
        )
        classes = _saliency_classes(eval_record, context, label_items=label_items)
        return [
            _saliency_method_coverage(
                method,
                getattr(eval_record, store_name, None),
                classes,
                context=context,
                record_reason=record_reason,
                payloads_verified=payloads_verified,
            )
            for method, store_name in SALIENCY_METHOD_STORE_NAMES.items()
        ]

    def project_run(
        self,
        eval_record: Any,
        *,
        plan_index: int,
        run_index: int,
        label_items: Iterable[tuple[object, object]] | None = None,
    ) -> SaliencyRunCoverageSnapshot:
        """Return the complete saliency coverage contract for one finished run."""
        return SaliencyRunCoverageSnapshot(
            plan_index=plan_index,
            run_index=run_index,
            methods=self.project_eval_record(
                eval_record,
                label_items=label_items,
            ),
        )

    @staticmethod
    def label_items_from_epoch(
        epoch_data: Any,
    ) -> list[tuple[object, object]]:
        """Return code/name class identities without materializing epoch samples."""
        if epoch_data is None:
            return []
        label_map = getattr(epoch_data, "label_map", None)
        if isinstance(label_map, dict) and label_map:
            return list(label_map.items())
        event_id = getattr(epoch_data, "event_id", None)
        if isinstance(event_id, dict):
            return [(code, name) for name, code in event_id.items()]
        return []


def _saliency_classes(
    eval_record: Any,
    context: Any,
    *,
    label_items: Iterable[tuple[object, object]] | None,
) -> list[tuple[object | None, str]]:
    normalized_items = _valid_saliency_label_items(getattr(context, "class_map", None))
    if not normalized_items:
        normalized_items = _valid_saliency_label_items(label_items)
    if normalized_items:
        return [(code, str(name)) for code, name in normalized_items]

    output = getattr(eval_record, "output", None)
    shape = getattr(output, "shape", None)
    if isinstance(shape, (tuple, list)) and len(shape) == 2:
        try:
            class_count = int(shape[1])
        except (TypeError, ValueError):
            class_count = 0
        if class_count > 0:
            return [(index, str(index)) for index in range(class_count)]

    keys = {}
    for store_name in SALIENCY_METHOD_STORE_NAMES.values():
        for key in _saliency_store_keys(getattr(eval_record, store_name, None)):
            keys.setdefault(saliency_class_token(key), key)
    return [(key, str(key)) for key in keys.values()]


def _valid_saliency_label_items(value: Any) -> list[tuple[object, object]]:
    if not isinstance(value, (list, tuple)):
        return []
    items: list[tuple[object, object]] = []
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return []
        items.append((item[0], item[1]))
    return items


def _saliency_method_coverage(
    method: str,
    store: Any,
    classes: list[tuple[object | None, str]],
    *,
    context: Any,
    record_reason: str | None,
    payloads_verified: bool,
) -> SaliencyMethodCoverageSnapshot:
    ordered = ordered_store_keys(store, classes)
    if ordered is not None:
        resolved_items = [(key, store[key]) for key in ordered]
    else:
        # Partial stores require an unambiguous code/name in both directions.
        by_token = defaultdict(list)
        for key in _saliency_store_keys(store):
            by_token[saliency_class_token(key)].append(key)
        resolved = []
        for code, name in classes:
            tokens = {
                saliency_class_token(value)
                for value in (code, name)
                if value is not None
            }
            matches = [key for token in tokens for key in by_token.get(token, ())]
            resolved.append(matches[0] if len(matches) == 1 else None)
        used = Counter(saliency_class_token(key) for key in resolved)
        resolved_items = [
            (key, store[key])
            if key is not None and used[saliency_class_token(key)] == 1
            else (None, None)
            for key in resolved
        ]
    method_reason = record_reason
    for _, value in resolved_items:
        if method_reason is not None:
            break
        if has_saliency_data(value):
            method_reason = _saliency_payload_unavailability_reason(
                value,
                context=context,
                payloads_verified=payloads_verified,
            )

    coverage: list[SaliencyClassCoverageSnapshot] = []
    for class_index, ((event_code, display_name), (store_key, value)) in enumerate(
        zip(classes, resolved_items, strict=True)
    ):
        available = method_reason is None and has_saliency_data(value)
        reason = None
        if not available:
            reason = method_reason or (
                f"No {method} saliency is available for {display_name}. "
                "Recompute saliency for this run and class."
            )
        coverage.append(
            SaliencyClassCoverageSnapshot(
                class_index=class_index,
                display_name=display_name,
                event_code=event_code,
                store_key=store_key,
                available=available,
                reason=reason,
            )
        )
    available = any(item.available for item in coverage)
    complete = bool(coverage) and all(item.available for item in coverage)
    return SaliencyMethodCoverageSnapshot(
        method=method,
        available=available,
        complete=complete,
        classes=coverage,
    )


def _saliency_record_contract(
    eval_record: Any,
) -> tuple[Any, str | None, bool]:
    try:
        context = getattr(eval_record, "saliency_context", None)
    except Exception as exc:
        return None, _recompute_reason(f"Saliency context read failed: {exc}"), False
    try:
        status = getattr(eval_record, "saliency_context_status", None)
    except Exception as exc:
        return (
            context,
            _recompute_reason(f"Saliency context status failed: {exc}"),
            False,
        )

    if status != "verified":
        try:
            detail = getattr(eval_record, "saliency_recompute_reason", None)
        except Exception as exc:
            detail = f"Saliency context reason failed: {exc}"
        if not detail:
            detail = (
                f"Saliency identity context is {status or 'unavailable'} and "
                "cannot be trusted."
            )
        return context, _recompute_reason(detail), False

    context_reason = _saliency_context_unavailability_reason(context)
    if context_reason is not None:
        return context, context_reason, False

    try:
        integrity_reason = getattr(eval_record, "saliency_integrity_reason", None)
    except Exception as exc:
        return (
            context,
            _recompute_reason(f"Saliency integrity status failed: {exc}"),
            False,
        )
    if integrity_reason is not None:
        return (
            context,
            _recompute_reason(
                f"Saliency artifact integrity failed: {integrity_reason}",
            ),
            False,
        )

    try:
        manifest = getattr(eval_record, "saliency_integrity_manifest", None)
    except Exception as exc:
        return (
            context,
            _recompute_reason(f"Saliency integrity manifest failed: {exc}"),
            False,
        )
    payloads_verified = isinstance(manifest, dict) and callable(
        getattr(eval_record, "validate_saliency_producer_identity", None),
    )
    return context, None, payloads_verified


def _saliency_context_unavailability_reason(context: Any) -> str | None:
    if context is None:
        return _recompute_reason("Saliency identity context is unavailable.")
    if not _valid_saliency_label_items(getattr(context, "class_map", None)):
        return _recompute_reason("Saliency class identity context is malformed.")
    channel_names = getattr(context, "channel_names", None)
    if (
        not isinstance(channel_names, (list, tuple))
        or not channel_names
        or any(not str(name).strip() for name in channel_names)
        or len({str(name) for name in channel_names}) != len(channel_names)
    ):
        return _recompute_reason("Saliency channel identity context is malformed.")
    sample_count = getattr(context, "epoch_sample_count", None)
    if (
        isinstance(sample_count, bool)
        or not isinstance(sample_count, int)
        or sample_count <= 0
    ):
        return _recompute_reason("Saliency epoch sample context is malformed.")
    return None


def _saliency_payload_unavailability_reason(
    value: Any,
    *,
    context: Any,
    payloads_verified: bool,
) -> str | None:
    if payloads_verified:
        raw_shape = getattr(value, "shape", None)
        if not isinstance(raw_shape, Iterable):
            return _recompute_reason("Saliency payload shape is unavailable.")
        try:
            shape = tuple(int(item) for item in raw_shape)
        except (OverflowError, TypeError, ValueError):
            return _recompute_reason("Saliency payload shape is unavailable.")
    else:
        try:
            # Loading provenance imports Torch. Keep state-only imports light.
            from ..saliency.provenance import describe_saliency_array  # noqa: PLC0415

            descriptor = describe_saliency_array(value, require_finite_float=True)
        except Exception as exc:
            return _recompute_reason(str(exc))
        raw_shape = descriptor.get("shape")
        if not isinstance(raw_shape, tuple):
            return _recompute_reason("Saliency payload shape is unavailable.")
        shape = raw_shape

    if len(shape) != 3 or shape[0] <= 0:
        return _recompute_reason(
            "Saliency payload shape must be (epochs, channels, samples).",
        )
    channel_names = cast(tuple[object, ...] | list[object], context.channel_names)
    if shape[1] != len(channel_names):
        return _recompute_reason(
            "Saliency payload channel count does not match its identity context.",
        )
    if shape[2] != context.epoch_sample_count:
        return _recompute_reason(
            "Saliency payload sample count does not match its epoch context.",
        )
    return None


def _recompute_reason(detail: object) -> str:
    text = str(detail).strip() or "Saliency artifact validation failed."
    if "recompute saliency" not in text.lower():
        text = f"{text} Recompute saliency for this run."
    return text


def _saliency_store_keys(store: Any) -> Iterable[object]:
    if isinstance(store, Mapping):
        return store.keys()
    if isinstance(store, (list, tuple)):
        return range(len(store))
    return []


def ordered_store_keys(
    store: Any, class_map: Iterable[tuple[object, str]]
) -> tuple[object, ...] | None:
    """Return original keys in model order for a single, complete key scheme."""
    labels = tuple(class_map)
    items = tuple(_saliency_store_keys(store))
    if not labels or len(items) != len(labels):
        return None
    keys = {saliency_class_token(key): key for key in items}
    if len(keys) != len(labels):
        return None
    for candidates in (
        tuple(range(len(labels))),
        tuple(code for code, _ in labels),
        tuple(name for _, name in labels),
    ):
        tokens = tuple(map(saliency_class_token, candidates))
        if set(tokens) == keys.keys():
            return tuple(keys[token] for token in tokens)
    return None


__all__ = ["SaliencyCoverageProjector", "ordered_store_keys"]
