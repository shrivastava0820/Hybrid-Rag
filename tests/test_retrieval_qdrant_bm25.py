"""Retrieval against a real in-memory Qdrant and a real BM25 index built from the database.

Uses the fake (deterministic) embedder and reranker from conftest; Qdrant's
search, payload filtering, upsert and delete are the real implementation.
"""

import pytest

from conftest import FakeEmbedder
import index_sync
import retrieval
import sparse
import store
import vectorstore

ALICE = [
    ("alice:git.pdf_1_0", 1, "Git stores snapshots of the project, not file diffs."),
    ("alice:git.pdf_1_1", 1, "A branch in git is a movable pointer to a commit."),
    ("alice:git.pdf_2_0", 2, "The xylophone appendix describes an unrelated percussion instrument."),
    ("alice:git.pdf_3_0", 3, "Rebasing rewrites commit history onto a new base commit."),
]
BOB = [
    ("bob:git.pdf_1_0", 1, "Git stores snapshots of the project, not file diffs."),
    ("bob:notes.pdf_1_0", 1, "Bob private notes about branch naming conventions."),
]


def _chunks(owner, rows, source="git.pdf"):
    return [
        {"chunk_id": cid, "owner_id": owner, "source": cid.split(":", 1)[1].rsplit("_", 2)[0],
         "page_number": page, "text": text}
        for cid, page, text in rows
    ]


@pytest.fixture()
def corpus(app_env, qdrant):
    embedder = FakeEmbedder()
    all_chunks = _chunks("alice", ALICE) + _chunks("bob", BOB)
    vectorstore.upsert_chunks(
        [{**c, "embedding": embedder.encode(c["text"])} for c in all_chunks], client=qdrant
    )
    store.upsert_chunks(all_chunks)
    index_sync.rebuild()
    return all_chunks


def _ids(results):
    return [r["chunk_id"] for r in results]


def test_qdrant_search_filters_by_owner(corpus, qdrant):
    query = FakeEmbedder().encode("git snapshots project diffs")
    alice = vectorstore.search(query, top_k=10, client=qdrant, owner_id="alice")
    bob = vectorstore.search(query, top_k=10, client=qdrant, owner_id="bob")

    assert set(_ids(alice)) == {cid for cid, _, _ in ALICE}
    assert set(_ids(bob)) == {cid for cid, _, _ in BOB}
    assert _ids(alice)[0] == "alice:git.pdf_1_0"
    assert _ids(bob)[0] == "bob:git.pdf_1_0"
    assert [r["score"] for r in alice] == sorted((r["score"] for r in alice), reverse=True)


def test_qdrant_upsert_is_idempotent_and_delete_removes_points(corpus, qdrant):
    embedder = FakeEmbedder()
    count_before = qdrant.count(vectorstore.QDRANT_COLLECTION).count
    vectorstore.upsert_chunks(
        [{**c, "embedding": embedder.encode(c["text"])} for c in corpus[:2]], client=qdrant
    )
    assert qdrant.count(vectorstore.QDRANT_COLLECTION).count == count_before == len(corpus)

    vectorstore.delete_chunks(["alice:git.pdf_2_0"], client=qdrant)
    assert qdrant.count(vectorstore.QDRANT_COLLECTION).count == len(corpus) - 1
    hits = vectorstore.search(embedder.encode("xylophone percussion"), top_k=10, client=qdrant, owner_id="alice")
    assert "alice:git.pdf_2_0" not in _ids(hits)

    vectorstore.delete_chunks([], client=qdrant)  # no-op, must not raise


def test_bm25_ranks_rare_keyword_first_and_isolates_owner(corpus):
    alice = sparse.search("xylophone", top_k=3, owner_id="alice")
    assert _ids(alice)[0] == "alice:git.pdf_2_0"
    assert alice[0]["score"] > 0
    assert all(cid.startswith("alice:") for cid in _ids(alice))
    assert all(cid.startswith("bob:") for cid in _ids(sparse.search("branch", top_k=5, owner_id="bob")))
    assert sparse.search("branch", top_k=5, owner_id="carol") == []


def test_retrieve_vector_end_to_end(corpus, qdrant):
    results = retrieval.retrieve_vector("What is a branch in git", top_k=2, client=qdrant, owner_id="alice")
    assert len(results) == 2
    assert _ids(results)[0] == "alice:git.pdf_1_1"
    assert all(cid.startswith("alice:") for cid in _ids(results))


def test_retrieve_hybrid_fuses_reranks_and_isolates(corpus, qdrant):
    results = retrieval.retrieve_hybrid(
        "xylophone percussion instrument", top_k=3, client=qdrant, owner_id="alice"
    )
    assert 1 <= len(results) <= 3
    assert _ids(results)[0] == "alice:git.pdf_2_0"
    assert all(cid.startswith("alice:") for cid in _ids(results))
    rerank_scores = [r["rerank_score"] for r in results]
    assert rerank_scores == sorted(rerank_scores, reverse=True)
    assert all("fused_score" in r and "score" not in r for r in results)


def test_retrieve_hybrid_for_owner_without_documents_is_empty(corpus, qdrant):
    assert retrieval.retrieve_hybrid("git", top_k=3, client=qdrant, owner_id="carol") == []


def test_retrieval_model_is_loaded_once(app_env, monkeypatch):
    loads = []
    monkeypatch.setattr(retrieval, "load_embedding_model", lambda: loads.append(1) or FakeEmbedder())
    retrieval._model = None
    first = retrieval.get_model()
    assert retrieval.get_model() is first
    assert loads == [1]
