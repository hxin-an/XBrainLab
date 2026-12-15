"""Lightweight BM25 scorer for hybrid RAG retrieval.

Implements Okapi BM25 scoring without external dependencies beyond the
Python standard library.  Designed to complement the Qdrant semantic
retriever with independently eligible lexical candidates.

Reference:
    Robertson, S. & Zaragoza, H. (2009). *The Probabilistic Relevance
    Framework: BM25 and Beyond*. Foundations and Trends in IR, 3(4).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable

from .config import RAGConfig

# ── BM25 hyper-parameters (Okapi defaults) ──────────────────
_K1 = 1.5
_B = 0.75


def _tokenize(text: str) -> list[str]:
    """Simple whitespace + punctuation tokenizer.

    Lowercases the text, splits on non-alphanumeric characters, and
    discards tokens shorter than 2 characters.
    """
    return [t for t in re.split(r"[^a-z0-9_]+", text.lower()) if len(t) >= 2]


class BM25Index:
    """In-memory BM25 index over a collection of documents.

    Term frequencies and length stay with the document they describe.
    """

    def __init__(self):
        self._docs: list[tuple[str, str, dict, Counter[str], int]] = []
        self._df: Counter[str] = Counter()
        self._total_tokens = 0

    @property
    def doc_count(self) -> int:
        return len(self._docs)

    @property
    def avg_dl(self) -> float:
        return self._total_tokens / self.doc_count if self.doc_count else 0.0

    def add_document(self, doc_id: str, text: str, metadata: dict | None = None):
        """Adds a single document to the index.

        Args:
            doc_id: Unique identifier for the document.
            text: The searchable content.
            metadata: Arbitrary metadata attached to this document.
        """
        tokens = _tokenize(text)
        tf = Counter(tokens)
        self._docs.append((doc_id, text, metadata or {}, tf, len(tokens)))
        self._df.update(tf.keys())
        self._total_tokens += len(tokens)

    def query(
        self,
        text: str,
        k: int = 3,
        *,
        eligible: Callable[[dict], bool] | None = None,
    ) -> list[tuple[float, str, str, dict]]:
        """Rank eligible documents meeting fixed symmetric IDF coverage.

        Args:
            text: The query text.
            k: Maximum number of results.
            eligible: Request-scoped eligibility applied before top-k; corpus
                IDF stays unchanged and does not depend on dense admission.

        Returns:
            A list of ``(score, doc_id, doc_text, metadata)`` tuples
            sorted by descending BM25 score.
        """
        if not self._docs or k <= 0:
            return []

        q_tokens = sorted(set(_tokenize(text)))
        if len(q_tokens) < RAGConfig.MIN_SPARSE_MATCHED_TERMS:
            return []

        scores: list[tuple[float, str, str, dict]] = []
        n = self.doc_count

        def idf(term: str) -> float:
            df = self._df[term]
            return math.log(1.0 + (n - df + 0.5) / (df + 0.5))

        # OOV terms retain df=0 query weight. Document containment can still
        # admit a longer query; this overlap rule is not relevance confidence.
        query_weights = {term: idf(term) for term in q_tokens}
        query_weight = math.fsum(query_weights.values())

        average_length = self.avg_dl
        for doc_id, doc_text, metadata, tf_map, dl in self._docs:
            matched = [term for term in q_tokens if term in tf_map]
            if len(matched) < RAGConfig.MIN_SPARSE_MATCHED_TERMS:
                continue
            matched_weight = math.fsum(query_weights[term] for term in matched)
            document_weight = math.fsum(idf(term) for term in sorted(tf_map))
            if matched_weight < RAGConfig.MIN_SPARSE_COVERAGE * min(
                query_weight, document_weight
            ):
                continue
            # Validate request-specific tool schemas only for lexical matches,
            # still before the candidate cutoff and with corpus-wide IDF.
            if eligible is not None and not eligible(metadata):
                continue
            normalization = _K1 * (1 - _B + _B * dl / average_length)
            score = 0.0
            for term in matched:
                frequency = tf_map[term]
                numerator = frequency * (_K1 + 1)
                score += query_weights[term] * numerator / (frequency + normalization)
            scores.append((score, doc_id, doc_text, metadata))

        scores.sort(key=lambda item: (-item[0], item[1]))
        return scores[:k]
