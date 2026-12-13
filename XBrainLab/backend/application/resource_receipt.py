"""One-shot resource confirmation authority and deterministic fingerprints."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from threading import RLock
from typing import TYPE_CHECKING, Any

from .resource_preflight import ResourceConfirmationChallenge

if TYPE_CHECKING:
    from .resource_guard import ResourcePreflightResult

DEFAULT_RESOURCE_RECEIPT_TTL_SECONDS = 120.0
DEFAULT_RESOURCE_RECEIPT_LIMIT = 8

_PREFLIGHT_FINGERPRINT_VOLATILE_KEYS = frozenset(
    {
        "allocated_bytes",
        "available_bytes",
        "available_memory_bytes",
        "available_ram_bytes",
        "available_vram_bytes",
        "confirmation_challenge",
        "confirmation_command",
        "confirmation_receipt_reused",
        "confirmation_token",
        "confirmation_ttl_seconds",
        "configuration_fingerprint",
        "free_bytes",
        "message",
        "preflight_fingerprint",
        "reserved_bytes",
        "scope_fingerprint",
        "suggestions",
        "total_bytes",
        "total_memory_bytes",
        "used_bytes",
        "used_memory_bytes",
    }
)


@dataclass(frozen=True, slots=True)
class _Receipt:
    """Stored challenge and its backend-only preflight payload."""

    challenge: ResourceConfirmationChallenge
    payload: ResourcePreflightResult
    created_at: float


class PreflightReceiptAuthority:
    """Thread-safe, bounded, consume-once authority for resource challenges."""

    def __init__(
        self,
        *,
        command_name: str,
        ttl_seconds: float = DEFAULT_RESOURCE_RECEIPT_TTL_SECONDS,
        max_receipts: int = DEFAULT_RESOURCE_RECEIPT_LIMIT,
        clock: Callable[[], float] | None = None,
        challenge_id_factory: Callable[[], str] | None = None,
    ) -> None:
        normalized_command = _text(command_name)
        if not normalized_command:
            raise ValueError("command_name is required")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if max_receipts <= 0:
            raise ValueError("max_receipts must be positive")
        self.command_name = normalized_command
        self.ttl_seconds = float(ttl_seconds)
        self.max_receipts = int(max_receipts)
        self._clock = clock or time.monotonic
        self._challenge_id_factory = challenge_id_factory or (
            lambda: secrets.token_urlsafe(24)
        )
        self._records: dict[str, _Receipt] = {}
        self._lock = RLock()

    def _issue_locked(
        self, preflight: ResourcePreflightResult, scope: dict[str, Any]
    ) -> _Receipt:
        self._discard_expired_locked()
        challenge_id = _text(self._challenge_id_factory())
        if challenge_id in self._records:
            raise RuntimeError("Resource challenge ID collision.")
        challenge = ResourceConfirmationChallenge(
            challenge_id=challenge_id,
            command_name=self.command_name,
            ttl_seconds=self.ttl_seconds,
            **scope,
        )
        # Only evict a pending confirmation after its replacement has validated.
        record = _Receipt(challenge, preflight, self._clock())
        if len(self._records) >= self.max_receipts:
            oldest = min(self._records.values(), key=lambda item: item.created_at)
            del self._records[oldest.challenge.challenge_id]
        self._records[challenge_id] = record
        return record

    def discard(self, challenge_id: str | None) -> None:
        normalized = _text(challenge_id)
        if not normalized:
            return
        with self._lock:
            self._records.pop(normalized, None)

    def clear(self) -> None:
        with self._lock:
            self._records.clear()

    def _discard_expired_locked(self) -> None:
        now = self._clock()
        expired = [
            challenge_id
            for challenge_id, record in self._records.items()
            if now - record.created_at >= self.ttl_seconds
        ]
        for challenge_id in expired:
            self._records.pop(challenge_id, None)

    def authorize_preflight(
        self,
        preflight: ResourcePreflightResult,
        *,
        token: str | None,
        confirmed: bool,
        reuse_pending: bool,
        fingerprints: Mapping[str, Any] | None = None,
        candidate_id: str | None = None,
    ) -> bool:
        """Consume a matching token, or return a scoped challenge before mutation."""
        from .resource_guard import (  # noqa: PLC0415
            ResourceConfirmationRequiredError,
            enforce_resource_preflight,
        )

        with self._lock:
            if preflight.blocking or not preflight.requires_confirmation:
                self.discard(token)
                enforce_resource_preflight(preflight, confirmed=False)
                return False

            source = preflight.diagnostics if fingerprints is None else fingerprints
            scope = {
                "scope_fingerprint": _text(str(source["scope_fingerprint"])),
                "configuration_fingerprint": _optional_text(
                    str(source["configuration_fingerprint"])
                ),
                "preflight_fingerprint": _optional_text(
                    str(source["preflight_fingerprint"])
                ),
                "candidate_id": _optional_text(candidate_id),
            }

            def matches(record: _Receipt) -> bool:
                challenge = record.challenge
                return challenge.command_name == self.command_name and all(
                    getattr(challenge, key) == value for key, value in scope.items()
                )

            self._discard_expired_locked()
            key = _text(token)
            receipt = self._records.get(key)
            if receipt is not None and not matches(receipt):
                del self._records[key]
                receipt = None

            if receipt is not None and confirmed:
                enforce_resource_preflight(preflight, confirmed=True)
                # The check itself can cross the TTL boundary.
                self._discard_expired_locked()
                if self._records.pop(key, None) is receipt:
                    return True
                receipt = None
            elif receipt is None and reuse_pending:
                # A request with no valid token may only redisplay a warning.
                receipt = max(
                    filter(matches, self._records.values()),
                    key=lambda item: item.created_at,
                    default=None,
                )
            if receipt is None:
                receipt = self._issue_locked(preflight, scope)
            raise ResourceConfirmationRequiredError(
                receipt.payload, challenge=receipt.challenge
            )


def fingerprint_resource_preflight(value: Any) -> str:
    """Return a stable fingerprint excluding live memory and receipt fields."""
    if hasattr(value, "to_diagnostics") and callable(value.to_diagnostics):
        value = value.to_diagnostics()
    return fingerprint_resource_scope(_stable_preflight_value(value))


def fingerprint_resource_scope(value: Any) -> str:
    """Return a deterministic SHA-256 fingerprint for caller-owned scope data."""
    payload = json.dumps(
        _canonical_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _stable_preflight_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _stable_preflight_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if str(key) not in _PREFLIGHT_FINGERPRINT_VOLATILE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_stable_preflight_value(item) for item in value]
    return _canonical_value(value)


def _canonical_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {
            str(key): _canonical_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized = [_canonical_value(item) for item in value]
        return sorted(
            normalized,
            key=lambda item: json.dumps(item, sort_keys=True, default=str),
        )
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, (str, int, float, bool)):
        return enum_value
    return repr(value)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _optional_text(value: Any) -> str | None:
    result = _text(value)
    return result or None
