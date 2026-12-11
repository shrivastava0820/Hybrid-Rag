"""Chunk store.

Persists the plain-text chunk records produced by ingestion.py as JSON, so
they act as the single source of truth that both the dense (Qdrant) and
sparse (BM25) indexes are built from. Embeddings are deliberately not
persisted here — this file holds pre-embedding chunk records only.
"""

import json
import os
from pathlib import Path
import tempfile

import config


def save_chunks(chunks: list[dict], path: Path | None = None) -> None:
    """Write chunk records to disk as a JSON array, replacing any existing file atomically."""
    target = Path(path) if path is not None else config.CHUNKS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)

    # Strip embeddings if present — this store is the pre-embedding source of
    # truth; vectors belong in the vector store, not duplicated on disk here.
    plain_chunks = [{k: v for k, v in chunk.items() if k != "embedding"} for chunk in chunks]

    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".chunks_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(plain_chunks, f, ensure_ascii=False, indent=2)
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def load_chunks(path: Path | None = None) -> list[dict]:
    """Read chunk records back from disk. Returns [] if the store doesn't exist yet."""
    target = Path(path) if path is not None else config.CHUNKS_PATH
    if not target.exists():
        return []

    with open(target, "r", encoding="utf-8") as f:
        return json.load(f)


def upsert_chunks(new_chunks: list[dict], path: Path | None = None) -> list[dict]:
    """Merge new_chunks into the existing store, keyed by chunk_id.

    Re-ingesting the same source document produces the same chunk_ids
    (source name + page + index are all deterministic), so this replaces
    stale chunks for that id rather than duplicating them, while chunks
    from other documents are left untouched.
    """
    target = Path(path) if path is not None else config.CHUNKS_PATH
    existing = {chunk["chunk_id"]: chunk for chunk in load_chunks(target)}

    for chunk in new_chunks:
        existing[chunk["chunk_id"]] = {k: v for k, v in chunk.items() if k != "embedding"}

    merged = list(existing.values())
    save_chunks(merged, target)
    return merged
