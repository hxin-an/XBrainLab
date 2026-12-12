from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import torch

from tests.unit.backend.training.test_training_plan import (
    dataset,  # noqa: F401
    epochs,  # noqa: F401
    model_holder,  # noqa: F401
    preprocessed_data_list,  # noqa: F401
    training_option,  # noqa: F401
    y,  # noqa: F401
)
from XBrainLab.backend.training.option import class_map_fingerprint
from XBrainLab.backend.training.record import EvalRecord, RecordKey, TrainRecord
from XBrainLab.backend.training.record import artifact_store as artifact_store_module
from XBrainLab.backend.training.record.artifact_store import (
    ArtifactStoreError,
    load_model_state_dict,
    read_json_npz_artifact,
    save_model_state_dict,
    write_json_npz_artifact,
)
from XBrainLab.backend.utils import set_seed
from XBrainLab.backend.utils.filesystem_identity import (
    FilesystemIdentityError,
    StableDirectoryIdentity,
)


class _ReplacingDirectoryIdentity:
    def __init__(self) -> None:
        self.validation_count = 0

    def assert_matches(self, _directory=None) -> None:
        self.validation_count += 1
        if self.validation_count >= 2:
            raise FilesystemIdentityError(
                "Directory or ancestor identity changed before filesystem use."
            )


def _read_manifest(
    path: Path, section: str
) -> tuple[dict[str, object], dict[str, object]]:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(manifest, dict)
    contents = manifest[section]
    assert isinstance(contents, dict)
    return manifest, contents


def test_failed_manifest_publication_preserves_previous_artifact(tmp_path, monkeypatch):
    manifest = tmp_path / "record"
    write_json_npz_artifact(
        manifest,
        artifact_type="test.record",
        payload={"epoch": 1},
        arrays={"loss": np.array([1.0])},
    )
    original_replace = StableDirectoryIdentity.replace_entry

    def fail_manifest_replace(identity, source, target):
        if Path(target) == manifest:
            raise OSError("manifest publication failed")
        original_replace(identity, source, target)

    monkeypatch.setattr(StableDirectoryIdentity, "replace_entry", fail_manifest_replace)
    with pytest.raises(OSError, match="manifest publication failed"):
        write_json_npz_artifact(
            manifest,
            artifact_type="test.record",
            payload={"epoch": 2},
            arrays={"loss": np.array([1.0, 0.5])},
        )

    payload, arrays = read_json_npz_artifact(
        manifest, expected_artifact_type="test.record"
    )
    assert payload == {"epoch": 1}
    np.testing.assert_array_equal(arrays["loss"], [1.0])


def _write_publication_fixture(manifest: Path, epoch: int) -> None:
    write_json_npz_artifact(
        manifest,
        artifact_type="test.record",
        payload={"epoch": epoch},
        arrays={"loss": np.arange(epoch, dtype=float)},
    )


def test_first_manifest_failure_leaves_no_public_artifact(tmp_path, monkeypatch):
    manifest = tmp_path / "record"
    original_replace = StableDirectoryIdentity.replace_entry

    def fail_manifest(identity, source, target):
        if Path(target) == manifest:
            raise OSError("manifest failed")
        original_replace(identity, source, target)

    monkeypatch.setattr(StableDirectoryIdentity, "replace_entry", fail_manifest)
    with pytest.raises(OSError, match="manifest failed"):
        _write_publication_fixture(manifest, 1)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("failure_stage", ["backup", "backup-missing", "arrays"])
def test_failure_before_manifest_keeps_previous_pair(
    tmp_path, monkeypatch, failure_stage
):
    manifest = tmp_path / "record"
    _write_publication_fixture(manifest, 1)
    old_files = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    original_open = StableDirectoryIdentity.open_existing_binary
    original_replace = StableDirectoryIdentity.replace_entry

    def fail_old_payload_read(identity, path):
        stream = original_open(identity, path)
        if not failure_stage.startswith("backup") or Path(path).name != "record.npz":
            return stream

        class FailedRead:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                stream.close()

            def read(self, _size):
                if failure_stage == "backup-missing":
                    raise FileNotFoundError("backup read failed")
                raise OSError("backup read failed")

        return FailedRead()

    def fail_arrays_replace(identity, source, target):
        if failure_stage == "arrays" and Path(target).name == "record.npz":
            raise OSError("arrays replacement failed")
        original_replace(identity, source, target)

    monkeypatch.setattr(
        StableDirectoryIdentity, "open_existing_binary", fail_old_payload_read
    )
    monkeypatch.setattr(StableDirectoryIdentity, "replace_entry", fail_arrays_replace)
    with pytest.raises(OSError, match="failed"):
        _write_publication_fixture(manifest, 2)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == old_files


def test_failed_rollback_retains_previous_numeric_bytes(tmp_path, monkeypatch):
    manifest = tmp_path / "record"
    _write_publication_fixture(manifest, 1)
    old_arrays = (tmp_path / "record.npz").read_bytes()
    original_replace = StableDirectoryIdentity.replace_entry
    arrays_replaced = False

    def fail_manifest_and_restore(identity, source, target):
        nonlocal arrays_replaced
        if Path(target) == manifest:
            raise OSError("manifest failed")
        if arrays_replaced:
            raise OSError("restore failed")
        original_replace(identity, source, target)
        arrays_replaced = True

    monkeypatch.setattr(
        StableDirectoryIdentity, "replace_entry", fail_manifest_and_restore
    )
    with pytest.raises(ArtifactStoreError, match="rollback") as caught:
        _write_publication_fixture(manifest, 2)
    assert isinstance(caught.value.__cause__, OSError)
    assert str(caught.value.__cause__) == "restore failed"
    assert str(caught.value.__cause__.__context__) == "manifest failed"
    backups = [path for path in tmp_path.iterdir() if path.name.startswith(".")]
    assert len(backups) == 1
    assert backups[0].read_bytes() == old_arrays
    assert backups[0].name in str(caught.value)


@pytest.mark.parametrize("failed_target", ["record.npz", "record"])
def test_post_replace_identity_failure_never_recovers_or_cleans(
    tmp_path, monkeypatch, failed_target
):
    manifest = tmp_path / "record"
    _write_publication_fixture(manifest, 1)
    original_replace = StableDirectoryIdentity.replace_entry
    original_unlink = StableDirectoryIdentity.unlink_entry
    rejected = False

    def reject_after_replace(identity, source, target):
        nonlocal rejected
        assert not rejected, "must not restore after identity rejection"
        original_replace(identity, source, target)
        if Path(target).name == failed_target:
            rejected = True
            raise FilesystemIdentityError("post-replace identity changed")

    def reject_cleanup(identity, path, *, missing_ok):
        assert not rejected, "must not clean after identity rejection"
        original_unlink(identity, path, missing_ok=missing_ok)

    monkeypatch.setattr(StableDirectoryIdentity, "replace_entry", reject_after_replace)
    monkeypatch.setattr(StableDirectoryIdentity, "unlink_entry", reject_cleanup)
    with pytest.raises(FilesystemIdentityError, match="identity changed"):
        _write_publication_fixture(manifest, 2)
    assert rejected


def test_successful_artifact_overwrite_keeps_public_names(tmp_path):
    manifest = tmp_path / "record"
    _write_publication_fixture(manifest, 1)
    _write_publication_fixture(manifest, 2)
    payload, arrays = read_json_npz_artifact(
        manifest, expected_artifact_type="test.record"
    )
    assert payload == {"epoch": 2}
    np.testing.assert_array_equal(arrays["loss"], [0.0, 1.0])
    assert {path.name for path in tmp_path.iterdir()} == {"record", "record.npz"}


def test_cleanup_failure_does_not_mask_manifest_error(tmp_path, monkeypatch):
    manifest = tmp_path / "record"
    _write_publication_fixture(manifest, 1)
    original_replace = StableDirectoryIdentity.replace_entry
    publication_error = OSError("manifest failed")

    def fail_manifest(identity, source, target):
        if Path(target) == manifest:
            raise publication_error
        original_replace(identity, source, target)

    def fail_cleanup(_identity, _path, *, missing_ok):
        raise OSError("cleanup failed")

    monkeypatch.setattr(StableDirectoryIdentity, "replace_entry", fail_manifest)
    monkeypatch.setattr(StableDirectoryIdentity, "unlink_entry", fail_cleanup)
    with pytest.raises(OSError, match="manifest failed") as caught:
        _write_publication_fixture(manifest, 2)
    assert caught.value is publication_error
    assert any("cleanup failed" in note for note in caught.value.__notes__)
    payload, _arrays = read_json_npz_artifact(
        manifest, expected_artifact_type="test.record"
    )
    assert payload == {"epoch": 1}


@pytest.mark.platform_contract
@pytest.mark.parametrize("link_kind", ["hardlink", "symlink"])
def test_artifact_overwrite_rejects_linked_old_numeric_payload(tmp_path, link_kind):
    store = tmp_path / "store"
    store.mkdir()
    manifest = store / "record"
    _write_publication_fixture(manifest, 1)
    arrays_path = store / "record.npz"
    outside = tmp_path / "outside.npz"
    old_arrays = arrays_path.read_bytes()
    if link_kind == "hardlink":
        os.link(arrays_path, outside)
    else:
        arrays_path.replace(outside)
        try:
            arrays_path.symlink_to(outside)
        except OSError as exc:
            pytest.skip(f"Native symbolic link creation unavailable: {exc}")
    with pytest.raises(FilesystemIdentityError):
        _write_publication_fixture(manifest, 2)
    assert outside.read_bytes() == old_arrays


def test_artifact_backup_leaf_is_exclusive(tmp_path, monkeypatch):
    manifest = tmp_path / "record"
    _write_publication_fixture(manifest, 1)
    old_arrays = (tmp_path / "record.npz").read_bytes()
    occupied = tmp_path / "occupied-backup"
    occupied.write_bytes(b"do not overwrite")
    temporary_paths = iter(
        [tmp_path / "new-arrays", tmp_path / "new-manifest", occupied]
    )
    monkeypatch.setattr(
        artifact_store_module, "_temporary_path", lambda _: next(temporary_paths)
    )
    with pytest.raises(FilesystemIdentityError, match="temporary entry"):
        _write_publication_fixture(manifest, 2)
    assert occupied.read_bytes() == b"do not overwrite"
    assert (tmp_path / "record.npz").read_bytes() == old_arrays


@pytest.mark.platform_contract
def test_artifact_backup_and_restore_support_native_long_paths(tmp_path, monkeypatch):
    directory = tmp_path / ("d" * (240 - len(str(tmp_path)) - 1))
    directory.mkdir()
    manifest = directory / "record"
    _write_publication_fixture(manifest, 1)
    original_replace = StableDirectoryIdentity.replace_entry

    def fail_manifest(identity, source, target):
        if Path(target) == manifest:
            raise OSError("manifest failed")
        original_replace(identity, source, target)

    monkeypatch.setattr(StableDirectoryIdentity, "replace_entry", fail_manifest)
    with pytest.raises(OSError, match="manifest failed"):
        _write_publication_fixture(manifest, 2)
    payload, _arrays = read_json_npz_artifact(
        manifest, expected_artifact_type="test.record"
    )
    assert payload == {"epoch": 1}
    assert {path.name for path in directory.iterdir()} == {"record", "record.npz"}


@pytest.mark.platform_contract
@pytest.mark.parametrize("relative", [False, True])
def test_checkpoint_round_trip_when_atomic_temporary_crosses_windows_max_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative: bool,
) -> None:
    # The handoff output directory fits MAX_PATH, but the private atomic suffix
    # makes the temporary checkpoint exceed it. Exercise actual native IO.
    directory = tmp_path / ("d" * (225 - len(str(tmp_path)) - 1))
    directory.mkdir()
    monkeypatch.chdir(tmp_path)
    target = directory / "best_val_accuracy_model"
    if relative:
        target = target.relative_to(tmp_path)
    assert len(str(target.absolute())) < 260
    assert len(str(artifact_store_module._temporary_path(target).absolute())) > 260
    state = {"weight": torch.Tensor([1.0, 2.0])}

    save_model_state_dict(state, target)
    loaded = load_model_state_dict(target)

    assert loaded["weight"].equal(state["weight"])
    assert {entry.name for entry in directory.iterdir()} == {target.name}

    # A longer published leaf also exercises the native read path, not just
    # creation of a long temporary followed by publication to a short target.
    long_target = target.with_name("model-" + "x" * 48)
    assert len(str(long_target.absolute())) > 260
    save_model_state_dict(state, long_target)
    assert load_model_state_dict(long_target)["weight"].equal(state["weight"])

    # Failed serialization must clean up the long private temporary and keep
    # the previously published checkpoint unchanged.
    with (
        patch.object(
            artifact_store_module.torch, "save", side_effect=OSError("write failed")
        ),
        pytest.raises(OSError, match="write failed"),
    ):
        save_model_state_dict({"weight": torch.Tensor([3.0])}, target)
    assert load_model_state_dict(target)["weight"].equal(state["weight"])
    assert {entry.name for entry in directory.iterdir()} == {
        target.name,
        long_target.name,
    }


def test_artifact_write_revalidates_before_opening_replaced_directory(
    tmp_path: Path,
) -> None:
    identity = _ReplacingDirectoryIdentity()

    with pytest.raises(FilesystemIdentityError, match="identity changed"):
        write_json_npz_artifact(
            tmp_path / "record",
            artifact_type="test.artifact",
            payload={},
            arrays={"values": np.array([1.0])},
            directory_identity=identity,  # type: ignore[arg-type]
        )

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("supports_option", [True, False])
def test_numeric_archive_contains_only_reviewed_arrays(
    tmp_path: Path, monkeypatch, supports_option: bool
) -> None:
    save = np.savez_compressed

    def modern(file, *, allow_pickle, **arrays):
        assert allow_pickle is False
        save(file, **arrays)

    def old(file, **arrays):
        # NumPy 2.0 and 2.1 interpret every keyword as an array name.
        assert set(arrays) == {"values"}
        save(file, **arrays)

    monkeypatch.setattr(np, "savez_compressed", modern if supports_option else old)
    write_json_npz_artifact(
        tmp_path / "record",
        artifact_type="test.artifact",
        payload={},
        arrays={"values": np.array([2.0])},
    )
    with np.load(tmp_path / "record.npz", allow_pickle=False) as restored:
        assert restored.files == ["values"]
        np.testing.assert_array_equal(restored["values"], [2.0])


@pytest.mark.parametrize("key", ["allow_pickle", "file"])
def test_artifact_writer_rejects_numpy_control_key(tmp_path: Path, key: str) -> None:
    manifest = tmp_path / "record"

    with pytest.raises(ArtifactStoreError, match="Invalid artifact array name"):
        write_json_npz_artifact(
            manifest,
            artifact_type="test.artifact",
            payload={},
            arrays={
                key: np.array([1.0]),
                "values": np.array([2.0]),
            },
        )

    assert not manifest.exists()
    assert not manifest.with_name("record.npz").exists()


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "posix", reason="POSIX no-follow artifact contract")
def test_artifact_manifest_symlink_is_rejected(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    manifest = store / "record"
    write_json_npz_artifact(
        manifest,
        artifact_type="test.artifact",
        payload={"value": 1},
        arrays={"values": np.array([1.0])},
    )
    outside_manifest = tmp_path / "outside-manifest.json"
    manifest.replace(outside_manifest)
    manifest.symlink_to(outside_manifest)

    with pytest.raises(FilesystemIdentityError, match="regular artifact file"):
        read_json_npz_artifact(
            manifest,
            expected_artifact_type="test.artifact",
        )


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "posix", reason="POSIX no-follow artifact contract")
def test_artifact_numeric_payload_symlink_is_rejected(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    manifest = store / "record"
    arrays_path = store / "record.npz"
    write_json_npz_artifact(
        manifest,
        artifact_type="test.artifact",
        payload={"value": 1},
        arrays={"values": np.array([1.0])},
        arrays_filename=arrays_path.name,
    )
    outside_arrays = tmp_path / "outside-arrays.npz"
    arrays_path.replace(outside_arrays)
    arrays_path.symlink_to(outside_arrays)

    with pytest.raises(FilesystemIdentityError, match="regular artifact file"):
        read_json_npz_artifact(
            manifest,
            expected_artifact_type="test.artifact",
        )


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "posix", reason="POSIX no-follow artifact contract")
def test_artifact_manifest_hardlink_is_rejected(tmp_path: Path) -> None:
    manifest = tmp_path / "record"
    write_json_npz_artifact(
        manifest,
        artifact_type="test.artifact",
        payload={"value": 1},
        arrays={"values": np.array([1.0])},
    )
    os.link(manifest, tmp_path / "manifest-alias")

    with pytest.raises(FilesystemIdentityError, match="multiple hard links"):
        read_json_npz_artifact(
            manifest,
            expected_artifact_type="test.artifact",
        )


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "posix", reason="POSIX no-follow artifact contract")
def test_artifact_numeric_payload_hardlink_is_rejected(tmp_path: Path) -> None:
    manifest = tmp_path / "record"
    arrays_path = tmp_path / "record.npz"
    write_json_npz_artifact(
        manifest,
        artifact_type="test.artifact",
        payload={"value": 1},
        arrays={"values": np.array([1.0])},
        arrays_filename=arrays_path.name,
    )
    os.link(arrays_path, tmp_path / "arrays-alias.npz")

    with pytest.raises(FilesystemIdentityError, match="multiple hard links"):
        read_json_npz_artifact(
            manifest,
            expected_artifact_type="test.artifact",
        )


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "posix", reason="POSIX no-follow artifact contract")
def test_artifact_write_does_not_follow_existing_temporary_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / "outside"
    outside.write_bytes(b"must remain unchanged")
    malicious_temp = tmp_path / "arrays-temp"
    malicious_temp.symlink_to(outside)
    temporary_paths = iter([malicious_temp, tmp_path / "manifest-temp"])
    monkeypatch.setattr(
        artifact_store_module,
        "_temporary_path",
        lambda _target: next(temporary_paths),
    )

    with pytest.raises(FilesystemIdentityError, match="temporary entry"):
        write_json_npz_artifact(
            tmp_path / "record",
            artifact_type="test.artifact",
            payload={},
            arrays={"values": np.array([1.0])},
        )

    assert outside.read_bytes() == b"must remain unchanged"


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "posix", reason="POSIX no-follow artifact contract")
def test_model_checkpoint_symlink_is_rejected(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    outside_checkpoint = tmp_path / "outside-checkpoint"
    outside_checkpoint.write_bytes(b"must not be opened through a symlink")
    checkpoint = store / "model"
    checkpoint.symlink_to(outside_checkpoint)

    with pytest.raises(FilesystemIdentityError, match="regular artifact file"):
        load_model_state_dict(checkpoint)


@pytest.mark.platform_contract
def test_model_checkpoint_hardlink_is_rejected(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    outside_checkpoint = tmp_path / "outside-checkpoint"
    outside_checkpoint.write_bytes(b"must not be opened through a hard link")
    checkpoint = store / "model"
    os.link(outside_checkpoint, checkpoint)

    with pytest.raises(FilesystemIdentityError, match="multiple hard links"):
        load_model_state_dict(checkpoint)


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "posix", reason="POSIX no-follow artifact contract")
def test_model_checkpoint_non_regular_file_is_rejected(tmp_path: Path) -> None:
    checkpoint = tmp_path / "model"
    assert hasattr(os, "mkfifo")
    os.mkfifo(checkpoint)

    with pytest.raises(FilesystemIdentityError, match="regular artifact file"):
        load_model_state_dict(checkpoint)


def test_eval_record_uses_versioned_json_and_non_pickle_npz(tmp_path: Path) -> None:
    label = np.array([0, 1], dtype=np.int64)
    output = np.array([[0.9, 0.1], [0.2, 0.8]], dtype=np.float32)
    record = EvalRecord(label, output, {}, {}, {}, {}, {})

    record.export(str(tmp_path))

    manifest, arrays = _read_manifest(tmp_path / "eval", "arrays")
    assert manifest["artifact_store_schema_version"] == 1
    assert manifest["artifact_type"] == "xbrainlab.evaluation_record"
    assert arrays["file"] == "eval.npz"
    with np.load(tmp_path / "eval.npz", allow_pickle=False) as archive:
        assert set(archive.files) == {"label", "output"}
        assert all(not archive[name].dtype.hasobject for name in archive.files)

    loaded = EvalRecord.load(str(tmp_path))
    assert loaded is not None
    np.testing.assert_array_equal(loaded.label, label)
    np.testing.assert_array_equal(loaded.output, output)


def test_eval_record_rejects_object_array_npz_without_pickle(
    tmp_path: Path,
) -> None:
    record = EvalRecord(
        np.array([0], dtype=np.int64),
        np.array([[1.0]], dtype=np.float32),
        {},
        {},
        {},
        {},
        {},
    )
    record.export(str(tmp_path))
    arrays_path = tmp_path / "eval.npz"
    np.savez(
        arrays_path,
        label=np.array([object()], dtype=object),
        output=np.array([[1.0]], dtype=np.float32),
    )
    manifest, arrays = _read_manifest(tmp_path / "eval", "arrays")
    arrays["sha256"] = hashlib.sha256(arrays_path.read_bytes()).hexdigest()
    (tmp_path / "eval").write_text(
        json.dumps(manifest),
        encoding="utf-8",
    )

    assert EvalRecord.load(str(tmp_path)) is None


def test_legacy_eval_artifact_is_rejected_without_deserialization(
    tmp_path: Path,
) -> None:
    torch.save(
        {
            "label": np.array([0]),
            "output": np.array([[1.0]]),
            "gradient": {},
        },
        tmp_path / "eval",
    )

    with (
        patch("torch.load", side_effect=AssertionError("must not deserialize")),
        pytest.raises(
            RuntimeError,
            match=r"(?i)unsupported legacy evaluation record.*start a new evaluation",
        ),
    ):
        EvalRecord.load(str(tmp_path))


def test_training_record_round_trip_uses_safe_store_and_state_dicts(
    tmp_path: Path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
) -> None:
    seed = set_seed(42)
    model = model_holder.get_model({})
    model_identity = {
        "model_id": "braindecode.eegnet",
        "provider": "braindecode",
        "source_revision": "braindecode==1.6.1",
    }
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(
            0,
            dataset,
            model,
            training_option,
            seed,
            model_identity=model_identity,
        )
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)
    record.update_train({RecordKey.LOSS: 0.5, RecordKey.ACC: 75.0})
    record.update_validation({RecordKey.LOSS: 0.6, RecordKey.ACC: 70.0})
    record.step()

    record.export_checkpoint()

    manifest, payload = _read_manifest(tmp_path / "record", "payload")
    assert manifest["artifact_store_schema_version"] == 1
    assert manifest["artifact_type"] == "xbrainlab.training_record"
    assert payload["model_identity"] == model_identity
    with np.load(tmp_path / "record.npz", allow_pickle=False) as archive:
        assert archive.files
        assert all(not archive[name].dtype.hasobject for name in archive.files)
    for checkpoint in (
        tmp_path / "Epoch-1-model",
        tmp_path / "best_val_loss_model",
        tmp_path / "best_val_accuracy_model",
    ):
        state = torch.load(checkpoint, map_location="cpu", weights_only=True)
        assert isinstance(state, dict)
        assert state
        assert all(isinstance(value, torch.Tensor) for value in state.values())

    with patch.object(TrainRecord, "init_dir"):
        loaded = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
            model_identity=model_identity,
        )
    loaded.target_path = str(tmp_path)
    loaded._artifact_io_path = str(tmp_path)
    loaded.load()
    assert loaded.seed == 42
    assert loaded.epoch == 1
    assert loaded.train[RecordKey.LOSS] == [0.5]
    assert loaded.val[RecordKey.ACC] == [70.0]
    assert loaded.model_identity == model_identity


def _class_weighting_payload(
    epoch_dataset,
    *,
    mode: str,
) -> tuple[dict[str, object], dict[str, object]]:
    class_map = epoch_dataset.get_epoch_data().get_label_map()
    class_order = sorted(class_map)
    class_names = [class_map[index] for index in class_order]
    counts = [5] * len(class_order)
    fingerprint = class_map_fingerprint(class_map)
    if mode in {"off", "balanced"}:
        requested: dict[str, object] = {
            "mode": mode,
            "custom_class_weights": {},
            "class_map_fingerprint": fingerprint,
        }
        weights = [1.0] * len(class_order)
    else:
        custom = {name: index + 1.0 for index, name in enumerate(class_names)}
        requested = {
            "mode": "custom",
            "custom_class_weights": custom,
            "class_map_fingerprint": fingerprint,
        }
        weights = [custom[name] for name in class_names]
    return requested, {
        "class_names": class_names,
        "class_order": class_order,
        "class_counts": counts,
        "weights": weights,
    }


@pytest.mark.parametrize("mode", ["off", "balanced", "custom"])
def test_training_record_v3_weighting_round_trip_is_lossless(
    tmp_path: Path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
    mode: str,
) -> None:
    requested, resolved = _class_weighting_payload(dataset, mode=mode)
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            1,
            class_weighting_requested=requested,
            class_weighting_resolution=resolved,
        )
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)
    record.export_checkpoint()

    _manifest, payload = _read_manifest(tmp_path / "record", "payload")
    assert payload["record_schema_version"] == 3
    assert payload["class_weighting"] == {
        "requested": requested,
        "resolved": resolved,
    }
    assert payload["early_stopping"] == {
        "enabled": False,
        "patience": 3,
        "min_delta": 0.0,
        "stopped_early": False,
        "best_value": None,
        "best_epoch": None,
        "consecutive_non_improvements": 0,
        "stop_epoch": None,
    }

    with patch.object(TrainRecord, "init_dir"):
        loaded = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
        )
    loaded.target_path = str(tmp_path)
    loaded._artifact_io_path = str(tmp_path)
    loaded.load()

    assert loaded.class_weighting == {
        "requested": requested,
        "resolved": resolved,
    }
    if mode == "off":
        assert loaded.criterion.weight is None
    else:
        assert loaded.criterion.weight is not None
        assert loaded.criterion.weight.tolist() == pytest.approx(resolved["weights"])


@pytest.mark.parametrize("patience,min_delta", [(7, 0.25), (1, 0.0)])
def test_disabled_early_stopping_retains_custom_settings_through_artifact_reload(
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
    patience,
    min_delta,
):
    training_option.early_stopping_patience = patience
    training_option.early_stopping_min_delta = min_delta
    training_option.validate()
    record = TrainRecord(0, dataset, model_holder.get_model({}), training_option, 17)
    record.update_train({RecordKey.LOSS: 0.75})
    record.step()
    record.export_checkpoint()

    with patch.object(TrainRecord, "init_dir"):
        restored = TrainRecord(
            0, dataset, model_holder.get_model({}), training_option, 0
        )
    restored.target_path = record.target_path
    restored._artifact_io_path = record._artifact_io_path
    restored.load()

    assert restored.epoch == 1
    assert restored.seed == 17
    assert restored.train[RecordKey.LOSS] == [0.75]
    assert restored.early_stopping == record.early_stopping
    assert restored.early_stopping["patience"] == patience
    assert restored.early_stopping["min_delta"] == min_delta


@pytest.mark.parametrize(
    "field,value",
    [
        ("patience", 0),
        ("patience", True),
        ("min_delta", -0.1),
        ("min_delta", True),
        ("stopped_early", True),
        ("best_value", 0.5),
        ("best_epoch", 1),
        ("consecutive_non_improvements", 1),
        ("stop_epoch", 1),
    ],
)
def test_disabled_early_stopping_rejects_invalid_settings_and_active_state(
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
    field,
    value,
):
    record = TrainRecord(0, dataset, model_holder.get_model({}), training_option, 17)
    record.update_train({RecordKey.LOSS: 0.75})
    record.step()
    record.export_checkpoint()
    assert record.target_path is not None
    manifest_path = Path(record.target_path) / "record"
    manifest, payload = _read_manifest(manifest_path, "payload")
    early_stopping = payload["early_stopping"]
    assert isinstance(early_stopping, dict)
    early_stopping[field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with patch.object(TrainRecord, "init_dir"):
        restored = TrainRecord(
            0, dataset, model_holder.get_model({}), training_option, 0
        )
    restored.target_path = record.target_path
    restored._artifact_io_path = record._artifact_io_path
    restored.load()

    assert restored.epoch == 0
    assert restored.seed == 0
    assert restored.train[RecordKey.LOSS] == []
    assert restored.early_stopping["enabled"] is False
    assert restored.early_stopping["best_epoch"] is None


def test_training_record_v2_migrates_early_stopping_to_disabled(
    tmp_path: Path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
) -> None:
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(0, dataset, model_holder.get_model({}), training_option, 1)
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)
    record.export_checkpoint()
    manifest_path = tmp_path / "record"
    manifest, payload = _read_manifest(manifest_path, "payload")
    payload["record_schema_version"] = 2
    del payload["early_stopping"]
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    with patch.object(TrainRecord, "init_dir"):
        restored = TrainRecord(
            0, dataset, model_holder.get_model({}), training_option, 1
        )
    restored.target_path = str(tmp_path)
    restored._artifact_io_path = str(tmp_path)
    restored.load()

    assert restored.early_stopping["enabled"] is False
    assert restored.early_stopping["stopped_early"] is False


@pytest.mark.parametrize(
    "mutate",
    [
        lambda weighting: weighting["requested"].pop("mode"),
        lambda weighting: weighting["resolved"].pop("weights"),
        lambda weighting: weighting["resolved"]["weights"].__setitem__(0, float("nan")),
        lambda weighting: weighting["resolved"]["weights"].__setitem__(0, -1.0),
        lambda weighting: weighting["resolved"]["class_counts"].__setitem__(0, -1),
        lambda weighting: weighting["resolved"]["weights"].append(1.0),
        lambda weighting: weighting["resolved"]["class_names"].__setitem__(
            0, "renamed"
        ),
        lambda weighting: weighting["requested"]["custom_class_weights"].__setitem__(
            " C1 ",
            weighting["requested"]["custom_class_weights"].pop("C1"),
        ),
    ],
)
def test_training_record_v2_rejects_weighting_mutations_without_partial_load(
    tmp_path: Path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
    mutate,
) -> None:
    requested, resolved = _class_weighting_payload(dataset, mode="custom")
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            1,
            class_weighting_requested=requested,
            class_weighting_resolution=resolved,
        )
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)
    record.export_checkpoint()
    manifest_path = tmp_path / "record"
    manifest, payload = _read_manifest(manifest_path, "payload")
    class_weighting = payload["class_weighting"]
    assert isinstance(class_weighting, dict)
    mutate(class_weighting)
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    with patch.object(TrainRecord, "init_dir"):
        restored = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
        )
    restored.target_path = str(tmp_path)
    restored._artifact_io_path = str(tmp_path)
    before = copy.deepcopy(restored.class_weighting)
    # Non-standard JSON NaN is rejected by the safe store before the v2 schema
    # parser; all other mutations reach its fail-closed validator.
    with suppress(RuntimeError):
        restored.load()

    assert restored.class_weighting == before


def test_training_record_v1_migrates_to_explicit_off_weighting(
    tmp_path: Path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
) -> None:
    requested, resolved = _class_weighting_payload(dataset, mode="custom")
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            1,
            class_weighting_requested=requested,
            class_weighting_resolution=resolved,
        )
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)
    record.export_checkpoint()
    manifest_path = tmp_path / "record"
    manifest, payload = _read_manifest(manifest_path, "payload")
    payload["record_schema_version"] = 1
    del payload["class_weighting"]
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    with patch.object(TrainRecord, "init_dir"):
        restored = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
        )
    restored.target_path = str(tmp_path)
    restored._artifact_io_path = str(tmp_path)
    restored.load()

    assert restored.class_weighting == {
        "requested": {
            "mode": "off",
            "custom_class_weights": {},
            "class_map_fingerprint": None,
        },
        "resolved": {
            "class_names": [],
            "class_order": [],
            "class_counts": [],
            "weights": [],
        },
    }


def test_training_record_rejects_v2_weighting_downgraded_only_by_schema_number(
    tmp_path: Path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
) -> None:
    requested, resolved = _class_weighting_payload(dataset, mode="custom")
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            1,
            class_weighting_requested=requested,
            class_weighting_resolution=resolved,
        )
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)
    record.export_checkpoint()

    manifest_path = tmp_path / "record"
    manifest, payload = _read_manifest(manifest_path, "payload")
    payload["record_schema_version"] = 1
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    with patch.object(TrainRecord, "init_dir"):
        restored = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
        )
    restored.target_path = str(tmp_path)
    restored._artifact_io_path = str(tmp_path)
    before = copy.deepcopy(restored.class_weighting)

    with pytest.raises(ArtifactStoreError, match=r"v1.*class-weighting"):
        restored.load()

    assert restored.class_weighting == before


def test_training_record_rejects_different_provider_identity(
    tmp_path: Path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
) -> None:
    upstream_identity = {
        "model_id": "braindecode.eegnet",
        "provider": "braindecode",
        "source_revision": "braindecode==1.6.1",
    }
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
            model_identity=upstream_identity,
        )
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)
    record.export_checkpoint()

    with patch.object(TrainRecord, "init_dir"):
        recovery = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
            model_identity={
                "model_id": "legacy.braindecode.eegnet",
                "provider": "legacy-braindecode",
                "source_revision": "braindecode==1.6.1+xbrainlab-reviewed",
            },
        )
    recovery.target_path = str(tmp_path)
    recovery._artifact_io_path = str(tmp_path)

    with pytest.raises(RuntimeError, match="model identity does not match"):
        recovery.load()


def test_training_record_does_not_assign_provider_to_identityless_artifact(
    tmp_path: Path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
) -> None:
    with patch.object(TrainRecord, "init_dir"):
        unknown = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
        )
    unknown.target_path = str(tmp_path)
    unknown._artifact_io_path = str(tmp_path)
    unknown.export_checkpoint()

    with patch.object(TrainRecord, "init_dir"):
        recovery = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
            model_identity={
                "model_id": "legacy.braindecode.eegnet",
                "provider": "legacy-braindecode",
                "source_revision": "braindecode==1.6.1+xbrainlab-reviewed",
            },
        )
    recovery.target_path = str(tmp_path)
    recovery._artifact_io_path = str(tmp_path)

    with pytest.raises(RuntimeError, match="no model provider identity"):
        recovery.load()


def test_training_record_rejects_malformed_provider_identity(
    tmp_path: Path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
) -> None:
    model_identity = {
        "model_id": "braindecode.eegnet",
        "provider": "braindecode",
        "source_revision": "braindecode==1.6.1",
    }
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
            model_identity=model_identity,
        )
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)
    record.export_checkpoint()
    manifest_path = tmp_path / "record"
    manifest, payload = _read_manifest(manifest_path, "payload")
    payload["model_identity"] = {"provider": "braindecode"}
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    with patch.object(TrainRecord, "init_dir"):
        restored = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
            model_identity=model_identity,
        )
    restored.target_path = str(tmp_path)
    restored._artifact_io_path = str(tmp_path)

    with pytest.raises(RuntimeError, match="model identity is malformed"):
        restored.load()


def test_legacy_training_record_is_rejected_without_deserialization(
    tmp_path: Path,
    dataset,  # noqa: F811
    training_option,  # noqa: F811
    model_holder,  # noqa: F811
) -> None:
    torch.save(
        {
            "train": {},
            "val": {},
            "best_record": {},
            "seed": 1,
        },
        tmp_path / "record",
    )
    with patch.object(TrainRecord, "init_dir"):
        record = TrainRecord(
            0,
            dataset,
            model_holder.get_model({}),
            training_option,
            0,
        )
    record.target_path = str(tmp_path)
    record._artifact_io_path = str(tmp_path)

    with (
        patch("torch.load", side_effect=AssertionError("must not deserialize")),
        pytest.raises(
            RuntimeError,
            match=r"(?i)unsupported legacy training record.*start a new training run",
        ),
    ):
        record.load()


def test_product_source_requires_weights_only_true() -> None:
    repo_root = Path(__file__).resolve().parents[5]
    forbidden = re.compile(r"weights_only\s*=\s*False")
    violations: list[str] = []
    unsafe_loads: list[str] = []
    for path in sorted((repo_root / "XBrainLab").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        relative_path = str(path.relative_to(repo_root))
        if forbidden.search(source):
            violations.append(relative_path)
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "torch"
                and node.func.attr == "load"
            ):
                continue
            weights_only = next(
                (
                    keyword.value
                    for keyword in node.keywords
                    if keyword.arg == "weights_only"
                ),
                None,
            )
            if not (
                isinstance(weights_only, ast.Constant) and weights_only.value is True
            ):
                unsafe_loads.append(f"{relative_path}:{node.lineno}")

    assert violations == []
    assert unsafe_loads == []
