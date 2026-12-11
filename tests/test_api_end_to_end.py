"""End-to-end /ingest -> /ask through the real pipeline.

Real: PDF parsing (pypdf), tiktoken chunking, SQLite DB via Alembic, BM25,
in-memory Qdrant, RRF, auth, rate limiting, chat logging.
Fake: embedder/reranker models (conftest) and the LLM (MockProvider).
"""

import json

from fastapi.testclient import TestClient
from sqlalchemy import func, select

import db
import index_sync
import llm
import main
from pdf_factory import make_pdf
import retrieval
import sparse
import store
import vectorstore

GIT_PDF = make_pdf(
    [
        "Git stores data as snapshots of the project.\nEach commit points to a tree object.",
        "A branch is a lightweight movable pointer to a commit.\nThe default branch is often called main.",
        "The reflog records where branch tips have been.\nIt helps recover lost commits.",
    ]
)


def _ingest(client, key, name="git.pdf", content=GIT_PDF):
    return client.post("/ingest", headers={"X-API-Key": key}, files={"file": (name, content, "application/pdf")})


def _ask(client, key, question, mode="hybrid", top_k=3, path="/ask"):
    return client.post(path, headers={"X-API-Key": key}, json={"question": question, "mode": mode, "top_k": top_k})


def _chat_logs():
    with db.get_session_factory()() as session:
        return session.scalars(select(db.ChatLog).order_by(db.ChatLog.id)).all()


def _parse_sse(text):
    events = []
    for block in text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((fields["event"], json.loads(fields["data"])))
    return events


def test_ingest_persists_document_chunks_and_vectors(client, make_key, qdrant):
    key, _ = make_key(owner_id="alice")

    res = _ingest(client, key)

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["source"] == "git.pdf" and body["pages"] == 3 and body["chunks"] == 3
    chunks = store.load_chunks(owner_id="alice")
    assert [c["chunk_id"] for c in chunks] == ["alice:git.pdf_1_0", "alice:git.pdf_2_0", "alice:git.pdf_3_0"]
    assert [c["page_number"] for c in chunks] == [1, 2, 3]
    assert store.list_documents("alice")[0]["pages"] == 3
    assert len(store.list_documents("alice")[0]["sha256"]) == 64
    assert qdrant.count(vectorstore.QDRANT_COLLECTION).count == 3
    assert sorted(sparse._chunk_ids) == [c["chunk_id"] for c in chunks]  # BM25 rebuilt by ingest


def test_ask_vector_and_hybrid_return_grounded_sources(client, make_key):
    key, _ = make_key(owner_id="alice")
    assert _ingest(client, key).status_code == 200
    mock = llm.MockProvider(answer="A branch is a movable pointer [alice:git.pdf_2_0].")
    llm.set_provider(mock)

    for mode in ("vector", "hybrid"):
        res = _ask(client, key, "What is a branch pointer?", mode=mode)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["retrieval_mode"] == mode
        assert body["answer"] == "A branch is a movable pointer [alice:git.pdf_2_0]."
        assert body["sources"][0]["chunk_id"] == "alice:git.pdf_2_0"
        assert body["sources"][0]["page_number"] == 2

    assert len(mock.prompts) == 2
    assert "[alice:git.pdf_2_0]" in mock.prompts[1]
    assert "A branch is a lightweight movable pointer" in mock.prompts[1]

    logs = _chat_logs()
    assert [(row.mode, row.status, row.streamed) for row in logs] == [("vector", "ok", False), ("hybrid", "ok", False)]
    assert logs[1].source_chunk_ids[0] == "alice:git.pdf_2_0"
    assert logs[1].answer.startswith("A branch")


def test_other_owner_cannot_retrieve_and_gets_not_found_without_llm_call(client, make_key):
    alice_key, _ = make_key(owner_id="alice")
    bob_key, _ = make_key(owner_id="bob")
    assert _ingest(client, alice_key).status_code == 200
    mock = llm.MockProvider(answer="should never be used")
    llm.set_provider(mock)

    for mode in ("vector", "hybrid"):
        res = _ask(client, bob_key, "What is a branch pointer?", mode=mode)
        assert res.status_code == 200
        assert res.json()["sources"] == []
        assert res.json()["answer"] == "not found in the documents"
    assert mock.prompts == []


def test_restart_rebuilds_bm25_from_database_and_returns_same_sources(app_env, make_key, qdrant):
    key, _ = make_key(owner_id="alice")
    llm.set_provider(llm.MockProvider())
    with TestClient(main.app) as first_process:
        assert _ingest(first_process, key).status_code == 200
        before = _ask(first_process, key, "reflog recover lost commits").json()["sources"]

    # Simulate a fresh process: all in-memory state gone. Qdrant (its own
    # volume in production) and the database survive.
    sparse._bm25, sparse._chunk_ids, sparse._chunk_lookup = None, [], {}
    index_sync.reset()
    retrieval._model = None

    with TestClient(main.app) as second_process:
        assert sorted(sparse._chunk_ids) == ["alice:git.pdf_1_0", "alice:git.pdf_2_0", "alice:git.pdf_3_0"]
        after = _ask(second_process, key, "reflog recover lost commits").json()["sources"]

    assert [s["chunk_id"] for s in after] == [s["chunk_id"] for s in before]
    assert after[0]["chunk_id"] == "alice:git.pdf_3_0"
    assert after == before


def test_reingest_shorter_document_removes_stale_chunks_everywhere(client, make_key, qdrant):
    key, _ = make_key(owner_id="alice")
    assert _ingest(client, key).status_code == 200
    shorter = make_pdf(["Git stores data as snapshots of the project."])

    res = _ingest(client, key, content=shorter)

    assert res.status_code == 200 and res.json()["chunks"] == 1
    assert [c["chunk_id"] for c in store.load_chunks()] == ["alice:git.pdf_1_0"]
    assert qdrant.count(vectorstore.QDRANT_COLLECTION).count == 1
    assert sparse._chunk_ids == ["alice:git.pdf_1_0"]
    assert len(store.list_documents("alice")) == 1


def test_ingest_pdf_without_text_is_rejected_and_nothing_is_stored(client, make_key, qdrant):
    key, _ = make_key(owner_id="alice")
    res = _ingest(client, key, name="scan.pdf", content=make_pdf(["", ""]))
    assert res.status_code == 400
    assert "no extractable text" in res.json()["detail"]
    assert store.list_documents("alice") == []


def test_ingest_corrupt_pdf_returns_400(client, make_key):
    key, _ = make_key(owner_id="alice")
    res = _ingest(client, key, name="bad.pdf", content=b"%PDF-1.4\nthis is not really a pdf")
    assert res.status_code == 400


def test_qdrant_failure_during_ingest_leaves_database_untouched(app_env, make_key, monkeypatch):
    key, _ = make_key(owner_id="alice")

    def qdrant_down(*_args, **_kwargs):
        raise ConnectionError("qdrant unreachable")

    monkeypatch.setattr(vectorstore, "upsert_chunks", qdrant_down)
    with TestClient(main.app, raise_server_exceptions=False) as client:
        res = _ingest(client, key)

    assert res.status_code == 500
    assert store.load_chunks() == []
    assert store.list_documents("alice") == []
    with db.get_session_factory()() as session:
        assert session.scalar(select(func.count()).select_from(db.Document)) == 0


def test_ask_stream_end_to_end_logs_streamed_exchange(client, make_key):
    key, _ = make_key(owner_id="alice")
    assert _ingest(client, key).status_code == 200
    llm.set_provider(llm.MockProvider(chunks=["Snapshots ", "[alice:git.pdf_1_0]."]))

    res = _ask(client, key, "How does git store data snapshots?", path="/ask/stream")

    assert res.status_code == 200
    events = _parse_sse(res.text)
    assert events[0][0] == "sources"
    assert events[0][1]["sources"][0]["chunk_id"] == "alice:git.pdf_1_0"
    assert "".join(d["text"] for e, d in events if e == "token") == "Snapshots [alice:git.pdf_1_0]."
    assert events[-1][0] == "done"
    (log,) = _chat_logs()
    assert (log.status, log.streamed, log.answer) == ("ok", True, "Snapshots [alice:git.pdf_1_0].")


def test_failed_generation_is_logged_with_status(client, make_key):
    key, _ = make_key(owner_id="alice")
    assert _ingest(client, key).status_code == 200
    llm.set_provider(llm.MockProvider(fail=True))

    assert _ask(client, key, "branch").status_code == 503
    (log,) = _chat_logs()
    assert (log.status, log.answer) == ("llm_unavailable", None)
    assert log.source_chunk_ids  # retrieval still happened and is recorded


def test_hybrid_ask_sees_chunks_written_by_another_worker(client, make_key, qdrant):
    key, _ = make_key(owner_id="alice")
    assert _ingest(client, key).status_code == 200
    llm.set_provider(llm.MockProvider())

    # Another worker/container ingests directly into the shared DB + Qdrant;
    # this process's BM25 was not rebuilt by that ingest.
    extra = {"chunk_id": "alice:other.pdf_1_0", "owner_id": "alice", "source": "other.pdf",
             "page_number": 1, "text": "Submodules embed one repository inside another."}
    from conftest import FakeEmbedder
    vectorstore.upsert_chunks([{**extra, "embedding": FakeEmbedder().encode(extra["text"])}], client=qdrant)
    store.replace_document("alice", "other.pdf", [extra], pages=1)
    assert "alice:other.pdf_1_0" not in sparse._chunk_ids

    res = _ask(client, key, "submodules embed repository")

    assert res.json()["sources"][0]["chunk_id"] == "alice:other.pdf_1_0"
    assert "alice:other.pdf_1_0" in sparse._chunk_ids
