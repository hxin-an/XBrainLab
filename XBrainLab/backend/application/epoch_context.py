"""Build epoch setup context from imported label and event interpretation."""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from enum import Enum
from typing import Any

from XBrainLab.backend.utils.check import finite_float_or_none

from .capabilities import CommandCapability
from .epoch_hints import (
    EpochHints,
    read_epoch_hints,
    sampling_frequency_warning,
)
from .errors import PreconditionError
from .resource_receipt import fingerprint_resource_scope

EPOCH_HINT_KEY = "data_interpretation_epoch_hint"
EPOCH_CONTEXT_AVAILABILITY_KEY = "context_availability"
EPOCH_DIALOG_CONTEXT_UNAVAILABLE_MESSAGE = "Workflow state is temporarily unavailable."
EPOCH_CONFIRMATION_CODE = "bids_duration_review"
EPOCH_CONFIRMATION_VERSION = 1

_EPOCH_CONFIRMATION_SECRET = secrets.token_bytes(32)

_EPOCH_HANDOFF_BOOLEAN_FIELDS = ("ready", "supervised_ready")
_EPOCH_HANDOFF_TEXT_LIST_FIELDS = (
    "default_epoch_events",
    "placement_modes",
    "selected_event_names",
    "supervised_blocker_codes",
    "supervised_blockers",
)


class EpochWindowMode(str, Enum):
    """Supported epoch-window interpretations exposed to product surfaces."""

    EVENT_LOCKED = "event_locked"
    DURATION = "duration"


class EpochContextAvailabilityCode(str, Enum):
    """Stable semantic result codes for epoch-context admission."""

    AVAILABLE = "available"
    NO_DATA = "no_data"
    HINT_MISSING = "hint_missing"
    HINT_READ_FAILED = "hint_read_failed"
    HINT_SEMANTICS_INVALID = "hint_semantics_invalid"
    HANDOFF_UNAVAILABLE = "handoff_unavailable"
    HANDOFF_SOURCE_MISMATCH = "handoff_source_mismatch"
    HANDOFF_PLACEMENT_MISMATCH = "handoff_placement_mismatch"
    DURATION_UNAVAILABLE = "duration_unavailable"
    SAMPLING_FREQUENCY_MISMATCH = "sampling_frequency_mismatch"
    INVALID_CONTEXT = "invalid_context"


@dataclass(frozen=True)
class EpochContextAvailability:
    """Authoritative semantic availability for one detached epoch context."""

    available: bool
    code: EpochContextAvailabilityCode
    reason: str
    window_mode: EpochWindowMode | None
    window_explanation: str

    @classmethod
    def ready(
        cls,
        *,
        window_mode: EpochWindowMode,
        window_explanation: str,
    ) -> EpochContextAvailability:
        return cls(
            available=True,
            code=EpochContextAvailabilityCode.AVAILABLE,
            reason="",
            window_mode=window_mode,
            window_explanation=window_explanation,
        )

    @classmethod
    def unavailable(
        cls,
        code: EpochContextAvailabilityCode,
        reason: str,
    ) -> EpochContextAvailability:
        if code is EpochContextAvailabilityCode.AVAILABLE:
            raise ValueError("Unavailable epoch context requires a blocking code")
        return cls(
            available=False,
            code=code,
            reason=str(reason).strip(),
            window_mode=None,
            window_explanation="",
        )

    def to_payload(self) -> dict[str, object]:
        """Return the detached representation consumed by UI and backend gates."""
        return {
            "available": self.available,
            "code": self.code.value,
            "reason": self.reason,
            "window_mode": (
                self.window_mode.value if self.window_mode is not None else None
            ),
            "window_explanation": self.window_explanation,
        }


@dataclass(frozen=True)
class _EpochWindowSuggestion:
    t_min: float
    t_max: float
    baseline: tuple[float | None, float | None] | None
    evidence: str
    warning: str
    mode: EpochWindowMode | None = None
    explanation: str = ""
    confirmation_message: str = ""
    unavailable_reason: str = ""

    def to_payload(self, sampling_frequencies: list[float]) -> dict[str, object]:
        """Keep the proposed mode for display even when admission fails."""
        return {
            "suggested_t_min": self.t_min,
            "suggested_t_max": self.t_max,
            "suggested_t_max_decimals": _tmax_decimal_places(
                self.t_max,
                sampling_frequencies_hz=sampling_frequencies,
            ),
            "suggested_baseline": self.baseline,
            "window_evidence": self.evidence,
            "window_warning": self.warning,
            "window_confirmation_message": self.confirmation_message,
            "window_mode": self.mode,
            "window_explanation": self.explanation,
        }


def validated_epoch_window_mode(value: object) -> EpochWindowMode:
    """Return one exact window-mode contract value or reject the payload."""
    if isinstance(value, EpochWindowMode):
        return value
    if not isinstance(value, str):
        raise ValueError("epoch_context.window_mode must be a supported string")
    try:
        return EpochWindowMode(value)
    except ValueError as exc:
        raise ValueError(
            "epoch_context.window_mode must be 'event_locked' or 'duration'"
        ) from exc


def validated_epoch_context_availability(
    epoch_context: Mapping[str, Any],
) -> EpochContextAvailability:
    """Parse one detached availability payload without semantic fallbacks."""
    raw = epoch_context.get(EPOCH_CONTEXT_AVAILABILITY_KEY)
    if not isinstance(raw, Mapping):
        raise ValueError("epoch_context.context_availability must be a mapping")
    available = raw.get("available")
    if not isinstance(available, bool):
        raise ValueError("epoch context availability must be a boolean")
    try:
        code = EpochContextAvailabilityCode(raw.get("code"))
    except (TypeError, ValueError) as exc:
        raise ValueError("epoch context availability code is invalid") from exc
    reason = raw.get("reason")
    explanation = raw.get("window_explanation")
    if not isinstance(reason, str) or not isinstance(explanation, str):
        raise ValueError("epoch context availability text fields must be strings")

    raw_mode = raw.get("window_mode")
    if available:
        if code is not EpochContextAvailabilityCode.AVAILABLE or reason.strip():
            raise ValueError("available epoch context has inconsistent status fields")
        mode = validated_epoch_window_mode(raw_mode)
        if not explanation.strip():
            raise ValueError("available epoch context requires a window explanation")
        return EpochContextAvailability.ready(
            window_mode=mode,
            window_explanation=explanation,
        )

    if code is EpochContextAvailabilityCode.AVAILABLE:
        raise ValueError("unavailable epoch context requires a blocking code")
    if not reason.strip() or raw_mode is not None or explanation.strip():
        raise ValueError("unavailable epoch context has inconsistent status fields")
    return EpochContextAvailability.unavailable(code, reason)


def require_epoch_context_available(
    epoch_context: Mapping[str, Any],
) -> EpochContextAvailability:
    """Return semantic availability or raise the shared backend precondition."""
    try:
        availability = validated_epoch_context_availability(epoch_context)
    except ValueError as exc:
        raise PreconditionError(
            "EEG epoch setup needs review because its workflow context is invalid.",
            diagnostics={
                "epoch_context_error": (
                    EpochContextAvailabilityCode.INVALID_CONTEXT.value
                )
            },
        ) from exc
    if not availability.available:
        raise PreconditionError(
            availability.reason,
            diagnostics={"epoch_context_error": availability.code.value},
        )
    return availability


@dataclass(frozen=True)
class EpochDialogContext:
    """One authoritative publication generation used to open epoch setup."""

    capability: CommandCapability | None
    epoch_handoff: dict[str, Any] | None
    epoch_setup: dict[str, Any] | None
    publication_generation: int | None
    usable: bool
    unavailable_reason: str | None

    def __post_init__(self) -> None:
        generation = self.publication_generation
        if generation is not None and (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 1
        ):
            raise ValueError("publication_generation must be a positive integer")
        if self.usable:
            if (
                self.capability is None
                or self.epoch_handoff is None
                or self.epoch_setup is None
            ):
                raise ValueError(
                    "A usable epoch dialog context requires capability, handoff, "
                    "and setup data"
                )
            if generation is None:
                raise ValueError(
                    "A usable epoch dialog context requires a publication generation"
                )
            if self.unavailable_reason is not None:
                raise ValueError(
                    "A usable epoch dialog context cannot have an unavailable reason"
                )
            return
        if self.epoch_handoff is not None or self.epoch_setup is not None:
            raise ValueError(
                "An unavailable epoch dialog context cannot expose workflow data"
            )
        if not str(self.unavailable_reason or "").strip():
            raise ValueError("An unavailable epoch dialog context requires a reason")

    @classmethod
    def unavailable(
        cls,
        *,
        reason: str = EPOCH_DIALOG_CONTEXT_UNAVAILABLE_MESSAGE,
        capability: CommandCapability | None = None,
        publication_generation: int | None = None,
    ) -> EpochDialogContext:
        """Build a typed unavailable context without fabricated defaults."""
        return cls(
            capability=capability,
            epoch_handoff=None,
            epoch_setup=None,
            publication_generation=publication_generation,
            usable=False,
            unavailable_reason=reason,
        )

    def require_usable(self) -> EpochDialogContext:
        """Return this context or raise the typed command precondition error."""
        if not self.usable:
            raise PreconditionError(
                self.unavailable_reason or EPOCH_DIALOG_CONTEXT_UNAVAILABLE_MESSAGE,
                diagnostics={"epoch_handoff_error": "publication_unavailable"},
            )
        return self


def validated_epoch_handoff(raw_handoff: object) -> dict[str, Any]:
    """Return an isolated handoff payload or reject malformed authoritative data."""
    if not isinstance(raw_handoff, dict):
        raise ValueError("epoch_handoff must be a mapping")
    if not all(isinstance(key, str) for key in raw_handoff):
        raise ValueError("epoch_handoff keys must be strings")

    for field_name in _EPOCH_HANDOFF_BOOLEAN_FIELDS:
        value = raw_handoff.get(field_name)
        if field_name in raw_handoff and not isinstance(value, bool):
            raise ValueError(f"epoch_handoff.{field_name} must be a boolean")

    for field_name in _EPOCH_HANDOFF_TEXT_LIST_FIELDS:
        if field_name not in raw_handoff:
            continue
        values = raw_handoff[field_name]
        if not isinstance(values, list) or any(
            not isinstance(value, str) for value in values
        ):
            raise ValueError(f"epoch_handoff.{field_name} must be a list of strings")

    aliases = raw_handoff.get("event_label_aliases")
    if "event_label_aliases" in raw_handoff and (
        not isinstance(aliases, dict)
        or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in aliases.items()
        )
    ):
        raise ValueError(
            "epoch_handoff.event_label_aliases must map strings to strings"
        )
    return deepcopy(raw_handoff)


def build_epoching_context(
    data_list: list[Any],
    *,
    epoch_handoff: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return UI/headless context for creating epochs from preprocessed data."""
    hints = read_epoch_hints(data_list, key=EPOCH_HINT_KEY)
    handoff = (
        validated_epoch_handoff(epoch_handoff or {})
        if epoch_handoff is not None
        else None
    )
    return epoch_context_from_hints(hints, handoff)


def epoch_context_from_hints(
    hints: EpochHints, validated_handoff: dict[str, Any] | None
) -> dict[str, Any]:
    """Project one detached handoff and the recording evidence used at execution."""
    sampling_frequencies = hints.sampling_frequencies
    rate_warning = sampling_frequency_warning(sampling_frequencies)
    suggestion = _suggested_window(hints, rate_warning)
    handoff = validated_handoff or {}
    blockers = [
        item.strip() for item in handoff.get("supervised_blockers", []) if item.strip()
    ]
    availability = _evaluate_epoch_context_availability(
        hints, handoff, blockers, suggestion, rate_warning
    )
    recommended_events = hints.recommended_events if availability.available else []
    context = {
        "source": hints.source or "Manual EEG epoch setup",
        "placement_method": hints.placement_method or "manual",
        "placement_label": epoch_placement_label(hints.placement_method),
        "label_field": hints.label_field,
        "time_field": hints.time_field,
        "duration_field": hints.duration_field,
        "duration_stats": hints.duration.stats,
        "sampling_frequencies_hz": sampling_frequencies,
        "requires_common_sampling_frequency": len(sampling_frequencies) > 1,
        "available_events": hints.available_events,
        "recommended_events": recommended_events,
        **suggestion.to_payload(sampling_frequencies),
        "has_import_hint": bool(hints.hint_count),
        "epoch_handoff": validated_handoff,
        "handoff_ready": bool(handoff.get("ready"))
        and not bool(handoff.get("supervised_blockers")),
        "handoff_blockers": blockers,
        EPOCH_CONTEXT_AVAILABILITY_KEY: availability.to_payload(),
    }
    context["confirmation_context_fingerprint"] = (
        _epoch_confirmation_context_fingerprint(context, epoch_handoff=handoff)
    )
    context["confirmation_requirement"] = (
        build_epoch_confirmation_requirement(
            context,
            t_min=suggestion.t_min,
            t_max=suggestion.t_max,
            event_ids=recommended_events,
        )
        if availability.available
        else None
    )
    return context


def build_epoch_confirmation_requirement(
    epoch_context: Mapping[str, Any],
    *,
    t_min: float,
    t_max: float,
    event_ids: list[str] | dict[str, int] | None,
) -> dict[str, Any] | None:
    """Issue one receipt for an exact risky BIDS epoch proposal."""
    require_epoch_context_available(epoch_context)
    message = str(epoch_context.get("window_confirmation_message") or "").strip()
    if not message:
        return None
    context_fingerprint = str(
        epoch_context.get("confirmation_context_fingerprint") or ""
    ).strip()
    if not context_fingerprint:
        raise ValueError("Epoch confirmation context fingerprint is required.")
    scope = {
        "t_min": _finite_required_float(t_min, "t_min"),
        "t_max": _finite_required_float(t_max, "t_max"),
        "selected_events": _selected_event_names(event_ids),
    }
    receipt_payload = {
        "version": EPOCH_CONFIRMATION_VERSION,
        "code": EPOCH_CONFIRMATION_CODE,
        "context_fingerprint": context_fingerprint,
        "scope": scope,
    }
    receipt = hmac.new(
        _EPOCH_CONFIRMATION_SECRET,
        fingerprint_resource_scope(receipt_payload).encode("ascii"),
        "sha256",
    ).hexdigest()
    return {
        **receipt_payload,
        "title": "Review BIDS event durations",
        "message": message,
        "confirmation_label": (
            "I reviewed this warning for this exact event selection and time window."
        ),
        "receipt": receipt,
    }


def _epoch_confirmation_context_fingerprint(
    context: Mapping[str, Any],
    *,
    epoch_handoff: Mapping[str, Any],
) -> str:
    payload = {
        "source": context.get("source"),
        "placement_method": context.get("placement_method"),
        "label_field": context.get("label_field"),
        "time_field": context.get("time_field"),
        "duration_field": context.get("duration_field"),
        "duration_stats": context.get("duration_stats"),
        "sampling_frequencies_hz": context.get("sampling_frequencies_hz"),
        "available_events": context.get("available_events"),
        EPOCH_CONTEXT_AVAILABILITY_KEY: context.get(EPOCH_CONTEXT_AVAILABILITY_KEY),
        "window_confirmation_message": context.get("window_confirmation_message"),
        "epoch_handoff": epoch_handoff,
    }
    return fingerprint_resource_scope(payload)


def epoch_handoff_matches_context(
    epoch_context: Mapping[str, Any],
    raw_handoff: object,
) -> bool:
    """Return whether one detached handoff belongs to this exact epoch context."""
    try:
        handoff = validated_epoch_handoff(raw_handoff)
    except ValueError:
        return False
    expected = str(epoch_context.get("confirmation_context_fingerprint") or "").strip()
    if not expected:
        return False
    actual = _epoch_confirmation_context_fingerprint(
        epoch_context,
        epoch_handoff=handoff,
    )
    return hmac.compare_digest(expected, actual)


def _selected_event_names(
    event_ids: list[str] | dict[str, int] | None,
) -> list[str]:
    values = event_ids.keys() if isinstance(event_ids, dict) else event_ids or []
    return sorted(
        {str(value).strip() for value in values if str(value).strip()},
        key=str.casefold,
    )


def _finite_required_float(value: Any, field_name: str) -> float:
    number = finite_float_or_none(value)
    if number is None:
        raise ValueError(f"{field_name} must be finite.")
    return number


def _evaluate_epoch_context_availability(
    hints: EpochHints,
    handoff: dict[str, Any],
    blockers: list[str],
    suggestion: _EpochWindowSuggestion,
    rate_warning: str,
) -> EpochContextAvailability:
    unavailable = EpochContextAvailability.unavailable
    if not hints.recordings:
        return unavailable(
            EpochContextAvailabilityCode.NO_DATA,
            "EEG epoch setup needs review because no preprocessed EEG data is "
            "available.",
        )
    if rate_warning:
        return unavailable(
            EpochContextAvailabilityCode.SAMPLING_FREQUENCY_MISMATCH,
            rate_warning,
        )
    if hints.read_failed:
        return unavailable(
            EpochContextAvailabilityCode.HINT_READ_FAILED,
            "EEG epoch setup needs review because imported event timing could not "
            "be read. Reopen Data Import and review the applied interpretation.",
        )
    if hints.hint_count != len(hints.recordings):
        return unavailable(
            EpochContextAvailabilityCode.HINT_MISSING,
            "EEG epoch setup needs review because the applied import does not "
            "provide event timing for every selected recording.",
        )

    semantic_errors = hints.semantic_errors
    if hints.source_kind is None or not hints.placement_method or semantic_errors:
        return unavailable(
            EpochContextAvailabilityCode.HINT_SEMANTICS_INVALID,
            "EEG epoch setup needs review because selected recordings disagree "
            "about label source, event placement, or timing evidence."
            + (f" Details: {'; '.join(semantic_errors)}." if semantic_errors else ""),
        )
    mismatch = _handoff_mismatch(hints, handoff, blockers)
    if mismatch is not None:
        return mismatch
    if suggestion.mode is None:
        return unavailable(
            EpochContextAvailabilityCode.DURATION_UNAVAILABLE,
            suggestion.unavailable_reason
            or "EEG epoch setup needs review because interval duration is unavailable.",
        )
    return EpochContextAvailability.ready(
        window_mode=suggestion.mode,
        window_explanation=suggestion.explanation,
    )


def _handoff_mismatch(
    hints: EpochHints, handoff: dict[str, Any], blockers: list[str]
) -> EpochContextAvailability | None:
    unavailable = EpochContextAvailability.unavailable
    if not handoff:
        return unavailable(
            EpochContextAvailabilityCode.HANDOFF_UNAVAILABLE,
            "EEG epoch setup needs review because the applied import state is "
            "unavailable.",
        )
    if handoff.get("ready") is not True or blockers:
        return unavailable(
            EpochContextAvailabilityCode.HANDOFF_UNAVAILABLE,
            "; ".join(blockers)
            or "EEG epoch setup needs review before the applied import can be used.",
        )

    handoff_source_kind = _handoff_source_kind(handoff.get("label_source"))
    if handoff_source_kind != hints.source_kind:
        return unavailable(
            EpochContextAvailabilityCode.HANDOFF_SOURCE_MISMATCH,
            "EEG epoch setup needs review because the applied label source does not "
            "match the runtime event timing source.",
        )
    placement_modes = {
        mode.strip() for mode in handoff.get("placement_modes", []) if mode.strip()
    }
    if handoff_source_kind == "internal" and not placement_modes:
        placement_modes.add("internal_events")
    if hints.placement_method not in placement_modes:
        return unavailable(
            EpochContextAvailabilityCode.HANDOFF_PLACEMENT_MISMATCH,
            "EEG epoch setup needs review because the applied label placement does "
            "not match the runtime event timing placement.",
        )
    return None


def _handoff_source_kind(value: object) -> str | None:
    source = str(value or "").strip()
    if source == "bids_events":
        return "bids"
    if source in {"embedded_events", "internal_events"}:
        return "internal"
    if source in {"external_files", "loaded_label_files"}:
        return "external"
    return None


def _suggested_window(hints: EpochHints, rate_warning: str) -> _EpochWindowSuggestion:
    evidence = "standard event-locked review default"
    if hints.placement_method == "interval":
        status = hints.duration.bids_status
        if status == "invalid":
            return _EpochWindowSuggestion(
                t_min=-0.2,
                t_max=1.0,
                baseline=(-0.2, 0.0),
                evidence="Imported BIDS duration evidence needs review.",
                warning=rate_warning,
                unavailable_reason=(
                    "EEG epoch setup needs review because imported BIDS duration "
                    "evidence is missing, contradictory, or only partially covered."
                ),
            )
        maximum = hints.duration.maximum
        if maximum is not None and maximum > 0:
            return _duration_window(hints, maximum, rate_warning)
        if status not in {"zero", "unknown"}:
            return _EpochWindowSuggestion(
                t_min=0.0,
                t_max=1.0,
                baseline=None,
                evidence="No positive imported interval duration is available.",
                warning=rate_warning,
                unavailable_reason=(
                    "EEG epoch setup needs review because imported interval labels "
                    "do not provide a positive duration. Review the duration field "
                    "in Data Import before creating EEG epochs."
                ),
            )
        reason = (
            "reviewed events have zero duration"
            if status == "zero"
            else "reviewed event durations are unknown"
        )
        evidence = (
            f"The {hints.duration_field} field shows that {reason}; using an "
            "event-locked review default."
        )
    return _EpochWindowSuggestion(
        t_min=-0.2,
        t_max=1.0,
        baseline=(-0.2, 0.0),
        evidence=evidence,
        mode=EpochWindowMode.EVENT_LOCKED,
        explanation=(
            "Event-locked window. EEG epochs are anchored to each reviewed BIDS "
            "event onset; the analysis window remains a user decision."
            if hints.source_kind == "bids"
            else "Event-locked window. EEG epochs are anchored to each reviewed "
            "event onset."
        ),
        warning=rate_warning,
    )


def _duration_window(
    hints: EpochHints,
    maximum: float,
    rate_warning: str,
) -> _EpochWindowSuggestion:
    is_bids = hints.source_kind == "bids"
    evidence = f"Suggested from imported {hints.duration_field} field."
    messages = []
    if is_bids and hints.hint_count > 1:
        evidence = (
            f"Suggested from imported {hints.duration_field} field across all "
            f"{hints.hint_count} selected runs; fixed EEG epochs use the longest "
            "observed duration."
        )
        if hints.duration.different_ranges:
            messages.append(
                "Selected BIDS runs have different duration ranges; fixed EEG epochs "
                "use the longest observed duration across all selected runs."
            )
    warning = _duration_policy_warning(hints.duration.minimum, maximum)
    if warning:
        messages.append(warning)
    t_max = maximum
    if is_bids and len(hints.sampling_frequencies) == 1:
        sfreq = hints.sampling_frequencies[0]
        t_max = _last_included_sample_offset(maximum, sfreq) / sfreq
    return _EpochWindowSuggestion(
        t_min=0.0,
        t_max=t_max,
        baseline=None,
        evidence=evidence,
        mode=EpochWindowMode.DURATION,
        explanation=(
            "Use one fixed window. Epochs start at onset and end at the "
            "largest reviewed event duration."
        ),
        warning=" ".join(part for part in (rate_warning, *messages) if part),
        confirmation_message=" ".join(messages) if is_bids else "",
    )


def _last_included_sample_offset(duration: float, sfreq: float) -> int:
    """Return the final sample offset strictly before a half-open interval end."""
    try:
        scaled_duration = Decimal(str(duration)) * Decimal(str(sfreq))
        sample_count = int(scaled_duration.to_integral_value(rounding=ROUND_CEILING))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Duration and sampling frequency must be finite.") from exc
    return max(sample_count - 1, 0)


def _tmax_decimal_places(
    tmax: float,
    *,
    sampling_frequencies_hz: list[float],
) -> int:
    """Keep Qt spinbox rounding on the same MNE sample offset."""
    if len(sampling_frequencies_hz) != 1:
        return 2
    sfreq = sampling_frequencies_hz[0]
    expected_offset = round(tmax * sfreq)
    decimal_value = Decimal(str(tmax))
    for places in range(2, 10):
        quantum = Decimal(1).scaleb(-places)
        displayed = float(decimal_value.quantize(quantum, rounding=ROUND_HALF_UP))
        if round(displayed * sfreq) == expected_offset:
            return places
    return 9


def _duration_policy_warning(
    min_duration: float | None,
    max_duration: float,
) -> str:
    if max_duration > 10:
        return (
            "Some BIDS event durations are longer than 10 seconds; review the "
            "EEG epoch window before training."
        )
    if (
        min_duration is not None
        and min_duration > 0
        and max_duration / min_duration > 3
    ):
        return (
            "BIDS event durations vary by more than 3x; review the EEG epoch window "
            "before training."
        )
    return ""


def epoch_placement_label(
    method: str, *, fallback: str = "Manual event selection"
) -> str:
    """Use the same placement labels for epoch setup and reviewed imports."""
    return {
        "internal_events": "Events inside EEG files",
        "eeg_event": "EEG event order",
        "time_field": "Label time",
        "interval": "Label interval",
        "event_code": "Label event code",
    }.get(method, fallback)
