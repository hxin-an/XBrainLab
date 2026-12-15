"""Local retrieval configuration and opt-in indexing and search components."""

from typing import TYPE_CHECKING, Any

from XBrainLab import _load_export

from .config import RAGConfig

if TYPE_CHECKING:
    from .bm25 import BM25Index
    from .indexer import RAGIndexer
    from .retriever import RAGRetriever

__all__ = ["BM25Index", "RAGConfig", "RAGIndexer", "RAGRetriever"]


def __getattr__(name: str) -> Any:
    return _load_export(
        name,
        __name__,
        {
            "BM25Index": ".bm25",
            "RAGIndexer": ".indexer",
            "RAGRetriever": ".retriever",
        },
    )
