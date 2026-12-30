from __future__ import annotations

import pytest

from scripts.validation import resource_calibration_contract as contract

_GUARD = "XBrainLab/backend/application/resource_guard.py"
_ESTIMATOR = "XBrainLab/backend/application/training_resource_estimation.py"


@pytest.mark.parametrize(
    ("lines", "dirty_count", "protected", "relevant"),
    [
        ([" M settings.json", f" M {_GUARD}"], 1, ["settings.json"], [_GUARD]),
        ([f"?? {_ESTIMATOR}"], 1, [], [_ESTIMATOR]),
        ([" M settings.json"], 0, ["settings.json"], []),
        (["M  settings.json"], 1, [], []),
        (None, None, [], []),
    ],
)
def test_source_identity_only_exempts_unstaged_root_settings(
    monkeypatch,
    tmp_path,
    lines,
    dirty_count,
    protected,
    relevant,
):
    monkeypatch.setattr(contract, "_git_lines", lambda *_args: lines)
    monkeypatch.setattr(contract, "_git_value", lambda *_args: "a" * 40)
    identity = contract.collect_calibration_source_identity(tmp_path)

    assert identity["status_available"] is (lines is not None)
    assert identity["dirty"] is (None if dirty_count is None else bool(dirty_count))
    assert identity["dirty_count"] == dirty_count
    assert identity["relevant_dirty_paths"] == relevant
    assert identity["protected_local_changes"] == protected
