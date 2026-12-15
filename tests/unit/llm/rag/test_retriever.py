import hashlib
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from qdrant_client import QdrantClient

from XBrainLab.llm.rag.bm25 import BM25Index
from XBrainLab.llm.rag.config import RAGConfig
from XBrainLab.llm.rag.indexer import RAGIndexer
from XBrainLab.llm.rag.retriever import RAGRetriever

from .support import DeterministicEmbeddings, write_embedding_snapshot


@pytest.fixture
def mock_retriever():
    """Query-only tests supply deterministic hits without a model or disk index."""
    retriever = RAGRetriever()
    retriever.client = MagicMock()
    retriever.embeddings = MagicMock()
    retriever.bm25_index = BM25Index()
    retriever.is_initialized = True
    yield retriever
    retriever.close()


def _metadata(example_id, action="start_training", text="Start training now."):
    return {
        "id": example_id,
        "source_text": text,
        "proposal": {
            "tool_name": action,
            "parameters": {},
        },
    }


def _point(point_id, score, content, metadata):
    return SimpleNamespace(
        id=point_id,
        score=score,
        payload={"page_content": content, "metadata": metadata},
    )


def test_get_similar_examples_success(mock_retriever):
    mock_retriever.client.query_points.return_value.points = [
        _point(
            "example",
            0.95,
            "Unverified search text",
            _metadata("example", "import_eeg_data", "User input"),
        )
    ]
    result = mock_retriever.get_similar_examples("query")

    payload = json.loads(result)
    assert payload["schema"] == "xbrainlab.untrusted_context.v1"
    assert payload["trust"] == "untrusted"
    assert len(payload["items"]) == 1
    example = payload["items"][0]
    assert example["type"] == "rag_example"
    assert example["source"]["kind"] == "xbrainlab_bundled_gold_set"
    assert example["data"]["input"] == "User input"
    assert (
        example["data"]["expected_proposal"]
        == _metadata("example", "import_eeg_data")["proposal"]
    )
    assert "Unverified search text" not in result
    assert "Assistant action:" not in result
    assert "```" not in result

    parsed_payload = example["data"]["expected_proposal"]
    assert set(parsed_payload) == {"tool_name", "parameters"}


def test_get_similar_examples_empty(mock_retriever):
    mock_retriever.client.query_points.return_value.points = []
    assert mock_retriever.get_similar_examples("query") == ""


class _ObservedClient(QdrantClient):
    """Track only this client's releases, including failed initialization."""

    close_count = 0

    def close(self, *args, **kwargs):
        super().close(*args, **kwargs)
        self.close_count += 1


@pytest.fixture
def offline_index(tmp_path, monkeypatch):
    """Use a real pinned snapshot layout, local Qdrant and deterministic vectors."""
    monkeypatch.setenv("XBRAINLAB_RAG_CACHE_DIR", str(tmp_path / "rag"))
    write_embedding_snapshot(tmp_path / "rag" / "models")
    assert RAGConfig.embedding_cache_ready()
    return tmp_path / "rag"


def test_indexes_share_one_verified_corpus_even_when_file_is_replaced(
    tmp_path, monkeypatch, offline_index
):
    path = tmp_path / "gold_set.json"
    first = json.loads(RAGConfig.get_gold_set_path().read_bytes())[0]
    payload = json.dumps([first]).encode()
    path.write_bytes(payload)
    monkeypatch.setattr(RAGConfig, "get_gold_set_path", lambda: path)
    monkeypatch.setattr(
        RAGConfig, "GOLD_SET_SHA256", hashlib.sha256(payload).hexdigest()
    )
    dense = []

    class ReplaceAfterEmbedding(DeterministicEmbeddings):
        def embed_documents(self, texts):
            vectors = super().embed_documents(texts)
            dense.extend(texts)
            path.write_bytes(b"[]")
            return vectors

    monkeypatch.setattr(
        RAGRetriever, "_create_embeddings", staticmethod(ReplaceAfterEmbedding)
    )
    retriever = RAGRetriever()
    try:
        retriever.initialize()
        assert retriever.is_initialized
        assert dense == [first["input"]]
        assert retriever.client is not None
        assert retriever.bm25_index is not None
        assert (
            retriever.client.count(
                collection_name=RAGConfig.COLLECTION_NAME, exact=True
            ).count
            == 1
        )
        assert retriever.bm25_index.doc_count == len(dense)
        assert retriever.bm25_index.query(first["input"])[0][1] == first["id"]
    finally:
        retriever.close()

    changed = RAGRetriever()
    try:
        changed.initialize()
        assert not changed.is_initialized
        assert changed.bm25_index is None
        assert dense == [first["input"]]
    finally:
        changed.close()


@pytest.mark.parametrize("dense_only", [False, True])
def test_sparse_failure_is_not_misreported_as_successful_hybrid(
    dense_only, offline_index
):
    client = _ObservedClient(path=RAGConfig.get_storage_path())
    with (
        patch.object(
            BM25Index, "add_document", side_effect=RuntimeError("sparse failed")
        ) as sparse,
        patch.object(RAGRetriever, "_create_embeddings", DeterministicEmbeddings),
        patch.object(RAGRetriever, "_create_client", return_value=client),
    ):
        retriever = RAGRetriever(dense_only=dense_only)
        retriever.initialize()
        try:
            if dense_only:
                sparse.assert_not_called()
                assert retriever.is_initialized
                assert retriever.client is client
                assert client.count(
                    collection_name=RAGConfig.COLLECTION_NAME, exact=True
                ).count == len(RAGIndexer.load_gold_set())
                assert retriever.bm25_index is None
                assert client.close_count == 0
            else:
                sparse.assert_called_once()
                assert not retriever.is_initialized
                assert client.close_count == 1
        finally:
            retriever.close()


def _low_score(content):
    return _point(
        "low", RAGConfig.SIMILARITY_THRESHOLD - 0.01, content, _metadata("low")
    )


def test_raw_semantic_score_below_threshold_is_not_injected(mock_retriever):
    mock_retriever.client.query_points.return_value.points = [
        _low_score("start training")
    ]
    result = mock_retriever.get_similar_examples(
        "inspect this unrelated recording",
        allowed_tool_names=frozenset({"start_training"}),
    )

    assert result == ""


@pytest.mark.parametrize("dense_present", [False, True])
def test_sparse_can_recall_without_dense_admission(mock_retriever, dense_present):
    mock_retriever.client.query_points.return_value.points = (
        [_low_score("start training with EEGNet")] if dense_present else []
    )
    mock_retriever.bm25_index = MagicMock()
    mock_retriever.bm25_index.query.return_value = [
        (
            8.0,
            "bm25-match",
            "start training with EEGNet",
            _metadata("bm25-match", text="start training with EEGNet"),
        )
    ]

    result = mock_retriever.get_similar_examples(
        "start training with EEGNet",
        allowed_tool_names=frozenset({"start_training"}),
    )

    assert "start training with EEGNet" in result


def test_rrf_promotes_shared_identity_and_uses_only_admitted_branch_ranks(
    mock_retriever,
):
    retriever = mock_retriever
    retriever.embeddings.embed_query.return_value = [0.1, 0.2, 0.3]
    retriever.client.query_points.return_value.points = [
        _point(
            "semantic-first",
            0.9,
            "semantic match",
            _metadata("semantic-first", text="semantic match"),
        ),
        _point(
            "keyword-first",
            0.8,
            "shared match",
            _metadata("shared-id", text="shared match"),
        ),
    ]

    def query(_query, *, k, eligible):
        assert k == 10
        assert eligible(_metadata("sparse-only"))
        return [
            (score, identity, text, _metadata(identity, text=text))
            for score, identity, text in [
                (10.0, "shared-id", "shared match"),
                (5.0, "sparse-only", "lexical match"),
            ]
        ]

    retriever.bm25_index = SimpleNamespace(query=query)
    payload = json.loads(
        retriever.get_similar_examples(
            "current workflow status",
            k=3,
            allowed_tool_names=frozenset({"start_training"}),
        )
    )

    assert [item["data"]["input"] for item in payload["items"]] == [
        "shared match",
        "semantic match",
        "lexical match",
    ]
    assert all(
        item["data"]["expected_proposal"]["tool_name"] == "start_training"
        for item in payload["items"]
    )


def test_retriever_filters_examples_to_request_scoped_tools(mock_retriever):
    mock_retriever.client.query_points.return_value.points = [
        _point("browse", 0.95, "List the files", _metadata("browse", "list_files")),
        _point("scan", 0.8, "Scan the source", _metadata("scan", "import_eeg_data")),
    ]
    result = mock_retriever.get_similar_examples(
        "Use the EEG recording at /data/eeg",
        allowed_tool_names=frozenset({"import_eeg_data"}),
    )

    assert "import_eeg_data" in result
    assert "list_files" not in result


def test_rrf_deduplicates_by_example_id_and_breaks_ties_stably(mock_retriever):
    mock_retriever.client.query_points.return_value.points = [
        _point(point_id, 0.9, f"Example {example_id}", _metadata(example_id))
        for point_id, example_id in [(99, "z"), (21, "a"), (22, "a")]
    ]
    payload = json.loads(mock_retriever.get_similar_examples("training", k=20))
    assert [item["source"]["id"] for item in payload["items"]] == ["a", "z"]


@pytest.mark.parametrize("missing", [False, True])
def test_sparse_failure_never_falls_back_to_available_dense_result(
    mock_retriever, missing
):
    mock_retriever.client.query_points.return_value.points = [
        _point(1, 0.9, "Start training.", _metadata("dense"))
    ]
    if missing:
        mock_retriever.bm25_index = None
    else:
        mock_retriever.bm25_index = MagicMock()
        mock_retriever.bm25_index.query.side_effect = RuntimeError("sparse failed")
    with pytest.raises(RuntimeError, match=r"BM25|sparse"):
        mock_retriever.get_similar_examples("training")
    assert mock_retriever._active_operations == 0


def test_explicit_dense_only_does_not_query_sparse(mock_retriever):
    mock_retriever.dense_only = True
    mock_retriever.bm25_index = MagicMock()
    mock_retriever.client.query_points.return_value.points = []
    assert mock_retriever.get_similar_examples("training") == ""
    mock_retriever.bm25_index.query.assert_not_called()


def test_initialize_failure_remains_unavailable_and_closes_created_client(
    offline_index,
):
    retriever = RAGRetriever()
    client = _ObservedClient(path=RAGConfig.get_storage_path())
    with (
        patch.object(RAGRetriever, "_create_embeddings", DeterministicEmbeddings),
        patch.object(
            RAGIndexer,
            "index_data",
            side_effect=RuntimeError("index inspection failed"),
        ) as index,
        patch.object(RAGRetriever, "_create_client", return_value=client),
    ):
        retriever.initialize()
    index.assert_called_once()
    assert retriever.is_initialized is False
    assert retriever.client is None
    assert retriever.bm25_index is None
    assert retriever.embeddings is None
    assert retriever.get_similar_examples("inspect the dataset") == ""
    assert client.close_count == 1


def test_retrieval_failure_propagates_and_releases_lifecycle_lease(mock_retriever):
    retriever = mock_retriever
    client = retriever.client
    retriever.embeddings.embed_query.side_effect = RuntimeError("embedding failed")
    with pytest.raises(RuntimeError, match="embedding failed"):
        retriever.get_similar_examples("inspect the dataset")

    assert retriever._active_operations == 0
    client.query_points.assert_not_called()
    retriever.close()
    client.close.assert_called_once_with()


def test_close_fences_in_flight_initialize_and_prevents_resource_republish(
    offline_index,
):
    """Closing during init must prevent late-published clients/vector stores."""
    constructor_entered = threading.Event()
    release_constructor = threading.Event()
    created_clients = []

    def delayed_client():
        client = _ObservedClient(":memory:")
        created_clients.append(client)
        constructor_entered.set()
        assert release_constructor.wait(timeout=5)
        return client

    retriever = RAGRetriever()

    with (
        patch.object(RAGRetriever, "_create_embeddings", DeterministicEmbeddings),
        patch.object(RAGRetriever, "_create_client", staticmethod(delayed_client)),
    ):
        init_thread = threading.Thread(target=retriever.initialize)
        init_thread.start()
        assert constructor_entered.wait(timeout=2)

        retriever.close()
        release_constructor.set()
        init_thread.join(timeout=10)

    assert not init_thread.is_alive()
    assert len(created_clients) == 1
    assert created_clients[0].close_count == 1
    assert retriever.client is None
    assert retriever.bm25_index is None
    assert retriever.embeddings is None
    assert retriever.is_initialized is False
    assert retriever.get_similar_examples("query") == ""


def test_concurrent_initialize_has_single_initializer(offline_index):
    """Only one thread may perform RAG initialization work."""
    constructor_entered = threading.Event()
    release_constructor = threading.Event()
    embedding_constructor_count = 0
    constructor_lock = threading.Lock()

    def _fake_embeddings(*args, **kwargs):
        nonlocal embedding_constructor_count
        with constructor_lock:
            embedding_constructor_count += 1
        constructor_entered.set()
        assert release_constructor.wait(timeout=2)
        return DeterministicEmbeddings()

    retriever = RAGRetriever()
    threads = [threading.Thread(target=retriever.initialize) for _ in range(4)]

    with (
        patch.object(
            RAGRetriever, "_create_embeddings", staticmethod(_fake_embeddings)
        ),
        patch.object(
            RAGRetriever, "_create_client", side_effect=lambda: QdrantClient(":memory:")
        ) as mock_client_cls,
    ):
        for thread in threads:
            thread.start()
        assert constructor_entered.wait(timeout=2)
        release_constructor.set()
        for thread in threads:
            thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert embedding_constructor_count == 1
    mock_client_cls.assert_called_once()
    assert retriever.is_initialized is True
    retriever.close()


def test_close_fences_work_and_only_last_reader_releases_client(mock_retriever):
    entered = threading.Barrier(3)
    releases = [threading.Event(), threading.Event()]
    results = []

    def embed(query):
        entered.wait(timeout=5)
        assert releases[int(query)].wait(timeout=5)
        return [0.1, 0.2]

    client = mock_retriever.client
    mock_retriever.embeddings.embed_query.side_effect = embed

    def retrieve(query):
        results.append(mock_retriever.get_similar_examples(query))

    first, last = [threading.Thread(target=retrieve, args=(str(i),)) for i in range(2)]
    first.start()
    last.start()
    try:
        entered.wait(timeout=5)
        started = time.monotonic()
        mock_retriever.close()
        assert time.monotonic() - started < 0.5
        assert mock_retriever.client is None
        assert mock_retriever.get_similar_examples("after close") == ""

        releases[0].set()
        first.join(timeout=2)
        assert not first.is_alive()
        mock_retriever.close()
        client.close.assert_not_called()
    finally:
        for release in releases:
            release.set()
        first.join(timeout=2)
        last.join(timeout=2)
    assert not last.is_alive()
    assert results == ["", ""]
    client.query_points.assert_not_called()
    client.close.assert_called_once_with()


def test_close_rejects_new_retrieval_without_querying_detached_resources():
    client = MagicMock()
    retriever = RAGRetriever()
    retriever.client = client
    retriever.embeddings = MagicMock()
    retriever.is_initialized = True

    retriever.close()

    assert retriever.get_similar_examples("query") == ""
    client.query_points.assert_not_called()
