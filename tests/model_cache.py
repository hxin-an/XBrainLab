"""Small pinned, sharded model cache for UI and command line readiness tests."""

from pathlib import Path

import pytest

from XBrainLab.llm.core.model_catalog import cache_io_path, local_model_spec


def create_hf_cache(
    cache_dir: Path, repo_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Readiness uses real artifacts; model-size policy has separate catalog tests.
    weight = b"x" * 1024
    monkeypatch.setattr(
        "XBrainLab.llm.core.model_catalog.MIN_MODEL_WEIGHT_BYTES", len(weight)
    )
    spec = local_model_spec(repo_id)
    assert spec is not None
    model_root = cache_io_path(cache_dir) / f"models--{repo_id.replace('/', '--')}"
    snapshot_dir = model_root / "snapshots" / spec.revision
    blobs_dir = model_root / "blobs"
    snapshot_dir.mkdir(parents=True)
    blobs_dir.mkdir(parents=True)
    (model_root / "refs").mkdir(parents=True)
    (model_root / "refs" / "main").write_text(spec.revision, encoding="utf-8")
    (blobs_dir / "cached-artifact").write_text("cached", encoding="utf-8")

    for filename in ("config.json", "tokenizer_config.json"):
        (snapshot_dir / filename).write_text("{}", encoding="utf-8")
    (snapshot_dir / "model.safetensors.index.json").write_text(
        '{"weight_map":{"layer":"model-00001-of-00001.safetensors"}}',
        encoding="utf-8",
    )
    (snapshot_dir / "model-00001-of-00001.safetensors").write_bytes(weight)


def isolated_settings_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    from XBrainLab.llm.core.config import LLMConfig

    user_path = tmp_path / "user" / "settings.json"
    legacy_path = tmp_path / "repo" / "settings.json"
    monkeypatch.setattr(
        LLMConfig, "_default_settings_path", staticmethod(lambda: str(user_path))
    )
    monkeypatch.setattr(
        LLMConfig, "_legacy_settings_path", staticmethod(lambda: str(legacy_path))
    )
    return user_path, legacy_path
