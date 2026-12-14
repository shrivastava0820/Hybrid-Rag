# Architecture

This document is written from the code on this branch. File references point at the code that does each thing. Anything not checked against code, a test, or a run is marked **unverified**.

Contents:

1. [Components](#1-components)
2. [Request flow: `POST /ingest`](#2-request-flow-post-ingest)
3. [Request flow: `POST /ask` and `POST /ask/stream`](#3-request-flow-post-ask-and-post-askstream)
4. [Data stores](#4-data-stores)
5. [Security model](#5-security-model)
6. [Failure modes](#6-failure-modes)
7. [Current bottlenecks](#7-current-bottlenecks)
8. [What changes at 10x and 100x load](#8-what-changes-at-10x-and-100x-load)

## 1. Components

```mermaid
flowchart LR
    user(["Browser"]) -->|HTTPS| nginx
    client(["API client: curl, scripts"]) -->|"HTTPS + X-API-Key"| nginx

    subgraph vm["Azure VM: Docker Compose (deploy/docker-compose.prod.yml)"]
        nginx["nginx<br/>TLS, routing<br/>only published ports: 80/443"]
        certbot["certbot<br/>renews the certificate"]
        frontend["frontend: Flask + gunicorn<br/>frontend/app.py<br/>session cookie holds the user's key"]
        subgraph api["app: FastAPI + uvicorn, 1 worker (main.py)"]
            auth["auth + rate limits<br/>src/auth.py, src/rate_limit.py"]
            ingestp["ingest pipeline<br/>pypdf, tiktoken chunker"]
            embed["embedder<br/>bge-small-en-v1.5 (in process)"]
            bm25["BM25 index<br/>in memory (src/sparse.py)"]
            rrf["RRF fusion"]
            rerank["cross-encoder<br/>bge-reranker-base (in process)"]
            gen["prompt + LLM client<br/>src/generation.py, src/llm.py"]
        end
        pg[("Postgres 17<br/>keys, documents,<br/>chunks, chat logs")]
        qdrant[("Qdrant 1.16<br/>384-d vectors + payload")]
        uploads[("uploads volume<br/>original PDFs")]
    end

    gemini["Google Gemini API"]

    nginx -->|"/ and /api/*"| frontend
    nginx -->|"/ask, /ask/stream, /ingest, /me, /health, /docs"| auth
    frontend -->|"X-API-Key of the signed-in user"| auth
    certbot -.->|certificate files| nginx
    auth --> pg
    ingestp --> embed --> qdrant
    ingestp --> pg
    ingestp --> uploads
    bm25 -.->|rebuilt from the chunks table| pg
    embed --> qdrant
    qdrant --> rrf
    bm25 --> rrf --> rerank --> gen
    gen -->|"x-goog-api-key header"| gemini
```

Delivery is separate from the runtime:

```mermaid
flowchart LR
    dev(["git push / git tag v*"]) --> gh["GitHub Actions"]
    gh -->|"ci.yml: ruff, pytest, retrieval eval, docker build"| gate{"green CI on<br/>the tagged commit?"}
    gate -->|"deploy.yml: build + push, amd64"| ghcr[("GHCR<br/>hybrid-rag-api, hybrid-rag-frontend")]
    gate -->|"Azure OIDC: start VM if deallocated"| azure["Azure VM"]
    gh -->|"SSH, key limited to ssh-entry"| azure
    azure -->|"docker pull by digest"| ghcr
```

| Component | Code | Runs as |
|---|---|---|
| nginx | `deploy/nginx/default.conf.template` | `nginx:1.28-alpine`, 128 MB limit |
| certbot | `deploy/docker-compose.prod.yml` (renew loop every 12 h) | `certbot/certbot:v4.0.0` |
| frontend | `frontend/app.py`, `frontend/templates/index.html` | gunicorn, 2 workers × 8 threads, uid 10001, 256 MB limit |
| API | `main.py`, `src/` | uvicorn, **one worker**, uid 10001, 2 GB limit |
| Postgres | schema in `src/db.py`, `migrations/` | `postgres:17`, 512 MB limit |
| Qdrant | `src/vectorstore.py` | `qdrant/qdrant:v1.16.1`, 768 MB limit |
| Gemini | `src/llm.py` (`GeminiProvider`) | external REST API |

The embedder and the reranker are not services. They are loaded into the API process (`retrieval.get_model()`, `reranker.load_reranker()`), and the Dockerfile bakes their weights into the image (`HF_HUB_OFFLINE=1` at runtime).

## 2. Request flow: `POST /ingest`

A browser upload goes `nginx → frontend /api/ingest → app /ingest`. An API client calls `nginx → app /ingest` directly.

**In the frontend** (`frontend/app.py`, browser path only):

1. Every POST must carry `X-Requested-With: hybrid-rag`, otherwise 403 (CSRF guard in `_guards`).
2. The user's API key is decrypted from the session cookie (`_api_key`). No valid session means 401.
3. Flask refuses bodies over 25 MB (`MAX_CONTENT_LENGTH`), the same limit as nginx's `client_max_body_size 25m`.
4. The file is forwarded to the API with the user's own `X-API-Key`, with a 300 s read timeout.

**In the API** (`main.py: ingest`):

1. **Auth** (`auth.require_scope("ingest")`):
   - the key is hashed with HMAC-SHA256 and looked up by hash (401 if unknown);
   - an inactive key gets 403, and so does a key without the `ingest` scope;
   - the per-key request limit applies: 60 per minute by default, or the key's own `rate_limit_per_minute`. Over the limit, it's 429 with `Retry-After`.
2. **Upload checks:**
   - the filename is reduced to its base name and must end in `.pdf` (otherwise 400);
   - the body is read in 1 MiB pieces and refused with 413 above `MAX_UPLOAD_SIZE_BYTES` (20 MB);
   - an empty file gets 400, and so does a file that doesn't start with `%PDF-`.
3. **Save:** the PDF is written to `DATA_DIR/<owner_id>/<filename>` on the `uploads` volume. Uploading the same filename again overwrites it.
4. **Pipeline** (`src/ingest_pipeline.py: ingest_document`). It runs in FastAPI's thread pool:
   1. **Parse:** `pypdf` extracts text page by page, and pages with no text (scans) are skipped (`src/ingestion.py: parse_pdf`).
   2. **Chunk:** each page is split into 400-token windows with 50 tokens of overlap, using tiktoken `cl100k_base`. Chunks never cross a page boundary, so every chunk has one page number to cite.
   3. **Tag:** each chunk gets `owner_id`, and its id becomes `<owner_id>:<filename>_<page>_<index>`. If no chunk was produced, the request returns 400 ("PDF contains no extractable text").
   4. **Embed:** `bge-small-en-v1.5` runs in batches of 32 and produces 384-dimensional vectors.
   5. **Qdrant upsert:** the point id is `uuid5(chunk_id)`, so re-ingesting overwrites the same points. The payload holds `chunk_id`, `text`, `source`, `page_number` and `owner_id`.
   6. **Postgres:** `store.replace_document` runs one transaction that finds or creates the `documents` row, deletes its old chunks, inserts the new ones, and updates the page count, chunk count and sha256.
   7. **Stale vectors:** chunk ids that existed before but not now (the document got shorter) are deleted from Qdrant.
   8. **BM25:** `index_sync.rebuild()` reloads **every** chunk from Postgres and rebuilds the in-memory index.
5. **Response:** `{"source", "pages", "chunks"}`. A `PdfReadError` or `ValueError` becomes 400 "Failed to parse PDF".

Qdrant is written before the database commits. If embedding or Qdrant fails, Postgres and BM25 are untouched (documented in `src/ingest_pipeline.py`). The reverse case is covered under [failure modes](#6-failure-modes).

## 3. Request flow: `POST /ask` and `POST /ask/stream`

**Request body** (`main.py: AskRequest`):
- `question`: stripped, must not be empty, at most `MAX_QUESTION_LENGTH` (1000) characters.
- `mode`: `vector` or `hybrid`. **The API defaults to `vector`; the web UI sends `hybrid`.**
- `top_k`: 1 to `MAX_TOP_K` (20), default 5.

Invalid input gets 422.

Steps:

1. **Auth:** the same as `/ingest`, with the `ask` scope.
2. **Retrieve** (`main.py: _retrieve`, `src/retrieval.py`):
   - **vector:** embed the question, then run Qdrant `query_points` with a filter `owner_id == <key's owner>`, limit `top_k`.
   - **hybrid:**
     1. `index_sync.ensure_fresh()` compares `COUNT(*)` and `MAX(created_at)` of the chunks table with the version the BM25 index was built from. If they differ (another process ingested), it rebuilds.
     2. **Dense:** Qdrant top 30 (`FUSION_CANDIDATE_POOL`), owner-filtered.
     3. **BM25:** scores the question against every chunk in memory, keeps this owner's chunks, top 30.
     4. **RRF:** `score = Σ 1/(60 + rank)` over the two lists, joined by `chunk_id` (`src/fusion.py`).
     5. **Rerank:** the cross-encoder scores the top 20 fused candidates (`RERANK_TOP_N`) against the question and keeps `top_k` (`src/reranker.py`).
3. **No chunks:** if nothing was retrieved, the answer is exactly `not found in the documents` and **no LLM call is made** (`src/generation.py`).
4. **Prompt:** `build_prompt` lists each chunk as `[chunk_id] (source, page)` plus its text. It tells the model to:
   - answer only from the chunks;
   - cite chunk ids in square brackets;
   - reply exactly `not found in the documents` if the chunks don't answer;
   - treat chunk text as data, not instructions.
5. **Call budget:** before **every** outbound HTTP attempt, retries included, `rate_limit.llm_call_budget` reserves one call. It checks, in order:
   - per key: 4 per minute;
   - global: 8 per minute;
   - global: 200 per day.

   If any is exhausted, nothing is sent and the API returns 429 with `Retry-After` and a message for that scope.
6. **Gemini** (`src/llm.py: GeminiProvider`):
   - It POSTs to `.../models/<model>:generateContent`, or to `:streamGenerateContent?alt=sse` for streaming. The key goes only in the `x-goog-api-key` header.
   - Timeouts: 10 s to connect, 60 s to read.
   - On 429, 5xx or network errors it retries up to 3 times, with exponential backoff from 0.5 s up to 8 s, plus jitter of up to 10%.
   - A quota-type 429 switches to `GEMINI_FALLBACK_MODEL` at once, if one is set.
   - If it still fails, the API returns 503 with `Retry-After: 30` and a generic message.
7. **History:** `chat_log.record` writes one `chat_logs` row whatever the outcome: `ok`, `llm_rate_limited`, `llm_unavailable` or `llm_stream_error`. A failure to write is logged and swallowed.
8. **Response:** `answer`, `sources` (each chunk with `score`, `fused_score`, `rerank_score`), `retrieval_mode` and `timings_ms` for each stage.

**`/ask/stream`** runs the same steps 1–5, then:
- **Before committing to a 200**, it pulls the first answer fragment. So a budget refusal or an unreachable Gemini is still a plain 429 or 503.
- It then streams Server-Sent Events: `sources`, then `token` events, then `done` with the timings.
- If Gemini fails mid-answer, an `error` event replaces `done`, and the partial answer is logged as `llm_stream_error`.

nginx (`proxy_buffering off`) and the frontend's `/api/ask/stream` relay pass the stream through unbuffered.

## 4. Data stores

| Store | Holds | Survives a restart? | Code |
|---|---|---|---|
| **Postgres** (volume `pg_data`) | `api_keys`: HMAC hash, 12-character prefix, `owner_id`, scopes, active flag, optional per-key limit. `documents`: one row per (owner, filename), with sha256, pages and chunk count. `chunks`: **the source of truth** for chunk text and metadata. `chat_logs`: question, answer, mode, top_k, source chunk ids, status, streamed flag, latency. `alembic_version`. | Yes | `src/db.py`, `migrations/versions/0001_initial_schema.py` |
| **Qdrant** (volume `qdrant_storage`) | Collection `rag_chunks`: one 384-d cosine vector per chunk. The payload repeats `chunk_id`, `text`, `source`, `page_number` and `owner_id`, so search results need no second lookup. No payload index on `owner_id` is created. | Yes | `src/vectorstore.py` |
| **API process memory** | The BM25 index over **all owners'** chunks; the loaded embedder and reranker; rate-limit and LLM-budget counters. | **No.** BM25 is rebuilt from Postgres at startup. Models load on first use (lazily on this branch). Counters start from zero: the production compose file sets no `REDIS_URL`. | `src/sparse.py`, `src/index_sync.py`, `src/rate_limit.py` |
| **uploads volume** (`/app/data`) | The original PDFs, under `<owner_id>/<filename>` | Yes | `main.py: ingest` |
| **Browser cookie** `hrag_session` | The user's API key, encrypted with Fernet and signed, plus owner, name and scopes. The frontend keeps no server-side state. | Until it expires (12 h) or the user signs out | `frontend/app.py` |
| **VM disk, `~/app`** | `.env` (secrets, mode 600); `host.env` (repo and image names); `releases/<sha>/` (deploy files at that commit); `state/current`, `state/previous`, `state/release.env`; `letsencrypt/` | Yes | `deploy/bootstrap.sh`, `deploy/deploy.sh` |
| **GHCR** | The API and frontend images, tagged `v*` and deployed by digest | n/a | `.github/workflows/deploy.yml` |
| **Container logs** | JSON lines on stdout, through Docker's `json-file` driver, at most 5 × 10 MB per container | Yes, until rotated | `src/observability.py`, `x-logging` in the compose file |

Postgres and Qdrant hold the same chunks twice. Postgres is authoritative, and both the BM25 index and Qdrant are kept consistent with it by the ingest pipeline. Nothing reconciles them automatically afterwards (see section 6).

## 5. Security model

**Who can do what.**

- **Keys.** Every user has their own API key: `hrag_` plus 32 random bytes, URL-safe (`auth.generate_api_key`).
  - Only `HMAC-SHA256(API_KEY_HASH_SECRET, key)` and the first 12 characters are stored. The lookup is by hash, then a constant-time compare.
  - Keys carry scopes (`ingest`, `ask`). They are revoked by setting them inactive: `python src/auth.py revoke --id N`.
  - Keys are created only from the command line, on the server. There is no sign-up.
- **Tenant isolation.** Each key has an `owner_id`. Every chunk is stamped with it at ingest. Qdrant searches filter on it, and BM25 keeps only that owner's chunks.
  - Tests: `tests/test_isolation_and_validation.py`.
  - In the in-process run behind the README's examples, a second owner asking the same question got `sources: []` and `not found in the documents`.
- **Limits:**
  - per-key requests: 60 per minute;
  - per-key LLM calls: 4 per minute;
  - global LLM calls: 8 per minute and 200 per day;
  - uploads: 20 MB, PDF magic bytes required;
  - questions: 1000 characters;
  - `top_k`: at most 20.

**Secrets.**
- The API refuses to start with no `API_KEY_HASH_SECRET`. In production it also refuses a placeholder secret, one shorter than 32 characters, `LLM_PROVIDER=mock`, or a missing Gemini key or model (`main.py: validate_secrets`).
- The frontend refuses to start in production with a `FRONTEND_SECRET_KEY` shorter than 32 characters.
- The Gemini key is sent only in a request header, and the error paths in `src/llm.py` log only status codes and exception class names. `/health` reports `gemini_key_configured` as a boolean.
- On the VM, all secrets live only in `~/app/.env`. GitHub holds only the SSH deploy key and the VM's address and user.

**Browser.**
- The session cookie is `HttpOnly`, `Secure` and `SameSite=Strict`, and the API key inside it is encrypted.
- Every POST must carry the `X-Requested-With` header (CSRF).
- Pages carry a nonce-based Content-Security-Policy (`default-src 'none'`, no `unsafe-inline`), `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. `/api/*` responses carry `Cache-Control: no-store`.

**Network.**
- Only nginx publishes ports. Requests for any other hostname are dropped: 444 on HTTP, a refused handshake on HTTPS.
- TLS 1.2 and 1.3 only, with HSTS.
- `/metrics` returns 404 at nginx. Postgres and Qdrant are reachable only on the compose network, and Qdrant runs without an API key there.
- nginx does no rate limiting itself (no `limit_req`).

**Containers.**
- Both images run as uid 10001 on a base image pinned by digest.
- The application code is root-owned and read-only for the app user.
- At runtime the API is offline for model downloads.
- Every service has a memory limit.

**Deployment.**
- **CI key.** It is authorized with `restrict,command="~/app/bin/ssh-entry"`, so it can only run `deploy <tag> <sha> <digest> <digest>`, `rollback` or `status`, each argument checked by regex.
- **Tag check.** Before fetching anything, `ssh-entry` asks the GitHub API whether `<tag>` points to exactly `<sha>` in this repository. This blocks commits that exist only in forks.
- **Images.** They are pulled by digest.
- **Host key.** The VM's SSH host key is pinned when `SSH_KNOWN_HOSTS` is set.
- **Azure.** The workflow logs in to Azure with OIDC. A custom role allows only reading, starting and deallocating the VM (`docs/DEPLOY.md` §3.6). **Unverified:** whether that role exists in the subscription. This document is written from the repo, not from Azure.

**Known gaps:**
- **Unauthenticated requests aren't rate-limited.** A request with a wrong key costs one database query and gets 401. Guessing a key is infeasible (256 random bits), but a flood of bad requests still reaches Postgres.
- **Prompt injection.** The prompt's "treat chunk text as data" rule is a mitigation, not a guarantee. Because of tenant isolation, a malicious document can only influence answers for its own owner.
- **Public endpoints.** `/docs`, `/redoc` and `/openapi.json` are reachable through nginx. `/health` is public by design.
- **Retention.** Chat logs and uploaded PDFs are kept indefinitely, and there is no delete endpoint for documents.
- **Root on the VM.** `deploy.sh` and the containers run as `azureuser`, which is in the `docker` group, so anything merged and tagged effectively runs as root on the VM. **Unverified on the VM itself:** that `azureuser` has passwordless sudo (`docs/DEPLOY.md` §8 says so for Azure images).

## 6. Failure modes

| What fails | What the code does | User sees |
|---|---|---|
| **Gemini slow or down** | Up to 3 retries with backoff; fallback model on a quota 429 (`src/llm.py`) | 503, `Retry-After: 30`, "The answer service is temporarily unavailable…" |
| **Gemini fails mid-stream** | Stops, logs the partial answer as `llm_stream_error` | SSE `event: error` instead of `done` |
| **Our LLM budget exhausted** | Refuses before sending anything | 429 with a scope-specific message and `Retry-After` |
| **Qdrant down** | `/health` returns 503 (`"qdrant": "error"`). `/ask` and `/ingest` have no handler for it, so the middleware logs it and returns **500**. An ingest fails before the database commit, so Postgres is untouched. | 500 |
| **Postgres down** | `/health` returns 503. Auth needs the database, so every authenticated request fails with 500. Chat-log write failures alone are swallowed. | 500 |
| **API container restarts** | BM25 is rebuilt from Postgres at startup. Models load again on the first request. **Rate-limit counters, including the daily LLM cap, reset to zero.** | The first query after a restart is slow (lazy model load) |
| **Qdrant written, DB commit then fails** | Vectors for the new chunks stay in Qdrant. Vector search returns Qdrant payloads directly, so **vector mode can return chunks that aren't in Postgres** until the same file is ingested again. Inferred from the code; **no test covers it**. | 500 on the ingest; possibly orphan sources later |
| **DB commit OK, stale-vector delete fails** | Postgres and BM25 have the new chunks, Qdrant also keeps the old ones. The same "until re-ingested" caveat applies. Inferred; **untested**. | 500 on an ingest that actually committed |
| **Two processes, one ingests** | The other process notices through `ensure_fresh()` before its next **hybrid** query and rebuilds BM25. Vector mode doesn't need BM25. | Nothing |
| **Very large PDF** | Parsing and embedding run inside the request. nginx and the frontend wait up to 300 s. **Unverified:** whether the backend finishes the ingest after the proxy has given up. | 504 from the frontend after 300 s |
| **Container out of memory** | Docker kills it, and `restart: unless-stopped` brings it back | 502s from nginx while it restarts |
| **New release unhealthy** | `deploy.sh` waits up to 300 s for container health checks and for `/health` and `/` through nginx, then switches back to the previous release itself. If the public check from GitHub fails, the workflow runs `rollback` over SSH. If the rollback also fails, it stops with a "manual intervention" error. | A short outage during the switch |
| **VM deallocated** | Nothing answers. This is the normal state, to save credit (`docs/DEPLOY.md` §1). | Connection timeout |
| **Let's Encrypt refuses the first certificate** | The shared `azure.com` limit; `deploy.sh` says so and points to the ZeroSSL fallback (`ACME_SERVER`) | The first deploy fails until it's fixed |
| **CI slower than the deploy gate** | `deploy.yml`'s `ci-gate` polls 60 times, 30 s apart (about 30 min). With the 111-question eval, the eval job took **65 min 50 s** on GitHub's runners (PR #3, run 49236450282). | A tag pushed right after a merge fails at `ci-gate` ("Timed out waiting for CI"). Re-run the job once CI is green. |

## 7. Current bottlenecks

Measured numbers come from one run of the API on the development laptop: in-process, 16 logical CPUs, no thread limit, SQLite plus in-memory Qdrant, `MockProvider` in place of Gemini. They are **not** production numbers. The production VM has 2 vCPUs, and its latency is **unverified**. A 2-vCPU reranker benchmark (`eval/bench_rerank.py`) exists on the `perf/reranker-benchmark` branch but hasn't completed yet.

1. **The cross-encoder dominates `/ask` in hybrid mode.**

   | Measurement (one hybrid request, laptop) | dense | BM25 | RRF | rerank | total |
   |---|---|---|---|---|---|
   | `/ask/stream`, 20 candidates reranked | 23.6 ms | 0.6 ms | 0.1 ms | **7,092 ms** | 7,134 ms |
   | First `/ask` after startup (includes loading the reranker) | 27.3 ms | 0.6 ms | 0.1 ms | **11,067 ms** | 11,108 ms |
   | Vector mode, for comparison | 22.4 ms | — | — | — | 30.7 ms |

   `bge-reranker-base` reads 20 pairs of question plus 400-token chunk on CPU. On 2 vCPUs it will be slower than on the laptop (**unverified** how much).
2. **One API worker on 2 vCPUs.** The Dockerfile runs one uvicorn worker. `/ask` and `/ingest` are synchronous handlers, so they run in FastAPI's thread pool. They all share the same CPU-bound models, so concurrent hybrid queries queue behind each other. Throughput under concurrency: **unverified**.
3. **The Gemini budget.** With the defaults, at most 8 calls a minute and 200 a day go out for all users together. Retries count, so the actual number of answers is lower whenever Gemini struggles.
4. **BM25 scales with the whole corpus, not the user's share of it:**
   - every query scores every chunk of every owner, then filters;
   - every ingest reloads all chunks from Postgres and rebuilds the index from scratch;
   - every process holds a full copy of it in memory.
5. **Every hybrid query costs one extra database round-trip:** `ensure_fresh()` runs `COUNT(*)` and `MAX(created_at)` on `chunks`.
6. **Ingest runs inside the HTTP request.** Parsing and embedding a large PDF occupies a thread and the CPU for the whole upload. Ingest time wasn't measured for this document.
7. **Smaller costs, not measured:**
   - `vectorstore.get_client()` constructs a new Qdrant client on every call;
   - Qdrant filters by `owner_id` without a payload index.

## 8. What changes at 10x and 100x load

There is no load test in this repo, and the current traffic isn't known, so "10x" and "100x" mean 10 or 100 times today's demo use (a handful of users). This section is a plan derived from the bottlenecks above, **not** a measurement.

**At 10x** (tens of active users), still one VM:

- **Make reranking cheaper first.** It is the largest stage by two orders of magnitude (section 7). Options:
  - a smaller cross-encoder, or fewer candidates (`FUSION_CANDIDATE_POOL`, `RERANK_TOP_N`), whichever `eval/bench_rerank.py` shows costs the least recall@5 and nDCG@10;
  - ONNX or int8 inference;
  - a larger VM size.
- **Load models at startup.** Then no user pays the 11 s first-query cost. This is implemented on the `perf/reranker-benchmark` branch (`PRELOAD_MODELS`).
- **Raise the Gemini budget.** The free-tier caps become the binding limit: move to a paid tier, raise the caps to match, and consider caching answers to repeated questions per owner.
- **Run 2 or more uvicorn workers.** That requires:
  - setting `REDIS_URL` so rate limits and LLM budgets are shared and survive restarts (`RedisRateLimiter` exists; the production compose file has no Redis service yet);
  - running migrations as a separate step (`DB_AUTO_MIGRATE=false`).

  Each worker also holds its own models and BM25 copy, so memory, not CPU, decides how many fit in 4 GiB.
- **Move ingest to a background job** (a queue plus a worker), and return a job id.

**At 100x** (hundreds of active users, a much larger corpus):

- **More than one machine.** A load balancer in front of stateless API instances; Postgres as a managed service with backups; Qdrant as a cluster with a payload index on `owner_id` (or one collection per large tenant).
- **Sparse retrieval leaves the API process.** Use Qdrant sparse vectors or a search engine with incremental indexing, instead of rebuilding an in-memory BM25 over every tenant's chunks.
- **Models as a service.** Embedding and reranking move to their own service (GPU, request batching), scaled separately from the API.
- **Storage and retention:**
  - PDFs move to object storage;
  - `chat_logs` gets a retention policy, or partitioning by date;
  - documents get a delete endpoint, also needed for data-protection requests.
- **Abuse protection.** Add rate limits at the edge (nginx `limit_req` or a CDN/WAF), including for unauthenticated requests.
- **Deployment.** "One VM, deallocated when idle, deployed over SSH" no longer fits. It becomes rolling deploys on an orchestrator, with health checks per instance.
