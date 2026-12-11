"""Pytest configuration and fixtures for the Hybrid RAG service."""

from dataclasses import dataclass
import importlib.util
from pathlib import Path
import sys
import types

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
for path in (str(REPO_ROOT), str(SRC_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)


def _install_missing_optional_stubs() -> list[str]:
    """Install lightweight stubs only for packages absent in the test environment."""
    stubbed: list[str] = []

    if importlib.util.find_spec("tiktoken") is None:
        tiktoken_mod = types.ModuleType("tiktoken")

        class _SimpleEncoding:
            def encode(self, text: str) -> list[bytes]:
                return [w.encode("utf-8") for w in text.split(" ")] if text else []

            def decode(self, tokens: list[bytes]) -> str:
                return " ".join(t.decode("utf-8") for t in tokens)

        tiktoken_mod.get_encoding = lambda _name: _SimpleEncoding()
        sys.modules["tiktoken"] = tiktoken_mod
        stubbed.append("tiktoken")

    if importlib.util.find_spec("sentence_transformers") is None:
        st_mod = types.ModuleType("sentence_transformers")

        class _StubModel:
            def __init__(self, *_args, **_kwargs) -> None:
                pass

            def encode(self, texts, **_kwargs):
                if isinstance(texts, str):
                    return [0.1, 0.2, 0.3]
                return [[0.1, 0.2, 0.3] for _ in texts]

            def predict(self, pairs):
                return [0.5 for _ in pairs]

        st_mod.SentenceTransformer = _StubModel
        st_mod.CrossEncoder = _StubModel
        sys.modules["sentence_transformers"] = st_mod
        stubbed.append("sentence_transformers")

    if importlib.util.find_spec("rank_bm25") is None:
        bm25_mod = types.ModuleType("rank_bm25")

        class _StubBM25Okapi:
            def __init__(self, corpus: list[list[str]]) -> None:
                self._corpus = corpus

            def get_scores(self, query_tokens: list[str]) -> list[float]:
                qset = set(query_tokens)
                return [float(sum(1 for tok in doc if tok in qset)) for doc in self._corpus]

        bm25_mod.BM25Okapi = _StubBM25Okapi
        sys.modules["rank_bm25"] = bm25_mod
        stubbed.append("rank_bm25")

    if importlib.util.find_spec("qdrant_client") is None:
        qc_mod = types.ModuleType("qdrant_client")
        qc_http = types.ModuleType("qdrant_client.http")
        qc_models = types.ModuleType("qdrant_client.http.models")

        @dataclass
        class _PointStruct:
            id: str
            vector: list[float]
            payload: dict

        @dataclass
        class _VectorParams:
            size: int
            distance: str

        class _Distance:
            COSINE = "Cosine"

        @dataclass
        class _MatchValue:
            value: object

        @dataclass
        class _FieldCondition:
            key: str
            match: _MatchValue

        @dataclass
        class _Filter:
            must: list

        class _QdrantClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

        qc_models.PointStruct = _PointStruct
        qc_models.VectorParams = _VectorParams
        qc_models.Distance = _Distance
        qc_models.MatchValue = _MatchValue
        qc_models.FieldCondition = _FieldCondition
        qc_models.Filter = _Filter
        qc_http.models = qc_models
        qc_mod.QdrantClient = _QdrantClient
        qc_mod.http = qc_http

        sys.modules["qdrant_client"] = qc_mod
        sys.modules["qdrant_client.http"] = qc_http
        sys.modules["qdrant_client.http.models"] = qc_models
        stubbed.append("qdrant_client")

    return stubbed


STUBBED_PACKAGES = _install_missing_optional_stubs()

import config  # noqa: E402
import db  # noqa: E402
import llm  # noqa: E402
import main  # noqa: E402
import rate_limit  # noqa: E402
import sparse  # noqa: E402
from auth import create_api_key  # noqa: E402


@pytest.fixture()
def app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate database, chunk store, data directory, and rate limiter per test."""
    data_dir = tmp_path / "data"
    processed_dir = data_dir / "processed"
    chunks_path = processed_dir / "chunks.json"
    db_url = f"sqlite:///{(tmp_path / 'auth.db').as_posix()}"

    monkeypatch.setattr(config, "APP_ENV", "test")
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "PROCESSED_DIR", processed_dir)
    monkeypatch.setattr(config, "CHUNKS_PATH", chunks_path)
    monkeypatch.setattr(config, "DATABASE_URL", db_url)
    monkeypatch.setattr(config, "API_KEY_HASH_SECRET", "unit-test-hmac-secret-key-0123456789")
    monkeypatch.setattr(config, "RATE_LIMIT_REQUESTS", 5)
    monkeypatch.setattr(config, "RATE_LIMIT_WINDOW_SECONDS", 60)
    monkeypatch.setattr(config, "REDIS_URL", "")
    monkeypatch.setattr(config, "MAX_UPLOAD_SIZE_BYTES", 1024 * 1024)
    monkeypatch.setattr(config, "MAX_QUESTION_LENGTH", 200)
    monkeypatch.setattr(config, "MAX_TOP_K", 20)
    monkeypatch.setattr(config, "LLM_PROVIDER", "mock")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    monkeypatch.setattr(config, "GEMINI_MODEL", "")
    monkeypatch.setattr(config, "GEMINI_FALLBACK_MODEL", "")
    llm.set_provider(None)

    db.reset_db_cache()
    db.init_db(db_url)
    rate_limit.reset_rate_limiter()
    sparse._bm25 = None
    sparse._chunk_ids = []
    sparse._chunk_lookup = {}

    yield tmp_path

    llm.set_provider(None)
    db.reset_db_cache()
    rate_limit.reset_rate_limiter()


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

