"""Training, validation, checkpoint, and stop behavior at an epoch boundary."""

from inspect import Parameter, signature
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
import torch
from torch.utils.data import DataLoader, TensorDataset

from tests.unit.backend.training.plan_fixtures import tiny_cpu_plan
from XBrainLab.backend.training.epoch_runner import EpochRunner
from XBrainLab.backend.training.record import RecordKey


@pytest.fixture
def batch():
    features = torch.FloatTensor([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0], [2.0, 1.0]])
    return features, torch.LongTensor([0, 1, 0, 0])


@pytest.fixture
def record(tmp_path):
    [record] = tiny_cpu_plan(tmp_path, "epoch").get_plans()
    record.optim.param_groups[0]["lr"] = 0.05
    return record


@pytest.fixture
def run_epoch(batch, record):
    loader = DataLoader(TensorDataset(*batch), batch_size=len(batch[1]))

    def run(*, interrupt=None, validation=None, interval=0):
        EpochRunner(interrupt=interrupt or Event(), checkpoint_epoch=interval).run(
            record.model,
            loader,
            loader if validation is not None else None,
            record.optim,
            record.criterion,
            record,
            validation if validation is not None else torch.nn.CrossEntropyLoss(),
        )

    return run


def test_interrupt_preserves_weights_and_skips_the_epoch_record(run_epoch, record):
    weight = record.model.linear.weight
    original = weight.detach().clone()
    stopped = Event()
    stopped.set()
    run_epoch(interrupt=stopped)
    torch.testing.assert_close(weight, original, atol=0, rtol=0)
    assert record.get_epoch() == 0
    assert not any(record.train.values())

    stopped.clear()
    run_epoch(interrupt=stopped)
    assert not weight.equal(original)
    assert record.get_epoch() == 1
    assert len(record.train[RecordKey.LOSS]) == 1


def test_recorded_validation_uses_the_validation_loss(run_epoch, record, batch):
    criterion = torch.nn.CrossEntropyLoss(weight=torch.FloatTensor([1.0, 9.0]))
    run_epoch(validation=criterion)
    with torch.no_grad():
        outputs = record.model(batch[0])
        expected = criterion(outputs, batch[1]).item()
        assert expected != pytest.approx(
            torch.nn.functional.cross_entropy(outputs, batch[1]).item()
        )
    assert record.val[RecordKey.LOSS] == pytest.approx([expected])


@pytest.mark.parametrize(
    ("interval", "epoch", "writes"), [(2, 2, 1), (2, 3, 0), (0, 10, 0)]
)
def test_checkpoint_schedule(run_epoch, record, interval, epoch, writes):
    record.epoch = epoch - 1
    with patch.object(
        record, "export_checkpoint", wraps=record.export_checkpoint
    ) as export:
        run_epoch(interval=interval)
    assert record.get_epoch() == epoch
    assert export.call_count == writes
    assert (Path(record.target_path) / "record").is_file() is bool(writes)


def test_epoch_checkpoint_selection_excludes_test_loader():
    parameters = signature(EpochRunner.run).parameters
    assert "test_loader" not in parameters
    assert parameters["validation_criterion"].default is Parameter.empty


def test_run_keeps_cuda_allocator_between_epochs(run_epoch, record):
    weight = record.model.linear.weight
    original = weight.detach().clone()
    with patch.object(torch.cuda, "empty_cache") as empty_cache:
        run_epoch()
    assert not weight.equal(original)
    empty_cache.assert_not_called()
