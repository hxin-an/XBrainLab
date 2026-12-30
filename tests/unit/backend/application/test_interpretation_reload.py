"""Recipe identity, resource limits and reload."""

from __future__ import annotations

import os
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.unit.backend.application.interpretation_service_support import (
    _CANDIDATE_BUILDER,
    _blocked_before,
    _confirm,
    _payload,
    _record_preflight_scopes,
    _reload,
    _resource_challenge,
    _service,
    _set_import_ram,
    _skip_recipe,
    _warn_for,
    _write_recipe,
)
from tests.unit.backend.application.preprocess_test_support import (
    _write_reviewed_epoch_fixture,
)
from XBrainLab.backend.application import (
    ApplicationService,
    resource_guard,
)
from XBrainLab.backend.application import (
    data_interpretation_resources as resources,
)
from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    ReviewInterpretationCommand,
)
from XBrainLab.backend.application.errors import (
    PreconditionError,
)
from XBrainLab.backend.application.resource_guard import ResourcePreflightResult
from XBrainLab.backend.study import Study
from XBrainLab.backend.utils import filesystem_identity


def test_recipe_reload_compares_only_the_reviewed_recordings(tmp_path: Path) -> None:
    import mne
    import numpy as np

    from XBrainLab.backend.load_data.recipe import ImportRecipe

    eeg = tmp_path / "sub-01_raw.fif"
    other_eeg = tmp_path / "sub-02_raw.fif"
    raw = mne.io.RawArray(
        np.zeros((1, 128)),
        mne.create_info(["Cz"], 128, "eeg"),
        verbose=False,
    )
    raw.save(eeg, verbose=False)
    raw.save(other_eeg, verbose=False)
    recipe_path = tmp_path / "subject-01.json"
    ImportRecipe(
        recipe_id="subset",
        interpretation_id="reviewed",
        source_path=str(tmp_path),
        source_kind="folder",
        selected_eeg_files=[str(eeg)],
        skip_labels=True,
    ).write_json(str(recipe_path))

    service = _service()
    payload = _payload(_reload(service, recipe_path))
    summary = payload["preview"]["recipe_reload_summary"]
    assert payload["preview"]["selected_eeg_files"] == [str(eeg)]
    assert summary["status"] == "matched", summary["diff_rows"]
    assert summary["eeg_file_remap_options"] == []


def test_apply_without_labels_clears_stale_embedded_choices_for_epoch(tmp_path: Path):
    eeg = tmp_path / "subject_raw.fif"
    _write_reviewed_epoch_fixture(eeg)
    service = ApplicationService(Study())
    try:
        review = service.execute(
            ReviewInterpretationCommand(
                source_path=str(eeg),
                choices={
                    "skip_labels": True,
                    "label_carrier": "embedded_events",
                    "excluded_label_carriers": ["previous.csv"],
                    "internal_event_selection": {"label_event_codes": ["left"]},
                    "class_map": {"left": "Left"},
                },
            )
        )
        assert review.ok, review.message
        result = service.execute(ApplyInterpretationCommand(confirmed=True))
        assert result.ok, result.message
        handoff = result.state.interpretation.epoch_handoff
        assert handoff["label_source"] == "none"
        applied = result.diagnostics["applied_interpretation"]
        assert applied["skip_labels"] is True
        assert applied["label_carrier"] == ""
        assert applied["excluded_label_carriers"] == []
        assert applied["class_map"] == {}
    finally:
        service.close()


def _external_recipe(tmp_path, eeg_path, label_path, **fields):
    return _write_recipe(
        tmp_path,
        eeg_path,
        interpretation_id="interp-1",
        source_path=str(eeg_path.parent),
        source_kind="folder",
        label_sources=[str(label_path.parent)],
        label_carriers=[str(label_path)],
        label_carrier_plan=[{"path": str(label_path)}],
        label_carrier="external_files",
        **fields,
    )


def test_reload_skip_label_recipe_does_not_rescan_external_label_sources(tmp_path):
    eeg = tmp_path / "eeg" / "sub-01_task-mi_raw.fif"
    labels = tmp_path / "labels" / "sub-01_task-mi_events.tsv"
    eeg.parent.mkdir()
    labels.parent.mkdir()
    eeg.write_bytes(b"not loaded during scan")
    labels.write_text("onset\ttrial_type\n0.0\tleft\n", encoding="utf-8")
    recipe = _external_recipe(
        tmp_path,
        eeg,
        labels,
        skip_labels=True,
        event_roles={"trial_type": "class cue"},
        class_map={"left": "left hand"},
    )
    payload = _payload(_reload(_service(), recipe))

    assert payload["scan_result"]["label_sources"] == []
    assert payload["scan_result"]["label_carriers"] == []
    assert payload["candidate"]["label_sources"] == []
    assert payload["candidate"]["label_carriers"] == []
    assert payload["candidate"]["class_map"] == {}
    assert payload["candidate"]["choices"]["skip_labels"] is True
    assert "label_carrier" not in payload["candidate"]["choices"]


def test_reload_reads_recipe_once_for_both_confirmation_and_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _skip_recipe(tmp_path)
    read = Mock(wraps=resources.read_import_recipe_bytes)
    monkeypatch.setattr(resources, "read_import_recipe_bytes", read)
    payload = _payload(_reload(_service(), source))
    assert payload["recipe"]["recipe_id"] == "recipe-1"
    read.assert_called_once()
    assert read.call_args.args[0] == source


def test_reload_recipe_blocks_large_label_before_candidate_materialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_dir = tmp_path / "eeg"
    label_dir = tmp_path / "labels"
    source_dir.mkdir()
    label_dir.mkdir()
    eeg_path = source_dir / "subject.fif"
    label_path = label_dir / "subject.mat"
    eeg_path.write_bytes(b"header only")
    with label_path.open("wb") as handle:
        handle.truncate(1_000_000)
    recipe_path = _external_recipe(tmp_path, eeg_path, label_path)
    service = _service()
    diagnostics = _blocked_before(
        monkeypatch,
        _CANDIDATE_BUILDER,
        10_000_000,
        partial(_reload, service, recipe_path),
    )
    assert diagnostics["label_carrier_count"] == 1


@pytest.mark.parametrize(
    "oversized", [True, False], ids=["size-limit", "resource-limit"]
)
def test_reload_admits_recipe_before_json_loader(tmp_path, monkeypatch, oversized):
    recipe_path = tmp_path / "recipe.json"
    recipe_path.write_text("{}", encoding="utf-8")
    if oversized:
        with recipe_path.open("ab") as handle:
            handle.truncate(resources.IMPORT_RECIPE_MAX_BYTES + 1)
    else:
        _set_import_ram(monkeypatch, 1)
        scopes = _record_preflight_scopes(monkeypatch)

    parser = Mock(
        side_effect=pytest.fail.Exception("recipe JSON loaded before admission")
    )
    monkeypatch.setattr(resources, "parse_import_recipe", parser)
    service = _service()
    with pytest.raises(PreconditionError) as raised:
        _reload(service, recipe_path)
    parser.assert_not_called()
    assert service.snapshot().has_scan_result is False
    if oversized:
        diagnostics = raised.value.diagnostics["recipe_input"]
        assert diagnostics["risk_level"] == "blocking"
        assert diagnostics["file_bytes"] == resources.IMPORT_RECIPE_MAX_BYTES + 1
        assert diagnostics["max_bytes"] == resources.IMPORT_RECIPE_MAX_BYTES
        assert "smaller recipe" in raised.value.message.lower()
    else:
        assert scopes == [(str(recipe_path.resolve()),)]


def test_reload_includes_bounded_recipe_file_in_resource_admission(
    tmp_path, monkeypatch
):
    recipe = _skip_recipe(tmp_path)
    scopes = _record_preflight_scopes(monkeypatch)
    _reload(_service(), recipe)
    first, second = scopes
    assert first == (str(recipe.resolve()),)
    assert str(recipe.resolve()) in second


@pytest.mark.parametrize("change", ["recording", "only-recipe-bytes"])
def test_reload_warning_receipt_is_bound_to_recipe_content_not_only_path(
    tmp_path, monkeypatch, change
):
    first_eeg = tmp_path / "first.fif"
    second_eeg = tmp_path / "second.fif"
    first_eeg.write_bytes(b"first header")
    second_eeg.write_bytes(b"second header")
    recipe_path = _write_recipe(tmp_path, first_eeg, skip_labels=True)
    _warn_for(monkeypatch, first_eeg, recipe_path)
    service = _service()
    command = ReloadInterpretationRecipeCommand(str(recipe_path))
    with pytest.raises(resource_guard.ResourceConfirmationRequiredError) as first:
        service.handle_reload_interpretation_recipe(command)
    first_challenge = _resource_challenge(first.value)

    if change == "recording":
        _write_recipe(tmp_path, second_eeg, skip_labels=True)
    else:
        # Keep all parsed fields identical. Only the original bytes bind this receipt.
        recipe_path.write_bytes(recipe_path.read_bytes() + b" ")
    with pytest.raises(resource_guard.ResourceConfirmationRequiredError) as changed:
        service.handle_reload_interpretation_recipe(_confirm(command, first_challenge))
    changed_challenge = _resource_challenge(changed.value)

    assert changed_challenge["challenge_id"] != first_challenge["challenge_id"]
    assert (
        changed_challenge["configuration_fingerprint"]
        != first_challenge["configuration_fingerprint"]
    )
    assert service.snapshot().has_scan_result is False


def test_reload_recipe_reader_blocks_growth_after_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipe_path = _skip_recipe(tmp_path)
    service = _service()
    admission_calls = 0
    original_read_text = Path.read_text
    check = resources.check_import_resource_preflight

    def _check(paths: list[str]) -> ResourcePreflightResult:
        nonlocal admission_calls
        admission_calls += 1
        if admission_calls == 1:
            with recipe_path.open("ab") as handle:
                handle.truncate(resources.IMPORT_RECIPE_MAX_BYTES + 100)
        return check(paths)

    def _guarded_read_text(path: Path, *args, **kwargs):
        if path == recipe_path:
            pytest.fail("authoritative recipe reader used unbounded read_text")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(resources, "check_import_resource_preflight", _check)
    monkeypatch.setattr(Path, "read_text", _guarded_read_text)

    with pytest.raises(PreconditionError) as raised:
        _reload(service, recipe_path)

    diagnostics = raised.value.diagnostics["recipe_input"]
    assert diagnostics["risk_level"] == "blocking"
    assert diagnostics["file_bytes_at_least"] == (resources.IMPORT_RECIPE_MAX_BYTES + 1)
    assert diagnostics["max_bytes"] == resources.IMPORT_RECIPE_MAX_BYTES
    assert admission_calls == 1
    assert service.snapshot().has_scan_result is False


def test_reload_recipe_reader_blocks_same_size_rewrite_during_parse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipe_path = _skip_recipe(tmp_path, recipe_id="recipe-a")
    service = _service()
    original_loader = resources.parse_import_recipe

    def _rewrite_then_load(encoded: bytes):
        original = recipe_path.read_text(encoding="utf-8")
        rewritten = original.replace("recipe-a", "recipe-b")
        assert len(rewritten.encode("utf-8")) == len(original.encode("utf-8"))
        replacement = recipe_path.with_suffix(".replacement.json")
        replacement.write_text(rewritten, encoding="utf-8")
        replacement.replace(recipe_path)
        return original_loader(encoded)

    monkeypatch.setattr(resources, "parse_import_recipe", _rewrite_then_load)

    with pytest.raises(PreconditionError) as raised:
        _reload(service, recipe_path)

    diagnostics = raised.value.diagnostics
    assert diagnostics["code"] == "interpretation_resource_changed_after_admission"
    assert diagnostics["purpose"] == "import recipe reload"
    assert diagnostics["parse_started"] is True
    assert service.snapshot().has_scan_result is False


@pytest.mark.parametrize(
    "observation", ["stable_skew", "descriptor_changed", "path_changed"]
)
def test_bounded_recipe_fingerprint_requires_each_observation_to_be_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observation: str
) -> None:
    monkeypatch.setattr(filesystem_identity, "_is_wsl_share_drive", lambda _: False)
    recipe_path = tmp_path / "recipe.json"
    recipe_path.write_bytes(b'{"recipe_id":"recipe-1"}')
    path_check = observation == "path_changed"
    owner, method = (Path, "stat") if path_check else (os, "fstat")
    original = getattr(owner, method)
    calls = 0

    def observe(target, *args, **kwargs):
        nonlocal calls
        observed = original(target, *args, **kwargs)
        if path_check and target != recipe_path:
            return observed
        calls += 1
        if observation != "stable_skew" and calls != 2:
            return observed
        return SimpleNamespace(
            st_mode=observed.st_mode,
            st_dev=observed.st_dev,
            st_ino=observed.st_ino,
            st_size=observed.st_size,
            st_mtime_ns=observed.st_mtime_ns,
            st_ctime_ns=observed.st_ctime_ns + 1,
        )

    monkeypatch.setattr(owner, method, observe)
    read = resources._read_stable_recipe
    if observation == "stable_skew":
        assert read(recipe_path) == recipe_path.read_bytes()
    else:
        with pytest.raises(PreconditionError) as raised:
            read(recipe_path)
        assert (
            raised.value.diagnostics["code"]
            == "interpretation_recipe_changed_during_fingerprint"
        )
    assert calls >= 2


def test_recipe_rejects_substituted_descriptor_before_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "recipe.json"
    other = tmp_path / "other.json"
    path.write_bytes(b"123")
    other.write_bytes(b"456")
    real_open = os.open

    def substitute(target, *args, **kwargs):
        return real_open(other if target == path else target, *args, **kwargs)

    monkeypatch.setattr(os, "open", substitute)
    monkeypatch.setattr(
        resources,
        "read_import_recipe_bytes",
        lambda *_: pytest.fail("Read an unreviewed recipe"),
    )
    with pytest.raises(PreconditionError) as raised:
        resources._read_stable_recipe(path)
    assert (
        raised.value.diagnostics["code"]
        == "interpretation_recipe_changed_during_fingerprint"
    )
