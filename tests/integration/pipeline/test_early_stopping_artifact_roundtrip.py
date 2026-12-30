"""Real optimizer, selected weights, final metrics and safe artifact evidence."""

import errno
from contextlib import closing
from copy import copy
from functools import partial
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import torch

from scripts.validation.capture_artifacts import publication_io_path
from tests.unit.backend.training.option_inputs import cpu_option_args
from tests.unit.backend.training.plan_fixtures import binary_dataset
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.application.saliency_resource import (
    ResourceChecker,
    check_saliency_resource_preflight,
    estimate_saliency_resources,
)
from XBrainLab.backend.application.training_history import project_plan_history
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.manager import TrainingManager
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption
from XBrainLab.backend.training.record import EvalRecord, RecordKey, TrainRecord
from XBrainLab.backend.training.record.artifact_store import load_model_state_dict
from XBrainLab.backend.training.state import TrainingOutcomeState
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import (
    SharedMemoryDataset,
    TrainingPlanHolder,
)
from XBrainLab.backend.utils.filesystem_identity import StableDirectoryIdentity


class TinyLinear(torch.nn.Module):
    def __init__(self, **_kwargs):
        super().__init__()
        self.linear = torch.nn.Linear(1, 2, bias=False)
        torch.nn.init.zeros_(self.linear.weight)

    def forward(self, inputs):
        return self.linear(inputs.flatten(start_dim=1))


@pytest.fixture
def training_manager():
    manager = TrainingManager()
    yield manager
    manager.clean_trainer()


@pytest.fixture
def tiny_training(tmp_path):
    # Opposing validation examples make validation loss strictly worse as the
    # training loss improves, without mocking metrics or the epoch runner.
    labels = np.tile([0, 1], 6)
    signals = (2 * labels - 1).astype(float).reshape(-1, 1, 1)
    signals[4:8] *= -1
    dataset = binary_dataset("early-stop-oracle", signals, labels)
    dataset.train_mask[:4] = True
    dataset.val_mask[4:8] = True
    dataset.test_mask[8:] = True
    dataset.remaining_mask[:] = False
    args = cpu_option_args(str(tmp_path), bs=4)
    args.update(
        optim=torch.optim.SGD,
        epoch=8,
        lr=0.5,
        checkpoint_epoch=1,
        evaluation_option=TrainingEvaluation.VAL_LOSS,
        repeat_num=2,
        seed=17,
        early_stopping_enabled=True,
        early_stopping_patience=1,
        early_stopping_min_delta=0.0,
    )
    model_holder = ModelHolder(TinyLinear, {})
    return dataset, TrainingOption(**args), model_holder


def test_missing_validation_class_blocks_auc_only(tiny_training):
    dataset, option, model = tiny_training
    dataset.val_mask[[5, 7]] = False
    dataset.train_mask[[5, 7]] = True
    option.evaluation_option = TrainingEvaluation.VAL_AUC
    with pytest.raises(ValueError, match="validation AUC"):
        TrainingPlanHolder(model, dataset, option, {})
    assert not list(Path(option.output_dir).glob("**/record"))

    option.evaluation_option = TrainingEvaluation.VAL_LOSS
    holder = TrainingPlanHolder(model, dataset, option, {})
    holder.train()
    assert holder.is_finished()
    for record in holder.get_plans():
        assert all(value is None for value in record.val[RecordKey.AUC])


@pytest.fixture
def holder(tiny_training) -> TrainingPlanHolder:
    dataset, option, model_holder = tiny_training
    return TrainingPlanHolder(model_holder, dataset, option, {})


def _history(holder: TrainingPlanHolder):
    return list(
        project_plan_history(
            holder, holder.get_plans(), 0, TinyLinear.__name__, active=False
        )
    )


def _artifact_path(record: TrainRecord) -> Path:
    assert record.target_path is not None
    return publication_io_path(Path(record.target_path).absolute())


def _assert_perfect(record: TrainRecord) -> None:
    evaluation = record.get_eval_record()
    assert evaluation is not None and evaluation.get_acc() == 1.0


@pytest.mark.parametrize("deep_output", [False, True], ids=["short-path", "long-path"])
def test_early_stop_evaluates_nonfinal_best_weights_and_reloads_real_artifacts(
    tiny_training, deep_output
):
    dataset, option, model_holder = tiny_training
    if deep_output:
        root = Path(option.output_dir)
        while len(str(root)) < 214:
            root /= "nested-training-results"
        option.output_dir = str(root)
    holder = TrainingPlanHolder(model_holder, dataset, option, {})
    holder.train()

    assert holder.error is None
    assert holder.is_finished()
    for index, record in enumerate(holder.get_plans()):
        assert record.seed == 17 + index
        assert record.epoch == 2
        assert record.is_finished()
        assert record.early_stopping["stopped_early"] is True
        assert record.early_stopping["best_epoch"] == 1
        assert record.early_stopping["stop_epoch"] == 2
        v1, v2 = record.val[RecordKey.LOSS][:2]
        t1, t2 = record.train[RecordKey.LOSS][:2]
        assert v1 is not None and v2 is not None and v1 < v2
        assert t1 is not None and t2 is not None and t1 > t2

        path = _artifact_path(record)
        selected = load_model_state_dict(path / "best_val_loss_model")
        final = load_model_state_dict(path / "Epoch-2-model")
        torch.testing.assert_close(
            selected["linear.weight"], torch.tensor([[-0.25], [0.25]])
        )
        assert not selected["linear.weight"].equal(final["linear.weight"])
        expected_logits = np.tile([[0.25, -0.25], [-0.25, 0.25]], (2, 1))
        evaluation = record.get_eval_record()
        assert evaluation is not None
        assert evaluation.evaluation_split == "test"
        np.testing.assert_allclose(evaluation.output, expected_logits, rtol=1e-6)
        np.testing.assert_array_equal(evaluation.label, [0, 1, 0, 1])

        # Bind a new record to the existing directory; all artifact readers and
        # writers remain real. Loading statistics is intentionally not resume.
        with patch.object(TrainRecord, "init_dir"):
            restored = TrainRecord(
                index,
                dataset,
                TinyLinear(),
                option,
                0,
                model_identity=model_holder.catalog_identity,
            )
        restored.target_path = record.target_path
        restored._artifact_io_path = record._artifact_io_path
        restored.load()
        assert restored.seed == record.seed
        assert restored.epoch == record.epoch
        assert restored.early_stopping == record.early_stopping
        assert restored.best_record == record.best_record
        assert restored.train == record.train
        assert restored.val == record.val
        assert restored.is_finished()
        assert set(restored.get_available_evaluation_splits()) == {
            "training",
            "validation",
            "test",
        }
        for split in restored.get_available_evaluation_splits():
            actual = restored.get_evaluation_record_for_split(split)
            original = record.get_evaluation_record_for_split(split)
            assert actual is not None and original is not None
            np.testing.assert_array_equal(actual.label, original.label)
            np.testing.assert_array_equal(actual.output, original.output)
            assert actual.get_acc() == original.get_acc()


@pytest.mark.parametrize(
    "failure",
    [
        torch.cuda.OutOfMemoryError("CUDA out of memory"),
        ValueError("Training model output contains NaN"),
    ],
    ids=["oom", "generic-model-error"],
)
def test_failure_then_fresh_real_training_preserves_failed_history(
    tiny_training, training_manager, failure
):
    dataset, option, model_holder = tiny_training
    manager = training_manager
    manager.apply_configuration(
        model_holder=model_holder,
        training_option=option,
    )
    manager.generate_plan([dataset])
    failed_holder = manager.get_training_plan_holders_snapshot()[0]
    # Inject allocation/model failure at the real forward seam. Plan,
    # record, optimizer, worker and manager lifecycle remain production code.
    with patch.object(TinyLinear, "forward", side_effect=failure):
        manager.train(interact=True)
        assert manager.wait_for_training_completion(timeout=10)
    failed_outcome = manager.get_training_terminal_outcome()
    assert failed_outcome.state is TrainingOutcomeState.FAILED
    assert str(failure) in failed_outcome.detail
    failed_row = _history(failed_holder)[0]
    assert failed_row["status"] == "Failed"
    assert failed_row["status_detail"] == failed_holder.error
    assert all(record.epoch == 0 for record in failed_holder.get_plans())
    assert all(record.eval_record is None for record in failed_holder.get_plans())
    assert all(
        not (_artifact_path(record) / "record").exists()
        for record in failed_holder.get_plans()
    )

    manager.generate_plan([dataset], append=True)
    manager.train(interact=True)
    assert manager.wait_for_training_completion(timeout=10)
    success = manager.get_training_terminal_outcome()
    assert success.state is TrainingOutcomeState.COMPLETED
    assert success.run != failed_outcome.run
    holders = manager.get_training_plan_holders_snapshot()
    assert holders[0] is failed_holder
    assert failed_holder.error is not None and str(failure) in failed_holder.error
    assert not failed_holder.is_finished()
    assert holders[1].is_finished()
    for record in holders[1].get_plans():
        _assert_perfect(record)
        assert (_artifact_path(record) / "record").is_file()


@pytest.mark.parametrize(
    "failure",
    [
        torch.cuda.OutOfMemoryError("CUDA out of memory"),
        ValueError("Invalid model output"),
    ],
    ids=["oom", "generic"],
)
def test_later_repeat_failure_preserves_completed_history(holder, failure):
    first, second = holder.get_plans()

    def fail_forward(_model, _inputs):
        raise failure

    with second.model.register_forward_pre_hook(fail_forward):
        holder.train()
    assert first.is_finished()
    assert not second.is_finished()
    rows = _history(holder)
    assert rows[0]["status"] == "Completed early"
    assert rows[1]["status"] == "Failed"
    assert rows[1]["status_detail"] == holder.error


@pytest.mark.parametrize("history_source", ["publication", "query"])
def test_training_panel_preserves_real_early_stop_status(holder, qtbot, history_source):
    from dataclasses import replace

    from XBrainLab.ui.application_capabilities import ApplicationUiRuntime
    from XBrainLab.ui.panels.training.panel import TrainingPanel

    study = Study()
    trainer = Trainer([holder])
    study.training_manager.trainer = trainer
    trainer.run(interact=False)
    assert holder.error is None
    rows = _history(holder)
    assert [row["status"] for row in rows] == ["Completed early"] * 2
    with closing(get_application_service(study)) as service:
        service.get_state()
        publication = service.get_view_publication()
        assert (
            publication.state.training.terminal_outcome.state
            is TrainingOutcomeState.COMPLETED
        )
        runtime = ApplicationUiRuntime(study)
        # Exercise both history paths against the same committed generation.
        publication = replace(
            publication,
            training_history=tuple(rows) if history_source == "publication" else None,
        )
        with (
            patch.object(
                ApplicationUiRuntime, "get_view_publication", return_value=publication
            ),
            patch.object(
                ApplicationUiRuntime,
                "query_training_history",
                wraps=runtime.query_training_history,
            ) as query,
        ):
            panel = TrainingPanel(query_port=runtime, publication_port=runtime)
            qtbot.addWidget(panel)
            panel.update_panel()
            panel.update_loop()
            assert query.called is (history_source == "query")
            for index in range(2):
                item = panel.history_table.item(index, 3)
                assert item is not None and item.text() == "Completed early"
            assert rows[1]["status_detail"] in panel.log_text.toPlainText()
            assert panel.tab_acc.test_vals == rows[1]["metrics"]["test"]["accuracy"]
            panel.close()


@pytest.mark.parametrize("failed_repeat", [0, 1])
def test_final_artifact_failure_does_not_publish_completed_evaluation(
    holder, monkeypatch, failed_repeat
):
    trainer = Trainer([holder])
    record = holder.get_plans()[failed_repeat]
    export_checkpoint = record.export_checkpoint

    def fail_final_export():
        if record.eval_record is not None:
            assert not trainer.get_state_snapshot_token().stable
            raise OSError("disk full during final artifact export")
        export_checkpoint()

    monkeypatch.setattr(record, "export_checkpoint", fail_final_export)
    holder.train()

    assert holder.error == "disk full during final artifact export"
    assert trainer.get_state_snapshot_token().stable
    assert not record.is_finished()
    assert record.eval_record is None
    assert record.get_available_evaluation_splits() == []
    rows = _history(holder)
    assert rows[failed_repeat]["status"] == "Failed"
    assert rows[failed_repeat]["status_detail"] == holder.error
    if failed_repeat:
        assert rows[0]["status"] == "Completed early"
        first = holder.get_plans()[0]
        _assert_perfect(first)
        assert (_artifact_path(first) / "eval").is_file()


@pytest.mark.parametrize("failure_stage", ["construct", "start", "clear_interrupt"])
def test_trainer_startup_failure_releases_admission_and_allows_real_retry(
    holder, monkeypatch, failure_stage
):
    trainer = Trainer([holder])
    before = trainer.capture_startup_snapshot()
    failure = RuntimeError(f"startup {failure_stage} failed")

    def fail_startup(*_args, **_kwargs):
        raise failure

    with monkeypatch.context() as faults:
        if failure_stage == "construct":
            faults.setattr(
                "XBrainLab.backend.training.trainer.threading.Thread",
                fail_startup,
            )
        elif failure_stage == "start":
            faults.setattr(
                "XBrainLab.backend.training.trainer.threading.Thread.start",
                fail_startup,
            )
        else:
            faults.setattr(holder, "clear_interrupt", fail_startup)
        with pytest.raises(RuntimeError, match=f"startup {failure_stage} failed"):
            trainer.run(interact=True)

    failed = trainer.get_terminal_outcome()
    assert failed.state is TrainingOutcomeState.FAILED
    assert failed.detail == str(failure)
    assert not trainer.is_running()
    assert trainer.job_thread is None
    assert trainer.get_state_snapshot_token().stable
    assert trainer.wait_for_completion(timeout=0.1)
    assert all(record.epoch == 0 for record in holder.get_plans())
    trainer.restore_startup_snapshot(before)
    assert trainer.capture_startup_snapshot() == before
    trainer.run(interact=True)
    assert trainer.wait_for_completion(timeout=10)
    assert trainer.get_terminal_outcome().state is TrainingOutcomeState.COMPLETED
    assert holder.is_finished()
    for record in holder.get_plans():
        _assert_perfect(record)


@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf")], ids=["nan", "inf"])
def test_real_nonfinite_model_output_fails_before_optimizer_or_artifact_publication(
    holder, nonfinite
):
    record = holder.get_plans()[0]
    model = record.model
    assert isinstance(model, TinyLinear)
    original_weights = model.linear.weight.detach().clone()

    def corrupt_output(_model, _inputs, output):
        return output * nonfinite

    with record.model.register_forward_hook(corrupt_output):
        trainer = Trainer([holder])
        trainer.run(interact=True)
        assert trainer.wait_for_completion(timeout=10)

    assert trainer.get_terminal_outcome().state is TrainingOutcomeState.FAILED
    assert holder.error is not None
    assert "contains NaN or infinite values" in holder.error
    current = record.model
    assert isinstance(current, TinyLinear)
    torch.testing.assert_close(current.linear.weight, original_weights)
    assert record.epoch == 0
    assert record.eval_record is None
    assert not (_artifact_path(record) / "record").exists()


def test_saliency_resource_estimate_covers_real_validation_fallback(tiny_training):
    dataset, option, model_holder = tiny_training
    dataset.test_mask[:] = False
    dataset.test_mask[[8, 10]] = True
    holder = TrainingPlanHolder(model_holder, dataset, option, {})
    holder.train()
    assert holder.is_finished()
    record = holder.get_plans()[0]
    _train_loader, val_loader, test_loader = holder.get_loader(record)
    selected = holder.get_saliency_evaluation_split(record)
    assert selected == "validation"
    assert val_loader is not None and isinstance(
        val_loader.dataset, SharedMemoryDataset
    )
    assert test_loader is not None and isinstance(
        test_loader.dataset, SharedMemoryDataset
    )
    assert len(val_loader.dataset) == 4
    assert len(test_loader.dataset) == 2

    estimate_resources = partial(
        estimate_saliency_resources,
        [dataset],
        option,
        model_holder,
        {"_methods": ["Gradient"]},
    )
    estimate = estimate_resources(training_plan_holders=[holder])

    assert estimate["datasets"][0]["evaluation_epoch_count"] >= len(val_loader.dataset)
    assert estimate["retained_attribution_bytes"] >= 4 * 1 * 1 * 4 * option.repeat_num

    # Changing today's configuration must not erase the two trained repeats from
    # the memory estimate. This iterable is intentionally single-use.
    option.repeat_num = 1
    changed = estimate_resources(training_plan_holders=iter([holder]))
    assert (
        changed["retained_attribution_bytes"] == estimate["retained_attribution_bytes"]
    )


def test_saliency_resource_uses_trained_batch_and_device_not_future_settings(
    tiny_training,
    monkeypatch,
):
    dataset, option, model_holder = tiny_training
    holder = TrainingPlanHolder(model_holder, dataset, option, {})
    holder.train()
    future_option = copy(option)
    future_option.bs = 1
    _train, validation, test = holder.get_loader(holder.get_plans()[0])
    assert test is not None and validation is not None
    assert test.batch_size == validation.batch_size == 4

    estimate_resources = partial(
        estimate_saliency_resources,
        [dataset],
        future_option,
        model_holder,
        {"_methods": ["Gradient"]},
    )
    estimate = estimate_resources(training_plan_holders=[holder])
    assert estimate["datasets"][0]["evaluation_batch_size"] == test.batch_size

    # Device routing evidence only: no GPU allocation is performed. Completed
    # holders retain their device even after new CPU settings are saved.
    holder.option.use_cpu = False
    holder.option.gpu_idx = 2
    gpu_estimate = estimate_resources(training_plan_holders=[holder])
    assert gpu_estimate["estimated_vram_working_set_bytes"] > 0
    assert gpu_estimate["gpu_index"] == 2

    # Different historic holders can target different devices. Admission must
    # check each selected device, not just the first GPU or today's CPU choice.
    other_holder = copy(holder)
    other_holder.option = copy(holder.option)
    other_holder.option.gpu_idx = 3
    probed = []

    def gpu_status(index):
        probed.append(index)
        return {"available_bytes": 10**12 if index == 2 else 1}

    monkeypatch.setattr(ResourceChecker, "get_gpu_vram_status", gpu_status)
    monkeypatch.setattr(
        ResourceChecker, "get_system_ram_status", lambda: {"available_bytes": 10**12}
    )
    admitted = check_saliency_resource_preflight(
        [dataset],
        future_option,
        model_holder,
        {"_methods": ["Gradient"]},
        training_plan_holders=[holder, other_holder],
    )
    assert probed == [2, 3]
    assert admitted.blocking
    assert admitted.diagnostics["vram_risk_level"] == "blocking"


@pytest.mark.parametrize("deep", [False, True], ids=["short", "long"])
@pytest.mark.parametrize(
    "target", ["record", "eval-training", "eval-validation", "eval"]
)
def test_failed_final_publication_cannot_reopen_as_completed(
    tiny_training, monkeypatch, deep, target
):
    dataset, option, model_holder = tiny_training
    option.epoch = option.repeat_num = 1
    if deep:
        root = Path(option.output_dir)
        while len(str(root)) < 214:
            root /= "nested-training-results"
        option.output_dir = str(root)
    plan = TrainingPlanHolder(model_holder, dataset, option, {})
    (record,) = plan.get_plans()
    replace = StableDirectoryIdentity.replace_entry

    def fail_final_manifest(identity, source, destination):
        if Path(destination).name == target and record.eval_record is not None:
            raise OSError(errno.ENOSPC, "disk full at final publication")
        return replace(identity, source, destination)

    with monkeypatch.context() as faults:
        faults.setattr(StableDirectoryIdentity, "replace_entry", fail_final_manifest)
        plan.train()

    assert plan.error is not None
    assert "disk full at final publication" in plan.error
    assert record.epoch == 1
    assert not record.is_finished()
    record.load()
    assert not record.is_finished()
    assert record.get_available_evaluation_splits() == []
    assert _history(plan)[0]["status"] == "Failed"
    assert record.target_path is not None
    for name in ("eval", "eval-training", "eval-validation"):
        assert EvalRecord.load(record.target_path, artifact_basename=name) is None
