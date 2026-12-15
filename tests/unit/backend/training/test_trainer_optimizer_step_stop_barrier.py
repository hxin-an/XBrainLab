from __future__ import annotations

import threading
from pathlib import Path

import torch

from tests.unit.backend.training.plan_fixtures import tiny_cpu_plan
from XBrainLab.backend.training.state import TrainingOutcomeState
from XBrainLab.backend.training.trainer import Trainer

WAIT_TIMEOUT_SECONDS = 2.0


def test_stop_after_optimizer_step_retires_old_run_before_fresh_plan(
    tmp_path: Path,
) -> None:
    old_active = tiny_cpu_plan(tmp_path, "old-active")
    old_queued = tiny_cpu_plan(tmp_path, "old-queued")
    trainer = Trainer([old_active, old_queued])
    old_step_finished = threading.Event()
    release_old_worker = threading.Event()
    execution_trace: list[str] = []

    old_active_record = old_active.get_plans()[0]
    old_queued_record = old_queued.get_plans()[0]
    old_optimizer = old_active_record.optim
    queued_optimizer = old_queued_record.optim
    assert old_optimizer is not None
    assert queued_optimizer is not None

    def barrier_after_old_step(
        _optimizer: torch.optim.Optimizer,
        _args: tuple[object, ...],
        _kwargs: dict[str, object],
    ) -> None:
        execution_trace.append("old-active")
        old_step_finished.set()
        assert release_old_worker.wait(timeout=WAIT_TIMEOUT_SECONDS)

    old_weights_before = [
        parameter.detach().clone() for parameter in old_active_record.model.parameters()
    ]

    with (
        old_optimizer.register_step_post_hook(barrier_after_old_step),
        queued_optimizer.register_step_post_hook(
            lambda *_: execution_trace.append("old-queued")
        ),
    ):
        try:
            trainer.run(interact=True)
            assert old_step_finished.wait(timeout=WAIT_TIMEOUT_SECONDS)
            assert execution_trace == ["old-active"]
            assert any(
                not before.equal(after)
                for before, after in zip(
                    old_weights_before,
                    old_active_record.model.parameters(),
                    strict=True,
                )
            )

            running = trainer.get_terminal_outcome()
            assert running.state is TrainingOutcomeState.RUNNING
            assert running.run is not None

            assert trainer.stop(wait_timeout=0.01) is False
            stop_requested = trainer.get_terminal_outcome()
            assert stop_requested.state is TrainingOutcomeState.STOP_REQUESTED
            assert stop_requested.run == running.run
            assert trainer.is_running() is True

            release_old_worker.set()
            assert trainer.wait_for_completion(timeout=WAIT_TIMEOUT_SECONDS) is True
        finally:
            release_old_worker.set()
            assert trainer.wait_for_completion(timeout=WAIT_TIMEOUT_SECONDS)
    cancelled = trainer.get_terminal_outcome()
    assert cancelled.state is TrainingOutcomeState.CANCELLED
    assert cancelled.run is not None and cancelled.run == running.run
    assert trainer.get_current_index() == 2
    assert old_active.get_training_status() == "Cancelled"
    assert old_queued.get_training_status() == "Cancelled"
    assert old_active_record.get_epoch() == 0
    assert old_queued_record.get_epoch() == 0
    assert execution_trace == ["old-active"]

    fresh = tiny_cpu_plan(tmp_path, "fresh")
    fresh_record = fresh.get_plans()[0]
    fresh_optimizer = fresh_record.optim
    assert fresh_optimizer is not None

    trainer.add_training_plan_holders([fresh])
    with fresh_optimizer.register_step_post_hook(
        lambda *_: execution_trace.append("fresh")
    ):
        trainer.run(interact=False)

    completed = trainer.get_terminal_outcome()
    assert completed.state is TrainingOutcomeState.COMPLETED
    assert completed.run is not None
    assert completed.run.trainer_id == cancelled.run.trainer_id
    assert completed.run.run_id == cancelled.run.run_id + 1
    assert trainer.get_current_index() == 3
    assert old_active.get_training_status() == "Cancelled"
    assert old_queued.get_training_status() == "Cancelled"
    assert old_active_record.get_epoch() == 0
    assert old_queued_record.get_epoch() == 0
    assert fresh_record.get_epoch() == 1
    assert fresh_record.eval_record is not None
    assert execution_trace == ["old-active", "fresh"]
