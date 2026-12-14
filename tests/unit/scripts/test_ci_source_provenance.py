from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.dev import ci_source_provenance
from tests.unit.scripts.handoff_checkout import git_output, make_handoff_checkout

JOBS = ("linux-a", "linux-b")
HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
TREE_SHA = "c" * 40
OTHER_TREE_SHA = "d" * 40
MERGE_SHA = "e" * 40


@pytest.fixture
def checkout(tmp_path, isolated_handoff_git_environment):
    repo, head, _branch = make_handoff_checkout(tmp_path)
    return repo, head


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
    checkout, environment
) -> None:
    repo, head = checkout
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


def test_build_provenance_binds_push_to_github_sha(checkout, environment) -> None:
    repo, head = checkout
    environment.update(GITHUB_EVENT_NAME="push", GITHUB_SHA=head)
    payload = ci_source_provenance.build_ci_source_provenance(
        job_key="public-dataset-gate", root=repo, environ=environment
    )
    assert payload["expected_head_sha"] == head
    assert payload["pull_request_head_sha"] == ""


def test_build_provenance_rejects_a_merge_ref_checkout(checkout, environment) -> None:
    repo, head = checkout
    environment["GITHUB_SHA"] = head
    _event(environment, HEAD_SHA)
    with pytest.raises(ValueError, match="expected event head"):
        ci_source_provenance.build_ci_source_provenance(
            job_key="linux-unit-backend", root=repo, environ=environment
        )


def _payload(
    job_key: str,
    *,
    tree: str = TREE_SHA,
    github_job: str = "linux-shard",
    run_id: str = "123",
    run_attempt: str = "1",
) -> dict[str, str]:
    return {
        "schema": ci_source_provenance.CI_SOURCE_PROVENANCE_SCHEMA,
        "job_key": job_key,
        "event_name": "pull_request",
        "repository": "hxin-an/XBrainLab",
        "workflow": "CI",
        "github_job": github_job,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "runner_os": "Linux",
        "runner_arch": "X64",
        "github_sha": MERGE_SHA,
        "expected_head_sha": HEAD_SHA,
        "pull_request_head_sha": HEAD_SHA,
        "pull_request_base_sha": BASE_SHA,
        "checked_out_head_sha": HEAD_SHA,
        "checked_out_tree_sha": tree,
    }


def _write_payload(path: Path, payload: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _member(root: Path, job: str) -> Path:
    return (
        root
        / "source-provenance"
        / f"linux-source-provenance-{job}"
        / f"ci-source-provenance-{job}.json"
    )


@pytest.fixture
def linux_set(tmp_path) -> Path:
    for job in JOBS:
        _write_payload(_member(tmp_path, job), _payload(job))
    _write_payload(
        tmp_path / "linux-test.json",
        _payload("linux-test", github_job="linux-test"),
    )
    return tmp_path


def _verify_linux(root: Path):
    return ci_source_provenance.verify_linux_source_provenance(
        root / "source-provenance",
        expected_job_keys=JOBS,
        expected_provenance_path=root / "linux-test.json",
        aggregate_path=root / "aggregate.json",
    )


def test_linux_provenance_requires_exact_checked_in_job_set(linux_set) -> None:
    aggregate, failures = _verify_linux(linux_set)
    assert failures == ()
    assert aggregate is not None
    assert aggregate["job_keys"] == list(JOBS)
    assert json.loads((linux_set / "aggregate.json").read_bytes()) == aggregate


def _verify_linux_retry(root, linux_b_payload):
    _write_payload(
        root / "linux-test.json",
        _payload("linux-test", github_job="linux-test", run_attempt="2"),
    )
    _write_payload(_member(root, "linux-b"), linux_b_payload)
    return _verify_linux(root)


def test_linux_provenance_accepts_earlier_attempt_from_same_run_and_source(
    linux_set,
) -> None:
    aggregate, failures = _verify_linux_retry(
        linux_set, _payload("linux-b", run_attempt="2")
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
    payload = _payload("linux-b")
    payload[field] = value
    aggregate, failures = _verify_linux_retry(linux_set, payload)

    assert aggregate is None
    assert failures


@pytest.mark.parametrize(
    "failure_kind",
    ["missing", "unknown", "duplicate-content", "different-tree", "wrong-producer"],
)
def test_linux_provenance_rejects_incomplete_or_inconsistent_sets(
    linux_set,
    failure_kind,
) -> None:
    member = _member(linux_set, "linux-b")
    if failure_kind == "missing":
        member.unlink()
    elif failure_kind == "unknown":
        _write_payload(_member(linux_set, "linux-c"), _payload("linux-c"))
    elif failure_kind == "duplicate-content":
        _write_payload(member.with_name("duplicate.json"), _payload("linux-b"))
    elif failure_kind == "different-tree":
        _write_payload(member, _payload("linux-b", tree=OTHER_TREE_SHA))
    elif failure_kind == "wrong-producer":
        _write_payload(member, _payload("linux-b", github_job="linux-test"))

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
        _write_payload(_member(linux_set, job), _payload(job, tree=OTHER_TREE_SHA))
    aggregate, failures = _verify_linux(linux_set)
    assert aggregate is None
    assert len(failures) == len(JOBS)
    assert all("aggregate job checkout" in failure for failure in failures)


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ([], "is malformed"),
        (_payload("linux-b"), "job key does not match"),
        (_payload("linux-a", run_attempt="0"), "run attempt is invalid"),
        (
            _payload("linux-a", tree="bad"),
            "field 'checked_out_tree_sha' is not a Git SHA",
        ),
        (_payload("linux-a", tree=""), "tree identity is missing"),
        (
            dict(_payload("linux-a", run_attempt="0"), runner_arch=1),
            "field 'runner_arch' is malformed",
        ),
        (_payload("linux-a", run_attempt="0", tree="bad"), "run attempt is invalid"),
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
