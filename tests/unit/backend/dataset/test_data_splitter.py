import pytest

from XBrainLab.backend.splitting.config import DataSplitter, DataSplittingConfig
from XBrainLab.backend.splitting.options import (
    SplitByType,
    SplitUnit,
    TrainingType,
    ValSplitByType,
)


@pytest.mark.parametrize(
    "split_unit,value_var,expected_value",
    [
        (SplitUnit.RATIO, "0.3", 0.3),
        (SplitUnit.NUMBER, "2", 2.0),
        (SplitUnit.KFOLD, "2", 2.0),
    ],
)
@pytest.mark.parametrize(
    "split_type",
    [
        *SplitByType,
        ValSplitByType.TRIAL,
        ValSplitByType.SESSION,
        ValSplitByType.SUBJECT,
    ],
)
def test_splitter_accepts_interior_values_for_every_enum_and_unit(
    split_type, split_unit, value_var, expected_value
):
    is_option = True
    splitter = DataSplitter(split_type, value_var, split_unit, is_option)

    assert splitter.is_option == is_option
    assert splitter.split_type == split_type
    assert splitter.value_var == value_var
    assert splitter.split_unit == split_unit

    assert splitter.is_valid()
    assert splitter.get_value() == expected_value


@pytest.mark.parametrize(
    "split_type",
    [
        SplitByType.TRIAL,
        ValSplitByType.TRIAL,
    ],
)
@pytest.mark.parametrize(
    "split_unit,value_var",
    [
        (SplitUnit.RATIO, "0"),
        (SplitUnit.RATIO, "1"),
        (SplitUnit.RATIO, "-0.1"),
        (SplitUnit.RATIO, "1.2"),
        (SplitUnit.RATIO, "not-a-number"),
        (SplitUnit.NUMBER, "0"),
        (SplitUnit.NUMBER, "-1"),
        (SplitUnit.NUMBER, "1.5"),
        (SplitUnit.NUMBER, "²"),
        (SplitUnit.KFOLD, "0"),
        (SplitUnit.KFOLD, "1"),
        (SplitUnit.KFOLD, "-1"),
        (SplitUnit.KFOLD, "2.0"),
    ],
)
def test_splitter_rejects_empty_and_out_of_range_values(
    split_type, split_unit, value_var
):
    splitter = DataSplitter(split_type, value_var, split_unit)

    assert not splitter.is_valid()
    with pytest.raises(ValueError):
        splitter.get_value()


@pytest.mark.parametrize("split_type", [SplitByType.SESSION, ValSplitByType.SESSION])
def test_splitter_without_unit_is_invalid(split_type):
    splitter = DataSplitter(split_type, "0.2")

    assert not splitter.is_valid()
    with pytest.raises(ValueError):
        splitter.get_value()


@pytest.mark.parametrize("split_type", [SplitByType.TRIAL, ValSplitByType.TRIAL])
@pytest.mark.parametrize("split_unit", list(SplitUnit))
def test_splitter_rejects_missing_value_for_every_unit(split_type, split_unit):
    splitter = DataSplitter(split_type, None, split_unit)

    assert not splitter.is_valid()
    with pytest.raises(ValueError):
        splitter.get_value()


def test_splitter_not_implemented():
    split_type = SplitByType.SESSION
    value_var = "2"
    is_option = True
    splitter = DataSplitter(split_type, value_var, SplitUnit.NUMBER, is_option)
    splitter.split_unit = "test"
    with pytest.raises(NotImplementedError):
        splitter.is_valid()


def test_config():
    train_type = TrainingType.FULL
    is_cross_validation = True
    val_splitter_list = [DataSplitter(SplitByType.SESSION, "1", SplitUnit.KFOLD, True)]
    test_splitter_list = [DataSplitter(SplitByType.SESSION, "1", SplitUnit.KFOLD, True)]
    config = DataSplittingConfig(
        train_type, is_cross_validation, val_splitter_list, test_splitter_list
    )

    assert config.train_type == train_type
    assert config.is_cross_validation == is_cross_validation
    assert config.val_splitter_list == val_splitter_list
    assert config.test_splitter_list == test_splitter_list


def test_explicit_disabled_validation_never_advertises_a_validation_audit():
    from XBrainLab.backend.splitting.audit import split_protocols_for_config

    config = DataSplittingConfig(
        TrainingType.FULL,
        False,
        [DataSplitter(ValSplitByType.DISABLE)],
        [DataSplitter(SplitByType.SUBJECT, "1", SplitUnit.NUMBER)],
    )
    assert split_protocols_for_config(config) == {"test": "subject-wise"}
