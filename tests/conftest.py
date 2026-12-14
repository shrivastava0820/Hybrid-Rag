"""Pytest configuration and fixtures for the Hybrid RAG service.

Real dependencies are used wherever they are cheap: tiktoken (chunking),
rank_bm25 (sparse), qdrant-client in local in-memory mode (a real Qdrant
engine, no server), SQLAlchemy + Alembic migrations on SQLite.

Only the heavy ML models are replaced, by deterministic fakes, so the suite
never downloads model weights:
- FakeEmbedder (stands in for the BGE bi-encoder): hashed bag-of-words
- FakeReranker (stands in for the BGE cross-encoder): query/text token overlap

No test talks to Gemini: LLM_PROVIDER is forced to "mock" and every
GeminiProvider in tests is built with a fake HTTP transport.
"""

import hashlib
import importlib.util
from pathlib import Path
import re
import sys
import types

from fastapi.testclient import TestClient
import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
for path in (str(REPO_ROOT), str(SRC_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

# sentence-transformers pulls in torch (~GBs). When it is not installed, give
# embeddings.py / reranker.py an importable placeholder; the fixtures below
# swap in the fake models either way, so the real package is never used.
if importlib.util.find_spec("sentence_transformers") is None:
    _st = types.ModuleType("sentence_transformers")

    class _NotAvailable:
        def __init__(self, *_args, **_kwargs) -> None:
            raise RuntimeError("sentence-transformers is not installed; tests must use the fake models")

    _st.SentenceTransformer = _NotAvailable
    _st.CrossEncoder = _NotAvailable
    sys.modules["sentence_transformers"] = _st

from qdrant_client import QdrantClient  # noqa: E402

from auth import create_api_key  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import embeddings  # noqa: E402
import index_sync  # noqa: E402
import llm  # noqa: E402
import main  # noqa: E402
import rate_limit  # noqa: E402
import reranker  # noqa: E402
import retrieval  # noqa: E402
import sparse  # noqa: E402
import vectorstore  # noqa: E402

FAKE_DIM = 64
_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


class FakeEmbedder:
    """Deterministic hashed bag-of-words embedder (L2-normalised), same API as SentenceTransformer."""

    def encode(self, texts, batch_size=32, show_progress_bar=False, convert_to_numpy=True, **_kwargs):
        single = isinstance(texts, str)
        batch = [texts] if single else list(texts)
        vectors = np.zeros((len(batch), FAKE_DIM), dtype=np.float32)
        for row, text in enumerate(batch):
            for token in _tokens(text):
                bucket = int(hashlib.md5(token.encode()).hexdigest(), 16) % FAKE_DIM
                vectors[row, bucket] += 1.0
            norm = np.linalg.norm(vectors[row])
            if norm:
                vectors[row] /= norm
        return vectors[0] if single else vectors


class FakeReranker:
    """Deterministic cross-encoder stand-in: fraction of query tokens present in the text."""

    def predict(self, pairs):
        scores = []
        for query, text in pairs:
            q, t = set(_tokens(query)), set(_tokens(text))
            scores.append(len(q & t) / len(q) if q else 0.0)
        return np.array(scores, dtype=np.float32)


@pytest.fixture()
def qdrant() -> QdrantClient:
    client = QdrantClient(location=":memory:")
    yield client
    client.close()


@pytest.fixture()
def app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qdrant: QdrantClient):
    """Isolate database, data dir, Qdrant, models, LLM provider and limiters per test."""
    data_dir = tmp_path / "data"
    db_url = f"sqlite:///{(tmp_path / 'rag.db').as_posix()}"

    monkeypatch.setattr(config, "APP_ENV", "test")
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_URL", db_url)
    monkeypatch.setattr(config, "DB_AUTO_MIGRATE", True)
    monkeypatch.setattr(config, "API_KEY_HASH_SECRET", "unit-test-hmac-secret-key-0123456789")
    monkeypatch.setattr(config, "RATE_LIMIT_REQUESTS", 5)
    monkeypatch.setattr(config, "RATE_LIMIT_WINDOW_SECONDS", 60)
    monkeypatch.setattr(config, "REDIS_URL", "")
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 100)
    monkeypatch.setattr(config, "LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 100)
    monkeypatch.setattr(config, "LLM_GLOBAL_MAX_CALLS_PER_DAY", 0)
    monkeypatch.setattr(config, "MAX_UPLOAD_SIZE_BYTES", 1024 * 1024)
    monkeypatch.setattr(config, "MAX_QUESTION_LENGTH", 200)
    monkeypatch.setattr(config, "MAX_TOP_K", 20)
    monkeypatch.setattr(config, "LLM_PROVIDER", "mock")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    monkeypatch.setattr(config, "GEMINI_MODEL", "")
    monkeypatch.setattr(config, "GEMINI_FALLBACK_MODEL", "")
    llm.set_provider(None)

    # Real (in-memory) Qdrant with the fake embedder's dimension.
    monkeypatch.setattr(vectorstore, "EMBEDDING_DIM", FAKE_DIM)
    monkeypatch.setattr(vectorstore, "get_client", lambda: qdrant)

    # Fake models everywhere a real one could be loaded.
    embedder = FakeEmbedder()
    monkeypatch.setattr(embeddings, "load_embedding_model", lambda: embedder)
    monkeypatch.setattr(retrieval, "load_embedding_model", lambda: embedder)
    monkeypatch.setattr(retrieval, "_model", None)
    monkeypatch.setattr(reranker, "_model", FakeReranker())

    db.reset_db_cache()
    db.init_db(db_url)
    rate_limit.reset_rate_limiter()
    index_sync.reset()
    sparse._bm25 = None
    sparse._chunk_ids = []
    sparse._chunk_lookup = {}

    yield tmp_path

    llm.set_provider(None)
    db.reset_db_cache()
    rate_limit.reset_rate_limiter()
    index_sync.reset()


@pytest.fixture()
def client(app_env):
    with TestClient(main.app) as test_client:
        yield test_client


@pytest.fixture()
def make_key(app_env):
    def _make_key(
        owner_id: str = "user-a",
        name: str = "test-key",
        scopes: str = "ingest,ask",
        is_active: bool = True,
        rate_limit_per_minute: int | None = None,
    ) -> tuple[str, db.ApiKey]:
        SessionLocal = db.get_session_factory()
        with SessionLocal() as session:
            return create_api_key(
                session,
                owner_id=owner_id,
                name=name,
                scopes=scopes,
                is_active=is_active,
                rate_limit_per_minute=rate_limit_per_minute,
            )

    return _make_key
