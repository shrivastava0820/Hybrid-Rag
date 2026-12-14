# Interview notes: how this system is built, shipped and run

Written for someone who knows what Docker and CI/CD are in theory but hasn't wired them together. Everything here was checked against the files in this repository. Points that depend on settings outside the repo (GitHub, Azure, the VM itself) are marked **unverified**.

Contents:

1. [The system in one minute](#1-the-system-in-one-minute)
2. [The words, mapped to this project](#2-the-words-mapped-to-this-project)
3. [From `git tag` to a running site](#3-from-git-tag-to-a-running-site)
4. [What each deployment file does](#4-what-each-deployment-file-does)
5. [Why it's built this way](#5-why-its-built-this-way)
6. [20 likely interview questions](#6-20-likely-interview-questions)

## 1. The system in one minute

A user uploads PDFs and asks questions about them. The backend finds the most relevant text chunks in two ways:
- **meaning:** vector search in Qdrant;
- **exact words:** BM25.

It merges the two lists (Reciprocal Rank Fusion), and a cross-encoder model re-scores the best 20. Gemini then writes an answer from those chunks only, citing them.

Each user has their own API key and sees only their own documents. Everything runs as six containers on one small Azure VM:
- nginx;
- certbot;
- the Flask web UI;
- the FastAPI backend;
- Postgres;
- Qdrant.

The VM is switched off when not in use, to save student credit.

Diagrams and request flows: [ARCHITECTURE.md](ARCHITECTURE.md).

## 2. The words, mapped to this project

| Term | In general | Here |
|---|---|---|
| **Image** | A packaged filesystem plus a start command | Two images: `hybrid-rag-api` (built from `Dockerfile`) and `hybrid-rag-frontend` (from `frontend/Dockerfile`). The API image already contains the two ML models. |
| **Container** | A running image | Six of them on the VM. |
| **Docker Compose** | One YAML file that starts several containers together, with their networks and volumes | `docker-compose.yml` for your laptop, `deploy/docker-compose.prod.yml` for the VM. |
| **Volume** | Storage that outlives a container | `pg_data` (Postgres), `qdrant_storage` (vectors), `uploads` (PDFs). Replacing a container doesn't lose data. |
| **Registry** | Where images are stored and downloaded from | GitHub Container Registry (GHCR): `ghcr.io/shrivastava0820/hybrid-rag-api` and `…-frontend`. |
| **Tag vs. digest** | A tag (`v0.1.1`) is a movable name. A digest (`sha256:…`) is the fingerprint of one exact image and can never point to anything else. | CI pushes the tag, but the VM pulls **by digest**. |
| **CI** | Checks that run automatically on every change | `.github/workflows/ci.yml`: lint, tests, retrieval-quality eval, Docker build. |
| **CD** | Automatically delivering a checked change to a server | `.github/workflows/deploy.yml`, triggered by pushing a git tag `v*`. |
| **Workflow / job / step / runner** | A workflow is a YAML file; it has jobs, jobs have steps; a runner is the throwaway machine GitHub runs a job on. | `deploy.yml` has three jobs: `ci-gate`, `build` (twice, for api and frontend), `deploy`. |
| **Secret / environment** | Encrypted values GitHub gives a job. An "environment" groups secrets and can restrict which branches or tags may use them. | The `production` environment holds `SSH_HOST`, `SSH_USER` and `SSH_PRIVATE_KEY`. Its tag rule should be `v*` (**unverified**: that's set in GitHub's settings). |
| **OIDC** | A job proves its identity to a cloud with a short-lived token, instead of a stored password | `azure/login` in `deploy.yml`, used to start and deallocate the VM. |
| **Forced command** | An SSH key that can only ever run one program, whatever the client asks for | The CI key can only run `~/app/bin/ssh-entry`. |
| **Health check** | A small request that says whether a service works | The API's `GET /health` returns 200 only if Postgres and Qdrant both answer. Docker, `deploy.sh` and the workflow all use it. |
| **Rollback** | Going back to the last version that worked | `deploy.sh` does it by itself when a new release fails its health checks. |
| **Deallocate** | Azure: stop the VM *and* release its hardware | Stops the compute charge. A plain shutdown from inside the VM does not. |

## 3. From `git tag` to a running site

Say `main` is at commit `abc123…` and CI has passed on it.

**On your PC:**

```bash
git tag v0.2.0 && git push origin v0.2.0
```

**On GitHub, job 1: `ci-gate`** (`deploy.yml`):
1. Checks the tag looks like `v` plus letters, digits, `.`, `_` or `-`. The VM applies the same rule later.
2. Asks GitHub for the `ci.yml` runs on exactly this commit, every 30 s, at most 60 times:
   - a successful run → it continues;
   - only failed runs → it stops;
   - no run at all after 5 minutes → it stops (the commit was never pushed to `main`);
   - still nothing after about 30 minutes → it stops ("Timed out waiting for CI").

   **Known issue:** the 111-question eval alone took 65 min on GitHub's runners (PR #3). So tag only after CI on `main` is already green.

**Job 2: `build`.** It runs twice in parallel, once per image:
1. Builds the image for `linux/amd64`, the VM's CPU type.
   - Layers are cached in GitHub's cache, so unchanged parts aren't rebuilt.
   - In the API image, the model-download stage doesn't depend on `requirements.txt`, so the ~1.3 GB of model weights are downloaded again only when the model stage changes.
2. Logs in to GHCR with the job's temporary token and pushes `…:v0.2.0`.
3. Saves the image **digest** as a small artifact for the next job.

**Job 3: `deploy`.** It runs in the `production` environment, so it can read the SSH secrets:
1. Reads the two digests.
2. Writes the SSH key and config. If `SSH_KNOWN_HOSTS` is set, it accepts only the VM's known host key; otherwise it warns.
3. *(If the Azure variables are set)* Logs in to Azure with OIDC, reads the VM's power state, and starts it if it isn't running.
4. Tries `ssh … status` for up to 40 × 10 s:
   - exit 255 means SSH isn't up yet, so it retries;
   - exit 2 with "no release deployed yet" means a fresh VM, so this will be the first deploy;
   - exit 0 means a release exists, so it waits for `https://<domain>/health`.
5. Runs `ssh … "deploy v0.2.0 <commit sha> <api digest> <frontend digest>"`.

**On the VM, `ssh-entry`:** `sshd` ignores the requested command and runs this script instead.
1. Splits the request and checks each part by regex: tag, 40-hex sha, `sha256:` + 64 hex twice.
2. Asks the GitHub API which commit `v0.2.0` points to, and refuses unless it is exactly that sha.
3. Downloads `deploy.sh`, the compose file and the nginx template **at that commit** into `~/app/releases/<sha>/`.
4. Hands over to that `deploy.sh`.

**On the VM, `deploy.sh deploy`:**
1. Checks that `~/app/.env` has every required secret, before changing anything.
2. Writes `state/release.env` with the two image references (`…:v0.2.0@sha256:…`).
3. `docker compose pull` downloads both images by digest. The GHCR packages are public, so no login is needed.
4. **First deploy only:** gets a TLS certificate.
   - nginx can't start without one, so the script first creates a throwaway self-signed certificate and starts nginx with it.
   - certbot then proves domain ownership to Let's Encrypt over HTTP and gets the real certificate.
   - nginx reloads with it.
5. `docker compose up -d --wait` replaces the containers and waits up to 300 s for every container's health check.
6. Calls `https://<domain>/health` and `https://<domain>/` through nginx on the VM itself.
7. **All good:** the release is recorded in `state/current`, the old one moves to `state/previous`, and old images are pruned. **Any failure:** it prints the last 50 log lines and switches back to the previous release.

**Back on GitHub:**
1. Calls `https://<domain>/health` from the internet and requires `"status": "ok"`. If that fails even though the VM was happy, it runs `ssh … rollback`.
2. If the workflow started the VM, it deallocates it again, even when the deploy failed, unless `VM_KEEP_RUNNING=true`.
3. Deletes the SSH key from the runner.

**Result:** after a reboot or a later start, every container has `restart: unless-stopped`, so starting the VM brings the last good release back by itself.

## 4. What each deployment file does

### `.github/workflows/`

| File | In plain words |
|---|---|
| `ci.yml` | Runs on every push and PR to `main`. Four jobs: **ruff** (style and bug-pattern lint); **pytest + coverage** (fails below 85%, with fake models and a mock LLM, so no network or secrets); **retrieval eval** (real models, 111 questions, fails if any score drops below `eval/thresholds.json`); **docker build** (builds both images for amd64 and checks the API image's imports work, without pushing). |
| `deploy.yml` | Runs when a `v*` tag is pushed. Waits for green CI, builds and pushes the images, starts the VM, deploys over the restricted SSH key, checks health from outside, rolls back if needed, and deallocates the VM again. Only one deploy runs at a time (`concurrency: deploy-production`). |

### `deploy/`

| File | Runs where | In plain words |
|---|---|---|
| `bootstrap.sh` | Once, on a fresh VM, by hand with `sudo` | Prepares the server. It is safe to run again, because each step checks first. It:<br>• installs Docker from Docker's signed apt repository;<br>• adds 2 GB of swap (the VM has 4 GiB of RAM);<br>• creates `~/app` and a secrets file `~/app/.env` (mode 600), generating the database password and the two app secrets, and leaving the Gemini key for you to fill in;<br>• installs `ssh-entry` and authorizes the CI key **only** for it;<br>• turns off SSH password login;<br>• prints the host-key line to put into GitHub. |
| `ssh-entry.sh` | On the VM, every time CI connects | The gatekeeper. It accepts only `deploy <tag> <sha> <digest> <digest>`, `rollback` or `status`. For `deploy`, it checks with GitHub that the tag really points to that commit in this repo, downloads the deploy files at that exact commit, and runs them. |
| `deploy.sh` | On the VM, started by `ssh-entry` (or by hand) | Does the actual release. Its subcommands:<br>• `deploy`: pull, start, wait for health, record, or roll back;<br>• `rollback`: go back to the previous good release;<br>• `redeploy`: restart the current release, e.g. after editing `.env`;<br>• `status`.<br>It also gets the first TLS certificate. |
| `docker-compose.prod.yml` | Read by `deploy.sh` | Describes the six production containers: images, settings taken from `.env`, volumes, memory limits (app 2 GB, Qdrant 768 MB, Postgres 512 MB, others 128–256 MB), log rotation, and restart on boot. Only nginx opens ports to the internet. |
| `nginx/default.conf.template` | Inside the nginx container | The front door:<br>• drops requests for any other hostname;<br>• redirects HTTP to HTTPS, except Let's Encrypt's challenge path;<br>• sends API paths (`/ask`, `/ingest`, `/me`, `/health`, `/docs`) to FastAPI and everything else to the Flask UI;<br>• turns off buffering for streamed answers;<br>• allows 25 MB uploads;<br>• hides `/metrics`. |

Related files outside these two folders:
- `Dockerfile` and `frontend/Dockerfile` build the images.
- `scripts/vm-start.sh` and `scripts/vm-stop.sh` start the VM and wait for `/health`, or deallocate it, using the Azure CLI on your PC.
- `docs/DEPLOY.md` is the full runbook.

## 5. Why it's built this way

**A restricted deploy key**, rather than a normal SSH key in GitHub:
- **The risk.** A deploy key sits in GitHub's secrets. If it leaks, through a malicious workflow change or a compromised action, an ordinary key gives a shell on the server.
- **The forced command.** With `restrict,command=…/ssh-entry`, the key can't open a shell, forward ports, or run anything except deploy, rollback or status, and every argument is checked.
- **The tag check.** GitHub serves files of commits that exist only in **forks** under the main repo's URL. Without checking that the tag points to that sha in *this* repo, a stolen key could deploy someone's fork commit. With it, a stolen key can only deploy what a maintainer already tagged.
- **Separate from the admin key.** `bootstrap.sh` refuses to set up a CI key that is already authorized without the restriction. Admin access stays with your own key.

**GHCR** rather than Docker Hub or a cloud registry:
- It's free for public images and lives next to the code.
- CI pushes with the job's built-in temporary token, so there's no registry password to store.
- The packages are public (they contain only code and public model weights), so the VM pulls without logging in. That's one less secret on the server. **Unverified:** that both packages are currently set to public. `docs/DEPLOY.md` explains how to check.
- Pulling **by digest** means the VM runs exactly the bytes CI built, even if someone re-pushes the same tag.

**A VM that is deallocated by default:**
- The budget is Azure for Students credit, about $36–45 until Feb 2027 (`docs/DEPLOY.md` §1).
- Prices from the Azure Retail Prices API, checked 2026-12-11 (`docs/DEPLOY.md` §1):
  - the VM: $0.0246 per hour while running, about $18 a month around the clock;
  - the static IP and the disk: about $6–9 a month whatever happens.
- Running all the time would cost more than the credit. Deallocated, only the disk and IP are billed.
- What makes that practical:
  - the deploy workflow starts the VM and switches it off again;
  - containers restart by themselves on boot;
  - the IP is static, so the DNS name and certificate stay valid.
- The trade-off is that the demo is "on request", not always up.

**An eval gate** (retrieval quality in CI, and CI required before deploy):
- **The problem.** Unit tests show the code runs, not that search still finds the right chunks. A new chunk size, model or fusion setting can pass every test and still make answers worse.
- **The check.** `eval/run_eval.py` scores six retrieval setups on 111 questions with known answer chunks, then fails CI if recall@5, MRR or nDCG@10 drops more than 0.03 below the last measured values (`eval/thresholds.json`).
- **The gate.** `deploy.yml` refuses to build a release whose commit hasn't passed CI, so a quality regression can't reach the server.
- **Kept honest.** Questions can't be edited to raise scores. Bad ones are moved to `eval/dropped_questions.json`, and every gold answer span is checked word for word against its chunk before scoring.
- **The cost.** The eval needs the real models and takes over an hour on GitHub's runners (see section 3).

**Other choices worth being able to explain:**
- **Models baked into the image.** The container starts without downloading anything, runs offline (`HF_HUB_OFFLINE=1`), and a release always runs the exact model version it was tested with.
- **Postgres as the source of truth.** BM25 is a cache rebuilt from it, and Qdrant holds vectors keyed by the same `chunk_id`. A restart loses nothing.
- **Rollback on the VM itself.** It works even if GitHub's connection drops halfway, because `deploy.sh` checks health and rolls back locally. The workflow's outside check is a second layer.
- **Two health checks.** The VM checks through its own nginx, and GitHub checks from the internet. The second catches problems the first can't see, such as DNS, the firewall or the certificate.
- **One API worker.** BM25, the models and the rate-limit counters live in process memory. More workers would need Redis for shared counters and more RAM than a 4 GiB VM has.

## 6. 20 likely interview questions

1. **Why hybrid retrieval instead of only vector search?**
   Vectors find meaning but miss exact terms like command names, flags and IDs. BM25 is the opposite. In this repo's eval, keyword questions get 47.4% recall@5 with vectors alone and 94.7% with hybrid plus reranker (`eval/RESULTS.md`).
2. **What is Reciprocal Rank Fusion, and why not just add the scores?**
   Each chunk scores `Σ 1/(60 + rank)` over the lists it appears in. Cosine similarity and BM25 scores are on unrelated scales, so adding them is meaningless. Ranks are comparable.
3. **Why a cross-encoder after fusion?**
   It reads the question and the chunk together, which ranks relevance better than comparing two separate embeddings. It's too slow to run over everything, so it only re-scores the top 20. Here it lifts hybrid recall@1 from 57.3% to 67.7%.
4. **What's the slowest part of a request?**
   Reranking. On the dev laptop it took 7.1 s of a 7.1 s hybrid query, against about 24 ms for dense search and under 1 ms for BM25 (ARCHITECTURE.md §7). The 2-vCPU VM figure is **unverified**, and a benchmark of smaller rerankers is in progress.
5. **How do you stop one user from seeing another's documents?**
   Every chunk is stamped with the uploader's `owner_id`. Qdrant searches filter on it and BM25 discards other owners' chunks. The owner comes from the API key, never from the request body, and tests cover it.
6. **How are API keys stored?**
   As HMAC-SHA256 with a server-side secret, plus a 12-character prefix for display. The raw key is shown once at creation. The lookup is by hash, then a constant-time compare.
7. **How do you keep the LLM bill and quota under control?**
   Before every outbound Gemini request, retries included, the app reserves one call from three budgets: 4 per minute per key, 8 per minute globally, 200 per day. When one is used up, users get a 429 with `Retry-After` and nothing is sent. The Gemini key belongs to a project without billing, so Google's own quota is a hard stop.
8. **What happens when Gemini is down?**
   Up to 3 retries with exponential backoff and jitter, a fallback model on quota errors, then a 503 with `Retry-After: 30` and a friendly message. For streaming, the first token is fetched before the 200 is sent, so early failures are still a proper 503.
9. **How do you reduce hallucinations?**
   The prompt allows only the retrieved chunks, requires chunk-id citations, and defines an exact "not found in the documents" reply. If retrieval finds nothing, the app returns that reply without calling the LLM. It reduces hallucinations but doesn't eliminate them, and there is no automatic answer-quality eval.
10. **Walk me through a deploy.**
    Tag → wait for green CI → build and push both images → start the VM → SSH with a restricted key → the VM checks the tag→sha mapping and fetches deploy files at that commit → pull by digest → health checks → record or roll back → outside health check → deallocate. Section 3 has the detail.
11. **What stops a stolen deploy key from taking over the server?**
    The forced command (only deploy, rollback or status, with validated arguments) and the check that the tag points to that sha in this repository. The worst it can do is redeploy or roll back releases a maintainer tagged.
12. **Why pull images by digest?**
    A tag can be moved and a digest can't, so the VM runs exactly what CI built and tested.
13. **How does rollback work?**
    `state/current` and `state/previous` each record a tag, its deploy files and both image digests. If the new release fails its health checks, `deploy.sh` brings the previous one up again. If the outside check fails, the workflow runs `rollback`. A manual `rollback` also clears `previous`, so it never bounces back to the bad release.
14. **Where do secrets live?**
    Only in `~/app/.env` on the VM, mode 600. `bootstrap.sh` generates the database password and the two app secrets; you add the Gemini key, the model name and the Let's Encrypt email. GitHub has the deploy key and the host's name. Azure access uses OIDC tokens, nothing stored. Startup refuses missing, placeholder or short secrets in production.
15. **What survives a restart?**
    Everything that matters: Postgres, Qdrant and the uploads are volumes. BM25 is rebuilt from Postgres. The rate-limit counters do **not** survive (no Redis in production), so the daily LLM cap restarts at zero.
16. **How would you scale to 10x users?**
    - First make reranking cheaper: a smaller model, fewer candidates, or quantization, chosen by the eval.
    - Preload models at startup.
    - Raise the Gemini budget.
    - Add Redis so several workers share rate limits.
    - Move ingest to a background job.

    At 100x: several API instances, managed Postgres, a Qdrant cluster, sparse search out of process, and a model-serving service (ARCHITECTURE.md §8).
17. **Why is the eval part of CI, and how do you keep it honest?**
    Retrieval quality can regress without any test failing. The questions are frozen in git before any run, every answer span is verified against its chunk, failing questions are dropped rather than edited, and thresholds sit 0.03 below the measured scores.
18. **What are the weak spots of this eval?**
    - Paraphrased questions reach only 52.6% recall@5 with the best config.
    - It's 111 questions over three Git books, not real user traffic.
    - It measures retrieval, not answer quality.
    - It takes over an hour in CI.
19. **Why one VM instead of Kubernetes or a managed service?**
    Cost and size. It's a demo on student credit, and six containers fit in 4 GiB with swap. Compose with health checks and rollback covers what's needed. The cost is no redundancy and downtime while the VM is off.
20. **What would you fix next?**
    - Pick a faster reranker from the 2-vCPU benchmark, and preload the models.
    - Raise the deploy gate's CI wait to cover the eval's runtime, or make the eval faster.
    - Add Redis for shared counters.
    - Add nginx rate limiting for unauthenticated requests.
    - Add document deletion and log retention.
    - Clear up the corpus PDFs' licensing, and add a LICENSE file.
