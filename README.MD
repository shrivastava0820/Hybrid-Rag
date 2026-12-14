# Hybrid RAG Document Search System

[![CI](https://github.com/shrivastava0820/Hybrid-Rag/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shrivastava0820/Hybrid-Rag/actions/workflows/ci.yml)

A high-performance, containerized hybrid Retrieval-Augmented Generation (RAG) system built with **FastAPI**, **Qdrant**, **BM25**, **Reciprocal Rank Fusion (RRF)**, and **BGE Cross-Encoder Reranking**. 

This system provides a full end-to-end pipeline for document ingestion, multi-stage retrieval, LLM-powered generation, and interactive search via a Flask frontend web interface.

---

## 🌟 Key Features

- **Multi-Stage Retrieval Pipeline**:
  - **Dense Search**: Semantic embeddings using `BAAI/bge-small-en-v1.5` stored in **Qdrant**.
  - **Sparse Search**: Exact keyword matching powered by `rank_bm25`.
  - **Reciprocal Rank Fusion (RRF)**: Merges dense and sparse result lists dynamically using constant $k=60$.
  - **Cross-Encoder Reranking**: Fine-grained relevance scoring of top candidates using `BAAI/bge-reranker-base`.
- **Evaluated & Benchmarked**: Includes an evaluation framework to compare vector-only vs. hybrid retrieval performance on target datasets.
- **FastAPI REST Service**: Clean, typed endpoints for document ingestion (`/ingest`) and question answering (`/ask`).
- **Interactive Flask Frontend**: Each user signs in with their own API key, uploads PDFs, and gets answers streamed token by token, with chunk-level sources, scores and per-stage timings. Errors keep their real status (rate limit, quota, unavailable).
- **Dockerized Architecture**: Pre-configured `docker-compose` setup linking FastAPI, Qdrant, and Flask.

---

## 📊 Benchmark Results

Retrieval only (no LLM), on 101 answerable + 10 unanswerable questions over the 554 chunks of the three PDFs in `data/`. Every gold answer span is checked verbatim against its chunk before the run. Full per-slice tables: [eval/RESULTS.md](eval/RESULTS.md).

| Config | recall@1 | recall@5 | recall@10 | MRR@10 | nDCG@10 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Vector only | 42.9% | 68.2% | 78.1% | 0.566 | 0.604 |
| BM25 only | 54.3% | 78.1% | 81.5% | 0.673 | 0.696 |
| Hybrid (RRF), no reranker | 57.3% | 78.5% | 88.4% | 0.700 | 0.733 |
| **Hybrid + reranker** (what `/ask` serves) | **67.7%** | **84.0%** | **88.4%** | **0.786** | **0.798** |

*Weakest slice: paraphrased questions (recall@5 52.6% for hybrid + reranker); see RESULTS.md.*

--- | :---: | :---: | :---: |
| **Vector-Only** (Baseline) | 5 | 15 | **86.67%** |
| **Hybrid (Dense + BM25 + RRF + Reranker)** | 5 | 15 | **100.00%** |

*Hybrid retrieval achieved a 100% hit rate by resolving keyword miss issues inherent to dense-only embeddings.*

---

## 📐 Architecture Overview

```text
               +-----------------------+
               |  PDF / Text Document  |
               +-----------+-----------+
                           |
                           v
              +-------------------------+
              | Ingestion & Chunking    |
              | (metadata & JSON store) |
              +------------+------------+
                           |
           +---------------+---------------+
           |                               |
           v                               v
 +-------------------+           +-------------------+
 |  Dense Embeddings |           |   Sparse BM25     |
 | (BGE + Qdrant)    |           |   Index           |
 +---------+---------+           +---------+---------+
           |                               |
           +---------------+---------------+
                           |
                           v
              +-------------------------+
              | Reciprocal Rank Fusion  |
              | (RRF) Candidate Merger  |
              +------------+------------+
                           |
                           v
              +-------------------------+
              | Cross-Encoder Reranker  |
              | (bge-reranker-base)     |
              +------------+------------+
                           |
                           v
              +-------------------------+
              |  LLM Generation         |
              |  (Google Gemini API)    |
              +-------------------------+
```

---

## 🛠️ Quickstart Guide

### Option 1: Docker Compose (Recommended)

1. **Clone the repository**:
   ```bash
   git clone https://github.com/shrivastava0820/Hybrid-Rag.git
   cd Hybrid-Rag
   ```

2. **Copy `.env.example` to `.env`**:
   ```bash
   cp .env.example .env
   ```
   Then set at least `API_KEY_HASH_SECRET`, `POSTGRES_PASSWORD`, `FRONTEND_SECRET_KEY`, `GEMINI_API_KEY` and `GEMINI_MODEL` (generate secrets with `openssl rand -hex 32`).

3. **Start the containers** (Postgres, Qdrant, API, frontend):
   ```bash
   docker compose up --build
   ```
   The API runs `alembic upgrade head` on startup and rebuilds the BM25 index from Postgres.

4. **Create an API key** (printed once):
   ```bash
   docker compose exec app python src/auth.py create --owner alice
   ```

5. **Access the services**:
   - **Frontend UI**: [http://localhost:5000](http://localhost:5000). Sign in with the key from step 4.
   - **FastAPI API Docs**: [http://localhost:8000/docs](http://localhost:8000/docs)
   - **Qdrant Dashboard**: [http://localhost:6333/dashboard](http://localhost:6333/dashboard)

---

### Option 2: Local Setup

#### Prerequisites
- Python 3.10+
- Running instance of Qdrant (e.g. `docker run -p 6333:6333 qdrant/qdrant`)
- A Google Gemini API key (`GEMINI_API_KEY`) and model id (`GEMINI_MODEL`) for answer generation

#### 1. Backend Setup
```bash
# Create and activate virtual environment
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Start FastAPI server
uvicorn main:app --reload --port 8000
```

#### 2. Frontend Setup
```bash
cd frontend
pip install -r requirements.txt
# The session cookie is Secure by default; browsers accept that on http://localhost.
FRONTEND_SECRET_KEY=$(openssl rand -hex 32) APP_ENV=development python app.py
```
Open [http://localhost:5000](http://localhost:5000) in your browser.

---

## 📡 API Reference

### Authentication
Every `/ingest` and `/ask` request must send an `X-API-Key` header. Keys are stored only as HMAC-SHA256 hashes and are scoped to an `owner_id`; each owner only ever retrieves their own documents (Qdrant and BM25 both filter by `owner_id`).

```bash
python src/auth.py create --owner alice            # prints the raw key once
python src/auth.py revoke --id 1
```

`GET /me` returns the key's `owner_id`, `name`, `key_prefix` and `scopes`. The frontend uses it to check a key at sign-in.

Responses: `401` missing/invalid key, `403` inactive key or missing scope, `429` per-key request limit, or per-key / global LLM-call cap, exceeded (with `Retry-After`), `503` the LLM provider is unavailable (friendly message, `Retry-After`).

Answers are grounded: the model is told to answer only from the retrieved chunks, cite chunk ids in square brackets (e.g. `[alice:guide.pdf_12_0]`), and reply `not found in the documents` when the chunks don't support an answer.

### `POST /ingest`
Uploads and processes a PDF file into chunks, populating both Qdrant and the BM25 index.

- **Request**: `multipart/form-data` with `file=@path/to/doc.pdf`
- **Response**:
  ```json
  {
    "source": "document.pdf",
    "pages": 12,
    "chunks": 48
  }
  ```

### `POST /ask`
Queries the system using either vector-only or hybrid mode.

- **Request Body**:
  ```json
  {
    "question": "What is Reciprocal Rank Fusion?",
    "mode": "hybrid",
    "top_k": 5
  }
  ```
- **Response**:
  ```json
  {
    "answer": "Reciprocal Rank Fusion (RRF) is a method to combine multiple ranked result lists...",
    "sources": [
      {
        "chunk_id": "doc_chunk_12",
        "source": "document.pdf",
        "page_number": 4,
        "text": "...chunk snippet text...",
        "rerank_score": 0.942
      }
    ],
    "retrieval_mode": "hybrid"
  }
  ```

### `POST /ask/stream` (Server-Sent Events)
Same request body and auth as `/ask`; the answer is streamed as `text/event-stream`:

```text
event: sources
data: {"sources": [...], "retrieval_mode": "hybrid"}

event: token
data: {"text": "Git stores snapshots "}

event: token
data: {"text": "[alice:guide.pdf_12_0]."}

event: done
data: {}
```

If Gemini is unavailable before streaming starts, the endpoint returns a normal `503`. If it fails mid-stream, an `event: error` with a friendly `message` replaces `done`.

```bash
curl -N -X POST http://localhost:8000/ask/stream   -H "X-API-Key: $HRAG_API_KEY" -H "Content-Type: application/json"   -d '{"question": "What is a git branch?", "mode": "hybrid"}'
```

---

## ⚙️ Configuration Settings

Key parameters can be configured via environment variables or `.env`:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `QDRANT_URL` | `http://localhost:6333` | Connection URL for vector store |
| `LLM_PROVIDER` | `gemini` | `gemini` or `mock` (offline canned answers; tests/dev only) |
| `GEMINI_API_KEY` | *(none, required)* | Google Gemini API key (sent only in the `x-goog-api-key` header) |
| `GEMINI_MODEL` | *(none, required)* | Gemini model id used for generation |
| `GEMINI_FALLBACK_MODEL` | *(empty)* | Model used automatically on quota / rate-limit errors |
| `GEMINI_CONNECT_TIMEOUT_SECONDS` / `GEMINI_TIMEOUT_SECONDS` | `10` / `60` | Connect / read timeouts |
| `GEMINI_MAX_RETRIES` | `3` | Retries on 429/5xx/network errors, exponential backoff |
| `API_KEY_HASH_SECRET` | *(none, required)* | HMAC secret for hashing API keys (>= 32 chars in production) |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | `rag` / *(required)* / `rag` | Postgres credentials (compose builds `DATABASE_URL` from these) |
| `DATABASE_URL` | SQLite `data/rag.db` outside compose | Documents, chunks, API keys, chat logs (`postgresql+psycopg://...`) |
| `DB_AUTO_MIGRATE` | `true` | Run `alembic upgrade head` on startup |
| `RATE_LIMIT_REQUESTS` / `RATE_LIMIT_WINDOW_SECONDS` | `60` / `60` | Per-key request limit |
| `REDIS_URL` | *(empty)* | Optional: share rate-limit state across workers |
| `LLM_GLOBAL_MAX_CALLS_PER_MINUTE` / `LLM_PER_KEY_MAX_CALLS_PER_MINUTE` | `10` / `5` | Caps on outbound Gemini calls (retries included) so one user can't exhaust the shared quota; `0` disables |
| `FRONTEND_SECRET_KEY` | *(required in production)* | Frontend: encrypts and signs the session cookie that holds the user's API key (>= 32 chars) |
| `FRONTEND_SESSION_HOURS` / `FRONTEND_COOKIE_SECURE` | `12` / `true` | Frontend: sign-in lifetime; Secure cookie flag |
| `LLM_GLOBAL_MAX_CALLS_PER_DAY` | `0` (off) | Rolling 24 h cap on all Gemini calls, to stay under a free-tier daily quota (in-memory: resets on restart unless `REDIS_URL` is set) |
| `MAX_UPLOAD_SIZE_BYTES` / `MAX_QUESTION_LENGTH` / `MAX_TOP_K` | `20971520` / `1000` / `20` | Input validation limits |
| `EMBEDDING_MODEL_NAME` | `BAAI/bge-small-en-v1.5` | Dense embedding model |
| `CHUNK_SIZE_TOKENS` | `400` | Token length per document chunk |
| `CHUNK_OVERLAP_TOKENS` | `50` | Overlap length between chunks |
| `RRF_K` | `60` | Constant $k$ for Reciprocal Rank Fusion |
| `FUSION_CANDIDATE_POOL` | `30` | Top candidates selected before reranking |

---

## ✅ Tests

```bash
python -m venv .venv && .venv/Scripts/activate      # Windows; use bin/activate elsewhere
pip install -r requirements.txt -r requirements-dev.txt
pytest --cov                                         # coverage of main.py + src/
```

Tests use the real tiktoken, rank-bm25, pypdf, SQLAlchemy/Alembic (SQLite) and an in-memory Qdrant. The embedding and reranker models are replaced by deterministic fakes, and the LLM by `MockProvider`. No test calls Gemini.

---

## 💾 Persistence

Documents, chunks, API keys and chat logs live in Postgres; vectors live in Qdrant. Both use named volumes. The BM25 index is rebuilt from Postgres on startup. See [docs/PERSISTENCE.md](docs/PERSISTENCE.md) for the full inventory of state and what survives a restart.

---

## 🧪 Running Evaluations

The eval scores **retrieval only**. It needs no LLM and no secrets.

- **Questions:** 111 questions in `eval/eval_set.json`: standard, paraphrased, keyword (exact terms or IDs), multi-chunk answers, and 10 unanswerable questions.
- **Configs:** vector-only, BM25-only and hybrid retrieval, each with and without the cross-encoder reranker.
- **Metrics:** recall@1/5/10, MRR@10 and nDCG@10.

```bash
# In-process (what CI runs): validates every answer span against the chunked corpus,
# ingests data/*.pdf into a throwaway SQLite DB + in-memory Qdrant, runs all six
# configs with the real BGE models, and gates on eval/thresholds.json.
python eval/run_eval.py --check-thresholds

# Only check the question set's answer spans (seconds, no models):
python eval/run_eval.py --validate-only

# Against a running API (vector and hybrid+rerank only; PDFs already ingested for that key's owner):
python eval/run_eval.py --base-url http://127.0.0.1:8000 --api-key <key> --owner-prefix <owner_id>
```

**Rules for the question set:**
- Each answerable question stores its gold chunk id(s) and a verbatim answer span, which must occur in that chunk and in no other chunk.
- Unanswerable questions list terms that must not appear anywhere in the corpus.
- Questions that fail these checks are moved to `eval/dropped_questions.json` with `--prune-invalid`, never edited.

Results go to `eval/eval_results.json` (per question) and `eval/RESULTS.md`. CI fails if any metric drops below `eval/thresholds.json`, which holds each measured value minus 0.03 (`--write-thresholds 0.03`).

## 🔄 CI

`.github/workflows/ci.yml` runs on every push and pull request to `main`:

1. **ruff**: `ruff check` (lint; formatting is not enforced).
2. **pytest + coverage**: fails below 85% coverage of `main.py` and `src/`.
3. **retrieval eval**: runs in parallel with the tests; no LLM and no secrets.
4. **docker build**: builds the API and frontend images for linux/amd64 (the production VM's architecture) and smoke-tests that the API image imports; nothing is pushed.

pip downloads, the BGE models and the tiktoken encoding are cached between runs.

## 🚀 Deployment

Pushing a `v*` tag deploys to one Azure VM (Azure for Students credit), with images on GitHub Container Registry, the VM's `*.cloudapp.azure.com` DNS name, Let's Encrypt TLS, health checks and automatic rollback. If the VM is deallocated, the workflow starts it and deallocates it again afterwards. To save credit, keep the VM deallocated and use `scripts/vm-start.sh` / `scripts/vm-stop.sh`. See [docs/DEPLOY.md](docs/DEPLOY.md) for setup and the cost breakdown.

---

## 📈 Observability

- **Logs**: one JSON object per line on stdout, each carrying the request's `request_id`. An incoming `X-Request-ID` header is reused if it is safe; otherwise a new ID is generated. Either way it is echoed back in the response.
- **`GET /metrics`** (Prometheus; unauthenticated, so keep it on an internal network):
  - `rag_http_requests_total{method,route,status}`
  - `rag_http_request_duration_seconds`
  - `rag_stage_duration_seconds{stage=dense|bm25|fusion|rerank|llm}`
  - `rag_errors_total{type}`
  - `rag_gemini_429_total{model}`
  - `rag_llm_tokens_total{model,kind}`
  - `rag_llm_tokens_per_call{kind}`
- **Per-request timings**: `/ask` returns `timings_ms`, for example `{"dense": 12.1, "bm25": 0.8, "fusion": 0.1, "rerank": 95.3, "llm": 840.2, "total": 951.0}`. `/ask/stream` puts the same object in its `done` event.
- **`GET /health`**: returns 200 only when both the database and Qdrant answer, and 503 otherwise. It reports `gemini_key_configured` as a boolean and never includes the key itself. The Docker `HEALTHCHECK` uses this endpoint.

---

## 📄 License
MIT License. Free for open use and contribution.