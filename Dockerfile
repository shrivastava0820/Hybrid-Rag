# syntax=docker/dockerfile:1
#
# Backend image: multi-stage, pinned base, non-root, models baked in, offline at runtime.
#   builder  -> CPU-only torch + requirements into /opt/venv
#   models   -> BGE embedder + reranker + tiktoken BPE downloaded into /opt/models
#   runtime  -> slim base + /opt/venv + /opt/models + app code, runs as uid 10001
#
# No GPU/CUDA packages and no Ollama. To bake different models, override the
# build args below (runtime env changes alone won't download them: HF is offline).

# python:3.12.16-slim on Debian 13 (trixie), pinned by digest.
ARG PYTHON_IMAGE=python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

FROM ${PYTHON_IMAGE} AS torch
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH=/opt/venv/bin:$PATH
# CPU-only torch from the PyTorch index, so nothing pulls the multi-GB CUDA
# wheels from PyPI. Its own layer: cached across requirements.txt edits.
RUN python -m venv /opt/venv \
    && pip install --index-url https://download.pytorch.org/whl/cpu torch==2.13.0


FROM torch AS builder
COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt


# Model download stage. Deliberately independent of requirements.txt so the
# ~1.3 GB download stays cached when unrelated dependencies change.
FROM torch AS models
ARG EMBEDDING_MODEL_NAME=BAAI/bge-small-en-v1.5
ARG RERANKER_MODEL_NAME=BAAI/bge-reranker-base
ENV HF_HOME=/opt/models/huggingface \
    TIKTOKEN_CACHE_DIR=/opt/models/tiktoken
RUN pip install sentence-transformers==5.6.1 transformers==5.14.1 tiktoken==0.13.0 \
    && python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')" \
    && python -c "from sentence_transformers import SentenceTransformer, CrossEncoder; \
SentenceTransformer('${EMBEDDING_MODEL_NAME}'); CrossEncoder('${RERANKER_MODEL_NAME}')" \
    && rm -rf /opt/models/huggingface/xet


FROM ${PYTHON_IMAGE} AS runtime
ARG EMBEDDING_MODEL_NAME=BAAI/bge-small-en-v1.5
ARG RERANKER_MODEL_NAME=BAAI/bge-reranker-base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    HF_HOME=/opt/models/huggingface \
    TIKTOKEN_CACHE_DIR=/opt/models/tiktoken \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    EMBEDDING_MODEL_NAME=${EMBEDDING_MODEL_NAME} \
    RERANKER_MODEL_NAME=${RERANKER_MODEL_NAME} \
    DATA_DIR=/app/data

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --from=models /opt/models /opt/models
# Code stays root-owned (read-only for the app user); only /app/data is writable.
COPY main.py alembic.ini ./
COPY migrations/ ./migrations/
COPY src/ ./src/
RUN mkdir -p /app/data && chown app:app /app/data

USER app
EXPOSE 8000

# /health returns 503 unless the database and Qdrant both answer.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

# Single worker: the BM25 index and models live in process memory.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
