"""Chunk store (database-backed).

The `chunks` table is the single source of truth for chunk text + metadata.
Both retrieval indexes are derived from it:
- BM25 (sparse.py) is rebuilt in memory from load_chunks() at startup and
  whenever chunk_store_version() changes;
- Qdrant holds the dense vectors under the same chunk_id.

Embeddings are deliberately not stored here — vectors belong in Qdrant.

This replaces the earlier data/processed/chunks.json file, which was local
to one container and had no locking around its read-modify-write.
"""

from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

import db
from db import Chunk, Document


def _session() -> Session:
    return db.get_session_factory()()


def _chunk_row(chunk: dict, document_id: int) -> Chunk:
    owner_id = chunk.get("owner_id")
    if not owner_id:
        raise ValueError(f"chunk {chunk.get('chunk_id')!r} has no owner_id")
    return Chunk(
        chunk_id=chunk["chunk_id"],
        document_id=document_id,
        owner_id=owner_id,
        source=chunk["source"],
        page_number=int(chunk["page_number"]),
        text=chunk["text"],
    )


def _get_or_create_document(session: Session, owner_id: str, filename: str) -> Document:
    document = session.scalar(
        select(Document).where(Document.owner_id == owner_id, Document.filename == filename)
    )
    if document is None:
        document = Document(owner_id=owner_id, filename=filename, pages=0, chunk_count=0)
        session.add(document)
        session.flush()
    return document


def replace_document(
    owner_id: str,
    filename: str,
    chunks: list[dict],
    pages: int,
    sha256: str | None = None,
) -> list[str]:
    """Atomically replace all chunks of (owner_id, filename) with `chunks`.

    Returns the chunk_ids that existed before but are not in the new set
    (e.g. the document got shorter), so callers can delete those vectors
    from Qdrant as well.
    """
    for chunk in chunks:
        if chunk.get("owner_id") != owner_id or chunk.get("source") != filename:
            raise ValueError("every chunk must belong to the document being replaced")

    with _session() as session, session.begin():
        document = _get_or_create_document(session, owner_id, filename)
        old_ids = set(session.scalars(select(Chunk.chunk_id).where(Chunk.document_id == document.id)))
        session.execute(delete(Chunk).where(Chunk.document_id == document.id))
        session.flush()
        session.add_all(_chunk_row(chunk, document.id) for chunk in chunks)
        document.pages = pages
        document.chunk_count = len(chunks)
        document.sha256 = sha256

    new_ids = {chunk["chunk_id"] for chunk in chunks}
    return sorted(old_ids - new_ids)


def upsert_chunks(new_chunks: Iterable[dict]) -> None:
    """Insert or update individual chunks, keyed by chunk_id.

    Chunks are grouped into documents by (owner_id, source); documents are
    created on first sight. Prefer replace_document() for whole-document
    ingests, which also removes stale chunks.
    """
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for chunk in new_chunks:
        if not chunk.get("owner_id"):
            raise ValueError(f"chunk {chunk.get('chunk_id')!r} has no owner_id")
        grouped[(chunk["owner_id"], chunk["source"])].append(chunk)

    with _session() as session, session.begin():
        for (owner_id, filename), chunks in grouped.items():
            document = _get_or_create_document(session, owner_id, filename)
            for chunk in chunks:
                session.merge(_chunk_row(chunk, document.id))
            session.flush()
            document.chunk_count = session.scalar(
                select(func.count()).select_from(Chunk).where(Chunk.document_id == document.id)
            )


def load_chunks(owner_id: str | None = None) -> list[dict]:
    """Return chunk records as plain dicts (the shape sparse.py and fusion expect)."""
    stmt = select(Chunk).order_by(Chunk.chunk_id)
    if owner_id is not None:
        stmt = stmt.where(Chunk.owner_id == owner_id)
    with _session() as session:
        return [
            {
                "chunk_id": row.chunk_id,
                "text": row.text,
                "source": row.source,
                "page_number": row.page_number,
                "owner_id": row.owner_id,
            }
            for row in session.scalars(stmt)
        ]


def chunk_store_version() -> tuple[int, str | None]:
    """Cheap fingerprint of the chunk table; changes whenever chunks are added/replaced/removed."""
    with _session() as session:
        count, newest = session.execute(select(func.count(Chunk.chunk_id), func.max(Chunk.created_at))).one()
    return int(count), (newest.isoformat() if newest is not None else None)


def list_documents(owner_id: str) -> list[dict]:
    with _session() as session:
        rows = session.scalars(
            select(Document).where(Document.owner_id == owner_id).order_by(Document.filename)
        )
        return [
            {"filename": d.filename, "pages": d.pages, "chunks": d.chunk_count, "sha256": d.sha256}
            for d in rows
        ]
