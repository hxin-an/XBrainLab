from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from XBrainLab.llm.core import model_catalog
from XBrainLab.llm.core.model_catalog import (
    MAX_SINGLE_MODEL_DOWNLOAD_GB,
    MAX_TOTAL_MODEL_CACHE_GB,
    MIN_DISK_FREE_AFTER_DOWNLOAD_GB,
    CacheInspectionError,
    LocalModelSpec,
    allowed_local_model_ids,
    cache_usage_bytes,
    default_local_model_id,
    disallowed_cache_candidates,
    inspect_model_download_consumption,
    local_model_policy_error,
    local_model_spec,
    model_cache_complete,
    plan_model_download,
)

PRIMARY_MODEL_ID = "ibm-granite/granite-4.0-micro"
PRIMARY_MODEL_REVISION = (
    "56111ae135df9c53a78c99028e7bc24035a9e979"  # pragma: allowlist secret
)
LOWER_MEMORY_MODEL_ID = "ibm-granite/granite-3.3-2b-instruct"
LOWER_MEMORY_MODEL_REVISION = (
    "707f574c62054322f6b5b04b6d075f0a8f05e0f0"  # pragma: allowlist secret
)
RETIRED_MODEL_IDS = (
    "microsoft/Phi-4-mini-instruct",
    "microsoft/Phi-3.5-mini-instruct",
)
VALID_TEST_WEIGHT_BYTES = 1024


def test_pinned_embedding_is_downloadable_but_not_a_generation_model(
    tmp_path: Path,
) -> None:
    from XBrainLab.llm.rag.config import RAGConfig

    model_id = RAGConfig.EMBEDDING_MODEL
    assert model_id not in allowed_local_model_ids()
    assert local_model_spec(model_id) is None
    assert local_model_policy_error(model_id) is not None
    plan = plan_model_download(model_id, str(tmp_path / "rag models"))
    assert plan.ok, plan.message
    assert plan.estimated_download_bytes == 100_000_000


@pytest.fixture
def small_weight_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scale only opted-in artifact tests, retaining the real completeness checks."""
    monkeypatch.setattr(
        model_catalog, "MIN_MODEL_WEIGHT_BYTES", VALID_TEST_WEIGHT_BYTES
    )


def test_cache_usage_scan_is_bounded_and_interruptible(tmp_path: Path) -> None:
    cache_dir = tmp_path / "models"
    cache_dir.mkdir()
    for index in range(3):
        (cache_dir / f"entry-{index}.bin").write_bytes(b"x")

    with pytest.raises(CacheInspectionError, match="entry limit"):
        cache_usage_bytes(str(cache_dir), max_entries=2)

    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(CacheInspectionError, match="cancelled"):
        cache_usage_bytes(str(cache_dir), cancel_event=cancelled)

    with pytest.raises(CacheInspectionError, match="deadline"):
        cache_usage_bytes(str(cache_dir), deadline=time.monotonic() - 1.0)


def _write_hardlinked_cache(tmp_path: Path) -> tuple[Path, Path, Path]:
    cache_dir = tmp_path / "models"
    nested = cache_dir / "nested"
    nested.mkdir(parents=True)
    payload = nested / "weights.bin"
    payload.write_bytes(b"12345")
    try:
        hardlink = cache_dir / "weights-hardlink.bin"
        os.link(payload, hardlink)
    except OSError as exc:  # pragma: no cover - platform privilege boundary
        pytest.skip(f"Hardlinks unavailable: {type(exc).__name__}")

    assert os.path.samefile(payload, hardlink)
    return cache_dir, payload, hardlink


def test_cache_usage_scan_preserves_normal_hardlink_aware_sizing(
    tmp_path: Path,
) -> None:
    cache_dir, _, _ = _write_hardlinked_cache(tmp_path)

    assert cache_usage_bytes(str(cache_dir)) == 5


def test_cache_usage_scan_handles_unreliable_windows_hardlink_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir, _, _ = _write_hardlinked_cache(tmp_path)

    original_scandir = os.scandir
    fake_inodes: dict[str, int] = {}

    class WindowsLikeDirEntry:
        def __init__(self, entry) -> None:
            self._entry = entry
            self.path = entry.path

        def stat(self, *, follow_symlinks: bool = True):
            entry_stat = self._entry.stat(follow_symlinks=follow_symlinks)
            if not self._entry.is_file(follow_symlinks=False):
                return entry_stat
            fake_inode = fake_inodes.setdefault(self.path, len(fake_inodes) + 1)
            return SimpleNamespace(
                st_mode=entry_stat.st_mode,
                st_size=entry_stat.st_size,
                st_dev=entry_stat.st_dev,
                st_ino=fake_inode,
                st_nlink=1,
            )

    class WindowsLikeScandir:
        def __init__(self, directory) -> None:
            self._entries = original_scandir(directory)

        def __enter__(self):
            self._entries.__enter__()
            return self

        def __exit__(self, *args):
            return self._entries.__exit__(*args)

        def __iter__(self):
            return (WindowsLikeDirEntry(entry) for entry in self._entries)

    monkeypatch.setattr(model_catalog.os, "scandir", WindowsLikeScandir)
    monkeypatch.setattr(
        model_catalog,
        "_requires_samefile_hardlink_fallback",
        lambda: True,
        raising=False,
    )

    assert cache_usage_bytes(str(cache_dir)) == 5


def _write_complete_project_cache(model_root: Path) -> None:
    model_root.mkdir(parents=True)
    (model_root / "config.json").write_text("{}", encoding="utf-8")
    (model_root / "tokenizer_config.json").write_text("{}", encoding="utf-8")
    (model_root / "model.safetensors").write_bytes(b"x" * VALID_TEST_WEIGHT_BYTES)


def _write_complete_hf_cache(
    cache_dir: Path,
    repo_id: str,
    *,
    revision: str = PRIMARY_MODEL_REVISION,
    create_blobs: bool = False,
    create_main_ref: bool = False,
    weight_bytes: int = VALID_TEST_WEIGHT_BYTES,
) -> Path:
    model_root = cache_dir / f"models--{repo_id.replace('/', '--')}"
    snapshot = model_root / "snapshots" / revision
    snapshot.mkdir(parents=True)
    if create_blobs:
        blobs = model_root / "blobs"
        blobs.mkdir()
        (blobs / "config-blob").write_text("{}", encoding="utf-8")
    if create_main_ref:
        refs = model_root / "refs"
        refs.mkdir()
        (refs / "main").write_text(revision, encoding="utf-8")
    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    (snapshot / "tokenizer_config.json").write_text("{}", encoding="utf-8")
    (snapshot / "model.safetensors").write_bytes(b"x" * weight_bytes)
    return model_root


def test_catalog_excludes_chinese_model_providers():
    allowed = allowed_local_model_ids()
    assert default_local_model_id() == PRIMARY_MODEL_ID
    assert all("Qwen" not in model_id for model_id in allowed)
    assert local_model_policy_error("Qwen/Qwen2.5-7B-Instruct") is not None
    deepseek_error = local_model_policy_error("deepseek-ai/deepseek-llm-7b-chat")
    assert deepseek_error is not None
    assert "Chinese model providers" in deepseek_error


def test_catalog_pins_supported_models_to_immutable_revisions() -> None:
    primary = local_model_spec(PRIMARY_MODEL_ID)
    lower_memory = local_model_spec(LOWER_MEMORY_MODEL_ID)

    assert primary is not None
    assert primary.revision == PRIMARY_MODEL_REVISION
    assert len(primary.revision) == 40
    assert lower_memory is not None
    assert lower_memory.revision == LOWER_MEMORY_MODEL_REVISION
    assert len(lower_memory.revision) == 40


def test_primary_granite_catalog_metadata_is_truthful() -> None:
    primary = local_model_spec(PRIMARY_MODEL_ID)

    assert allowed_local_model_ids()[0] == PRIMARY_MODEL_ID
    assert primary is not None
    assert primary.label == "Granite 4.0 Micro 3B (Recommended)"
    assert primary.provider == "IBM"
    assert primary.role == "primary"
    assert primary.license == "Apache-2.0"
    assert primary.parameters == "3B dense"
    assert primary.context_tokens == 131_072
    assert primary.runtime_context_tokens == 8_192
    assert primary.estimated_download_gb == pytest.approx(6.82)
    assert primary.estimated_download_gb < 10.0
    assert primary.estimated_vram_gb == pytest.approx(8.0)
    assert primary.quantization.startswith("BF16 safetensors")
    assert "trust_remote_code" not in {field.name for field in fields(LocalModelSpec)}
    assert primary.preferred_cuda_dtype == "bfloat16"
    assert primary.source_url == (
        "https://huggingface.co/ibm-granite/granite-4.0-micro"
    )


def test_lower_memory_granite_remains_selectable_without_becoming_fallback() -> None:
    lower_memory = local_model_spec(LOWER_MEMORY_MODEL_ID)

    assert lower_memory is not None
    assert lower_memory.label == "Granite 3.3 2B (Lower memory)"
    assert lower_memory.role == "lower-memory"
    assert lower_memory.parameters == "2.5B (2B class)"
    assert lower_memory.estimated_download_gb == pytest.approx(5.08)
    assert lower_memory.estimated_vram_gb == pytest.approx(6.0)


def test_product_catalog_contains_only_two_exact_granite_choices() -> None:
    assert allowed_local_model_ids() == [PRIMARY_MODEL_ID, LOWER_MEMORY_MODEL_ID]

    for model_id in RETIRED_MODEL_IDS:
        assert local_model_spec(model_id) is None
        message = local_model_policy_error(model_id)
        assert message is not None
        assert "no longer available" in message
        assert PRIMARY_MODEL_ID in message
        assert "not changed" in message


def test_download_preflight_allows_primary_under_limits(tmp_path: Path):
    result = plan_model_download(
        PRIMARY_MODEL_ID,
        str(tmp_path / "models"),
    )

    assert result.ok is True
    assert result.estimated_download_bytes < result.max_single_model_bytes
    assert result.projected_cache_bytes < result.max_total_cache_bytes


def test_download_preflight_fails_closed_when_disk_capacity_is_unknown(
    tmp_path: Path,
) -> None:
    with patch(
        "XBrainLab.llm.core.model_catalog.available_disk_bytes",
        return_value=0,
    ):
        result = plan_model_download(
            PRIMARY_MODEL_ID,
            str(tmp_path / "models"),
        )

    assert result.ok is False
    assert "could not be verified" in result.message


def test_download_preflight_preserves_disk_reserve_after_download(
    tmp_path: Path,
) -> None:
    with patch(
        "XBrainLab.llm.core.model_catalog.available_disk_bytes",
        return_value=10_000_000_000,
    ):
        result = plan_model_download(
            PRIMARY_MODEL_ID,
            str(tmp_path / "models"),
        )

    assert result.ok is False
    assert "free after the download" in result.message


@pytest.mark.parametrize(
    ("model_bytes", "total_bytes", "free_bytes", "expected_message"),
    [
        (
            int(MAX_SINGLE_MODEL_DOWNLOAD_GB * 1_000_000_000) + 1,
            int(MAX_SINGLE_MODEL_DOWNLOAD_GB * 1_000_000_000) + 1,
            10_000_000_000,
            "per-model cache limit",
        ),
        (
            1_000_000_000,
            int(MAX_TOTAL_MODEL_CACHE_GB * 1_000_000_000) + 1,
            10_000_000_000,
            "total cache limit",
        ),
        (
            1_000_000_000,
            1_000_000_000,
            int(MIN_DISK_FREE_AFTER_DOWNLOAD_GB * 1_000_000_000) - 1,
            "free disk reserve",
        ),
    ],
)
def test_inflight_consumption_inspection_enforces_actual_resource_limits(
    tmp_path: Path,
    model_bytes: int,
    total_bytes: int,
    free_bytes: int,
    expected_message: str,
) -> None:
    with (
        patch(
            "XBrainLab.llm.core.model_catalog._directory_size_bytes",
            return_value=model_bytes,
        ),
        patch(
            "XBrainLab.llm.core.model_catalog.cache_usage_bytes",
            return_value=total_bytes,
        ),
        patch(
            "XBrainLab.llm.core.model_catalog.available_disk_bytes",
            return_value=free_bytes,
        ),
    ):
        result = inspect_model_download_consumption(
            PRIMARY_MODEL_ID,
            str(tmp_path / "models"),
        )

    assert result.ok is False
    assert expected_message in result.public_message
    assert str(tmp_path) not in result.public_message
    assert "model_cache_bytes=" in result.diagnostic_message
    assert "total_cache_bytes=" in result.diagnostic_message
    assert "available_disk_bytes=" in result.diagnostic_message


def test_inflight_consumption_inspection_fails_closed_without_leaking_diagnostics(
    tmp_path: Path,
) -> None:
    sensitive = r"C:\Users\alice\.cache token=hf_secret"
    with patch(
        "XBrainLab.llm.core.model_catalog._directory_size_bytes",
        side_effect=CacheInspectionError(sensitive),
    ):
        result = inspect_model_download_consumption(
            PRIMARY_MODEL_ID,
            str(tmp_path / "models"),
        )

    assert result.ok is False
    assert sensitive not in result.public_message
    assert sensitive in result.diagnostic_message


@pytest.mark.usefixtures("small_weight_limit")
def test_download_preflight_allows_already_cached_model_without_increment(
    tmp_path: Path,
):
    cache_dir = tmp_path / "models"
    repo_id = PRIMARY_MODEL_ID
    cached_model = _write_complete_hf_cache(cache_dir, repo_id)

    result = plan_model_download(
        repo_id,
        str(cache_dir),
    )

    assert model_cache_complete(str(cache_dir), repo_id) is True
    assert cached_model.exists()
    assert result.ok is True
    assert result.estimated_download_bytes == 0
    assert result.projected_cache_bytes == result.current_cache_bytes
    assert "already cached" in result.message


@pytest.mark.usefixtures("small_weight_limit")
def test_windows_style_snapshot_does_not_require_blobs_or_symlinks(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "models"
    model_root = _write_complete_hf_cache(cache_dir, PRIMARY_MODEL_ID)

    assert not (model_root / "blobs").exists()
    assert model_cache_complete(str(cache_dir), PRIMARY_MODEL_ID) is True


@pytest.mark.usefixtures("small_weight_limit")
def test_pinned_snapshot_is_discoverable_by_huggingface_local_cache_lookup(
    tmp_path: Path,
) -> None:
    from huggingface_hub import try_to_load_from_cache

    cache_dir = tmp_path / "models"
    model_root = _write_complete_hf_cache(cache_dir, PRIMARY_MODEL_ID)

    cached_config = try_to_load_from_cache(
        PRIMARY_MODEL_ID,
        "config.json",
        cache_dir=cache_dir,
        revision=PRIMARY_MODEL_REVISION,
    )

    assert cached_config == str(
        model_root / "snapshots" / PRIMARY_MODEL_REVISION / "config.json"
    )


@pytest.mark.usefixtures("small_weight_limit")
def test_internal_hf_blob_symlinks_are_supported(tmp_path: Path) -> None:
    cache_dir = tmp_path / "models"
    model_root = cache_dir / f"models--{PRIMARY_MODEL_ID.replace('/', '--')}"
    snapshot = model_root / "snapshots" / PRIMARY_MODEL_REVISION
    blobs = model_root / "blobs"
    snapshot.mkdir(parents=True)
    blobs.mkdir()
    config_blob = blobs / "config"
    tokenizer_blob = blobs / "tokenizer"
    weight_blob = blobs / "weights"
    config_blob.write_text("{}", encoding="utf-8")
    tokenizer_blob.write_text("{}", encoding="utf-8")
    weight_blob.write_bytes(b"x" * VALID_TEST_WEIGHT_BYTES)
    try:
        (snapshot / "config.json").symlink_to(config_blob)
        (snapshot / "tokenizer_config.json").symlink_to(tokenizer_blob)
        (snapshot / "model.safetensors").symlink_to(weight_blob)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    assert model_cache_complete(str(cache_dir), PRIMARY_MODEL_ID) is True


@pytest.mark.usefixtures("small_weight_limit")
def test_sharded_weights(tmp_path: Path) -> None:
    # Keep room for the pinned revision and shard names on Windows.
    cache_dir = tmp_path
    snapshot = (
        cache_dir
        / f"models--{PRIMARY_MODEL_ID.replace('/', '--')}"
        / "snapshots"
        / PRIMARY_MODEL_REVISION
    )
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    (snapshot / "tokenizer_config.json").write_text("{}", encoding="utf-8")
    (snapshot / "model.safetensors.index.json").write_text(
        json.dumps(
            {
                "weight_map": {
                    "layer.0": "model-00001-of-00002.safetensors",
                    "layer.1": "model-00002-of-00002.safetensors",
                }
            }
        ),
        encoding="utf-8",
    )
    # A missing shard must fail even if present weights already meet the minimum.
    (snapshot / "model-00001-of-00002.safetensors").write_bytes(
        b"x" * VALID_TEST_WEIGHT_BYTES
    )

    assert model_cache_complete(str(cache_dir), PRIMARY_MODEL_ID) is False

    (snapshot / "model-00002-of-00002.safetensors").write_bytes(
        b"x" * VALID_TEST_WEIGHT_BYTES
    )

    assert model_cache_complete(str(cache_dir), PRIMARY_MODEL_ID) is True


@pytest.mark.usefixtures("small_weight_limit")
def test_project_local_dir_layout_is_not_reported_as_runtime_cache(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "models"
    _write_complete_project_cache(cache_dir / PRIMARY_MODEL_ID.replace("/", "_"))

    assert model_cache_complete(str(cache_dir), PRIMARY_MODEL_ID) is False


def test_tiny_weight_file_is_not_reported_as_complete(tmp_path: Path) -> None:
    cache_dir = tmp_path / "models"
    _write_complete_hf_cache(
        cache_dir,
        PRIMARY_MODEL_ID,
        create_blobs=True,
        create_main_ref=True,
        weight_bytes=1,
    )

    assert model_cache_complete(str(cache_dir), PRIMARY_MODEL_ID) is False


def test_production_minimum_rejects_scaled_fixture(tmp_path: Path) -> None:
    # Deliberately outside small_weight_limit: fixture scaling cannot lower policy.
    assert model_catalog.MIN_MODEL_WEIGHT_BYTES == 256_000_000
    _write_complete_hf_cache(tmp_path, PRIMARY_MODEL_ID)

    assert model_cache_complete(str(tmp_path), PRIMARY_MODEL_ID) is False


@pytest.mark.usefixtures("small_weight_limit")
@pytest.mark.parametrize("offset, complete", [(-1, False), (0, True), (1, True)])
def test_weight_size_boundary(tmp_path: Path, offset: int, complete: bool) -> None:
    _write_complete_hf_cache(
        tmp_path, PRIMARY_MODEL_ID, weight_bytes=VALID_TEST_WEIGHT_BYTES + offset
    )

    assert model_cache_complete(str(tmp_path), PRIMARY_MODEL_ID) is complete


@pytest.mark.usefixtures("small_weight_limit")
def test_corrupt_model_metadata_is_not_reported_as_complete(tmp_path: Path) -> None:
    cache_dir = tmp_path / "models"
    model_root = _write_complete_hf_cache(cache_dir, PRIMARY_MODEL_ID)
    snapshot = model_root / "snapshots" / PRIMARY_MODEL_REVISION
    (snapshot / "config.json").write_text("{not-json", encoding="utf-8")

    assert model_cache_complete(str(cache_dir), PRIMARY_MODEL_ID) is False


@pytest.mark.usefixtures("small_weight_limit")
def test_weight_symlink_outside_cache_is_not_reported_as_complete(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "models"
    model_root = _write_complete_hf_cache(
        cache_dir,
        PRIMARY_MODEL_ID,
        create_blobs=True,
        create_main_ref=True,
    )
    snapshot = model_root / "snapshots" / PRIMARY_MODEL_REVISION
    weight = snapshot / "model.safetensors"
    weight.unlink()
    outside_weight = tmp_path / "outside.safetensors"
    outside_weight.write_bytes(b"x" * VALID_TEST_WEIGHT_BYTES)
    try:
        weight.symlink_to(outside_weight)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    assert model_cache_complete(str(cache_dir), PRIMARY_MODEL_ID) is False


@pytest.mark.usefixtures("small_weight_limit")
@pytest.mark.parametrize(
    "partial_layout",
    (
        "empty",
        "config-only",
        "lock",
        "missing-shard",
        "hf-no-ref",
        "hf-wrong-revision",
    ),
)
def test_partial_cache_never_bypasses_download_estimate(
    tmp_path: Path,
    partial_layout: str,
) -> None:
    repo_id = PRIMARY_MODEL_ID
    cache_dir = tmp_path / "models"
    project_root = cache_dir / repo_id.replace("/", "_")
    hf_root = cache_dir / f"models--{repo_id.replace('/', '--')}"

    if partial_layout == "empty":
        project_root.mkdir(parents=True)
    elif partial_layout == "config-only":
        project_root.mkdir(parents=True)
        (project_root / "config.json").write_text("{}", encoding="utf-8")
    elif partial_layout == "lock":
        _write_complete_project_cache(project_root)
        (project_root / "model.safetensors.lock").write_text(
            "active",
            encoding="utf-8",
        )
    elif partial_layout == "missing-shard":
        project_root.mkdir(parents=True)
        (project_root / "config.json").write_text("{}", encoding="utf-8")
        (project_root / "tokenizer_config.json").write_text("{}", encoding="utf-8")
        (project_root / "model.safetensors.index.json").write_text(
            json.dumps({"weight_map": {"layer": "missing-00001.safetensors"}}),
            encoding="utf-8",
        )
    else:
        revision = "partial-revision"
        snapshot = hf_root / "snapshots" / revision
        snapshot.mkdir(parents=True)
        (snapshot / "config.json").write_text("{}", encoding="utf-8")
        (snapshot / "tokenizer_config.json").write_text("{}", encoding="utf-8")
        (snapshot / "model.safetensors").write_bytes(b"x" * VALID_TEST_WEIGHT_BYTES)
        if partial_layout == "hf-no-ref":
            (hf_root / "blobs").mkdir()
            (hf_root / "blobs" / "weights").write_bytes(b"weights")
        else:
            (hf_root / "refs").mkdir()
            (hf_root / "refs" / "main").write_text(revision, encoding="utf-8")

    result = plan_model_download(repo_id, str(cache_dir))

    assert model_cache_complete(str(cache_dir), repo_id) is False
    assert result.estimated_download_bytes > 0
    assert result.projected_cache_bytes > result.current_cache_bytes
    assert "already cached" not in result.message


def test_large_partial_cache_cannot_bypass_total_limit(tmp_path: Path) -> None:
    repo_id = PRIMARY_MODEL_ID
    cache_dir = tmp_path / "models"
    empty_plan = plan_model_download(repo_id, str(cache_dir))
    quota_gb = (empty_plan.estimated_download_bytes + 200) / 1e9
    partial = cache_dir / repo_id.replace("/", "_")
    partial.mkdir(parents=True)
    (partial / "config.json").write_text("{}", encoding="utf-8")
    (partial / "model.safetensors.incomplete").write_bytes(b"x" * 300)

    result = plan_model_download(repo_id, str(cache_dir), max_total_cache_gb=quota_gb)

    assert empty_plan.ok is True
    assert result.estimated_download_bytes == empty_plan.estimated_download_bytes
    assert result.current_cache_bytes == 302
    assert result.projected_cache_bytes == (
        result.current_cache_bytes + result.estimated_download_bytes
    )
    assert result.current_cache_bytes < result.max_total_cache_bytes
    assert result.estimated_download_bytes <= result.max_total_cache_bytes
    assert result.ok is False
    assert result.projected_cache_bytes > result.max_total_cache_bytes
    assert "would raise" in result.message


def test_download_preflight_blocks_total_cache_over_limit(tmp_path: Path):
    cache_dir = tmp_path / "models"
    empty_plan = plan_model_download(PRIMARY_MODEL_ID, str(cache_dir))
    quota_gb = (empty_plan.estimated_download_bytes + 200) / 1e9
    blocked_cache = cache_dir / "models--Qwen--Qwen2.5-7B-Instruct"
    blocked_cache.mkdir(parents=True)
    blocked_cache.joinpath("weights.safetensors").write_bytes(b"x" * 300)

    result = plan_model_download(
        PRIMARY_MODEL_ID,
        str(cache_dir),
        max_total_cache_gb=quota_gb,
    )

    assert empty_plan.ok is True
    assert result.estimated_download_bytes == empty_plan.estimated_download_bytes
    assert result.current_cache_bytes == 300
    assert result.projected_cache_bytes == (
        result.current_cache_bytes + result.estimated_download_bytes
    )
    assert result.current_cache_bytes < result.max_total_cache_bytes
    assert result.estimated_download_bytes <= result.max_total_cache_bytes
    assert result.ok is False
    assert result.projected_cache_bytes > result.max_total_cache_bytes
    assert "would raise" in result.message
    assert str(blocked_cache) in result.cleanup_candidates
    assert disallowed_cache_candidates(str(cache_dir)) == [str(blocked_cache)]


def test_cache_scan_error_fails_closed_instead_of_assuming_zero(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "models"
    cache_dir.mkdir()

    with patch(
        "XBrainLab.llm.core.model_catalog.os.scandir",
        side_effect=PermissionError("cache subtree is unreadable"),
    ):
        result = plan_model_download(PRIMARY_MODEL_ID, str(cache_dir))

    assert result.ok is False
    assert result.current_cache_bytes == 0
    assert "could not be verified" in result.message


def test_failed_target_scan_retains_estimate_without_projecting_a_download(
    tmp_path: Path,
) -> None:
    with patch.object(
        model_catalog,
        "_directory_size_bytes",
        side_effect=[123, CacheInspectionError("unreadable target")],
    ):
        result = plan_model_download(PRIMARY_MODEL_ID, str(tmp_path))

    assert not result.ok
    assert result.cache_complete is None
    assert result.estimated_download_bytes > 0
    assert result.projected_cache_bytes == result.current_cache_bytes == 123
    assert PRIMARY_MODEL_ID in result.message
