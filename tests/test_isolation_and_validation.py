"""Tests for per-user document isolation (Qdrant + BM25) and input validation."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import config
import embeddings
import generation
import ingest_pipeline
import retrieval
import sparse
import store
import vectorstore


def test_bm25_isolates_results_by_owner_id(app_env):
    chunks = [
        {
            "chunk_id": "alice:doc.pdf_1_0",
            "source": "doc.pdf",
            "page_number": 1,
            "text": "alice secret deployment token alpha",
            "owner_id": "alice",
        },
        {
            "chunk_id": "bob:doc.pdf_1_0",
            "source": "doc.pdf",
            "page_number": 1,
            "text": "bob secret deployment token deployment deployment",
            "owner_id": "bob",
        },
    ]
    store.upsert_chunks(chunks)
    sparse.build_index()

    alice_hits = sparse.search("secret deployment token", top_k=5, owner_id="alice")
    bob_hits = sparse.search("secret deployment token", top_k=5, owner_id="bob")
    charlie_hits = sparse.search("secret deployment token", top_k=5, owner_id="charlie")

    assert [c["chunk_id"] for c in alice_hits] == ["alice:doc.pdf_1_0"]
    assert all(c["owner_id"] == "alice" for c in alice_hits)
    assert [c["chunk_id"] for c in bob_hits] == ["bob:doc.pdf_1_0"]
    assert all(c["owner_id"] == "bob" for c in bob_hits)
    assert charlie_hits == []


def test_qdrant_search_passes_owner_id_filter():
    mock_client = MagicMock()
    point = SimpleNamespace(
        payload={
            "chunk_id": "alice:doc.pdf_1_0",
            "text": "alice text",
            "source": "doc.pdf",
            "page_number": 1,
            "owner_id": "alice",
        },
        score=0.91,
    )
    mock_client.query_points.return_value = SimpleNamespace(points=[point])

    results = vectorstore.search([0.1, 0.2, 0.3], top_k=3, client=mock_client, owner_id="alice")

    assert len(results) == 1
    assert results[0]["chunk_id"] == "alice:doc.pdf_1_0"
    kwargs = mock_client.query_points.call_args.kwargs
    query_filter = kwargs["query_filter"]
    assert query_filter is not None
    assert len(query_filter.must) == 1
    assert query_filter.must[0].key == "owner_id"
    assert query_filter.must[0].match.value == "alice"


def test_ingest_tags_owner_id_and_isolates_same_filename(client, make_key, monkeypatch):
    key_a, _ = make_key(owner_id="alice")
    key_b, _ = make_key(owner_id="bob")

    monkeypatch.setattr(
        ingest_pipeline,
        "parse_pdf",
        lambda pdf_path: [{"text": f"content from {pdf_path.parent.name}", "page_number": 1, "source": pdf_path.name}],
    )
    monkeypatch.setattr(embeddings, "load_embedding_model", lambda: object())
    monkeypatch.setattr(
        embeddings,
        "embed_chunks",
        lambda chunks, _model: [{**c, "embedding": [0.1, 0.2, 0.3]} for c in chunks],
    )
    qdrant_upserted = []
    monkeypatch.setattr(
        vectorstore,
        "upsert_chunks",
        lambda chunks, **_kwargs: qdrant_upserted.extend(chunks),
    )

    res_a = client.post(
        "/ingest",
        headers={"X-API-Key": key_a},
        files={"file": ("shared_name.pdf", b"%PDF-1.4\nalice", "application/pdf")},
    )
    res_b = client.post(
        "/ingest",
        headers={"X-API-Key": key_b},
        files={"file": ("shared_name.pdf", b"%PDF-1.4\nbob", "application/pdf")},
    )

    assert res_a.status_code == 200
    assert res_b.status_code == 200

    saved_chunks = store.load_chunks()
    assert {c["chunk_id"] for c in saved_chunks} == {
        "alice:shared_name.pdf_1_0",
        "bob:shared_name.pdf_1_0",
    }
    assert {c["owner_id"] for c in saved_chunks} == {"alice", "bob"}
    assert {c["owner_id"] for c in qdrant_upserted} == {"alice", "bob"}
    assert (config.DATA_DIR / "alice" / "shared_name.pdf").exists()
    assert (config.DATA_DIR / "bob" / "shared_name.pdf").exists()


def test_ask_forwards_authenticated_owner_id_to_retrieval(client, make_key, monkeypatch):
    key_a, _ = make_key(owner_id="alice")
    seen_owners: list[tuple[str, str | None]] = []

    def fake_vector(question, top_k=5, client=None, owner_id=None):
        seen_owners.append(("vector", owner_id))
        return [
            {
                "chunk_id": "alice:doc.pdf_1_0",
                "source": "doc.pdf",
                "page_number": 1,
                "text": "hello",
                "score": 0.9,
            }
        ]

    def fake_hybrid(question, top_k=5, **_kwargs):
        seen_owners.append(("hybrid", _kwargs.get("owner_id")))
        return []

    monkeypatch.setattr(retrieval, "retrieve_vector", fake_vector)
    monkeypatch.setattr(retrieval, "retrieve_hybrid", fake_hybrid)
    monkeypatch.setattr(generation, "generate_answer", lambda q, c, **_kwargs: "answer")

    r1 = client.post(
        "/ask",
        headers={"X-API-Key": key_a},
        json={"question": "What?", "mode": "vector"},
    )
    r2 = client.post(
        "/ask",
        headers={"X-API-Key": key_a},
        json={"question": "What?", "mode": "hybrid"},
    )

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert seen_owners == [("vector", "alice"), ("hybrid", "alice")]


def test_ingest_validation_rejects_bad_type_empty_oversize_and_sanitizes_path(
    client, make_key, monkeypatch
):
    key, _ = make_key(owner_id="alice")
    monkeypatch.setattr(config, "MAX_UPLOAD_SIZE_BYTES", 32)
    monkeypatch.setattr(
        ingest_pipeline,
        "ingest_document",
        lambda pdf_path, owner_id=None, model=None: {
            "source": pdf_path.name,
            "pages": 1,
            "chunks": 1,
        },
    )

    # Wrong extension -> 400
    r_ext = client.post(
        "/ingest",
        headers={"X-API-Key": key},
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert r_ext.status_code == 400

    # Empty file -> 400
    r_empty = client.post(
        "/ingest",
        headers={"X-API-Key": key},
        files={"file": ("empty.pdf", b"", "application/pdf")},
    )
    assert r_empty.status_code == 400

    # Spoofed .pdf without PDF magic header -> 400
    r_magic = client.post(
        "/ingest",
        headers={"X-API-Key": key},
        files={"file": ("fake.pdf", b"not-a-pdf", "application/pdf")},
    )
    assert r_magic.status_code == 400

    # Oversize file -> 413
    r_big = client.post(
        "/ingest",
        headers={"X-API-Key": key},
        files={"file": ("big.pdf", b"%PDF-1.4\n" + b"x" * 64, "application/pdf")},
    )
    assert r_big.status_code == 413

    # Path traversal filename is stripped to basename inside owner dir
    r_trav = client.post(
        "/ingest",
        headers={"X-API-Key": key},
        files={"file": ("../../escape.pdf", b"%PDF-1.4\nok", "application/pdf")},
    )
    assert r_trav.status_code == 200
    assert r_trav.json()["source"] == "escape.pdf"
    assert (config.DATA_DIR / "alice" / "escape.pdf").exists()
    assert not (config.DATA_DIR.parent / "escape.pdf").exists()


def test_ask_validation_rejects_empty_long_question_and_invalid_top_k(client, make_key, monkeypatch):
    key, _ = make_key(owner_id="alice")
    monkeypatch.setattr(config, "MAX_QUESTION_LENGTH", 20)
    monkeypatch.setattr(config, "MAX_TOP_K", 10)

    r_empty = client.post(
        "/ask",
        headers={"X-API-Key": key},
        json={"question": "   "},
    )
    assert r_empty.status_code == 422

    r_long = client.post(
        "/ask",
        headers={"X-API-Key": key},
        json={"question": "x" * 21},
    )
    assert r_long.status_code == 422

    r_topk_low = client.post(
        "/ask",
        headers={"X-API-Key": key},
        json={"question": "valid?", "top_k": 0},
    )
    assert r_topk_low.status_code == 422

    r_topk_high = client.post(
        "/ask",
        headers={"X-API-Key": key},
        json={"question": "valid?", "top_k": 11},
    )
    assert r_topk_high.status_code == 422


def test_create_api_key_rejects_unsafe_owner_id(make_key):
    import pytest

    with pytest.raises(ValueError, match="owner_id"):
        make_key(owner_id="../evil")


