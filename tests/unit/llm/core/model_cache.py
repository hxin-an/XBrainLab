"""Pinned test artifacts shared by cache, lifecycle and download checks."""

from pathlib import Path

from XBrainLab.llm.core.model_catalog import cache_io_path

PRIMARY_MODEL_ID = "ibm-granite/granite-4.0-micro"
PRIMARY_MODEL_REVISION = (
    "56111ae135df9c53a78c99028e7bc24035a9e979"  # pragma: allowlist secret
)
VALID_TEST_WEIGHT_BYTES = 1024


def write_model_cache(
    cache_dir: Path,
    repo_id: str = PRIMARY_MODEL_ID,
    *,
    revision: str = PRIMARY_MODEL_REVISION,
    create_blobs: bool = False,
    create_main_ref: bool = False,
    weight_bytes: int = VALID_TEST_WEIGHT_BYTES,
) -> Path:
    model_root = cache_io_path(cache_dir) / f"models--{repo_id.replace('/', '--')}"
    snapshot = model_root / "snapshots" / revision
    snapshot.mkdir(parents=True, exist_ok=True)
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
    with (snapshot / "model.safetensors").open("wb") as stream:
        stream.truncate(weight_bytes)
    return model_root
