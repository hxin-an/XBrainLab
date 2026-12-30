"""Cross-source training and import/preprocess smoke for public fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.validation.fetch_public_eeg_fixtures import resolve_public_fixture_dir
from scripts.validation.report_data_interpretation_format_matrix import (
    capture_public_fixture_facts,
)
from scripts.validation.run_public_cross_source_training_smoke import (
    PUBLIC_EPOCH_ONLY_FIXTURES,
    PUBLIC_TRAINING_FIXTURES,
    PublicTrainingFixture,
    run_fixture_smoke,
)

pytestmark = pytest.mark.optional_public_fixture
ROOT = Path(__file__).resolve().parents[3]
FIXTURES = (*PUBLIC_TRAINING_FIXTURES, *PUBLIC_EPOCH_ONLY_FIXTURES)


@pytest.fixture(scope="module", params=FIXTURES, ids=lambda f: f["name"])
def verified_fixture(request: pytest.FixtureRequest) -> PublicTrainingFixture:
    fixture = request.param
    filepath = resolve_public_fixture_dir() / fixture["filename"]
    if not filepath.exists():
        pytest.skip(f"Public fixture not downloaded at {filepath}")

    fact_case_id = {
        "physionet-edf": "public_physionet_motor_edf",
        "bbci-gdf": "public_bbci_gdf",
        "sccn-eeglab": "public_sccn_eeglab",
        "mne-cnt": "public_mne_cnt",
    }[fixture["name"]]
    facts = capture_public_fixture_facts(fact_case_id, ROOT)
    assert facts["status"] == "passed"
    assert facts["mismatches"] == []
    return fixture


def test_verified_public_fixture_facts(verified_fixture: PublicTrainingFixture) -> None:
    """Keep the two supervised sources distinct from the two boundary cases."""
    supervised = verified_fixture["name"] in {"physionet-edf", "bbci-gdf"}
    assert ("split_ratio" in verified_fixture) is supervised
    assert ("expected_epoch_block" in verified_fixture) is not supervised


def test_public_cross_source_training_smoke(
    verified_fixture: PublicTrainingFixture,
) -> None:
    """Run directly with pytest. CI executes this protocol via the strict JSON CLI."""
    fixture = verified_fixture
    result = run_fixture_smoke(fixture, ROOT)
    assert result.status == "passed", result.message
    assert result.artifacts_reloaded is ("split_ratio" in fixture)
    assert result.dataset_count == (1 if "split_ratio" in fixture else 0)
