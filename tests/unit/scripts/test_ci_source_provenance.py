from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.dev import ci_source_provenance
from tests.unit.scripts.handoff_checkout import (
    AGGREGATE_SOURCE,
    MEMBER_ROOT,
    git_output,
    linux_member,
    linux_provenance,
    write_linux_provenance,
    write_payload,
)

JOBS = ("linux-a", "linux-b")
HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
OTHER_TREE_SHA = "d" * 40
MERGE_SHA = "e" * 40


@pytest.fixture
def environment(tmp_path) -> dict[str, str]:
    return {
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(tmp_path / "event.json"),
        "GITHUB_SHA": MERGE_SHA,
        "GITHUB_REPOSITORY": "hxin-an/XBrainLab",
        "GITHUB_WORKFLOW": "CI",
        "GITHUB_JOB": "linux-shard",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
    }


def _event(environment: dict[str, str], head: str) -> None:
    event = {"pull_request": {"head": {"sha": head}, "base": {"sha": BASE_SHA}}}
    Path(environment["GITHUB_EVENT_PATH"]).write_text(
        json.dumps(event), encoding="utf-8"
    )


def test_build_provenance_binds_pull_request_head_and_tree(
    handoff_checkout, environment
) -> None:
    repo, head, _ = handoff_checkout
    _event(environment, head)
    payload = ci_source_provenance.build_ci_source_provenance(
        job_key="linux-unit-backend", root=repo, environ=environment
    )
    assert payload["expected_head_sha"] == head
    assert payload["pull_request_base_sha"] == BASE_SHA
    assert payload["checked_out_head_sha"] == head
    assert payload["checked_out_tree_sha"] == git_output(
        repo, "show", "-s", "--format=%T", "HEAD"
    )


def test_build_provenance_binds_push_to_github_sha(
    handoff_checkout, environment
) -> None:
    repo, head, _ = handoff_checkout
    environment.update(GITHUB_EVENT_NAME="push", GITHUB_SHA=head)
    payload = ci_source_provenance.build_ci_source_provenance(
        job_key="public-dataset-gate", root=repo, environ=environment
    )
    assert payload["expected_head_sha"] == head
    assert payload["pull_request_head_sha"] == ""


def test_build_provenance_rejects_a_merge_ref_checkout(
    handoff_checkout, environment
) -> None:
    repo, head, _ = handoff_checkout
    environment["GITHUB_SHA"] = head
    _event(environment, HEAD_SHA)
    with pytest.raises(ValueError, match="expected event head"):
        ci_source_provenance.build_ci_source_provenance(
            job_key="linux-unit-backend", root=repo, environ=environment
        )


def test_pull_request_requires_the_base_even_if_head_matches(
    handoff_checkout, environment
):
    repo, head, _ = handoff_checkout
    Path(environment["GITHUB_EVENT_PATH"]).write_text(
        json.dumps({"pull_request": {"head": {"sha": head}}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="base is missing"):
        ci_source_provenance.build_ci_source_provenance(
            job_key="linux-unit-backend", root=repo, environ=environment
        )


@pytest.fixture
def linux_set(tmp_path) -> Path:
    write_linux_provenance(tmp_path, JOBS)
    return tmp_path


def _verify_linux(root: Path):
    return ci_source_provenance.verify_linux_source_provenance(
        root / MEMBER_ROOT,
        expected_job_keys=JOBS,
        expected_provenance_path=root / AGGREGATE_SOURCE,
        aggregate_path=root / "aggregate.json",
    )


def test_linux_provenance_requires_exact_checked_in_job_set(linux_set) -> None:
    aggregate, failures = _verify_linux(linux_set)
    assert failures == ()
    assert aggregate is not None
    assert aggregate["job_keys"] == list(JOBS)
    assert json.loads((linux_set / "aggregate.json").read_bytes()) == aggregate


def _verify_linux_retry(root, linux_b_payload):
    write_payload(
        root / AGGREGATE_SOURCE,
        linux_provenance("linux-test", github_job="linux-test", run_attempt="2"),
    )
    write_payload(linux_member(root, "linux-b"), linux_b_payload)
    return _verify_linux(root)


def test_linux_provenance_accepts_earlier_attempt_from_same_run_and_source(
    linux_set,
) -> None:
    aggregate, failures = _verify_linux_retry(
        linux_set, linux_provenance("linux-b", run_attempt="2")
    )

    assert failures == ()
    assert aggregate is not None
    assert [member["run_attempt"] for member in aggregate["members"]] == ["1", "2"]


@pytest.mark.parametrize(
    ("field", "value"),
    [("run_id", "456"), ("run_attempt", "3")],
)
def test_linux_provenance_rejects_other_run_or_future_attempt(
    linux_set,
    field,
    value,
) -> None:
    payload = linux_provenance("linux-b")
    payload[field] = value
    aggregate, failures = _verify_linux_retry(linux_set, payload)

    assert aggregate is None
    assert failures


@pytest.mark.parametrize(
    "failure_kind",
    [
        "missing",
        "root-file",
        "unknown",
        "duplicate-content",
        "different-tree",
        "wrong-producer",
    ],
)
def test_linux_provenance_rejects_incomplete_or_inconsistent_sets(
    linux_set,
    failure_kind,
) -> None:
    member = linux_member(linux_set, "linux-b")
    if failure_kind == "missing":
        member.unlink()
    elif failure_kind == "root-file":
        (linux_set / MEMBER_ROOT / "extra.json").touch()
    elif failure_kind == "unknown":
        write_payload(linux_member(linux_set, "linux-c"), linux_provenance("linux-c"))
    elif failure_kind == "duplicate-content":
        write_payload(member.with_name("duplicate.json"), linux_provenance("linux-b"))
    elif failure_kind == "different-tree":
        write_payload(member, linux_provenance("linux-b", tree=OTHER_TREE_SHA))
    elif failure_kind == "wrong-producer":
        write_payload(member, linux_provenance("linux-b", github_job="linux-test"))

    aggregate_path = linux_set / "aggregate.json"
    aggregate_path.write_text("stale", encoding="utf-8")
    aggregate, failures = _verify_linux(linux_set)
    assert aggregate is None
    assert failures
    assert not aggregate_path.exists()


def test_linux_provenance_rejects_members_that_are_consistently_stale(
    linux_set,
) -> None:
    for job in JOBS:
        write_payload(
            linux_member(linux_set, job), linux_provenance(job, tree=OTHER_TREE_SHA)
        )
    aggregate, failures = _verify_linux(linux_set)
    assert aggregate is None
    assert len(failures) == len(JOBS)
    assert all("aggregate job checkout" in failure for failure in failures)


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ([], "is malformed"),
        (linux_provenance("linux-b"), "job key does not match"),
        (
            dict(
                linux_provenance("linux-a"),
                event_name="push",
                pull_request_head_sha="",
                pull_request_base_sha="",
            ),
            "event head is inconsistent",
        ),
        (dict(linux_provenance("linux-a"), github_sha=""), "GitHub SHA is missing"),
        (linux_provenance("linux-a", run_attempt="0"), "run attempt is invalid"),
        (
            linux_provenance("linux-a", tree="bad"),
            "field 'checked_out_tree_sha' is not a Git SHA",
        ),
        (linux_provenance("linux-a", tree=""), "tree identity is missing"),
        (
            dict(linux_provenance("linux-a", run_attempt="0"), runner_arch=1),
            "field 'runner_arch' is malformed",
        ),
        (
            linux_provenance("linux-a", run_attempt="0", tree="bad"),
            "run attempt is invalid",
        ),
    ],
)
def test_validate_provenance_rejects_malformed_or_wrong_job(
    tmp_path, payload, reason
) -> None:
    path = tmp_path / "provenance.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert ci_source_provenance.validate_ci_source_provenance(
        path, expected_job_key="linux-a"
    ) == (None, f"CI source provenance {reason}.")
