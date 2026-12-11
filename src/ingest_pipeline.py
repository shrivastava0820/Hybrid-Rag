"""Ingestion pipeline glue.

Wires ingestion.py (parse + chunk) -> embeddings.py (dense vectors) ->
vectorstore.py (Qdrant upsert) -> store.py (chunks table, the source of
truth) -> index_sync (BM25 rebuild) into the single flow the /ingest
endpoint and the CLI bulk-ingest below both call.

Ordering matters: vectors are written to Qdrant *before* the database
transaction commits. If embedding or Qdrant fails, the database (and so
BM25) is untouched and the request fails cleanly. Qdrant upserts are
idempotent (deterministic point ids), so a retry after a failed DB commit
just overwrites the same points.
"""

import argparse
import hashlib
from pathlib import Path

import embeddings
import index_sync
import store
import vectorstore
from config import DATA_DIR
from ingestion import chunk_page, parse_pdf


class EmptyDocumentError(ValueError):
    """The PDF has no extractable text (e.g. scanned images only)."""


def ingest_document(pdf_path: Path, model=None, owner_id: str | None = None) -> dict:
    """Run one PDF through parse -> chunk -> embed -> Qdrant -> DB -> BM25.

    Returns a small summary dict (pages/chunks counts) so callers (the API
    endpoint, the bulk CLI below) can report what happened.
    """
    if not owner_id:
        raise ValueError("owner_id is required to ingest a document")

    pages = parse_pdf(pdf_path)

    chunks = []
    for page in pages:
        chunks.extend(chunk_page(page))
    if not chunks:
        raise EmptyDocumentError("PDF contains no extractable text")

    for chunk in chunks:
        chunk["owner_id"] = owner_id
        chunk["chunk_id"] = f"{owner_id}:{chunk['chunk_id']}"

    model = model or embeddings.load_embedding_model()
    embedded_chunks = embeddings.embed_chunks(chunks, model)
    vectorstore.upsert_chunks(embedded_chunks)

    stale_ids = store.replace_document(
        owner_id=owner_id,
        filename=pdf_path.name,
        chunks=chunks,
        pages=len(pages),
        sha256=hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
    )
    if stale_ids:
        vectorstore.delete_chunks(stale_ids)

    index_sync.rebuild()  # keep this process's BM25 in sync immediately

    return {"source": pdf_path.name, "pages": len(pages), "chunks": len(chunks)}


def ingest_all(owner_id: str, data_dir: Path = DATA_DIR) -> list[dict]:
    """Bulk-ingest every PDF already sitting in data_dir for one owner.

    Used to seed the index from the repo's sample PDFs (for eval-set
    building, etc.) without uploading each one through the API individually.
    """
    model = embeddings.load_embedding_model()
    return [
        ingest_document(pdf_path, model=model, owner_id=owner_id)
        for pdf_path in sorted(data_dir.glob("*.pdf"))
    ]


if __name__ == "__main__":
    import db

    parser = argparse.ArgumentParser(description="Bulk-ingest PDFs from a directory for one owner")
    parser.add_argument("--owner", required=True, help="owner_id the documents belong to")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    args = parser.parse_args()

    db.init_db()
    for summary in ingest_all(args.owner, args.data_dir):
        print(f"{summary['source']}: {summary['pages']} pages, {summary['chunks']} chunks")
