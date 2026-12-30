"""Real, isolated checkout for handoff runner and recorder tests."""

import json
import os
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path


def isolate_git(monkeypatch):
    """Synthetic handoff repositories must never use the caller's index or worktree."""
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


def git_output(repo: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None
    completed = subprocess.run(  # noqa: S603 - resolved git with test-owned args.
        [git, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return completed.stdout.strip()


def init_checkout(repo: Path) -> None:
    git_output(repo, "init", "-q", "-b", "candidate")
    git_output(repo, "config", "user.email", "test@example.invalid")
    git_output(repo, "config", "user.name", "Test")


def make_handoff_checkout(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_checkout(repo)
    (repo / ".gitignore").write_text("build/\nsettings.json\n", encoding="utf-8")
    (repo / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "settings.json").write_text('{"local": false}\n', encoding="utf-8")
    git_output(repo, "add", ".")
    git_output(repo, "add", "-f", "settings.json")
    git_output(repo, "commit", "-qm", "initial")
    return (
        repo,
        git_output(repo, "rev-parse", "HEAD"),
        git_output(repo, "branch", "--show-current"),
    )


def linux_provenance(
    job_key: str,
    *,
    tree: str = "c" * 40,
    github_job: str = "linux-shard",
    run_attempt: str = "1",
) -> dict[str, str]:
    return {
        "schema": "xbrainlab.ci-source-provenance.v1",
        "job_key": job_key,
        "event_name": "pull_request",
        "repository": "hxin-an/XBrainLab",
        "workflow": "CI",
        "github_job": github_job,
        "run_id": "123",
        "run_attempt": run_attempt,
        "runner_os": "Linux",
        "runner_arch": "X64",
        "github_sha": "e" * 40,
        "expected_head_sha": "a" * 40,
        "pull_request_head_sha": "a" * 40,
        "pull_request_base_sha": "b" * 40,
        "checked_out_head_sha": "a" * 40,
        "checked_out_tree_sha": tree,
    }


def write_payload(path: Path, payload: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


# Keep both real artifact names below MAX_PATH and the aggregate outside
# the downloaded jobs and the linux-*.json result set.
MEMBER_ROOT = Path("p")
AGGREGATE_SOURCE = Path("aggregate/linux-test-source-provenance.json")


def linux_member(root: Path, job: str) -> Path:
    return (
        root
        / MEMBER_ROOT
        / f"linux-source-provenance-{job}"
        / f"ci-source-provenance-{job}.json"
    )


def write_linux_provenance(
    root: Path, jobs: Iterable[str], *, tree: str = "c" * 40
) -> None:
    for job in jobs:
        write_payload(linux_member(root, job), linux_provenance(job, tree=tree))
    write_payload(
        root / AGGREGATE_SOURCE,
        linux_provenance("linux-test", github_job="linux-test"),
    )
