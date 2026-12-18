"""A failed CUDA release must never hide the original allocation error."""

import pytest
import torch

from tests.unit.backend.training.plan_fixtures import tiny_cpu_plan


@pytest.mark.parametrize(
    "release_fails", [False, True], ids=["released", "cleanup-error"]
)
def test_training_plan_marks_cuda_oom_as_failed_and_releases_cache(
    tmp_path, monkeypatch, release_fails
) -> None:
    holder = tiny_cpu_plan(tmp_path, "oom")
    calls = []

    record = holder.get_plans()[0]

    def raise_oom(optimizer, args, kwargs):
        assert optimizer is record.optim
        raise RuntimeError("CUDA out of memory. Tried to allocate 1.00 GiB")

    def empty_cache():
        calls.append("empty")
        if release_fails:
            raise RuntimeError("CUDA runtime is already shutting down")

    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "empty_cache", empty_cache)
    with record.optim.register_step_pre_hook(raise_oom):
        holder.train()

    assert not record.is_finished()
    assert record.epoch == 0

    assert holder.status == "Failed: CUDA out of memory"
    assert holder.error is not None
    assert "CUDA out of memory during training" in holder.error
    assert calls == ["empty"]
