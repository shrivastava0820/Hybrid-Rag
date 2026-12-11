"""Alembic migrations, the database-backed chunk store, BM25 sync, and chat logs."""

import logging

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
import pytest
from sqlalchemy import create_engine, inspect, select

import chat_log
import db
import index_sync
import sparse
import store

EXPECTED_TABLES = {"alembic_version", "api_keys", "documents", "chunks", "chat_logs"}


def _chunk(owner, source, page, idx, text):
    return {
        "chunk_id": f"{owner}:{source}_{page}_{idx}",
        "owner_id": owner,
        "source": source,
        "page_number": page,
        "text": text,
    }


def test_migration_creates_all_tables_and_matches_models(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    try:
        db.run_migrations(url)
        engine = create_engine(url)
        assert set(inspect(engine).get_table_names()) == EXPECTED_TABLES
        with engine.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), db.Base.metadata)
        assert diffs == [], f"ORM models and migrations disagree: {diffs}"
        engine.dispose()
    finally:
        db.reset_db_cache()


def test_migration_downgrade_and_reupgrade(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    from alembic import command
    from alembic.config import Config

    try:
        db.run_migrations(url)
        cfg = Config(str(db.ALEMBIC_INI))
        cfg.set_main_option("script_location", str(db.MIGRATIONS_DIR))
        cfg.attributes["database_url"] = url
        command.downgrade(cfg, "base")
        engine = create_engine(url)
        assert set(inspect(engine).get_table_names()) == {"alembic_version"}
        engine.dispose()

        db.run_migrations(url)
        engine = create_engine(url)
        assert set(inspect(engine).get_table_names()) == EXPECTED_TABLES
        engine.dispose()
    finally:
        db.reset_db_cache()


def test_replace_document_stores_chunks_and_reports_stale_ids(app_env):
    v1 = [_chunk("alice", "g.pdf", 1, i, f"text {i}") for i in range(3)]
    assert store.replace_document("alice", "g.pdf", v1, pages=1, sha256="a" * 64) == []
    assert [c["chunk_id"] for c in store.load_chunks()] == [c["chunk_id"] for c in v1]
    assert store.list_documents("alice") == [{"filename": "g.pdf", "pages": 1, "chunks": 3, "sha256": "a" * 64}]

    v2 = [_chunk("alice", "g.pdf", 1, 0, "new text 0")]
    stale = store.replace_document("alice", "g.pdf", v2, pages=1)

    assert stale == ["alice:g.pdf_1_1", "alice:g.pdf_1_2"]
    assert store.load_chunks() == [v2[0]]
    assert store.list_documents("alice")[0]["chunks"] == 1


def test_replace_document_rejects_chunks_of_another_document(app_env):
    with pytest.raises(ValueError):
        store.replace_document("alice", "g.pdf", [_chunk("bob", "g.pdf", 1, 0, "x")], pages=1)
    with pytest.raises(ValueError):
        store.replace_document("alice", "g.pdf", [_chunk("alice", "other.pdf", 1, 0, "x")], pages=1)
    assert store.load_chunks() == []


def test_upsert_chunks_requires_owner_and_merges_by_id(app_env):
    with pytest.raises(ValueError, match="owner_id"):
        store.upsert_chunks([{"chunk_id": "x", "source": "s.pdf", "page_number": 1, "text": "t"}])

    store.upsert_chunks([_chunk("alice", "s.pdf", 1, 0, "first")])
    store.upsert_chunks([_chunk("alice", "s.pdf", 1, 0, "second"), _chunk("alice", "s.pdf", 2, 0, "p2")])

    assert [c["text"] for c in store.load_chunks()] == ["second", "p2"]
    assert store.list_documents("alice")[0]["chunks"] == 2


def test_load_chunks_filters_by_owner(app_env):
    store.upsert_chunks([_chunk("alice", "s.pdf", 1, 0, "a"), _chunk("bob", "s.pdf", 1, 0, "b")])
    assert [c["owner_id"] for c in store.load_chunks(owner_id="bob")] == ["bob"]


def test_chunk_store_version_changes_on_every_write(app_env):
    v0 = store.chunk_store_version()
    assert v0 == (0, None)
    store.replace_document("alice", "g.pdf", [_chunk("alice", "g.pdf", 1, 0, "x")], pages=1)
    v1 = store.chunk_store_version()
    store.replace_document("alice", "g.pdf", [_chunk("alice", "g.pdf", 1, 0, "y")], pages=1)
    v2 = store.chunk_store_version()
    assert len({v0, v1, v2}) == 3


def test_index_sync_rebuilds_bm25_only_when_database_changed(app_env):
    # Several background docs: with only 2 docs, Okapi IDF for a term in 1 of
    # them is log(1.5/1.5) = 0 and BM25 can't rank anything.
    background = [_chunk("alice", "s.pdf", 1, i, f"zebra crossing number {i}") for i in range(4)]
    store.upsert_chunks(background)
    assert index_sync.rebuild() == 4
    assert index_sync.ensure_fresh() is False

    # Simulates another worker/container writing to the shared database.
    store.upsert_chunks([_chunk("alice", "s.pdf", 2, 0, "quokka habitat")])
    assert "alice:s.pdf_2_0" not in sparse._chunk_ids
    assert index_sync.ensure_fresh() is True
    assert "alice:s.pdf_2_0" in sparse._chunk_ids
    assert [c["chunk_id"] for c in sparse.search("quokka", top_k=1, owner_id="alice")] == ["alice:s.pdf_2_0"]


def test_chat_log_record_persists_row(app_env):
    chat_log.record(
        api_key_id=None, owner_id="alice", question="q?", answer="a", mode="hybrid", top_k=3,
        source_chunk_ids=["c1", "c2"], status="ok", streamed=False, latency_ms=12.5,
    )
    with db.get_session_factory()() as session:
        (row,) = session.scalars(select(db.ChatLog)).all()
    assert (row.owner_id, row.question, row.answer, row.source_chunk_ids, row.status) == (
        "alice", "q?", "a", ["c1", "c2"], "ok"
    )


def test_chat_log_failures_never_raise(app_env, monkeypatch, caplog):
    def broken_factory():
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "get_session_factory", broken_factory)
    with caplog.at_level(logging.ERROR, logger="rag.chat_log"):
        chat_log.record(
            api_key_id=None, owner_id="alice", question="q", answer=None, mode="vector", top_k=1,
            source_chunk_ids=[], status="ok", streamed=False, latency_ms=None,
        )
    assert any("Failed to record chat log" in r.getMessage() for r in caplog.records)
