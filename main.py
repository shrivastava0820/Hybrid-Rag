"""FastAPI application entrypoint for the RAG service.

Wires up the ingestion and ask endpoints. Route handlers stay thin —
all retrieval/generation logic lives in src/, this file just adapts it to
HTTP.
"""

from contextlib import asynccontextmanager
import logging
from pathlib import Path
import sys
from typing import Literal

# src/ modules import each other with bare names (e.g. `from config import
# ...`), matching the convention already used in embeddings.py's __main__
# block. Adding src/ to sys.path once here lets every src module be
# imported the same way regardless of whether it's the top-level script or
# imported as a dependency of another src module.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from collections.abc import Iterator
from contextlib import nullcontext
import json
import re
import time
import uuid

from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, field_validator
from pypdf.errors import PdfReadError
from sqlalchemy import text

from auth import require_scope, verify_api_key
import chat_log
import config
from config import DEFAULT_TOP_K
import db
from db import ApiKey, init_db
import generation
import index_sync
import ingest_pipeline
import llm
import observability
from observability import timed
import rate_limit
import retrieval
import vectorstore

observability.setup_logging(config.LOG_LEVEL)
require_ingest = require_scope("ingest")
require_ask = require_scope("ask")
logger = logging.getLogger("rag")

LLM_UNAVAILABLE_MESSAGE = (
    "The answer service is temporarily unavailable. Please try again in a few moments."
)
LLM_KEY_LIMIT_MESSAGE = (
    "You have reached your answer limit for this minute. Please wait and try again."
)
LLM_GLOBAL_LIMIT_MESSAGE = (
    "The answer service is at capacity right now. Please try again in a minute."
)
LLM_DAILY_LIMIT_MESSAGE = (
    "The answer service has used up today's quota. Please try again later."
)
LLM_LIMIT_MESSAGES = {"key": LLM_KEY_LIMIT_MESSAGE, "daily": LLM_DAILY_LIMIT_MESSAGE}


def validate_secrets() -> None:
    """Fail fast on missing/weak secrets instead of erroring on the first request."""
    secret = config.API_KEY_HASH_SECRET
    if not secret:
        raise RuntimeError("API_KEY_HASH_SECRET must be set")
    if config.APP_ENV == "production":
        if secret in config.KNOWN_PLACEHOLDER_SECRETS:
            raise RuntimeError("API_KEY_HASH_SECRET is a placeholder value; generate a real secret")
        if len(secret) < config.MIN_SECRET_LENGTH:
            raise RuntimeError(
                f"API_KEY_HASH_SECRET must be at least {config.MIN_SECRET_LENGTH} characters in production"
            )
    validate_llm_config()


def validate_llm_config() -> None:
    """Check LLM provider settings. Hard failure in production, warning elsewhere."""
    provider = config.LLM_PROVIDER.strip().lower()
    if provider not in {"gemini", "mock"}:
        raise RuntimeError(f"LLM_PROVIDER must be 'gemini' or 'mock', got {provider!r}")

    problems: list[str] = []
    if provider == "mock" and config.APP_ENV == "production":
        problems.append("LLM_PROVIDER=mock is not allowed in production")
    if provider == "gemini":
        if not config.GEMINI_API_KEY:
            problems.append("GEMINI_API_KEY is not set")
        if not config.GEMINI_MODEL:
            problems.append("GEMINI_MODEL is not set")
    if not problems:
        return
    if config.APP_ENV == "production":
        raise RuntimeError("; ".join(problems))
    for problem in problems:
        logger.warning("%s; /ask will return 503 until this is fixed", problem)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_secrets()
    if config.DB_AUTO_MIGRATE:
        init_db()  # alembic upgrade head
    # BM25 lives in memory; rebuild it from the chunks table so a restart
    # serves exactly the same sparse results as before.
    indexed = index_sync.rebuild()
    logger.info("BM25 index rebuilt from database: %d chunks", indexed)
    # Create the Qdrant collection up front: otherwise /ask before the first
    # ingest fails with "collection not found" (500).
    try:
        vectorstore.ensure_collection(vectorstore.get_client())
    except Exception as exc:  # noqa: BLE001 - /health reports Qdrant problems
        logger.warning("Could not ensure Qdrant collection at startup (%s)", type(exc).__name__)
    yield


app = FastAPI(title="RAG Service", lifespan=lifespan)

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


@app.middleware("http")
async def observe_requests(request: Request, call_next):
    """Request ID propagation, one structured access-log line, HTTP metrics."""
    incoming = request.headers.get("x-request-id", "")
    request_id = incoming if _REQUEST_ID_RE.fullmatch(incoming) else uuid.uuid4().hex
    token = observability.request_id_var.set(request_id)
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-ID"] = request_id
        return response
    except Exception:
        observability.ERRORS.labels(type="unhandled_exception").inc()
        logger.exception("unhandled error")
        raise
    finally:
        elapsed = time.perf_counter() - start
        route = getattr(request.scope.get("route"), "path", "unmatched")
        observability.HTTP_REQUESTS.labels(method=request.method, route=route, status=str(status)).inc()
        observability.HTTP_LATENCY.labels(method=request.method, route=route).observe(elapsed)
        if status >= 500:
            observability.ERRORS.labels(type="http_5xx").inc()
        logger.info(
            "request",
            extra={"method": request.method, "route": route, "status": status,
                   "duration_ms": round(elapsed * 1000, 2)},
        )
        observability.request_id_var.reset(token)


@app.get("/health")
def health(response: Response) -> dict:
    """Readiness: checks the database and Qdrant; reports LLM config without secrets.

    Returns 200 when every dependency answers, 503 otherwise (used by the
    Docker HEALTHCHECK). The Gemini key is reported only as a boolean.
    """
    checks: dict[str, str] = {}
    try:
        with db.get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
        logger.warning("health: database check failed (%s)", type(exc).__name__)
        checks["database"] = "error"
    try:
        vectorstore.get_client().get_collections()
        checks["qdrant"] = "ok"
    except Exception as exc:  # noqa: BLE001
        logger.warning("health: qdrant check failed (%s)", type(exc).__name__)
        checks["qdrant"] = "error"

    healthy = all(value == "ok" for value in checks.values())
    response.status_code = 200 if healthy else 503
    return {
        "status": "ok" if healthy else "degraded",
        "checks": checks,
        "llm": {
            "provider": config.LLM_PROVIDER,
            "gemini_key_configured": bool(config.GEMINI_API_KEY),
            "gemini_model_configured": bool(config.GEMINI_MODEL),
        },
    }


class MeResponse(BaseModel):
    owner_id: str
    name: str | None
    key_prefix: str
    scopes: list[str]


@app.get("/me", response_model=MeResponse)
def me(response: Response, api_key: ApiKey = Depends(verify_api_key)) -> MeResponse:
    """Who this API key belongs to (used by the frontend to validate a login)."""
    rate_limit.enforce_rate_limit(api_key, response)
    scopes = [s.strip() for s in api_key.scopes.split(",") if s.strip()]
    return MeResponse(owner_id=api_key.owner_id, name=api_key.name, key_prefix=api_key.key_prefix, scopes=scopes)


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    """Prometheus metrics. Serve on an internal network only; it is unauthenticated."""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


class SourceChunk(BaseModel):
    chunk_id: str
    source: str
    page_number: int
    text: str
    score: float | None = None
    fused_score: float | None = None
    rerank_score: float | None = None


class AskRequest(BaseModel):
    question: str
    mode: Literal["vector", "hybrid"] = "vector"
    top_k: int = DEFAULT_TOP_K

    @field_validator("question")
    @classmethod
    def validate_question(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Question cannot be empty")
        if len(cleaned) > config.MAX_QUESTION_LENGTH:
            raise ValueError(
                f"Question exceeds maximum length of {config.MAX_QUESTION_LENGTH} characters"
            )
        return cleaned

    @field_validator("top_k")
    @classmethod
    def validate_top_k(cls, value: int) -> int:
        if value < 1 or value > config.MAX_TOP_K:
            raise ValueError(f"top_k must be between 1 and {config.MAX_TOP_K}")
        return value


class AskResponse(BaseModel):
    answer: str
    sources: list[SourceChunk]
    retrieval_mode: str
    # Per-stage latency in ms: dense, bm25, fusion, rerank (hybrid only), llm, total.
    timings_ms: dict[str, float]


class IngestResponse(BaseModel):
    source: str
    pages: int
    chunks: int


async def _read_upload_with_limit(file: UploadFile, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    chunk_size = 1024 * 1024  # 1 MiB
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"File exceeds maximum allowed size of {max_bytes} bytes",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/ingest", response_model=IngestResponse)
async def ingest(
    file: UploadFile = File(...),
    api_key: ApiKey = Depends(require_ingest),
) -> IngestResponse:
    raw_name = file.filename or ""
    safe_name = Path(raw_name).name
    if not safe_name or not safe_name.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported")

    content = await _read_upload_with_limit(file, config.MAX_UPLOAD_SIZE_BYTES)
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    if not content.lstrip().startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="Invalid PDF file content")

    safe_owner = Path(api_key.owner_id).name
    if not safe_owner or safe_owner != api_key.owner_id or safe_owner in {".", ".."}:
        raise HTTPException(status_code=400, detail="Invalid owner_id")

    owner_dir = config.DATA_DIR / safe_owner
    owner_dir.mkdir(parents=True, exist_ok=True)
    dest_path = owner_dir / safe_name
    dest_path.write_bytes(content)

    try:
        # The embedding model is loaded once per process (retrieval.get_model)
        # instead of being reloaded on every upload.
        summary = await run_in_threadpool(
            ingest_pipeline.ingest_document,
            dest_path,
            owner_id=api_key.owner_id,
            model=retrieval.get_model(),
        )
    except ingest_pipeline.EmptyDocumentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except (PdfReadError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Failed to parse PDF: {exc}") from None

    return IngestResponse(**summary)


def _retrieve(request: AskRequest, owner_id: str) -> list[dict]:
    if request.mode == "vector":
        return retrieval.retrieve_vector(request.question, top_k=request.top_k, owner_id=owner_id)
    # Another worker/container may have ingested since this process built
    # its BM25 index; rebuild from the database if so.
    index_sync.ensure_fresh()
    return retrieval.retrieve_hybrid(request.question, top_k=request.top_k, owner_id=owner_id)


def _llm_unavailable(exc: Exception) -> HTTPException:
    # Provider error messages are written to never contain the API key, and
    # only a generic message reaches the client.
    logger.warning("LLM unavailable: %s", exc)
    observability.ERRORS.labels(type="llm_unavailable").inc()
    return HTTPException(
        status_code=503,
        detail=LLM_UNAVAILABLE_MESSAGE,
        headers={"Retry-After": "30"},
    )


def _llm_rate_limited(exc: llm.LLMRateLimitedError) -> HTTPException:
    logger.info("LLM call refused by budget (%s scope)", exc.scope)
    observability.ERRORS.labels(type=f"llm_rate_limited_{exc.scope}").inc()
    detail = LLM_LIMIT_MESSAGES.get(exc.scope, LLM_GLOBAL_LIMIT_MESSAGE)
    return HTTPException(status_code=429, detail=detail, headers={"Retry-After": str(exc.retry_after)})


class _ChatLogger:
    """Collects one exchange's outcome and writes it to chat_logs exactly once."""

    def __init__(self, request: AskRequest, api_key: ApiKey, streamed: bool) -> None:
        self.request = request
        self.api_key_id = api_key.id
        self.owner_id = api_key.owner_id
        self.streamed = streamed
        self.started = time.perf_counter()
        self.source_ids: list[str] = []

    def write(self, status: str, answer: str | None = None) -> None:
        chat_log.record(
            api_key_id=self.api_key_id,
            owner_id=self.owner_id,
            question=self.request.question,
            answer=answer,
            mode=self.request.mode,
            top_k=self.request.top_k,
            source_chunk_ids=self.source_ids,
            status=status,
            streamed=self.streamed,
            latency_ms=(time.perf_counter() - self.started) * 1000,
        )


@app.post(
    "/ask",
    response_model=AskResponse,
    responses={
        429: {"description": "Per-key request limit, or per-key/global LLM call limit, reached"},
        503: {"description": "LLM provider unavailable"},
    },
)
def ask(
    request: AskRequest,
    api_key: ApiKey = Depends(require_ask),
) -> AskResponse:
    log = _ChatLogger(request, api_key, streamed=False)
    timings = observability.start_timings()
    chunks = _retrieve(request, api_key.owner_id)
    log.source_ids = [chunk["chunk_id"] for chunk in chunks]

    try:
        # Only time "llm" when a call is actually made (no chunks -> no call).
        with timed("llm") if chunks else nullcontext():
            answer = generation.generate_answer(
                request.question,
                chunks,
                on_request=rate_limit.llm_call_budget(api_key.id),
            )
    except llm.LLMRateLimitedError as exc:
        log.write("llm_rate_limited")
        raise _llm_rate_limited(exc) from None
    except llm.LLMUnavailableError as exc:
        log.write("llm_unavailable")
        raise _llm_unavailable(exc) from None

    log.write("ok", answer)
    timings["total"] = round((time.perf_counter() - log.started) * 1000, 2)
    return AskResponse(
        answer=answer,
        sources=[SourceChunk(**chunk) for chunk in chunks],
        retrieval_mode=request.mode,
        timings_ms=timings,
    )


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post(
    "/ask/stream",
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "SSE stream: sources, token*, done | error"},
        429: {"description": "Per-key request limit, or per-key/global LLM call limit, reached"},
        503: {"description": "LLM provider unavailable"},
    },
)
def ask_stream(
    request: AskRequest,
    response: Response,
    api_key: ApiKey = Depends(require_ask),
) -> StreamingResponse:
    """Stream the answer as Server-Sent Events.

    Events, in order:
      event: sources  data: {"sources": [...], "retrieval_mode": "..."}
      event: token    data: {"text": "..."}          (repeated)
      event: done     data: {}
    If the provider fails mid-stream, an `event: error` with a friendly
    message replaces `done`. If it fails (or the LLM call budget refuses)
    before streaming starts, the endpoint returns a normal 503 / 429.
    """
    log = _ChatLogger(request, api_key, streamed=True)
    timings = observability.start_timings()
    chunks = _retrieve(request, api_key.owner_id)
    log.source_ids = [chunk["chunk_id"] for chunk in chunks]
    sources = [SourceChunk(**chunk).model_dump() for chunk in chunks]

    llm_started = time.perf_counter()
    try:
        fragments = generation.stream_answer(
            request.question,
            chunks,
            on_request=rate_limit.llm_call_budget(api_key.id),
        )
        # Pull the first fragment before committing to a 200 response, so
        # an unavailable provider still yields a proper 503.
        first = next(fragments, None)
    except llm.LLMRateLimitedError as exc:
        log.write("llm_rate_limited")
        raise _llm_rate_limited(exc) from None
    except llm.LLMUnavailableError as exc:
        log.write("llm_unavailable")
        raise _llm_unavailable(exc) from None

    def event_stream() -> Iterator[str]:
        parts: list[str] = []
        yield _sse("sources", {"sources": sources, "retrieval_mode": request.mode})
        try:
            if first is not None:
                parts.append(first)
                yield _sse("token", {"text": first})
            for fragment in fragments:
                parts.append(fragment)
                yield _sse("token", {"text": fragment})
        except llm.LLMUnavailableError as exc:
            logger.warning("LLM stream failed: %s", exc)
            log.write("llm_stream_error", "".join(parts) or None)
            yield _sse("error", {"message": LLM_UNAVAILABLE_MESSAGE})
            return
        log.write("ok", "".join(parts))
        if chunks:
            observability.observe_stage("llm", time.perf_counter() - llm_started, timings)
        timings["total"] = round((time.perf_counter() - log.started) * 1000, 2)
        yield _sse("done", {"timings_ms": timings})

    # Returning a Response directly skips FastAPI's merge of dependency-set
    # headers, so carry the rate-limit headers over explicitly.
    headers = {k: v for k, v in response.headers.items() if k.lower().startswith("x-ratelimit-")}
    headers.update({"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)
