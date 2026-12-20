"""Shared fixtures for data interpretation service."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.unit.backend.application.discovery_commands import (
    run_discovery,
)
from XBrainLab.backend.application import (
    data_interpretation_resources as resources,
)
from XBrainLab.backend.application import (
    resource_guard,
)
from XBrainLab.backend.application.commands import (
    ReloadInterpretationRecipeCommand,
    ScanSourceCommand,
)
from XBrainLab.backend.application.data_interpretation_service import (
    DataInterpretationCommandService,
    HandlerResult,
)
from XBrainLab.backend.application.errors import (
    PreconditionError,
)
from XBrainLab.backend.dataset.state import DatasetStateService
from XBrainLab.backend.study import Study


def _data_filepath(data: Any) -> str:
    get_filepath = getattr(data, "get_filepath", None)
    if callable(get_filepath):
        return str(get_filepath())
    return str(getattr(data, "filepath", ""))


def _service() -> DataInterpretationCommandService:
    return DataInterpretationCommandService(
        DatasetStateService(Study()), data_filepath=_data_filepath
    )


def _payload(result: HandlerResult) -> dict[str, Any]:
    assert isinstance(result, tuple)
    _, payload = result
    assert isinstance(payload, dict)
    return payload


def _discovery_payload(service, command) -> dict[str, Any]:
    return _payload(run_discovery(service, command))


def _scan_payload(service, source):
    return _discovery_payload(service, ScanSourceCommand(source_path=str(source)))


def _resource_challenge(exc: resource_guard.ResourceConfirmationRequiredError) -> dict:
    diagnostics = exc.diagnostics["resource_preflight"]
    challenge = diagnostics.get("confirmation_challenge")
    assert isinstance(challenge, dict)
    assert challenge["challenge_id"]
    return challenge


def _blocked_before(monkeypatch, reader, available, action):
    """The real preflight must reject the command before this reader runs."""
    monkeypatch.setattr(resource_guard, "available_ram_bytes", lambda: available)

    def read(*_args, **_kwargs):
        pytest.fail(f"{reader} ran before RAM admission")

    monkeypatch.setattr(reader, read)
    with pytest.raises(PreconditionError) as raised:
        action()
    diagnostics = raised.value.diagnostics["resource_preflight"]
    assert diagnostics["risk_level"] == "blocking"
    return diagnostics


_CANDIDATE_BUILDER = "XBrainLab.backend.application.data_interpretation_review.build_interpretation_candidate"


def _scan_recording_with_labels(eeg_path: Path, label_path: Path):
    service = _service()
    run_discovery(
        service,
        ScanSourceCommand(
            source_path=str(eeg_path),
            label_sources=[str(label_path)],
        ),
    )
    return service


def _set_import_ram(monkeypatch, available):
    """Both cached and fresh preflight must see the same available RAM."""
    for module in (resources, resource_guard):
        monkeypatch.setattr(module, "available_ram_bytes", lambda: available)


def _warn_for(monkeypatch, *files):
    estimate = resource_guard.check_import_resource_preflight(
        [str(path) for path in files]
    )
    _set_import_ram(monkeypatch, estimate.diagnostics["required_memory_bytes"] * 3 // 2)


def _confirm(command, challenge):
    return replace(
        command,
        resource_preflight_confirmed=True,
        resource_preflight_token=challenge["challenge_id"],
    )


def _record_preflight_scopes(monkeypatch):
    scopes = []
    check = resources.check_import_resource_preflight

    def observe(paths):
        scopes.append(tuple(paths))
        return check(paths)

    monkeypatch.setattr(resources, "check_import_resource_preflight", observe)
    return scopes


def _reload(service, recipe: Path) -> HandlerResult:
    return service.handle_reload_interpretation_recipe(
        ReloadInterpretationRecipeCommand(recipe_path=str(recipe))
    )


def _write_recipe(tmp_path: Path, eeg: Path, **fields) -> Path:
    recipe = tmp_path / "recipe.json"
    payload = {
        "recipe_id": "recipe-1",
        "interpretation_id": "interpretation-1",
        "source_path": str(eeg),
        "source_kind": "file",
        "selected_eeg_files": [str(eeg)],
        **fields,
    }
    recipe.write_text(json.dumps(payload), encoding="utf-8")
    return recipe


def _skip_recipe(tmp_path: Path, **fields) -> Path:
    eeg = tmp_path / "subject.fif"
    eeg.write_bytes(b"header only")
    return _write_recipe(tmp_path, eeg, skip_labels=True, **fields)
