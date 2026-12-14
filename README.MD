# Hybrid RAG Document Search

[![CI](https://github.com/shrivastava0820/Hybrid-Rag/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shrivastava0820/Hybrid-Rag/actions/workflows/ci.yml)

Upload PDFs, ask questions, and get answers that cite the exact chunk and page they came from.

- **Retrieval** combines dense vectors (`bge-small-en-v1.5` in Qdrant) with BM25 keyword search. Reciprocal Rank Fusion merges the two lists, and a cross-encoder (`bge-reranker-base`) reranks them.
- **Answers** come from Google Gemini, which is told to answer only from the retrieved chunks and to say `not found in the documents` otherwise.
- **Users** each have their own API key, see only their own documents, and have their own rate limits.
- **Stack:** FastAPI backend, Flask web UI, Postgres, Docker Compose, deployed by a git tag to one Azure VM.

**Live demo: on request.** It runs on Azure for Students credit, so the VM is kept switched off (deallocated) when nobody is using it. Ask, and I'll start it and give you an API key.

**Demo video:** _coming soon_ <!-- TODO: replace with the video link -->

## Screenshots

<!-- TODO: add the images under docs/screenshots/ and replace these placeholders. -->

| | |
|---|---|
| _Screenshot placeholder: sign-in with your API key_ (`docs/screenshots/sign-in.png`) | _Screenshot placeholder: uploading a PDF_ (`docs/screenshots/ingest.png`) |
| _Screenshot placeholder: a streamed answer with cited chunks_ (`docs/screenshots/answer.png`) | _Screenshot placeholder: sources with dense, fused and rerank scores and stage timings_ (`docs/screenshots/sources.png`) |

## Architecture

```mermaid
flowchart LR
    user(["Browser"]) -->|HTTPS| nginx
    client(["API client"]) -->|"HTTPS + X-API-Key"| nginx
    subgraph vm["One Azure VM, Docker Compose"]
        nginx["nginx<br/>TLS (Let's Encrypt)"]
        frontend["Flask UI"]
        subgraph api["FastAPI"]
            dense["dense: bge-small + Qdrant"]
            bm25["BM25 (in memory)"]
            rrf["RRF fusion"]
            rerank["cross-encoder rerank"]
            gen["grounded prompt"]
        end
        pg[("Postgres<br/>keys, documents, chunks, chat logs")]
        qdrant[("Qdrant<br/>vectors")]
    end
    gemini["Gemini API"]
    nginx --> frontend --> api
    nginx --> api
    dense --> rrf
    bm25 --> rrf --> rerank --> gen --> gemini
    dense --- qdrant
    bm25 -.->|rebuilt from| pg
```

The request flows step by step, the data stores, the security model, the failure modes and the bottlenecks are in **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

## Results

Retrieval quality on 111 questions about the three PDFs in `data/`. Copied from [eval/RESULTS.md](eval/RESULTS.md), run of 2026-12-14 07:31 UTC: 554 chunks, 101 answerable and 10 unanswerable questions. Retrieval only, no LLM involved. Every gold answer span was checked verbatim against its chunk before the run.

| config | recall@1 | recall@5 | recall@10 | MRR@10 | nDCG@10 |
| --- | --- | --- | --- | --- | --- |
| vector | 42.9% | 68.2% | 78.1% | 0.566 | 0.604 |
| vector+rerank | 62.7% | 76.1% | 80.0% | 0.725 | 0.732 |
| bm25 | 54.3% | 78.1% | 81.5% | 0.673 | 0.696 |
| bm25+rerank | 66.2% | 81.5% | 85.3% | 0.764 | 0.771 |
| hybrid | 57.3% | 78.5% | 88.4% | 0.700 | 0.733 |
| **hybrid+rerank** (the web UI's mode) | **67.7%** | **84.0%** | **88.4%** | **0.786** | **0.798** |

The weakest slice is paraphrased questions: recall@5 is 52.6% for hybrid+rerank. RESULTS.md also has per-slice tables, the unanswerable-question analysis, and the questions dropped by validation.

## Quick start (Docker Compose)

```bash
git clone https://github.com/shrivastava0820/Hybrid-Rag.git
cd Hybrid-Rag
cp .env.example .env
```

In `.env`, set:
- `POSTGRES_PASSWORD`, `API_KEY_HASH_SECRET` and `FRONTEND_SECRET_KEY`, each from `openssl rand -hex 32`;
- `GEMINI_API_KEY` and `GEMINI_MODEL`. Without them, `/ask` returns 503. For an offline try-out, set `LLM_PROVIDER=mock` and `APP_ENV=development`.

```bash
docker compose up --build                                       # Postgres, Qdrant, API, UI
docker compose exec app python src/auth.py create --owner alice # prints the API key once
```

- Web UI: http://localhost:5000 (sign in with that key)
- API docs: http://localhost:8000/docs

To work on the code without Docker, run tests, or run the eval:

```bash
python -m venv .venv && source .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install --index-url https://download.pytorch.org/whl/cpu torch==2.13.0
pip install -r requirements.txt -r requirements-dev.txt
pytest --cov                                                    # fake models, mock LLM, no network
python eval/run_eval.py --check-thresholds                      # retrieval eval, real models, no LLM
```

The API's settings and their defaults are listed in [.env.example](.env.example) (all except `LOG_LEVEL`, default `INFO`) and in `src/config.py`.

## API examples

Every call needs `X-API-Key`. The responses below are real, captured on 2026-12-14 from this code running in-process:
- **real:** the embedder and reranker, SQLite, an in-memory Qdrant;
- **mocked:** the LLM (`LLM_PROVIDER=mock`, hence `"answer": "Mock answer."`).

Long chunk texts are cut short with `…`, and the API key is replaced by `$KEY`.

**Who am I** (`GET /me`):

```bash
curl -s https://<host>/me -H "X-API-Key: $KEY"
```
```json
{"owner_id": "alice", "name": "alice laptop", "key_prefix": "hrag_mCcy8Nm", "scopes": ["ingest", "ask"]}
```

**Upload a PDF** (`POST /ingest`):

```bash
curl -s https://<host>/ingest -H "X-API-Key: $KEY" -F "file=@Git Internals - PeepCode.pdf"
```
```json
{"source": "Git Internals - PeepCode.pdf", "pages": 121, "chunks": 130}
```

**Ask** (`POST /ask`, hybrid mode, top 3):

```bash
curl -s https://<host>/ask -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"question": "What does git gc do with loose objects?", "mode": "hybrid", "top_k": 3}'
```
```json
{
  "answer": "Mock answer.",
  "sources": [
    {"chunk_id": "alice:Git Internals - PeepCode.pdf_93_0", "source": "Git Internals - PeepCode.pdf", "page_number": 93,
     "text": "93\ngarbage collection\nThe �git gc� command is an important one to remember. It will pack \nup your objects into the delta-compressed format…",
     "score": null, "fused_score": 0.03252247488101534, "rerank_score": 0.8885684013366699},
    {"chunk_id": "alice:Git Internals - PeepCode.pdf_117_0", "source": "Git Internals - PeepCode.pdf", "page_number": 117,
     "text": "117\nsoftware/scm/git/docs/git-instaweb.html)\nWrapper script to quickly run a web server…",
     "score": null, "fused_score": 0.03131881575727918, "rerank_score": 0.6213548183441162},
    {"chunk_id": "alice:Git Internals - PeepCode.pdf_96_0", "source": "Git Internals - PeepCode.pdf", "page_number": 96,
     "text": "96\n$ git clone git@github.com:schacon/ticgit.git ticgit_\ndirectory…",
     "score": null, "fused_score": 0.015384615384615385, "rerank_score": 0.3748188316822052}
  ],
  "retrieval_mode": "hybrid",
  "timings_ms": {"dense": 27.33, "bm25": 0.62, "fusion": 0.11, "rerank": 11067.38, "llm": 0.07, "total": 11108.07}
}
```

The `�` characters are what pypdf extracted from this PDF's curly quotes. This was the first hybrid query after startup, so `rerank` includes loading the reranker. The next hybrid query reranked in 7,092 ms on the same laptop (see [ARCHITECTURE.md §7](docs/ARCHITECTURE.md#7-current-bottlenecks)).

**Stream the answer** (`POST /ask/stream`, Server-Sent Events):

```bash
curl -sN https://<host>/ask/stream -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"question": "What does git gc do with loose objects?", "mode": "hybrid", "top_k": 2}'
```
```text
event: sources
data: {"sources": [{"chunk_id": "alice:Git Internals - PeepCode.pdf_93_0", …}, …], "retrieval_mode": "hybrid"}

event: token
data: {"text": "Mock"}

event: token
data: {"text": " answer."}

event: done
data: {"timings_ms": {"dense": 23.55, "bm25": 0.63, "fusion": 0.1, "rerank": 7091.71, "llm": 14.57, "total": 7133.54}}
```

**Isolation:** another user (`owner_id` `bob`) asking the same question gets nothing from alice's documents, and no LLM call is made:

```json
{"answer": "not found in the documents", "sources": [], "retrieval_mode": "hybrid",
 "timings_ms": {"dense": 31.17, "bm25": 0.06, "fusion": 0.01, "rerank": 0.0, "total": 41.55}}
```

**Errors**, also captured in that run:

| Request | Status | Body |
|---|---|---|
| no `X-API-Key` | 401 | `{"detail": "Missing X-API-Key header"}` |
| wrong key | 401 | `{"detail": "Invalid API key"}` |
| upload `notes.txt` | 400 | `{"detail": "Only PDF files are supported"}` |
| `"top_k": 99` | 422 | `… "msg": "Value error, top_k must be between 1 and 20" …` |

These weren't triggered in that run; they come from the code:
- **429:** per-key request limit, or the LLM call budget. It carries `Retry-After`.
- **503:** Gemini unavailable. It carries `Retry-After: 30`.

`GET /health` (no key needed) returns `{"status": "ok", "checks": {"database": "ok", "qdrant": "ok"}, "llm": {…}}`, or 503 if a dependency is down.

## Deployment

Pushing a `v*` tag deploys to one Azure VM (Standard_B2als_v2: 2 vCPU, 4 GiB):

1. **CI:** `.github/workflows/ci.yml` runs ruff, pytest (85% coverage minimum), the retrieval eval against `eval/thresholds.json`, and a Docker build.
2. **Gate:** `.github/workflows/deploy.yml` waits for green CI on the tagged commit.
3. **Build:** it builds both images for linux/amd64 and pushes them to GitHub Container Registry.
4. **Start:** it starts the VM if it's deallocated (Azure OIDC login, no stored Azure secret).
5. **Deploy:** it connects over SSH with a key that can only run `deploy/ssh-entry.sh`.
6. **On the VM,** `deploy/deploy.sh`:
   - pulls the images by digest;
   - waits for health checks through nginx;
   - rolls back on its own if they fail.
7. **Stop:** the workflow then deallocates the VM again if it was off before.

Setup, costs and operations: **[docs/DEPLOY.md](docs/DEPLOY.md)**. A plain-language walkthrough of the pipeline: **[docs/INTERVIEW_NOTES.md](docs/INTERVIEW_NOTES.md)**.

## Limitations

- **Slow reranking on CPU.** The cross-encoder takes most of a hybrid query's time: about 7 s for 20 candidates on the dev laptop. On the 2-vCPU VM, the latency is **unverified**. A benchmark of smaller rerankers and candidate pools is in progress.
- **Models load lazily.** On this branch they load on the first request, not at startup, so the first query after a restart is slower (11 s in the run above).
- **One API worker, in-memory state:**
  - BM25 and the rate-limit counters live in the API process, and the production compose file has no Redis;
  - restarting the API resets the daily LLM cap;
  - scaling to several workers needs `REDIS_URL`.
- **BM25 scales with the whole corpus:** it scores every owner's chunks on each query and is rebuilt from scratch after each upload.
- **Ingest is synchronous.** A large PDF is parsed and embedded inside the upload request, which can run into the 300 s proxy timeout.
- **Free-tier Gemini.** By default at most 8 LLM calls a minute and 200 a day go out for all users together, retries included.
- **No self-service.** API keys are created on the server with `python src/auth.py create`. There is no sign-up, and no endpoint to delete a document or chat history.
- **The eval set is weak on paraphrases.** It is 111 questions over three Git books; the paraphrased slice reaches only 52.6% recall@5, and the questions aren't a sample of real user queries.
- **Deploy gate vs eval time.** With the 111-question eval, the eval CI job took 65 min 50 s on GitHub's runners, but the deploy workflow waits at most about 30 min for CI. Tag a commit only after its CI is green, or re-run the deploy.
- **Single VM, off by default.** There is no redundancy, and the demo is down while the VM is deallocated.
- **Licensing:**
  - The repository has no LICENSE file yet.
  - The PDFs in `data/` are third-party books used as the eval corpus. Check their licences before redistributing them.
