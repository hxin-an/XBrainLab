"""Import campaign completion and reuse must fail closed."""

import json

import pytest

from scripts.validation import run_moabb_import_conformance as campaign
from scripts.validation.moabb_user_journeys.import_catalog import (
    CATALOG_PATH,
    load_catalog,
)
from scripts.validation.run_moabb_import_conformance import (
    completion_status,
    require_same_identity,
)
from tests.unit.scripts.handoff_checkout import git_output, init_checkout


def test_missing_required_case_cannot_be_a_complete_campaign():
    rows = [{"id": "one", "status": "required"}, {"id": "two", "status": "required"}]
    assert completion_status(rows, {"one": {"status": "passed"}}) == "failed"


def test_known_blocker_is_visible_but_not_a_required_case_failure():
    rows = [{"id": "one", "status": "required"}, {"id": "two", "status": "blocked"}]
    assert completion_status(rows, {"one": {"status": "passed"}}) == "passed"


@pytest.mark.parametrize("field", ["source", "environment", "catalog"])
def test_resume_rejects_each_changed_identity(field):
    original = {"source": "a", "environment": "b", "catalog": "c"}
    changed = {**original, field: "different"}
    with pytest.raises(ValueError, match="identity"):
        require_same_identity(original, changed)


def test_identical_resume_is_allowed():
    require_same_identity({"source": "a"}, {"source": "a"})


@pytest.mark.parametrize("location", ["dev", "validation", "missing", "duplicate"])
def test_campaign_rejects_downgrade_of_previously_promoted_case(
    tmp_path, monkeypatch, isolated_handoff_git_environment, location
):
    init_checkout(tmp_path)
    path = tmp_path / CATALOG_PATH.relative_to(campaign.REPO_ROOT)
    path.parent.mkdir(parents=True)
    original = tmp_path / "scripts/dev/moabb_user_journeys/data" / path.name
    catalog = load_catalog()
    row = next(row for row in catalog["entries"] if row["id"] == "BNCI2015_006")
    row["status"] = "required"
    row["evidence_hashes"] = ["1" * 64]  # This Git-only fixture does not execute EEG.
    payload = json.dumps(catalog).encode()
    if location in {"dev", "duplicate"}:
        original.parent.mkdir(parents=True)
        original.write_bytes(payload)
    if location in {"validation", "duplicate"}:
        path.write_bytes(payload)
    git_output(tmp_path, "add", ".")
    git_output(tmp_path, "commit", "--allow-empty", "-qm", "accepted")
    git_output(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.setattr(campaign, "REPO_ROOT", tmp_path)
    path.write_bytes(payload)
    if location in {"missing", "duplicate"}:
        with pytest.raises(ValueError, match="exactly one"):
            campaign._campaign_inputs(path)
        return
    rows, identity = campaign._campaign_inputs(path)
    assert rows == catalog
    assert identity == json.loads(json.dumps(identity))
    assert identity["catalog"] == campaign.file_sha256(path)
    assert identity["accepted_baseline"]["catalog_sha256"] == campaign.file_sha256(path)
    row["status"] = "blocked"
    path.write_text(json.dumps(catalog), encoding="utf-8")
    with pytest.raises(ValueError, match=r"regression.*BNCI2015_006"):
        campaign._campaign_inputs(path)
