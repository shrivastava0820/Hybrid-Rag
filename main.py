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

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from pydantic import BaseModel, field_validator
from pypdf.errors import PdfReadError

import config
from auth import require_scope
from db import ApiKey, init_db
import generation
import ingest_pipeline
import retrieval
from config import DEFAULT_TOP_K


logger = logging.getLogger("rag")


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
    if not config.GEMINI_API_KEY:
        logger.warning("GEMINI_API_KEY is not set; /ask will return sources without a generated answer")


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


@app.post("/ask", response_model=AskResponse)
def ask(
    request: AskRequest,
    api_key: ApiKey = Depends(require_scope("ask")),
) -> AskResponse:
    if request.mode == "vector":
        chunks = retrieval.retrieve_vector(
            request.question,
            top_k=request.top_k,
            owner_id=api_key.owner_id,
        )
    else:
        chunks = retrieval.retrieve_hybrid(
            request.question,
            top_k=request.top_k,
            owner_id=api_key.owner_id,
        )

    try:
        answer = generation.generate_answer(request.question, chunks)
    except generation.GenerationError as exc:
        # Retrieval already succeeded at this point, so we still return the
        # sources that would have grounded an answer (needed by the eval
        # script's hit-rate check, and useful for debugging) rather than
        # failing the whole request over a generation-side outage. The
        # exception detail is logged server-side, not returned to clients.
        logger.warning("Generation failed: %s", exc)
        answer = "[generation unavailable]"

    return AskResponse(
        answer=answer,
        sources=[SourceChunk(**chunk) for chunk in chunks],
        retrieval_mode=request.mode,
    )
