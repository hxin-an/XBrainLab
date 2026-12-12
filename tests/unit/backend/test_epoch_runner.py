"""Training, validation, checkpoint, and stop behavior at an epoch boundary."""

from inspect import signature
from threading import Event
from unittest.mock import MagicMock, patch

import pytest
import torch
from torch.utils.data import DataLoader, TensorDataset

from XBrainLab.backend.training.epoch_runner import EpochRunner


@pytest.fixture
def batch():
    features = torch.tensor([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0], [2.0, 1.0]])
    labels = torch.tensor([0, 1, 0, 0])
    return features, labels


@pytest.fixture
def run_epoch(batch):
    loader = DataLoader(TensorDataset(*batch), batch_size=len(batch[1]))
    model = torch.nn.Linear(2, 2, bias=False)
    with torch.no_grad():
        model.weight.copy_(torch.eye(2))
    optimizer = torch.optim.SGD(model.parameters(), lr=0.05)

    def run(runner, record, *, validation=None):
        runner.run(
            model,
            loader,
            loader if validation is not None else None,
            optimizer,
            torch.nn.CrossEntropyLoss(),
            record,
            validation if validation is not None else torch.nn.CrossEntropyLoss(),
        )

    return model, run


def test_interrupt_preserves_weights_and_skips_the_epoch_record(run_epoch):
    model, run = run_epoch
    original = model.weight.detach().clone()
    stopped = Event()
    stopped.set()
    record = MagicMock()
    run(EpochRunner(interrupt=stopped), record)
    torch.testing.assert_close(model.weight, original, atol=0, rtol=0)
    record.step.assert_not_called()
    record.update_train.assert_not_called()

    stopped.clear()
    run(EpochRunner(interrupt=stopped), record)
    assert not torch.equal(model.weight, original)
    record.step.assert_called_once()
    record.update_train.assert_called_once()


def test_recorded_validation_uses_the_validation_loss(run_epoch, batch):
    model, run = run_epoch
    criterion = torch.nn.CrossEntropyLoss(weight=torch.tensor([1.0, 9.0]))
    record = MagicMock()
    run(EpochRunner(interrupt=Event()), record, validation=criterion)
    actual = record.update_validation.call_args.args[0]
    with torch.no_grad():
        outputs = model(batch[0])
        expected = criterion(outputs, batch[1]).item()
        assert expected != pytest.approx(
            torch.nn.functional.cross_entropy(outputs, batch[1]).item()
        )
    assert actual["loss"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("interval", "epoch", "writes"), [(2, 2, 1), (2, 3, 0), (0, 10, 0)]
)
def test_checkpoint_schedule(run_epoch, interval, epoch, writes):
    _, run = run_epoch
    record = MagicMock()
    record.get_epoch.return_value = epoch
    run(EpochRunner(interrupt=Event(), checkpoint_epoch=interval), record)
    assert record.export_checkpoint.call_count == writes


def test_epoch_checkpoint_selection_excludes_test_loader():
    parameters = signature(EpochRunner.run).parameters
    assert "test_loader" not in parameters
    assert (
        parameters["validation_criterion"].default is signature(EpochRunner.run).empty
    )


def test_run_keeps_cuda_allocator_between_epochs(run_epoch):
    model, run = run_epoch
    original = model.weight.detach().clone()
    with patch(
        "XBrainLab.backend.training.epoch_runner.torch.cuda.empty_cache"
    ) as empty_cache:
        run(EpochRunner(interrupt=Event()), MagicMock())
    assert not torch.equal(model.weight, original)
    empty_cache.assert_not_called()
