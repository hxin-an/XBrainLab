import os
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch

import numpy as np
import pytest
import torch

from tests.unit.backend.training.test_training_plan import (
    CLASS_NUM,
    FakeModel,
    dataset,  # noqa: F401
    epochs,  # noqa: F401
    export_mocker,  # noqa: F401
    model_holder,  # noqa: F401
    preprocessed_data_list,  # noqa: F401
    training_option,  # noqa: F401
    y,  # noqa: F401
)
from XBrainLab.backend.training.record import (
    EvalRecord,
    RecordKey,
    TrainRecord,
    TrainRecordKey,
)
from XBrainLab.backend.training.state_tracker import TrainingStateTracker
from XBrainLab.backend.utils import set_seed
from XBrainLab.backend.utils.filesystem_identity import filesystem_safe_identity


def test_cpu_record_can_pause_and_resume_without_opening_cuda(
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
    monkeypatch,
):
    model = model_holder.get_model({})
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(
        torch.cuda, "get_rng_state_all", lambda: pytest.fail("CPU run opened CUDA")
    )
    record = TrainRecord(0, dataset, model, training_option, seed=0)
    assert Path(record.target_path).is_dir()
    record.pause()
    expected = torch.rand(3)
    record.resume()
    assert torch.equal(torch.rand(3), expected)


def test_train_record_does_not_implicitly_load_existing_output(
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
):
    seed = set_seed(0)
    model = model_holder.get_model({})
    with (
        patch.object(TrainRecord, "init_dir"),
        patch.object(TrainRecord, "load") as load_mock,
    ):
        TrainRecord(0, dataset, model, training_option, seed, plan_id="fresh-plan")

    load_mock.assert_not_called()


def test_train_record_getter(
    eval_record,
    export_mocker,  # noqa: F811
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
):
    repeat = 0
    seed = set_seed(0)
    model = model_holder.get_model({})
    record = TrainRecord(repeat, dataset, model, training_option, seed)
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


def test_train_record_init_dir(
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
):
    repeat = 0
    seed = set_seed(0)
    model = model_holder.get_model({})
    record = TrainRecord(repeat, dataset, model, training_option, seed)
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
def train_record(tmp_path, dataset, training_option, model_holder):  # noqa: F811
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
    "test_result_key, expected_key",
    [
        (TrainRecordKey.LOSS, "best_val_loss"),
    ],
)
def test_train_record_update_smaller(train_record, test_result_key, expected_key):
    for i in range(10):
        v = 0.1 / (i + 1)
        train_record.update_validation({test_result_key: v})
        train_record.step()
        assert train_record.val[test_result_key][-1] == v
        assert train_record.best_record[expected_key] == v
        assert train_record.best_record[expected_key + "_epoch"] == i

    expected_value = v
    for i in range(10):
        v = i + 1
        train_record.update_validation({test_result_key: v})
        train_record.step()
        assert train_record.val[test_result_key][-1] == v
        assert train_record.best_record[expected_key] == expected_value
        assert train_record.best_record[expected_key + "_epoch"] == 9


@pytest.mark.parametrize(
    "test_result_key, expected_key",
    [
        (TrainRecordKey.ACC, "best_val_accuracy"),
        (TrainRecordKey.AUC, "best_val_auc"),
    ],
)
def test_train_record_update_larger(train_record, test_result_key, expected_key):
    for i in range(10):
        v = i + 1
        train_record.update_validation({test_result_key: v})
        train_record.step()
        assert train_record.val[test_result_key][-1] == v
        assert train_record.best_record[expected_key] == v
        assert train_record.best_record[expected_key + "_epoch"] == i

    expected_value = v
    for i in range(10):
        v = 0.1 / (i + 1)
        train_record.update_validation({test_result_key: v})
        train_record.step()
        assert train_record.val[test_result_key][-1] == v
        assert train_record.best_record[expected_key] == expected_value
        assert train_record.best_record[expected_key + "_epoch"] == 9


def test_train_record_does_not_rank_undefined_auc(train_record):
    train_record.update_validation({TrainRecordKey.AUC: None})

    assert train_record.val[TrainRecordKey.AUC] == [None]
    assert train_record.best_record["best_val_auc"] is None
    assert train_record.best_record["best_val_auc_epoch"] is None
    assert train_record.best_val_auc_model is None


def test_train_record_update_validation(train_record):
    with patch.object(train_record, "_update_validation_metrics") as update_mock:
        train_record.update_validation("testing")
        update_mock.assert_called_once_with("testing")


def test_train_record_has_no_writable_per_epoch_test_api(train_record):
    assert not hasattr(train_record, "test")
    assert not hasattr(train_record, "update_test")
    assert not any(key.startswith("best_test_") for key in train_record.best_record)


def test_train_record_update_train(train_record):
    mock = {"accuracy": "testing", "loss": "testing2"}
    train_record.update_train(mock)
    for key, value in mock.items():
        assert train_record.train[key][-1] == value


def test_train_record_update_statistic(train_record):
    mock = {TrainRecordKey.TIME: "testing", TrainRecordKey.LR: "testing2"}
    train_record.update_statistic(mock)
    for key, value in mock.items():
        assert train_record.train[key][-1] == value


def test_train_record_step(train_record):
    for i in range(10):
        train_record.step()
        assert train_record.get_epoch() == i + 1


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
    expected_state = {"weight": torch.tensor([1.0])}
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


def test_split_prediction_records_round_trip_with_primary_split(
    tmp_path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
):
    seed = set_seed(0)
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            seed,
        )
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)
    records = {
        split: EvalRecord(
            np.array([index]),
            np.array([[0.9, 0.1]]),
            {},
            {},
            {},
            {},
            {},
            evaluation_split=split,
        )
        for index, split in enumerate(("training", "validation", "test"))
    }
    record.complete_evaluation(records, primary_split="test")

    with patch.object(TrainRecord, "init_dir"):
        restored = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            seed,
        )
    restored.target_path = str(tmp_path)
    restored._artifact_io_path = str(tmp_path)
    restored.load()

    assert set(restored.evaluation_records) == {
        "training",
        "validation",
        "test",
    }
    for index, split in enumerate(("training", "validation", "test")):
        loaded = restored.evaluation_records[split]
        assert loaded.evaluation_split == split
        np.testing.assert_array_equal(loaded.label, np.array([index]))
    assert restored.eval_record is restored.evaluation_records["test"]


@pytest.mark.parametrize("failure", [OSError("export failed"), KeyboardInterrupt()])
def test_failed_completion_restores_prior_records_before_becoming_stable(
    train_record, monkeypatch, failure
):
    def evaluation(split):
        return EvalRecord(
            np.array([0]),
            np.array([[0.9, 0.1]]),
            {},
            {},
            {},
            {},
            {},
            evaluation_split=split,
        )

    tracker = TrainingStateTracker()
    train_record.bind_state_tracker(tracker)
    previous = evaluation("validation")
    train_record.set_evaluation_records(
        {"validation": previous}, primary_split="validation"
    )
    previous_store = train_record.evaluation_records
    replacement = evaluation("test")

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


def test_eval_artifact_load_preserves_primary_base_and_split_sidecars(
    tmp_path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
):
    """Characterize real artifact precedence before result-read migration."""
    seed = set_seed(0)

    def new_record(path: Path) -> TrainRecord:
        with patch.object(TrainRecord, "init_dir"):
            result = TrainRecord(
                0,
                dataset,
                model_holder.get_model({}),
                training_option,
                seed,
            )
        result.target_path = str(path)
        result._artifact_io_path = str(path)
        return result

    def eval_for(split: str, label: int) -> EvalRecord:
        return EvalRecord(
            np.array([label]),
            np.array([[0.9, 0.1]]),
            {},
            {},
            {},
            {},
            {},
            evaluation_split=split,
        )

    three_split_path = tmp_path / "three-split"
    three_split_path.mkdir()
    original = new_record(three_split_path)
    original.set_evaluation_records(
        {
            "training": eval_for("training", 0),
            "validation": eval_for("validation", 1),
            "test": eval_for("test", 2),
        },
        primary_split="validation",
    )
    original.export_checkpoint()

    restored = new_record(three_split_path)
    restored.load()
    assert restored.eval_record is restored.evaluation_records["validation"]
    assert set(restored.evaluation_records) == {"training", "validation", "test"}

    base_only_path = tmp_path / "base-only"
    base_only_path.mkdir()
    base_only = new_record(base_only_path)
    base_only.eval_record = eval_for("test", 3)
    base_only.eval_record.export(str(base_only_path))
    restored = new_record(base_only_path)
    restored.load()
    assert restored.eval_record.evaluation_split == "test"
    assert restored.evaluation_records["test"] is restored.eval_record

    conflicting_path = tmp_path / "conflicting"
    conflicting_path.mkdir()
    primary_base = eval_for("test", 4)
    primary_base.export(str(conflicting_path))
    eval_for("test", 5).export(str(conflicting_path), artifact_basename="eval-test")
    restored = new_record(conflicting_path)
    restored.load()
    np.testing.assert_array_equal(restored.eval_record.label, np.array([4]))
    np.testing.assert_array_equal(
        restored.evaluation_records["test"].label, np.array([5])
    )


def test_evaluation_result_queries_preserve_primary_split_and_saliency(
    train_record,
):
    def eval_for(
        split: str,
        label: int,
        *,
        gradient: dict[int, np.ndarray] | None = None,
    ) -> EvalRecord:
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
