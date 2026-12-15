"""Contract tests for typed resource preflight views and one-shot challenges."""

from __future__ import annotations

import pytest

from XBrainLab.backend.application.resource_guard import (
    ResourceConfirmationRequiredError,
    ResourcePreflightResult,
)
from XBrainLab.backend.application.resource_preflight import (
    RESOURCE_PREFLIGHT_SCHEMA_VERSION,
    ResourceConfirmationChallenge,
    ResourcePreflightContractError,
    ResourcePreflightView,
)
from XBrainLab.backend.application.resource_receipt import (
    PreflightReceiptAuthority,
)


@pytest.mark.parametrize(
    ("risk_level", "requires_confirmation"),
    [
        ("safe", False),
        ("warning", True),
        ("blocking", False),
        ("unknown", True),
    ],
)
def test_preflight_view_parses_every_resource_risk(
    risk_level: str,
    requires_confirmation: bool,
) -> None:
    view = ResourcePreflightView.from_diagnostics(
        {
            "resource_preflight": {
                "schema_version": RESOURCE_PREFLIGHT_SCHEMA_VERSION,
                "risk_level": risk_level,
                "requires_confirmation": requires_confirmation,
                "message": f"Resource risk is {risk_level}.",
                "issues": ["blocked"] if risk_level == "blocking" else [],
                "warnings": ["warning"] if risk_level == "warning" else [],
                "unknowns": ["unknown"] if risk_level == "unknown" else [],
                "required_memory_bytes": 512,
                "available_memory_bytes": 1_024,
                "dataset_ram_risk_level": risk_level,
                "vram_risk_level": risk_level,
                "vram": {
                    "risk_level": risk_level,
                    "required_memory_bytes": 256,
                    "available_memory_bytes": 2_048,
                    "gpu_name": "Test GPU",
                },
            }
        }
    )

    assert view is not None
    assert view.schema_version == RESOURCE_PREFLIGHT_SCHEMA_VERSION
    assert view.risk_level == risk_level
    assert view.requires_confirmation is requires_confirmation
    assert view.dataset_ram.risk_level == risk_level
    assert view.dataset_ram.required_memory_bytes == 512
    assert view.vram.risk_level == risk_level
    assert view.vram.available_memory_bytes == 2_048
    assert view.vram.gpu_name == "Test GPU"


def test_preflight_view_round_trip_owns_challenge_serialization() -> None:
    challenge = ResourceConfirmationChallenge(
        challenge_id="challenge-1",
        command_name="start_training",
        scope_fingerprint="scope-1",
        preflight_fingerprint="preflight-1",
        configuration_fingerprint="configuration-1",
        ttl_seconds=120.0,
    )
    view = ResourcePreflightView.create(
        risk_level="warning",
        requires_confirmation=True,
        message="Training is close to available GPU memory.",
        warnings=("Training is close to available GPU memory.",),
        details={
            "model_name": "EEGNet",
            "training_batch_size": 64,
            "estimated_gpu_batch_working_set_bytes": 4_096,
            "available_vram_bytes": 8_192,
        },
        challenge=challenge,
    )

    diagnostics = {"resource_preflight": view.to_diagnostics()}
    restored = ResourcePreflightView.from_diagnostics(diagnostics)

    assert restored == view
    assert diagnostics["resource_preflight"]["schema_version"] == 1
    assert diagnostics["resource_preflight"]["confirmation_challenge"] == {
        "schema_version": 1,
        "challenge_id": "challenge-1",
        "command_name": "start_training",
        "scope_fingerprint": "scope-1",
        "ttl_seconds": 120.0,
        "candidate_id": None,
        "configuration_fingerprint": "configuration-1",
        "preflight_fingerprint": "preflight-1",
    }
    assert restored is not None
    assert restored.challenge == challenge


def test_preflight_view_rejects_unknown_schema_version() -> None:
    with pytest.raises(ResourcePreflightContractError, match="schema version"):
        ResourcePreflightView.from_diagnostics(
            {
                "resource_preflight": {
                    "schema_version": 999,
                    "risk_level": "safe",
                    "requires_confirmation": False,
                    "message": "Safe",
                }
            }
        )


@pytest.mark.parametrize(
    "diagnostics",
    [
        {"resource_preflight": "not-a-mapping"},
        {
            "resource_preflight": {
                "schema_version": RESOURCE_PREFLIGHT_SCHEMA_VERSION,
                "risk_level": "danger",
                "requires_confirmation": True,
                "message": "Invalid risk value.",
            }
        },
        {
            "resource_preflight": {
                "schema_version": RESOURCE_PREFLIGHT_SCHEMA_VERSION,
                "risk_level": "warning",
                "requires_confirmation": "false",
                "message": "Invalid boolean value.",
            }
        },
    ],
)
def test_preflight_view_rejects_malformed_contract_values(
    diagnostics: dict[str, object],
) -> None:
    with pytest.raises(ResourcePreflightContractError):
        ResourcePreflightView.from_diagnostics(diagnostics)


def _warn(authority, token=None, *, confirmed=False, candidate="candidate", **changes):
    preflight = ResourcePreflightResult(
        issues=(),
        warnings=("High memory use",),
        diagnostics={
            "scope_fingerprint": "scope",
            "preflight_fingerprint": "risk",
            "configuration_fingerprint": "config",
            **changes,
        },
    )
    return authority.authorize_preflight(
        preflight,
        candidate_id=candidate,
        token=token,
        confirmed=confirmed,
        reuse_pending=token is None,
    )


def _challenge(authority, *args, **kwargs):
    with pytest.raises(ResourceConfirmationRequiredError) as raised:
        _warn(authority, *args, **kwargs)
    view = ResourcePreflightView.from_diagnostics(raised.value.diagnostics)
    assert view is not None and view.challenge is not None
    return view.challenge


@pytest.mark.parametrize("command", ["apply_interpretation", "start_training"])
def test_only_explicit_confirmation_can_use_an_exact_challenge_once(command):
    authority = PreflightReceiptAuthority(command_name=command)
    challenge = _challenge(authority)
    assert challenge == ResourceConfirmationChallenge(
        challenge_id=challenge.challenge_id,
        command_name=command,
        ttl_seconds=120.0,
        scope_fingerprint="scope",
        configuration_fingerprint="config",
        preflight_fingerprint="risk",
        candidate_id="candidate",
    )
    assert (
        _challenge(authority)
        == _challenge(authority, challenge.challenge_id)
        == challenge
    )
    assert _warn(authority, challenge.challenge_id, confirmed=True)
    assert _challenge(authority, challenge.challenge_id, confirmed=True) != challenge


@pytest.mark.parametrize(
    "field",
    [
        "scope_fingerprint",
        "configuration_fingerprint",
        "preflight_fingerprint",
        "candidate",
    ],
)
def test_mismatched_confirmation_invalidates_original_challenge(field):
    authority = PreflightReceiptAuthority(command_name="apply_interpretation")
    token = _challenge(authority).challenge_id
    _challenge(authority, token, confirmed=True, **{field: "other"})
    _challenge(authority, token, confirmed=True)


def test_challenge_collision_never_overwrites_an_active_grant():
    authority = PreflightReceiptAuthority(
        command_name="start_training",
        max_receipts=1,
        challenge_id_factory=lambda: "duplicate",
    )
    original = _challenge(authority)
    with pytest.raises(RuntimeError, match="challenge ID collision"):
        _challenge(authority, scope_fingerprint="different")
    assert _warn(authority, original.challenge_id, confirmed=True)


def test_expiry_including_during_confirmation():
    now = 10.0
    authority = PreflightReceiptAuthority(
        command_name="start_training", ttl_seconds=5, clock=lambda: now
    )
    first = _challenge(authority)
    now = 15.0
    second = _challenge(authority, first.challenge_id, confirmed=True)
    assert first != second
    times = iter([19.99, 20.0])
    authority._clock = lambda: next(times, 20.0)
    assert _challenge(authority, second.challenge_id, confirmed=True) != second


def test_oldest_pending_challenge_is_evicted_at_capacity():
    authority = PreflightReceiptAuthority(command_name="start_training", max_receipts=2)
    first, second, third = [_challenge(authority, candidate=x) for x in "abc"]
    assert _warn(authority, second.challenge_id, confirmed=True, candidate="b")
    assert _warn(authority, third.challenge_id, confirmed=True, candidate="c")
    _challenge(authority, first.challenge_id, confirmed=True, candidate="a")
