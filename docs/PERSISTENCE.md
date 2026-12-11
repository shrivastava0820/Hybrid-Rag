# State and persistence

What survives a restart of the containers, and where it lives.

## Inventory: state that was lost (or at risk) on restart before this change

| State | Where it lived before | Lost on restart? | Now |
| :--- | :--- | :--- | :--- |
| **BM25 index** | Module globals in `src/sparse.py` | **Yes.** It was rebuilt lazily from `chunks.json` on the first hybrid query. | Still in memory by design (cheap to rebuild). Rebuilt from **Postgres** at startup (`main.py` lifespan → `index_sync.rebuild()`), after each ingest, and before a hybrid query when another worker or container has changed the `chunks` table (`index_sync.ensure_fresh()`). |
| **Chunk text and metadata** | `data/processed/chunks.json` on a bind mount; unlocked read-modify-write | Survived only on the host bind mount. Lost on any ephemeral container (ECS/Fargate). Not shared between containers. | `chunks` table in **Postgres**, with each document replaced in a single transaction. |
| **Document records** | None (only implied by chunk ids) | n/a | `documents` table: owner, filename, sha256, pages, chunk count. |
| **API keys** | SQLite `data/auth.db` | Same as chunks: bind mount only. | `api_keys` table in **Postgres**. |
| **Chat history** | **Did not exist.** `/ask` recorded nothing. | n/a | `chat_logs` table: question, answer, mode, top_k, source chunk ids, status (`ok`, `llm_unavailable`, `llm_rate_limited`, `llm_stream_error`), streamed flag, latency. |
| **Dense vectors** | Qdrant, named volume `qdrant_storage` | No | Unchanged. |
| **Rate-limit counters** (per-key requests, per-key and global LLM calls) | In-memory `SlidingWindowRateLimiter` | **Yes**, and not shared across workers. | Unchanged by default. Set `REDIS_URL` to share and persist them (`redis` is in `requirements.txt`, but compose has no Redis service yet). |
| **Loaded ML models** (embedder, reranker) | Process memory | Yes, by nature | Reloaded on first use. Weights are cached in the `hf_cache` volume, so nothing is re-downloaded. |
| **Uploaded PDFs** | `./data/<owner_id>/` bind mount | Bind mount only | Unchanged. Their content is fully captured in Postgres and Qdrant, so they are no longer needed to answer queries. |

## Schema

The schema is managed by Alembic (`migrations/`). The app runs `alembic upgrade head` on startup when `DB_AUTO_MIGRATE=true`, which is the default. If several workers or containers start at once, set it to `false` and run `alembic upgrade head` once as a deploy step.

```bash
alembic upgrade head                       # uses DATABASE_URL from the environment
alembic revision --autogenerate -m "..."   # after changing src/db.py models
```

`tests/test_migrations_and_store.py` fails if the ORM models and migrations drift apart.

## Migrating old data

The old `data/processed/chunks.json` chunks have no `owner_id`, so no API key can retrieve them, and they are not imported. To re-ingest the sample PDFs for an owner:

```bash
python src/ingest_pipeline.py --owner <owner_id> --data-dir data
```

A SQLite `data/auth.db` created before this change has no `alembic_version` table. Delete it, or point `DATABASE_URL` at Postgres, and re-create the keys with `python src/auth.py create --owner <owner_id>`.
