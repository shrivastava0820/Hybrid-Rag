"""Central configuration.

Every tunable the README calls out as "a parameter, not a hardcoded magic
number" (chunk size/overlap, top-k, RRF k, rerank top-N) lives here, each
overridable via an environment variable so behavior can change per
deployment without touching code.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _int_env(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _float_env(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


# --- Environment ---
APP_ENV = os.getenv("APP_ENV", "development")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

# --- Chunking (Step 1) ---
CHUNK_SIZE_TOKENS = _int_env("CHUNK_SIZE_TOKENS", 400)
CHUNK_OVERLAP_TOKENS = _int_env("CHUNK_OVERLAP_TOKENS", 50)

# --- Retrieval top-k (Steps 2, 4, 9) ---
DEFAULT_TOP_K = _int_env("DEFAULT_TOP_K", 5)

# --- Hybrid retrieval (Steps 6-8) ---
RRF_K = _int_env("RRF_K", 60)
FUSION_CANDIDATE_POOL = _int_env("FUSION_CANDIDATE_POOL", 30)  # how many each of dense/sparse feed into RRF
RERANK_TOP_N = _int_env("RERANK_TOP_N", 20)  # how many fused candidates go to the cross-encoder

# --- Dense embeddings ---
EMBEDDING_MODEL_NAME = os.getenv("EMBEDDING_MODEL_NAME", "BAAI/bge-small-en-v1.5")
EMBEDDING_DIM = _int_env("EMBEDDING_DIM", 384)  # bge-small-en-v1.5 output dimension

# --- Cross-encoder reranker (Step 8) ---
RERANKER_MODEL_NAME = os.getenv("RERANKER_MODEL_NAME", "BAAI/bge-reranker-base")

# --- Qdrant vector store (Step 2) ---
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")
QDRANT_COLLECTION = os.getenv("QDRANT_COLLECTION", "rag_chunks")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY", "")

# --- Generation LLM (Step 3) ---
# LLM_PROVIDER selects the backend: "gemini" (Google Gemini API) or "mock"
# (offline canned answers, for tests/local dev). Model names are config only.
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "gemini")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "")
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "")
GEMINI_BASE_URL = os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta")
GEMINI_CONNECT_TIMEOUT_SECONDS = _float_env("GEMINI_CONNECT_TIMEOUT_SECONDS", 10.0)
GEMINI_TIMEOUT_SECONDS = _float_env("GEMINI_TIMEOUT_SECONDS", 60.0)  # read timeout
GEMINI_MAX_RETRIES = _int_env("GEMINI_MAX_RETRIES", 3)
GEMINI_BACKOFF_BASE_SECONDS = _float_env("GEMINI_BACKOFF_BASE_SECONDS", 0.5)
GEMINI_BACKOFF_MAX_SECONDS = _float_env("GEMINI_BACKOFF_MAX_SECONDS", 8.0)

# --- Uploaded PDFs (chunks themselves live in the database) ---
DATA_DIR = Path(os.getenv("DATA_DIR", str(Path(__file__).resolve().parent.parent / "data")))

# --- Auth & Database ---
# Postgres in docker-compose / production, e.g.
#   postgresql+psycopg://rag:<password>@postgres:5432/rag
# Defaults to a local SQLite file for quick local dev.
DATABASE_URL = os.getenv("DATABASE_URL") or f"sqlite:///{(DATA_DIR / 'rag.db').as_posix()}"
# Run `alembic upgrade head` on app startup. Disable when migrations run as a
# separate deploy step (e.g. several workers/containers starting at once).
DB_AUTO_MIGRATE = os.getenv("DB_AUTO_MIGRATE", "true").strip().lower() == "true"
API_KEY_HASH_SECRET = os.getenv("API_KEY_HASH_SECRET", "")
# Placeholder values shipped in .env.example; refused at startup in production.
KNOWN_PLACEHOLDER_SECRETS = frozenset(
    {
        "change-me-to-a-random-32-byte-secret",
        "local-dev-secret-change-in-production",
    }
)
MIN_SECRET_LENGTH = 32

# --- Rate Limiting ---
RATE_LIMIT_REQUESTS = _int_env("RATE_LIMIT_REQUESTS", 60)
RATE_LIMIT_WINDOW_SECONDS = _int_env("RATE_LIMIT_WINDOW_SECONDS", 60)
REDIS_URL = os.getenv("REDIS_URL", "")
# Caps on outbound LLM (Gemini) calls per rolling minute; 0 disables a cap.
# Every HTTP attempt counts (retries + fallback included), so set the global
# cap at or below your Gemini quota's requests-per-minute. The defaults are
# deliberately conservative so an unconfigured deployment stays inside a
# free-tier key's limits; raise them only to match your actual quota.
LLM_GLOBAL_MAX_CALLS_PER_MINUTE = _int_env("LLM_GLOBAL_MAX_CALLS_PER_MINUTE", 8)
LLM_PER_KEY_MAX_CALLS_PER_MINUTE = _int_env("LLM_PER_KEY_MAX_CALLS_PER_MINUTE", 4)
# Rolling 24h cap on all outbound LLM calls (0 disables). Gemini's free tier
# also has a requests-per-day quota; staying under it turns "quota exhausted"
# into a clear 429 instead of failed calls. In-memory state resets when the
# app restarts (Redis keeps it), so this is a guard rail, not an accounting system.
LLM_GLOBAL_MAX_CALLS_PER_DAY = _int_env("LLM_GLOBAL_MAX_CALLS_PER_DAY", 200)

# --- Input Validation ---
MAX_UPLOAD_SIZE_BYTES = _int_env("MAX_UPLOAD_SIZE_BYTES", 20 * 1024 * 1024)
MAX_QUESTION_LENGTH = _int_env("MAX_QUESTION_LENGTH", 1000)
MAX_TOP_K = _int_env("MAX_TOP_K", 20)
