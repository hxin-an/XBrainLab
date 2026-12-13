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


def test_campaign_rejects_downgrade_of_previously_promoted_case(
    tmp_path, monkeypatch, isolated_handoff_git_environment
):
    init_checkout(tmp_path)
    path = tmp_path / CATALOG_PATH.relative_to(campaign.REPO_ROOT)
    path.parent.mkdir(parents=True)
    catalog = load_catalog()
    row = next(row for row in catalog["entries"] if row["id"] == "BNCI2015_006")
    row["status"] = "required"
    row["evidence_hashes"] = ["1" * 64]  # This Git-only fixture does not execute EEG.
    path.write_text(json.dumps(catalog), encoding="utf-8")
    git_output(tmp_path, "add", ".")
    git_output(tmp_path, "commit", "-qm", "accepted")
    git_output(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.setattr(campaign, "REPO_ROOT", tmp_path)
    campaign._identity(path)
    row["status"] = "blocked"
    path.write_text(json.dumps(catalog), encoding="utf-8")
    with pytest.raises(ValueError, match=r"regression.*BNCI2015_006"):
        campaign._identity(path)
