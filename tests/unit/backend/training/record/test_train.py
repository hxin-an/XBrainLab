import json
import os
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch

import numpy as np
import pytest
import torch

from tests.unit.backend.training import plan_fixtures
from tests.unit.backend.training.plan_fixtures import CLASS_NUM, FakeModel
from XBrainLab.backend.training.record import (
    EvalRecord,
    RecordKey,
    TrainRecord,
    TrainRecordKey,
    UnsupportedArtifactError,
)
from XBrainLab.backend.training.state_tracker import TrainingStateTracker
from XBrainLab.backend.utils import set_seed
from XBrainLab.backend.utils.filesystem_identity import (
    StableDirectoryIdentity,
    filesystem_safe_identity,
)

epoch_template = plan_fixtures.epoch_template
epochs = plan_fixtures.epochs
dataset = plan_fixtures.dataset
model_holder = plan_fixtures.model_holder
training_option = plan_fixtures.training_option


def test_cpu_record_can_pause_and_resume_without_opening_cuda(
    dataset,
    training_option,
    model_holder,
    monkeypatch,
):
    model = model_holder.get_model({})
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(
        torch.cuda, "get_rng_state_all", lambda: pytest.fail("CPU run opened CUDA")
    )
    record = TrainRecord(0, dataset, model, training_option, seed=0)
    assert record.target_path is not None
    assert Path(record.target_path).is_dir()
    record.pause()
    expected = torch.rand(3)
    record.resume()
    assert expected.equal(torch.rand(3))


def test_train_record_does_not_implicitly_load_existing_output(
    dataset,
    training_option,
    model_holder,
):
    seed = set_seed(0)
    model = model_holder.get_model({})
    with patch.object(TrainRecord, "load") as load:
        first = TrainRecord(
            0, dataset, model, training_option, seed, plan_id="fresh-plan"
        )
        assert first.get_epoch() == 0
        assert first.target_path is not None
        assert Path(first.target_path).is_dir()
        with pytest.raises(FileExistsError, match="implicit resume"):
            TrainRecord(0, dataset, model, training_option, seed, plan_id="fresh-plan")

    load.assert_not_called()


@pytest.fixture
def fresh_record(dataset, training_option, model_holder):
    seed = set_seed(0)
    return TrainRecord(0, dataset, model_holder.get_model({}), training_option, seed)


def test_train_record_getter(eval_record, training_option, fresh_record):
    record = fresh_record
    assert record.get_name() == "Repeat-0"
    assert record.get_epoch() == 0

    with pytest.raises(RuntimeError):
        record.get_training_model("error")
    assert isinstance(record.get_training_model("cpu"), FakeModel)
    assert record.is_finished() is False

    for i in range(training_option.epoch):
        record.step()
        assert record.get_epoch() == i + 1
        assert record.is_finished() is False
    assert record.is_finished() is False
    record.set_evaluation_records({"test": eval_record}, primary_split="test")
    assert record.is_finished()


def test_resume_and_pause_preserve_training_interval_boundaries(train_record):
    with patch(
        "XBrainLab.backend.training.record.train.time.time",
        side_effect=[10.0, 20.0],
    ):
        train_record.resume()
        assert train_record.start_timestamp == 10.0
        assert train_record.end_timestamp is None
        train_record.pause()
        assert train_record.start_timestamp == 10.0
        assert train_record.end_timestamp == 20.0
        train_record.resume()

    assert train_record.start_timestamp == 10.0
    assert train_record.end_timestamp is None


def test_train_record_init_dir(dataset, training_option, fresh_record):
    record = fresh_record
    expected_path = (
        Path(training_option.get_output_dir()).resolve()
        / filesystem_safe_identity(
            dataset.get_name(),
            field="dataset display metadata",
        )
        / (f"FakeModel_{record.plan_id}" if record.plan_id else "FakeModel")
        / record.get_name()
    )
    assert record.target_path is not None
    assert Path(record.target_path) == expected_path
    assert os.path.exists(record.target_path)
    assert os.path.isdir(record.target_path)


@pytest.fixture()
def train_record(tmp_path, dataset, training_option, model_holder):
    repeat = 0
    seed = set_seed(0)
    model = model_holder.get_model({})
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(repeat, dataset, model, training_option, seed)
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)
    return record


def test_train_record_update_train_fills_missing_epochs(train_record):
    for _ in range(5):
        train_record.step()
    train_record.update_train({RecordKey.LOSS: 15})
    assert train_record.train[RecordKey.LOSS] == [None] * 5 + [15]


@pytest.mark.parametrize(
    ("metric", "best", "improving", "worsening"),
    [
        (TrainRecordKey.LOSS, "best_val_loss", [0.7, 0.5, 0.3], [0.4, 0.6]),
        (TrainRecordKey.ACC, "best_val_accuracy", [45, 60, 75], [70, 55]),
        (TrainRecordKey.AUC, "best_val_auc", [0.62, 0.71, 0.87], [0.81, 0.67]),
    ],
)
def test_validation_keeps_the_best_epoch(
    train_record, metric, best, improving, worsening
):
    for epoch, value in enumerate(improving + worsening):
        train_record.update_validation({metric: value})
        train_record.step()
        expected = min(epoch, len(improving) - 1)
        assert train_record.val[metric][-1] == value
        assert train_record.best_record[best] == improving[expected]
        assert train_record.best_record[best + "_epoch"] == expected


def test_train_record_does_not_rank_undefined_auc(train_record):
    train_record.update_validation({TrainRecordKey.AUC: None})

    assert train_record.val[TrainRecordKey.AUC] == [None]
    assert train_record.best_record["best_val_auc"] is None
    assert train_record.best_record["best_val_auc_epoch"] is None
    assert train_record.best_val_auc_model is None


def test_validation_captures_one_model_for_all_improving_metrics(train_record):
    # A state-dict hook can be stateful. Every metric from this epoch must
    # describe the same snapshot, even when all three improve together.
    captures = []

    def capture(_module, state, _prefix, _metadata):
        captures.append(len(captures) + 1)
        state["version"] = torch.LongTensor([captures[-1]])[0]

    hook = train_record.model.register_state_dict_post_hook(capture)
    try:
        train_record.update_validation({"loss": 0.4, "accuracy": 70, "auc": 0.8})
        train_record.step()
        train_record.update_validation({"loss": 0.5, "accuracy": 60, "auc": None})
    finally:
        hook.remove()

    assert captures == [1]
    train_record.export_checkpoint()
    for metric in RecordKey():
        saved = Path(train_record.target_path) / f"best_val_{metric}_model"
        state = torch.load(saved, map_location="cpu", weights_only=True)
        assert state["version"].item() == 1
    # Callers can still edit each selected snapshot independently.
    train_record.best_val_loss_model["version"].zero_()
    assert train_record.best_val_accuracy_model["version"].item() == 1
    assert train_record.best_val_auc_model["version"].item() == 1


def test_train_record_update_validation(train_record):
    train_record.update_validation({RecordKey.LOSS: 0.4, RecordKey.ACC: 70.0})
    original = train_record.model.fc.weight.detach().clone()
    with torch.no_grad():
        train_record.model.fc.weight.add_(1)
    train_record.step()
    train_record.update_validation({RecordKey.LOSS: 0.5, RecordKey.ACC: 80.0})

    assert train_record.val[RecordKey.LOSS] == [0.4, 0.5]
    assert train_record.val[RecordKey.ACC] == [70.0, 80.0]
    assert original.equal(train_record.best_val_loss_model["fc.weight"])
    assert (original + 1).equal(train_record.best_val_accuracy_model["fc.weight"])


def test_train_record_has_no_writable_per_epoch_test_api(train_record):
    assert not hasattr(train_record, "test")
    assert not hasattr(train_record, "update_test")
    assert not any(key.startswith("best_test_") for key in train_record.best_record)


def test_train_record_combines_statistics_and_corrects_same_epoch(train_record):
    train_record.update_train({RecordKey.ACC: 71.0, RecordKey.LOSS: 0.7})
    train_record.update_statistic({TrainRecordKey.TIME: 0.2, TrainRecordKey.LR: 0.01})
    train_record.update_train({RecordKey.LOSS: 0.5})
    assert train_record.train == {
        "accuracy": [71.0],
        "loss": [0.5],
        "time": [0.2],
        "lr": [0.01],
        "auc": [],
    }


@pytest.fixture()
def eval_record():
    label = np.arange(CLASS_NUM).repeat(CLASS_NUM)
    output = np.zeros((CLASS_NUM * CLASS_NUM, CLASS_NUM))
    for i in range(CLASS_NUM):
        output[i * CLASS_NUM : (i + 1) * CLASS_NUM, i] = 1
    output[0][1] = 10
    gradient = {}
    return EvalRecord(label, output, gradient, {}, {}, {}, {})


@pytest.mark.parametrize("key", list(RecordKey()))
def test_export_writes_only_validation_checkpoints(train_record, key):
    train_record.export_checkpoint()

    files = os.listdir(train_record.target_path)
    assert "Epoch-0-model" in files
    assert "record" in files
    assert "record.npz" in files

    checkpoint_name = "best_val_" + key + "_model"
    expected_state = {"weight": torch.FloatTensor([1.0])}
    setattr(train_record, checkpoint_name, expected_state)
    train_record.export_checkpoint()

    restored = torch.load(
        os.path.join(train_record.target_path, checkpoint_name),
        map_location="cpu",
        weights_only=True,
    )
    torch.testing.assert_close(restored["weight"], expected_state["weight"])


def test_export_ignores_legacy_test_selected_checkpoint(train_record):
    train_record.best_test_accuracy_model = "must-not-be-exported"

    train_record.export_checkpoint()

    assert not os.path.exists(
        os.path.join(train_record.target_path, "best_test_accuracy_model")
    )


@pytest.mark.parametrize("target_kind", ["none", "missing"])
def test_load_without_training_artifact_preserves_current_state(
    train_record,
    tmp_path,
    target_kind,
):
    train_record.update_train({RecordKey.LOSS: 0.75})
    train_record.step()
    target = None if target_kind == "none" else str(tmp_path / "missing")
    train_record.target_path = target
    train_record._artifact_io_path = target

    train_record.load()

    assert train_record.epoch == 1
    assert train_record.train[RecordKey.LOSS] == [0.75]
    assert train_record.target_path == target


def test_export_without_target_path_has_no_filesystem_side_effect(
    train_record, tmp_path
):
    train_record.target_path = None
    train_record._artifact_io_path = None

    train_record.export_checkpoint()

    assert train_record.target_path is None
    assert list(tmp_path.iterdir()) == []


def eval_for(split: str, label: int = 0, *, gradient=None) -> EvalRecord:
    return EvalRecord(
        np.array([label]),
        np.array([[0.9, 0.1]]),
        gradient or {},
        {},
        {},
        {},
        {},
        evaluation_split=split,
    )


@pytest.mark.parametrize("primary", ["test", "validation"])
def test_split_prediction_records_round_trip_with_primary_split(
    dataset,
    training_option,
    model_holder,
    primary,
):
    record = TrainRecord(
        0, dataset, model_holder.get_model({}), training_option, seed=17
    )
    records = {
        split: eval_for(split, index)
        for index, split in enumerate(("training", "validation", "test"))
    }
    record.complete_evaluation(records, primary_split=primary)
    record.eval_record = None
    record.evaluation_records = {}
    record.seed = 0
    record.load()

    assert record.seed == 17
    assert record.evaluation_records.keys() == records.keys()
    for split, original in records.items():
        loaded = record.evaluation_records[split]
        assert loaded is not original
        assert loaded.evaluation_split == split
        np.testing.assert_array_equal(loaded.label, original.label)
    assert record.eval_record is record.evaluation_records[primary]


@pytest.mark.parametrize("failure", [OSError("export failed"), KeyboardInterrupt()])
def test_failed_completion_restores_prior_records_before_becoming_stable(
    train_record, monkeypatch, failure
):
    tracker = TrainingStateTracker()
    train_record.bind_state_tracker(tracker)
    previous = eval_for("validation")
    train_record.set_evaluation_records(
        {"validation": previous}, primary_split="validation"
    )
    previous_store = train_record.evaluation_records
    replacement = eval_for("test")

    def fail_export():
        assert not tracker.token().stable
        assert train_record.get_eval_record() is replacement
        raise failure

    monkeypatch.setattr(train_record, "export_checkpoint", fail_export)
    with pytest.raises(type(failure)) as raised:
        train_record.complete_evaluation({"test": replacement}, primary_split="test")

    assert raised.value is failure
    assert tracker.token().stable
    assert train_record.get_eval_record() is previous
    assert train_record.evaluation_records is previous_store
    assert train_record.get_available_evaluation_splits() == ["validation"]


@pytest.mark.parametrize("sidecar", [False, True])
def test_eval_artifact_load_preserves_primary_base_and_split_sidecars(
    train_record, sidecar
):
    directory = train_record.target_path
    eval_for("test", 4).export(directory)
    if sidecar:
        eval_for("test", 5).export(directory, artifact_basename="eval-test")
    train_record.load()
    primary = train_record.get_eval_record()
    saved = train_record.get_saved_evaluation_record("test")
    assert primary.evaluation_split == "test"
    np.testing.assert_array_equal(primary.label, [4])
    np.testing.assert_array_equal(saved.label, [5 if sidecar else 4])
    assert (saved is primary) == (not sidecar)


@pytest.mark.parametrize("declared", ["validation", " TRAINING "])
def test_conflicting_saved_split_cannot_replace_results(train_record, declared):
    previous = eval_for("validation")
    train_record.set_evaluation_records(
        {"validation": previous}, primary_split="validation"
    )
    with pytest.raises(ValueError, match="split"):
        train_record.complete_evaluation(
            {"test": eval_for(declared)}, primary_split="test"
        )
    assert train_record.get_eval_record() is previous
    assert train_record.get_available_evaluation_splits() == ["validation"]
    assert not (Path(train_record.target_path) / "eval-test").exists()


def test_evaluation_result_queries_preserve_primary_split_and_saliency(train_record):
    primary = eval_for("validation", 0)
    train_record.set_evaluation_records(
        {
            "training": eval_for("training", 1),
            "validation": primary,
            "test": eval_for("test", 2),
        },
        primary_split="validation",
    )

    assert train_record.get_eval_record() is primary
    assert train_record.get_available_evaluation_splits() == [
        "test",
        "training",
        "validation",
    ]
    assert train_record.get_saved_evaluation_record("test").evaluation_split == "test"
    assert train_record.get_evaluation_record_for_split("validation") is primary
    train_record.evaluation_records["test"] = eval_for("validation", 3)
    assert train_record.get_saved_evaluation_record("test") is None
    assert train_record.get_evaluation_record_for_split("test") is None
    assert train_record.get_available_evaluation_splits() == ["training", "validation"]

    uppercase_test = eval_for("TEST", 4)
    train_record.evaluation_records = MappingProxyType({"test": uppercase_test})
    assert train_record.get_saved_evaluation_record("test") is None
    assert train_record.get_evaluation_record_for_split("test") is uppercase_test

    train_record.evaluation_records = {}
    assert train_record.get_saved_evaluation_record("validation") is None
    assert train_record.get_evaluation_record_for_split("validation") is primary
    saliency = eval_for(
        "test",
        5,
        gradient={0: np.ones((1, 1, 1), dtype=np.float32)},
    )
    train_record._replace_saliency_evaluation_record(saliency)

    assert train_record.get_eval_record() is primary
    assert train_record.get_saliency_eval_record() is saliency
    assert train_record.get_available_evaluation_splits() == ["test", "validation"]


@pytest.mark.parametrize(
    ("name", "failure"),
    [
        ("record", "malformed"),
        ("eval", "unsupported"),
        ("eval-validation", "unsupported"),
        ("eval-validation", "malformed"),
        ("eval-validation", "mismatched-split"),
    ],
)
def test_failed_reopen_preserves_one_complete_generation(train_record, name, failure):
    train_record.update_train({RecordKey.LOSS: 0.2})
    train_record.step()
    train_record.complete_evaluation(
        {"validation": eval_for("validation"), "test": eval_for("test")},
        primary_split="test",
    )
    path = Path(train_record.target_path) / name
    if failure == "unsupported":
        path.write_bytes(b"unsupported artifact")
    elif failure == "mismatched-split":
        eval_for("test").export(train_record.target_path, artifact_basename=name)
    else:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        del manifest["payload"]["seed" if name == "record" else "label_array"]
        path.write_text(json.dumps(manifest), encoding="utf-8")

    previous = eval_for("training")
    train_record.set_evaluation_records(
        {"training": previous}, primary_split="training"
    )
    previous_store = train_record.evaluation_records
    criterion = train_record.criterion
    train_record.seed = 37
    train_record.update_train({RecordKey.LOSS: 0.1})
    train_record.step()
    if failure == "unsupported":
        with pytest.raises(UnsupportedArtifactError):
            train_record.load()
    else:
        train_record.load()
    assert train_record.seed == 37
    assert train_record.epoch == 2
    assert train_record.train[RecordKey.LOSS] == [0.2, 0.1]
    assert train_record.criterion is criterion
    assert train_record.eval_record is previous
    assert train_record.evaluation_records is previous_store


@pytest.mark.parametrize("published", ["Epoch-1-model", "eval.npz", "eval"])
def test_completed_training_never_unlinks_a_published_temporary(
    tmp_path, monkeypatch, published
):
    plan = plan_fixtures.tiny_cpu_plan(tmp_path, "completed")
    (record,) = plan.get_plans()
    moved = set()
    replace = StableDirectoryIdentity.replace_entry
    unlink = StableDirectoryIdentity.unlink_entry

    def track_replace(identity, source, target):
        replace(identity, source, target)
        if Path(target).name == published:
            moved.add(source)

    def reject_reused_name(identity, path, *, missing_ok):
        if path in moved:
            raise PermissionError("temporary name no longer belongs to this write")
        unlink(identity, path, missing_ok=missing_ok)

    monkeypatch.setattr(StableDirectoryIdentity, "replace_entry", track_replace)
    monkeypatch.setattr(StableDirectoryIdentity, "unlink_entry", reject_reused_name)
    plan.train()
    assert moved
    assert plan.error is None
    assert record.is_finished()
    record.eval_record = None
    record.evaluation_records = {}
    record.load()
    assert record.is_finished()
    assert record.get_available_evaluation_splits() == ["test", "training"]


def test_second_completion_cannot_mix_old_primary_with_new_predictions(train_record):
    original = {"test": eval_for("test", 1), "training": eval_for("training", 2)}
    train_record.complete_evaluation(original, primary_split="test")
    with pytest.raises(ValueError, match="already published"):
        train_record.complete_evaluation(
            {"test": eval_for("test", 3), "training": eval_for("training", 4)},
            primary_split="test",
        )
    assert train_record.get_eval_record() is original["test"]
    train_record.load()
    for split, expected in original.items():
        loaded = train_record.get_evaluation_record_for_split(split)
        np.testing.assert_array_equal(loaded.label, expected.label)


def test_incomplete_evaluation_preserves_saved_training_progress(train_record):
    train_record.update_train({RecordKey.LOSS: 0.25})
    train_record.step()
    train_record.export_checkpoint()
    eval_for("training").export(
        train_record.target_path,
        artifact_basename="eval-training",
        requires_primary=True,
    )
    train_record.epoch = 0
    train_record.load()
    assert train_record.epoch == 1
    assert not train_record.is_finished()
    assert train_record.get_available_evaluation_splits() == []


@pytest.mark.parametrize("retry_primary", ["test", "validation"])
def test_retry_cannot_reuse_a_failed_split_prediction(
    train_record, monkeypatch, retry_primary
):
    replace = StableDirectoryIdentity.replace_entry

    def fail_primary(identity, source, target):
        if Path(target).name == "eval":
            raise OSError("primary failed")
        replace(identity, source, target)

    with monkeypatch.context() as fault:
        fault.setattr(StableDirectoryIdentity, "replace_entry", fail_primary)
        with pytest.raises(OSError, match="primary failed"):
            train_record.complete_evaluation(
                {"test": eval_for("test", 1), "validation": eval_for("validation", 2)},
                primary_split="test",
            )
    with pytest.raises(ValueError, match="unpublished"):
        train_record.complete_evaluation(
            {retry_primary: eval_for(retry_primary, 3)}, primary_split=retry_primary
        )
    train_record.load()
    assert train_record.get_available_evaluation_splits() == []

    fresh = {"test": eval_for("test", 4), "validation": eval_for("validation", 5)}
    train_record.complete_evaluation(fresh, primary_split="test")
    train_record.load()
    for split, expected in fresh.items():
        saved = train_record.get_saved_evaluation_record(split)
        np.testing.assert_array_equal(saved.label, expected.label)
