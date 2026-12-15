from pathlib import Path

from langchain_core.embeddings import Embeddings

from XBrainLab.llm.rag.config import RAGConfig


def write_embedding_snapshot(cache_dir: Path) -> Path:
    snapshot = RAGConfig.embedding_snapshot_path(cache_dir)
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    (snapshot / "modules.json").write_text("[]", encoding="utf-8")
    (snapshot / "tokenizer_config.json").write_text("{}", encoding="utf-8")
    (snapshot / "model.safetensors").write_bytes(b"weights")
    pooling = snapshot / "1_Pooling"
    pooling.mkdir()
    (pooling / "config.json").write_text("{}", encoding="utf-8")
    return snapshot


class DeterministicEmbeddings(Embeddings):
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_query(text) for text in texts]

    def embed_query(self, _text: str) -> list[float]:
        return [1.0] + [0.0] * (RAGConfig.VECTOR_SIZE - 1)
