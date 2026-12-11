# Repository Audit — Hybrid-Rag

**Date:** 2026-12-11
**Scope:** Every source, config, test, Docker, eval, and docs file in the working tree, including uncommitted changes. I did not modify any code.

> This file replaces an earlier `docs/AUDIT.md`. That version had several claims the current code no longer supports. It said chunk-store writes were non-atomic, that Redis rate-limit members could collide, that `owner_id` was not re-sanitized, and that the tests had never passed.

## What was actually checked

| Check | Ran? | Result |
| :--- | :--- | :--- |
| Read every source, config, test, Docker, and eval file | Yes | — |
| `python -m pytest -q -p no:cacheprovider` (Python 3.12.6, local Windows) | **Yes** | **18 passed**, 14 warnings, 1.36s. **Caveat:** `tiktoken`, `sentence_transformers`, `rank_bm25`, and `qdrant_client` are not installed locally. `tests/conftest.py` replaced them with stubs, so the tests did not exercise real tokenization, BM25, embeddings, reranking, or Qdrant. |
| `eval/run_eval.py` | **No** | Not run. It needs a live backend, Qdrant, and Ollama. |
| `docker build` / `docker compose up` | **No** | Not run. |
| Live Qdrant / Ollama / HTTP calls | **No** | Not run. |
| Grep for hardcoded secrets in tracked `.py`/`.yml`/`.json`/`.html` | Yes | No matches. See (c) for `.env` and `.env.example`. |
| `git status` / `git ls-files` / `git log -- .env` | Yes | Auth, DB, rate limiting, tests, and docs are **uncommitted** (`src/auth.py`, `src/db.py`, `src/rate_limit.py`, `tests/`, and `docs/` are untracked; 14 files are modified). `.env` has never been committed. |

---

## (a) What exists

### API endpoints — FastAPI (`main.py`)
| Endpoint | Auth | Behaviour |
| :--- | :--- | :--- |
| `GET /health` (`main.py:45-48`) | None | Returns `{"status": "ok"}` and checks nothing else. |
| `POST /ingest` (`main.py:116-146`) | `require_scope("ingest")` | Upload checks: PDF extension, size capped at `MAX_UPLOAD_SIZE_BYTES` (413 if over), empty file rejected (400), `%PDF-` magic bytes required (400). Also checks `owner_id` is safe to use as a path. Writes the file to `DATA_DIR/<owner_id>/<basename>`, then calls `ingest_pipeline.ingest_document`. Only `PdfReadError` and `ValueError` are mapped to 400. |
| `POST /ask` (`main.py:149-180`) | `require_scope("ask")` | Validates the request with Pydantic: question is non-empty and ≤ `MAX_QUESTION_LENGTH`, `1 ≤ top_k ≤ MAX_TOP_K`, `mode ∈ {vector, hybrid}`. Retrieval is filtered by `owner_id`. Generation errors are caught and returned as part of a 200 response. |

### API endpoints — Flask frontend (`frontend/app.py`)
- `GET /` serves `templates/index.html`.
- `POST /api/ask` and `POST /api/ingest` proxy to the backend. They forward the incoming `X-API-Key` header, or fall back to the `BACKEND_API_KEY` env var (`frontend/app.py:23-25`).

### Auth (uncommitted)
- **API keys only** (`src/auth.py`).
  - Clients send an `X-API-Key` header.
  - Keys are stored as HMAC-SHA256 hashes, keyed with `API_KEY_HASH_SECRET`. Lookup compares hashes with `hmac.compare_digest`.
  - Missing or invalid key → 401. Inactive key or missing scope → 403.
  - Scopes are a comma-separated string (`ingest,ask`).
  - CLI: `python src/auth.py create|revoke`.
  - `owner_id` must match `[A-Za-z0-9_-]{1,128}` (`auth.py:44`).
- **No JWT.** Nothing in the code or `requirements.txt` references JWT.

### Rate limiting (uncommitted)
- `src/rate_limit.py` implements a per-key sliding window, enforced inside `require_scope` (`auth.py:105`). Over-limit requests get 429 with `Retry-After` and `X-RateLimit-*` headers.
- The default backend is in-memory (`SlidingWindowRateLimiter`).
- A `RedisRateLimiter` is used when `REDIS_URL` is set. However, the `redis` package is not in `requirements.txt` and not installed locally.

### Database and persistence
- **Auth DB** (`src/db.py`): SQLAlchemy model `ApiKey` (`api_keys` table).
  - `DATABASE_URL` defaults to SQLite at `data/auth.db` (`config.py:63`).
  - Tables are created with `Base.metadata.create_all`. There are no migrations.
- **Chunk store** (`src/store.py`): a JSON file at `data/processed/chunks.json`. Writes are atomic (temp file + `os.replace`, `store.py:26-34`), but there is no lock around the read-modify-write in `upsert_chunks`.
- **Vectors** (`src/vectorstore.py`): Qdrant `v1.16.1` in compose, with a named volume `qdrant_storage`. Point IDs are deterministic (`uuid5`). `owner_id` is stored in the payload and used as a search filter.
- **BM25** (`src/sparse.py`): `rank_bm25.BM25Okapi` held in process globals, rebuilt from `chunks.json`.

### Tests (uncommitted)
- `tests/conftest.py`: stubs for any missing ML/Qdrant packages, plus fixtures for an isolated tmp SQLite DB, data dir, and limiter.
- `tests/test_auth_and_rate_limit.py`: health; keys stored hashed; 401 for missing/invalid key; 403 for inactive key or missing scope; 429 per key, keys independent; per-key override; sliding-window reset.
- `tests/test_isolation_and_validation.py`: BM25 owner isolation; Qdrant filter construction (mock client); same filename from two owners isolated; `owner_id` forwarded to retrieval; ingest/ask validation (extension, empty, magic bytes, 413, path traversal, 422s); unsafe `owner_id` rejected.
- Results: **18 passed** (see caveat above). There are no tests for the frontend, the eval script, the ingestion/chunking logic itself, fusion, the reranker, or a real Qdrant/Ollama.
- `pytest` is **not** in `requirements.txt`, and there is no `pytest.ini` or `pyproject.toml`.

### Docker
- **`Dockerfile`** (backend):
  - `python:3.12-slim`, single stage. Installs CPU-only `torch==2.13.0`, then `requirements.txt`.
  - Runs `uvicorn main:app` with one worker, as root.
  - No `HEALTHCHECK`.
- **`frontend/Dockerfile`**: `python:3.12-slim`, runs `python app.py` (Flask's development server), as root. No `HEALTHCHECK`.
- **`docker-compose.yml`**:
  - Services: `qdrant`, `app`, `frontend`.
  - Volumes: `./data` bind mount, `qdrant_storage`, `hf_cache`.
  - `API_KEY_HASH_SECRET` is required via `:?`. `APP_ENV` defaults to `production`.
  - `depends_on` has no health conditions. No Redis or Postgres service.
- `.dockerignore` excludes `.env`, `*.db`, `eval/`, and `*.pdf`.

### CI
- **None.** There is no `.github/` directory and no other CI config.

### Eval script
- `eval/run_eval.py` sends each of the 15 questions in `eval/eval_set.json` to `POST {base_url}/ask` and computes hit rate (whether `expected_chunk_id` appears in the returned `sources`). It writes `eval/eval_results.json` and `eval/eval_results.md`.
- Recorded results in `eval_results.md`: vector 86.67%, hybrid 100.00% (top_k=5). I did not re-run it, so these numbers are **not verified** against current code.

---

## (b) Missing vs. target

| Target | Status | What I found |
| :--- | :--- | :--- |
| **JWT / API-key auth** | Partial | API-key auth exists (uncommitted, tests pass with stubs). No JWT issuance, verification, or refresh. Key rotation is limited to the CLI `revoke`. |
| **Rate limiting** | Partial | Works in memory. Redis path exists but `redis` is not a dependency and there is no Redis service. Unauthenticated requests are not rate-limited (see c). |
| **Postgres persistence** | Missing | Auth uses SQLite by default. Chunks are in a JSON file. There is no Postgres service, no `psycopg` driver in `requirements.txt`, no document/chunk tables, and no Alembic migrations. |
| **Persisted BM25 index** | Missing | Lives only in process memory (`sparse.py:14-16`). It is not built at startup (`main.py` lifespan never calls `sparse.build_index`), so it is rebuilt lazily from `chunks.json` on the first hybrid query. |
| **Tests** | Partial | 18 unit/API tests pass with stubbed ML deps. No integration tests (real Qdrant, models, PDF parsing), no frontend tests, no coverage config, `pytest` not pinned. |
| **GitHub Actions CI** | Missing | No `.github/workflows/`. |
| **Prod Dockerfile** | Missing | Single stage, runs as root, single uvicorn worker, no `HEALTHCHECK`, model weights downloaded at runtime. Frontend uses Flask's dev server. |
| **AWS deploy** | Missing | No Terraform/CDK/CloudFormation, ECR/ECS/EKS definitions, Secrets Manager/SSM wiring, or S3 storage for PDFs. |
| **Health checks** | Missing | `/health` is a static response that checks no dependency (Qdrant, Ollama, DB, models). No readiness endpoint. No Docker or compose health checks. The frontend has no health route. |

---

## (c) Risks

### 1. Secrets and configuration
- **Placeholder secret passes the production check.** The startup check (`main.py:36-37`) only tests that `API_KEY_HASH_SECRET` is non-empty. The README tells users to `cp .env.example .env`, and `.env.example:37` ships `change-me-to-a-random-32-byte-secret`. Compose defaults `APP_ENV=production`. Together, a deployment can run on a publicly known HMAC secret.
- **Local `.env` uses a weak literal secret.** `API_KEY_HASH_SECRET` in `.env` is `local-dev-secret-change-in-production`, and `QDRANT_API_KEY` and `BACKEND_API_KEY` are empty. `.env` is gitignored and `git log -- .env` shows it was never committed. The risk is that it gets reused outside local dev.
- **Outside production, a missing secret only fails at request time.** If the secret is unset and `APP_ENV != production`, startup succeeds. Every authenticated request then raises `RuntimeError` in `auth._get_hash_secret()` (`auth.py:19-21`), which surfaces as a 500.
- **Qdrant is exposed without auth by default.** Compose publishes `6333:6333` on the host, and `QDRANT_API_KEY` defaults to empty. Anyone who can reach port 6333 can read or write all vectors, bypassing `owner_id` isolation.
- **The frontend has no auth and holds a shared key.** `index.html` never sends `X-API-Key` (no matches in the template), so every UI request uses the single `BACKEND_API_KEY`. Anyone who can reach `:5000` therefore acts as that key's owner, and all UI users share one `owner_id`.
- **Flask debug defaults to on.** `frontend/app.py:79` defaults `FRONTEND_DEBUG` to `"true"` and binds `0.0.0.0`. `.env.example` also sets `true`. Running `python app.py` locally exposes the Werkzeug debugger on the network. Compose sets it to `false`.
- **Unauthenticated requests are not rate-limited.** Rate limiting runs only after a key is verified (`auth.py:105`), so invalid-key attempts (each one a DB lookup) are unlimited.
- **The Redis limiter can be exceeded under concurrency.** It counts and adds in two separate pipelines (`rate_limit.py:61-76`), so concurrent requests can push past the limit.
- **`.claude/settings.local.json` is tracked in git.** Grep found no secret keywords in it, but it is machine-local config.

### 2. In-memory state lost on restart
- **BM25 index** (`sparse.py`): lost on restart and rebuilt on the first hybrid query (adds latency). With more than one worker or container, each process has its own copy; `/ingest` only rebuilds the copy in the process that handled it.
- **Rate-limit counters** (in-memory default): reset on restart and not shared across workers or containers. With N workers, the effective limit is N× the configured value.
- **Model handles**: the embedding model (`retrieval._model`) and reranker are lazy-loaded per process. `/ingest` also **reloads the embedding model on every request**, because `main.py:142` does not pass `model=` to `ingest_document` (see `ingest_pipeline.py:40`).
- **Local-disk state**: uploaded PDFs, `chunks.json`, and the SQLite `auth.db` are on the `./data` bind mount. They will not survive an ephemeral container (ECS/Fargate) without external storage.
- **No lock on concurrent ingests**: two concurrent ingests can each read `chunks.json`, add their chunks, and write it back, so one ingest's chunks are lost. The atomic replace prevents a corrupted file, not a lost update.
- **Existing data is unreachable through the API**: the committed `data/processed/chunks.json` has 554 chunks and **0** carry `owner_id`. BM25 search with any `owner_id` excludes them (`sparse.py:54-61`). By the same payload logic, any Qdrant points ingested before this change lack `owner_id` and are filtered out. `eval/run_eval.py` also sends no `X-API-Key`, so its requests would get 401. As a result, the README benchmark cannot be reproduced with the current code without re-ingesting and changing the eval script. This is inferred from the code; I did not run it.

### 3. Missing error handling
- **Partial ingest**: `ingest_pipeline.ingest_document` writes `chunks.json` and rebuilds BM25 **before** embedding and the Qdrant upsert (`ingest_pipeline.py:37-42`). If embedding or Qdrant fails, the two stores disagree and the client gets an unhandled 500. Only `PdfReadError` and `ValueError` are caught (`main.py:143`).
- **Orphaned uploads**: the PDF is written to disk before parsing (`main.py:139`) and is never removed if parsing or indexing fails.
- **`/ask` retrieval is unguarded**: Qdrant connection errors, a missing collection, or model load failures in `retrieve_vector`/`retrieve_hybrid` (`main.py:154-165`) return an unhandled 500.
- **Error details leak to clients**: generation failures return HTTP 200 with `answer = "[generation unavailable: {exc}]"` (`main.py:174`), which exposes internal URLs and exception text.
- **Unbatched Qdrant upsert**: a whole document goes in one `client.upsert` call (`vectorstore.py:71`).
- **Startup crashes on bad config**: `_int_env`/`_float_env` (`config.py:17-22`) raise `ValueError` at import if an env var is malformed. If `CHUNK_OVERLAP_TOKENS >= CHUNK_SIZE_TOKENS`, `range(0, n, step)` (`ingestion.py:93-95`) raises when the step is 0, and misbehaves when it is negative.
- **Frontend hides backend errors**: `frontend/app.py:52,72` catches `HTTPError` from `raise_for_status()`, so backend 400/401/403/413/422/429 responses all become `502 "Backend unreachable"`. `request.get_json(force=True)` raises if the body is not a JSON object.
- **Frontend template issues**: `index.html:193,221` call `res.json()` without checking the response status. `index.html:257` inserts `data.retrieval_mode` into `innerHTML` without escaping. The backend restricts it to `vector`/`hybrid`, so the risk is low.
- **No observability**: no module imports `logging`, and there are no request IDs or metrics.
- **No schema migrations**: `create_all` cannot evolve existing tables.
