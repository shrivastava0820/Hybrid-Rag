"""FastAPI application entrypoint for the RAG service.

Wires up the ingestion and ask endpoints. Route handlers stay thin —
all retrieval/generation logic lives in src/, this file just adapts it to
HTTP.
"""

from contextlib import asynccontextmanager
import logging
import sys
from pathlib import Path
from typing import Literal

# src/ modules import each other with bare names (e.g. `from config import
# ...`), matching the convention already used in embeddings.py's __main__
# block. Adding src/ to sys.path once here lets every src module be
# imported the same way regardless of whether it's the top-level script or
# imported as a dependency of another src module.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from collections.abc import Iterator
import json

from fastapi import Depends, FastAPI, File, HTTPException, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, field_validator
from pypdf.errors import PdfReadError

import config
from auth import require_scope
from db import ApiKey, init_db
import generation
import ingest_pipeline
import llm
import retrieval
from config import DEFAULT_TOP_K


logger = logging.getLogger("rag")

LLM_UNAVAILABLE_MESSAGE = (
    "The answer service is temporarily unavailable. Please try again in a few moments."
)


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
    init_db()
    yield


app = FastAPI(title="RAG Service", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    """Basic liveness check placeholder."""
    return {"status": "ok"}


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
    api_key: ApiKey = Depends(require_scope("ingest")),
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
        summary = ingest_pipeline.ingest_document(dest_path, owner_id=api_key.owner_id)
    except (PdfReadError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Failed to parse PDF: {exc}") from exc

    return IngestResponse(**summary)


def _retrieve(request: AskRequest, owner_id: str) -> list[dict]:
    if request.mode == "vector":
        return retrieval.retrieve_vector(request.question, top_k=request.top_k, owner_id=owner_id)
    return retrieval.retrieve_hybrid(request.question, top_k=request.top_k, owner_id=owner_id)


def _llm_unavailable(exc: Exception) -> HTTPException:
    # Provider error messages are written to never contain the API key, but
    # only the exception *type* and our own message reach the log, and only a
    # generic message reaches the client.
    logger.warning("LLM unavailable: %s", exc)
    return HTTPException(
        status_code=503,
        detail=LLM_UNAVAILABLE_MESSAGE,
        headers={"Retry-After": "30"},
    )


@app.post(
    "/ask",
    response_model=AskResponse,
    responses={503: {"description": "LLM provider unavailable"}},
)
def ask(
    request: AskRequest,
    api_key: ApiKey = Depends(require_scope("ask")),
) -> AskResponse:
    chunks = _retrieve(request, api_key.owner_id)

    try:
        answer = generation.generate_answer(request.question, chunks)
    except llm.LLMUnavailableError as exc:
        raise _llm_unavailable(exc) from None

    return AskResponse(
        answer=answer,
        sources=[SourceChunk(**chunk) for chunk in chunks],
        retrieval_mode=request.mode,
    )


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post(
    "/ask/stream",
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "SSE stream: sources, token*, done | error"},
        503: {"description": "LLM provider unavailable"},
    },
)
def ask_stream(
    request: AskRequest,
    response: Response,
    api_key: ApiKey = Depends(require_scope("ask")),
) -> StreamingResponse:
    """Stream the answer as Server-Sent Events.

    Events, in order:
      event: sources  data: {"sources": [...], "retrieval_mode": "..."}
      event: token    data: {"text": "..."}          (repeated)
      event: done     data: {}
    If the provider fails mid-stream, an `event: error` with a friendly
    message replaces `done`. If it fails before streaming starts, the
    endpoint returns a normal HTTP 503 instead of a stream.
    """
    chunks = _retrieve(request, api_key.owner_id)
    sources = [SourceChunk(**chunk).model_dump() for chunk in chunks]

    try:
        fragments = generation.stream_answer(request.question, chunks)
        # Pull the first fragment before committing to a 200 response, so
        # an unavailable provider still yields a proper 503.
        first = next(fragments, None)
    except llm.LLMUnavailableError as exc:
        raise _llm_unavailable(exc) from None

    def event_stream() -> Iterator[str]:
        yield _sse("sources", {"sources": sources, "retrieval_mode": request.mode})
        try:
            if first is not None:
                yield _sse("token", {"text": first})
            for fragment in fragments:
                yield _sse("token", {"text": fragment})
        except llm.LLMUnavailableError as exc:
            logger.warning("LLM stream failed: %s", exc)
            yield _sse("error", {"message": LLM_UNAVAILABLE_MESSAGE})
            return
        yield _sse("done", {})

    # Returning a Response directly skips FastAPI's merge of dependency-set
    # headers, so carry the rate-limit headers over explicitly.
    headers = {k: v for k, v in response.headers.items() if k.lower().startswith("x-ratelimit-")}
    headers.update({"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)
