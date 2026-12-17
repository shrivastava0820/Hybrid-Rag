# Kubernetes (local only, kind)

`k8s/` has Kubernetes manifests for the whole stack. They are for running and testing **locally on a [kind](https://kind.sigs.k8s.io/) cluster only**.

> **The Azure deployment stays Docker Compose** on one VM (see [DEPLOY.md](DEPLOY.md)). AKS would exceed the Azure for Students credit. The compose VM is a single B2als v2 (2 vCPU, 4 GiB) that is deallocated when idle. AKS bills its worker nodes all the time they run. A 4 GiB node can't hold this stack once AKS reserves memory for the kubelet and system pods (the API alone requests 1 GiB and can use 2 GiB). You would need a bigger node or a second one, plus a Standard Load Balancer and its public IP for ingress. Nothing in `k8s/` is wired into the deploy workflow; CI only validates the manifests.

Contents:

1. [Layout](#1-layout)
2. [What is deployed](#2-what-is-deployed)
3. [Run it on kind](#3-run-it-on-kind)
4. [Secrets and configuration](#4-secrets-and-configuration)
5. [Probes](#5-probes)
6. [Resources](#6-resources)
7. [Tested results](#7-tested-results)
8. [CI validation](#8-ci-validation)
9. [Cleanup](#9-cleanup)

## 1. Layout

```
k8s/
  kind-cluster.yaml           one-node kind cluster
  base/                       kustomize base (APP_ENV=production, LLM_PROVIDER=gemini)
    kustomization.yaml
    namespace.yaml            namespace hybrid-rag
    configmap.yaml            non-secret settings owned by the manifests
    postgres.yaml             headless Service + StatefulSet + 2Gi PVC
    qdrant.yaml               headless Service + StatefulSet + 2Gi PVC
    api.yaml                  uploads PVC (1Gi) + Service + Deployment
    frontend.yaml             Service + Deployment
  overlays/kind/              APP_ENV=development, LLM_PROVIDER=mock, non-Secure cookie
```

These are plain manifests with kustomize (built into `kubectl`), not a Helm chart. There are only two variants, and a patch covers the difference.

## 2. What is deployed

| Component | Kind | Image | Storage | Service |
|---|---|---|---|---|
| postgres | StatefulSet (1) | `postgres:17` | PVC `data-postgres-0`, 2Gi, `PGDATA` in a subdirectory | `postgres:5432` (headless) |
| qdrant | StatefulSet (1) | `qdrant/qdrant:v1.16.1` | PVC `storage-qdrant-0`, 2Gi | `qdrant:6333` (headless) |
| api | Deployment (1, `Recreate`) | `hybrid-rag-api:local` | PVC `api-uploads`, 1Gi at `/app/data` | `api:8000` |
| frontend | Deployment (1) | `hybrid-rag-frontend:local` | none (`/tmp` emptyDir) | `frontend:5000` |

- **The API runs exactly one replica.** The BM25 index and the models live in process memory, and the uploads volume is ReadWriteOnce. That is why the Deployment uses `Recreate` instead of a rolling update.
- An init container (same image) waits for Postgres before the API starts, because the API runs `alembic upgrade head` on startup.
- API and frontend run as uid 10001 (the images' `app` user), non-root, with a read-only root filesystem (writable `/tmp` emptyDir), all capabilities dropped and `RuntimeDefault` seccomp. `fsGroup: 10001` makes the uploads volume writable.
- No Ingress: reach the services with `kubectl port-forward` (below).

## 3. Run it on kind

Prerequisites: Docker, [kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation) and kubectl.

```bash
# 1. Cluster (kind v0.32 uses node image kindest/node:v1.36.1)
kind create cluster --name hybrid-rag --config k8s/kind-cluster.yaml

# 2. Build the images and load them into the kind node (no registry needed).
#    The API image is ~2.8 GB, so loading took ~3.5 minutes here.
docker build -t hybrid-rag-api:local .
docker build -t hybrid-rag-frontend:local frontend
kind load docker-image hybrid-rag-api:local hybrid-rag-frontend:local --name hybrid-rag

# 3. Namespace + Secret from your .env (see section 4 for the required keys)
kubectl apply -f k8s/base/namespace.yaml
kubectl -n hybrid-rag create secret generic hybrid-rag-env --from-env-file=.env

# 4. Everything else. Use the kind overlay for the offline mock LLM,
#    or k8s/base for real Gemini (needs GEMINI_API_KEY and GEMINI_MODEL in .env).
kubectl apply -k k8s/overlays/kind
kubectl -n hybrid-rag rollout status deploy/api --timeout=7m

# 5. An API key, created inside the API pod (it writes to Postgres)
kubectl -n hybrid-rag exec deploy/api -c api -- python src/auth.py create --owner demo

# 6. Use it
kubectl -n hybrid-rag port-forward svc/api 8000:8000        # API
kubectl -n hybrid-rag port-forward svc/frontend 5000:5000   # UI at http://localhost:5000
curl -H "X-API-Key: $KEY" -F "file=@data/Git Pocket Guide - A Working Introduction.pdf" localhost:8000/ingest
curl -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
     -d '{"question":"How do I undo the last commit?","mode":"hybrid","top_k":3}' localhost:8000/ask
```

To pick up a code change: rebuild, `kind load docker-image ...` again, then `kubectl -n hybrid-rag rollout restart deploy/api`. To run a released image instead of a local one, run `kustomize edit set image hybrid-rag-api=ghcr.io/<owner>/hybrid-rag-api:vX.Y.Z` in `k8s/base`. Releases are published under `v*` tags only; there is no `latest`.

## 4. Secrets and configuration

**Secret `hybrid-rag-env`** is created from a `.env` file with `kubectl create secret generic --from-env-file`. It is never committed and is not part of the kustomization. Keys the manifests require:

| Key | Used by | Notes |
|---|---|---|
| `POSTGRES_PASSWORD` | postgres, api | Goes into `DATABASE_URL` unescaped, so keep it URL-safe, e.g. `python -c "import secrets; print(secrets.token_hex(24))"` |
| `API_KEY_HASH_SECRET` | api | ≥ 32 random chars; the placeholder is rejected when `APP_ENV=production` |
| `FRONTEND_SECRET_KEY` | frontend | ≥ 32 random chars |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | api | Only with `LLM_PROVIDER=gemini` (the base) |

A pod won't start if one of the first three keys is missing (`CreateContainerConfigError`). The local `.env` used for non-Docker development doesn't have `POSTGRES_PASSWORD` or `FRONTEND_SECRET_KEY`; add them first. Use `.env.example` as the template.

**How values combine in the API pod.** The whole Secret is loaded with `envFrom`, then the container's explicit `env:` overrides it. The explicit values come from ConfigMap `hybrid-rag-config` or the manifest itself. So a laptop `.env` with `QDRANT_URL=http://localhost:6333` or a SQLite `DATABASE_URL` still works: the cluster values win for `APP_ENV`, `LOG_LEVEL`, `LLM_PROVIDER`, `QDRANT_URL`, `DB_AUTO_MIGRATE`, `POSTGRES_USER`/`POSTGRES_DB`, `DATABASE_URL` (built from the parts like docker compose does), `DATA_DIR` and the thread counts. Every other `.env` setting, such as rate limits, chunking and `GEMINI_*`, passes through unchanged.

The **frontend** does not get the whole Secret. It gets only `FRONTEND_SECRET_KEY` plus its ConfigMap values (`BACKEND_URL=http://api:8000`, `APP_ENV`, cookie and debug flags), so the Gemini key and DB password stay out of that pod.

To change a secret: `kubectl -n hybrid-rag create secret generic hybrid-rag-env --from-env-file=.env --dry-run=client -o yaml | kubectl apply -f -`, then `kubectl -n hybrid-rag rollout restart deploy/api deploy/frontend`.

## 5. Probes

| Pod | startup | readiness | liveness |
|---|---|---|---|
| api | `GET /health`, every 5 s, up to 60 failures (5 min) | `GET /health`, every 10 s, 3 failures | `GET /health`, every 30 s, 6 failures (~3 min) |
| frontend | none | `GET /health`, every 10 s | `GET /health`, every 20 s |
| postgres | none | `pg_isready` | `pg_isready` |
| qdrant | none | `GET /readyz` | `GET /livez` (Qdrant has no `/health`) |

The API's `/health` returns 503 unless Postgres **and** Qdrant answer. Readiness reacts quickly: the pod leaves the Service while a dependency is down. Liveness waits about 3 minutes, so a short database or Qdrant blip doesn't restart the pod and make it reload both models. The startup probe allows for migrations, the BM25 rebuild and the model preload, which run before uvicorn accepts connections.

The frontend's `/health` doesn't call the backend, so an API outage never restarts the UI.

## 6. Resources

| Container | requests | limits | Basis |
|---|---|---|---|
| api | 250m CPU, 1Gi | 2 CPU, 2Gi | measured ~490 MiB idle and ~1 GiB after the first query on compose; on kind, 1.06 GiB anonymous memory after ingesting 309 chunks |
| frontend | 50m, 128Mi | 500m, 256Mi | |
| postgres | 100m, 256Mi | 1 CPU, 512Mi | same memory cap as `deploy/docker-compose.prod.yml` |
| qdrant | 100m, 256Mi | 1 CPU, 768Mi | same memory cap as `deploy/docker-compose.prod.yml` |

Total requests: 500m CPU and about 1.6 GiB.

**Torch threads follow the CPU limit.** torch sizes its thread pool from the node's cores, not from the container's CPU limit. On kind the node shows all 16 host cores, so with a 2-CPU limit the API was throttled in 2,885 of about 2,900 CFS periods. A 20-pair rerank took about 29 s. The API now sets `OMP_NUM_THREADS` and `MKL_NUM_THREADS` from `limits.cpu` (via `resourceFieldRef`). Raise the CPU limit and the thread count follows. The same reranker benchmark in a separate pod with the same 2-CPU limit took 32.0 s with 1 thread, **16.8 s with 2** and 49.8 s with 16.

**Don't `kubectl exec` a second Python process that loads the models into the API pod.** It shares the pod's 2 GiB limit, and an OOM kills the whole container. That happened once during testing.

## 7. Tested results

Run on 2026-12-17: kind v0.32.0, node `kindest/node:v1.36.1`, Docker Desktop on Windows 11. Overlay `k8s/overlays/kind` (mock LLM). Images built from the working tree.

| Check | Result |
|---|---|
| Rollout | all 4 pods Ready, 0 restarts; 3 PVCs Bound (`standard` local-path) |
| API startup | `alembic upgrade head` ran (`0001_initial`); models preloaded in 6.3 s; Ready about 20 s after Postgres |
| `GET /health` | `200 {"status":"ok","checks":{"database":"ok","qdrant":"ok"},"llm":{"provider":"mock",...}}` |
| `GET /me` | without key: `401 Missing X-API-Key header`; with key: `200`, owner `k8s-test`, scopes `ingest, ask` |
| `POST /ingest` | `Git Pocket Guide - A Working Introduction.pdf`: **223 pages, 309 chunks**, 200, 2 min 30 s (embedding at the 2-CPU limit) |
| `POST /ask` (hybrid, top_k 3) | 200, answer `Mock answer.`, sources pages 70, 81, 80 (rerank scores 0.85, 0.82, 0.79). Total time: ~29.8 s before the thread fix, **13.8–19.8 s after**; almost all of it is rerank |
| `POST /ask/stream` | events `sources`, `token` ×2, `done` |
| Frontend | `GET /health` 200, `GET /` 200 through the `frontend` Service |
| API pod deleted | BM25 rebuilt from Postgres (309 chunks); same hybrid sources |
| `postgres-0` and `qdrant-0` deleted | data kept on PVCs: the API key still worked; vector-only results the same (pages 81, 77, 79); Postgres held 1 document, 309 chunks, 12 chat logs, 2 keys |
| Qdrant scaled to 0 | API pod went NotReady and left the Service endpoints, **0 restarts**; Ready again within seconds of Qdrant returning |

**Known issue.** With Qdrant gone, `/health` took more than 10 s to answer instead of returning 503 straight away (the Qdrant client waits on its own timeout). The probe's 5 s timeout counts that as a failure, so readiness still behaves correctly. A shorter Qdrant timeout in the health check would make it return 503 directly.

## 8. CI validation

The `k8s manifests (kubeconform)` job in `.github/workflows/ci.yml`:

1. Installs kubeconform v0.8.0 from its GitHub release and checks the SHA-256.
2. Renders `k8s/base` and `k8s/overlays/kind` with `kubectl kustomize`.
3. Validates the output with `kubeconform -strict` against Kubernetes 1.36.1 schemas, the same version as the kind node. `-strict` rejects unknown fields, so a misspelled key fails the job.

It checks schemas only. It doesn't run a cluster, so a missing Secret key or a bad image tag shows up only at deploy time (section 3). To run the same check locally:

```bash
kubectl kustomize k8s/overlays/kind | kubeconform -strict -summary -kubernetes-version 1.36.1 -
```

## 9. Cleanup

```bash
kubectl delete namespace hybrid-rag      # workloads, Secret and PVCs (data is deleted)
kind delete cluster --name hybrid-rag    # the whole cluster
```
