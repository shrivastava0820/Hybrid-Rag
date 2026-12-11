"""Keeps the in-memory BM25 index in sync with the chunks table.

The BM25 index itself is cheap to rebuild and is not persisted; the chunks
it is built from are (Postgres). Each process rebuilds it:
- at startup (main.py lifespan), so a restart loses nothing;
- after its own ingests;
- lazily before a hybrid query when another worker/container changed the
  chunks table (detected via store.chunk_store_version()).
"""

import threading

import sparse
import store

_lock = threading.Lock()
_built_version: tuple[int, str | None] | None = None


def rebuild() -> int:
    """Rebuild BM25 from the database now. Returns the number of indexed chunks."""
    global _built_version
    with _lock:
        version = store.chunk_store_version()
        sparse.build_index()
        _built_version = version
        return version[0]


def ensure_fresh() -> bool:
    """Rebuild BM25 if the chunks table changed since the last build. Returns True if rebuilt."""
    if store.chunk_store_version() == _built_version:
        return False
    rebuild()
    return True


def reset() -> None:
    """Forget the built version (tests / simulated restarts)."""
    global _built_version
    _built_version = None
