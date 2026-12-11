# Deploying Hybrid RAG for $0

One Oracle Cloud **Always Free** Arm VM runs everything with Docker Compose: the web UI at `https://<name>.duckdns.org/`, and the JSON API (`/ask`, `/ask/stream`, `/ingest`, `/me`, `/health`, `/docs`) on the same domain. Images live in **GitHub Container Registry** (public packages), the hostname is a free **DuckDNS** subdomain, TLS comes from **Let's Encrypt**, and releases are deployed by **GitHub Actions** over SSH.

```
                  https://<name>.duckdns.org
                              │
┌─ Oracle Cloud Always Free VM (Ampere A1, Ubuntu 24.04 arm64) ───────────────┐
│  nginx :80/:443 ─┬─► frontend (Flask UI: /, /api/*) ──► app                │
│                  └─► app (FastAPI: /ask, /ingest, …) ──► postgres, qdrant   │
│  certbot (renews)                                    └──► Gemini (free tier) │
│  duckdns.timer keeps the DNS record on this VM's IP                          │
└──────────────────────────────────────────────────────────────────────────────┘
        ▲  ssh deploy@… "deploy <tag> <sha> <digest>"  (key can run nothing else)
GitHub Actions on tag v*: CI gate → build api + frontend for amd64 + arm64 → ghcr.io/<owner>/hybrid-rag-{api,frontend}:<tag> → deploy → /health → rollback on failure
```

**Status:** the scripts and workflows are written and checked locally:
- shellcheck, actionlint, and `docker compose config`;
- a 38-case test of `ssh-entry.sh` and `deploy.sh` with stubbed Docker;
- the real images behind this repo's nginx config over TLS (self-signed), covering sign-in, ingest, streamed answers, 401/403/429 relaying and `/metrics` blocked. Nothing has run on Oracle Cloud, GHCR, DuckDNS, or Let's Encrypt yet, and the arm64 image has not been built yet (it builds on GitHub's Arm runners on the first CI run).

## 1. Cost: $0, and what keeps it that way

| Piece | Price | What keeps it free |
| :--- | :--- | :--- |
| Oracle Cloud VM (A1 Flex, up to 4 OCPU / 24 GB total), 200 GB block storage, 10 TB/month egress | $0 (Always Free) | Stay within the Always Free shapes. Don't upgrade the account to Pay As You Go unless you accept that going over the limits gets billed. |
| GitHub Actions (incl. `ubuntu-24.04-arm` runners) | $0 | The repository is public. |
| GitHub Container Registry | $0 | Both packages are public (storage and bandwidth are free for public packages). |
| DuckDNS subdomain | $0 | |
| Let's Encrypt certificate | $0 | |
| Gemini API | $0 (free tier) | Use an API key from a Google Cloud project **without billing enabled**. Then the free tier is a hard limit: when it runs out, calls fail with 429 and nothing is charged. |
| Postgres, Qdrant, nginx, certbot | $0 | Self-hosted on the VM. |

Things to know before relying on it. These are Oracle's and Google's terms as I understand them; check the current pages before you sign up:

- **Oracle asks for a card** to verify identity. Always Free resources are not charged.
- **Always Free A1 instances must be in your home region**, which you choose at signup and cannot change. Popular regions are often "out of capacity" for A1. Pick a less busy region, or retry later.
- **Oracle may reclaim idle Always Free instances.** Their stated rule is roughly CPU, network and (for A1) memory all under 20% over 7 days. A demo with little traffic can hit that, so keep backups (section 6).
- **Gemini free tier:** Google may use free-tier prompts and responses to improve its products. Don't upload documents you can't share.
- **Gemini rate limits** depend on the model and change over time. Look them up in AI Studio and set `LLM_GLOBAL_MAX_CALLS_PER_MINUTE` / `LLM_GLOBAL_MAX_CALLS_PER_DAY` at or below them (section 3.6). Every retry counts as a call.

## 2. Sizing (measured)

Container memory, measured with `docker stats` on the hardened images:

| Container | Idle, cold | Idle, warm (embedder + reranker loaded) |
| :--- | ---: | ---: |
| app | 493 MiB | **890 MiB** (1.03 GiB right after a hybrid query) |
| qdrant | 84 MiB | 96 MiB |
| postgres | 58 MiB | 60 MiB |
| frontend (gunicorn, 2 workers × 8 threads) | 76 MiB | 76 MiB |
| nginx | 17 MiB | 17 MiB |
| **Stack total** | ~0.75 GiB | **~1.2 GiB** |

These were measured on amd64. The arm64 numbers should be close, but they have not been measured.

- **Recommended shape:** `VM.Standard.A1.Flex` with **2 OCPU / 12 GB**. That is far more than enough and leaves half the free allowance for something else. Use 4 OCPU / 24 GB if you want faster reranking.
- **The free AMD shape** (`VM.Standard.E2.1.Micro`, 1 GB RAM) **does not fit**: the warm stack alone is about 1.07 GiB.
- **Disk:** the API image is 2.77 GB (torch CPU venv 1.4 GB plus models 1.2 GB). The default boot volume (about 47 GB) holds several releases.
- **Compose memory caps:** `app` 2 GiB, `qdrant` 768 MiB, `postgres` 512 MiB, `frontend` 256 MiB.
- **Images:** API 2.77 GB, frontend 158 MB.

## 3. One-time setup

### 3.1 Oracle Cloud: network and VM

1. Sign up at cloud.oracle.com and pick your home region (see the caveats above).
2. **Networking:** Networking → Virtual Cloud Networks → *Start VCN Wizard* → *Create VCN with Internet Connectivity*.
   - Open the VCN's public subnet → its *Default Security List* → *Add Ingress Rules*.
   - Add two rules, both with source `0.0.0.0/0`, protocol TCP: destination port `80`, and destination port `443`.
   - Port 22 is already open. It stays open to the internet because GitHub's runners have no fixed IPs; SSH accepts keys only (`bootstrap.sh` disables passwords).
3. **VM:** Compute → Instances → *Create instance*:
   - Image: **Canonical Ubuntu 24.04** (the aarch64 build is picked automatically for A1).
   - Shape: **Ampere → VM.Standard.A1.Flex**, 2 OCPU / 12 GB.
   - Networking: the public subnet above, *Assign a public IPv4 address*.
   - SSH keys: upload **your own** public key. This is your admin login, not the CI key.

### 3.2 DuckDNS

Sign in at duckdns.org, create a subdomain (for example `myrag` → `myrag.duckdns.org`), and keep the page open for the **token**. Don't commit it or paste it anywhere else; `bootstrap.sh` asks for it.

### 3.3 Create the CI deploy key (on your PC)

```bash
ssh-keygen -t ed25519 -N "" -C github-deploy -f hybrid-rag-deploy
# hybrid-rag-deploy      -> private key: goes into the GitHub secret (3.5), then delete it locally
# hybrid-rag-deploy.pub  -> public key: passed to bootstrap.sh
```

### 3.4 Bootstrap the VM

```bash
ssh ubuntu@<vm-public-ip>
REF=<commit sha on main>     # pin it: bootstrap installs ssh-entry from this exact commit
curl -fsSLO "https://raw.githubusercontent.com/<owner>/<repo>/$REF/deploy/bootstrap.sh"
less bootstrap.sh            # read it first
sudo bash bootstrap.sh --repo <owner>/<repo> --duckdns myrag --ref "$REF" \
     --ci-pubkey "ssh-ed25519 AAAA... github-deploy"
```

The script prompts for the DuckDNS token. It then:
- installs Docker and the compose plugin, adds swap, and opens 80/443 in the host firewall;
- creates the `deploy` user, whose CI key is restricted to `/opt/hybrid-rag/bin/ssh-entry`;
- writes `/opt/hybrid-rag/secrets.env`, with a generated `POSTGRES_PASSWORD`, `API_KEY_HASH_SECRET` and `FRONTEND_SECRET_KEY`;
- starts the DuckDNS updater timer and disables SSH password logins.

It ends by printing two values for GitHub. Copy them.

Then fill in the remaining secrets (the file is mode 600, owned by `deploy`):

```bash
sudo -u deploy nano /opt/hybrid-rag/secrets.env
#   LETSENCRYPT_EMAIL=you@example.com
#   GEMINI_API_KEY=...        (from a project without billing)
#   GEMINI_MODEL=...          (a model with a free tier)
#   GEMINI_FALLBACK_MODEL=... (optional)
```

### 3.5 GitHub

**Settings → Environments → New environment `production`:**

- **Deployment branches and tags** → *Selected branches and tags* → add a **tag** rule `v*`. Only release tags can use this environment's secret.
- Optional: *Required reviewers* = you, to approve each deploy by hand.
- **Environment secret** `DEPLOY_SSH_KEY`: the full contents of the private key `hybrid-rag-deploy`. Then delete the local file.
- **Environment variables:**

| Variable | Value |
| :--- | :--- |
| `DEPLOY_DOMAIN` | `myrag.duckdns.org` |
| `DEPLOY_SSH_KNOWN_HOSTS` | the `myrag.duckdns.org ssh-ed25519 AAAA…` line printed by `bootstrap.sh` (pins the VM's host key, so no trust-on-first-use) |

That is the only secret. The workflows use the automatic `GITHUB_TOKEN` for GHCR, and no cloud credentials exist anywhere.

### 3.6 Gemini limits

`secrets.env` starts with conservative caps: 8 calls/minute in total, 4 per API key, 200 per day. Compare them with the limits AI Studio shows for your model and adjust, then run `redeploy` (section 5). The daily counter is in memory and restarts with the app, so Gemini's own quota remains the real limit. The cap is there to turn quota exhaustion into a clear 429 for users.

## 4. Releasing

```bash
git checkout main && git pull           # the commit must have passed CI on main
git tag v0.1.0 && git push origin v0.1.0
```

`.github/workflows/deploy.yml` then runs these steps:

1. **ci-gate:** waits for a green `ci.yml` run on that exact commit.
2. **build (api, frontend) × (amd64, arm64):** each image is built natively and pushed by digest. Layers are cached in the GitHub Actions cache.
3. **merge:** creates the multi-arch tags `ghcr.io/<owner>/hybrid-rag-api:v0.1.0` and `…/hybrid-rag-frontend:v0.1.0`, and checks that each contains both amd64 and arm64.
4. **deploy:**
   - `ssh deploy@<domain> "deploy v0.1.0 <sha> <api-digest> <frontend-digest>"`. The VM fetches `deploy/` at that commit and runs `deploy.sh`.
   - `deploy.sh` pulls both images by digest (pinned, so a re-pushed tag can't change what runs) and starts the stack.
   - It waits for every container health check, plus `https://<domain>/health` (API) and `https://<domain>/` (UI) through nginx.
   - On the first deploy, it also obtains the Let's Encrypt certificate.
   - If the new release is unhealthy, it **rolls back to the previous release on its own**.
5. **Public health check:** `https://<domain>/health` from GitHub's network. If that fails after a successful deploy, the workflow runs `rollback` over SSH.

**First release only:** new GHCR packages may be created **private**, and then the VM can't pull them. If the deploy fails with `image pull failed … (are both GHCR packages public?)`:
1. Open github.com/<owner> → *Packages*.
2. For **both** `hybrid-rag-api` and `hybrid-rag-frontend`: *Package settings* → *Change visibility* → **Public**.
3. Re-run the failed jobs.

The images contain only code and public models, no secrets.

### Create API keys (one per person)

```bash
ssh ubuntu@<vm-ip>
sudo -u deploy docker exec -it hybrid-rag-app-1 python src/auth.py create --owner alice --name "alice laptop"
# prints the X-API-Key once; only its HMAC hash is stored
```

Give each person their own key. They sign in at `https://<domain>/` with it and only ever see their own documents. To revoke a key, run `python src/auth.py revoke --id <id>`; the user's next request then signs them out.

Scripts can call the API directly with the same key: `curl -H "X-API-Key: …" https://<domain>/ask …`.

## 5. Operations (as your admin user on the VM)

```bash
R="$(cut -d' ' -f2 /opt/hybrid-rag/state/current)"                     # current release dir
sudo -u deploy bash "$R/deploy.sh" status
sudo -u deploy docker compose -p hybrid-rag --env-file /opt/hybrid-rag/.env -f "$R/docker-compose.prod.yml" logs -f app   # JSON logs with request_id
```

- **Manual rollback:** `sudo -u deploy bash "$R/deploy.sh" rollback`, or from CI with `ssh deploy@<domain> rollback`.
- **Rotate a secret:**
  1. Edit `/opt/hybrid-rag/secrets.env`.
  2. Run `sudo -u deploy bash "$R/deploy.sh" redeploy`. This re-renders `.env` and restarts the same image.
  - Changing `POSTGRES_PASSWORD` in the file does **not** change the existing database user's password. Run `ALTER USER rag PASSWORD '…'` in Postgres first.
  - Changing `API_KEY_HASH_SECRET` invalidates every API key.
  - Changing `FRONTEND_SECRET_KEY` signs everyone out of the web UI.
- **Rotate the CI key:**
  1. Create a new key pair.
  2. Re-run `bootstrap.sh` with the new `--ci-pubkey`. It is idempotent and rewrites `authorized_keys`.
  3. Update `DEPLOY_SSH_KEY` in GitHub.
- **Update `ssh-entry`:** re-run `bootstrap.sh --ref <new sha>`. The forced command is root-owned and is only changed by bootstrap, never by a deploy.
- **Certificates:** the `certbot` container renews every 12 h when due, and nginx reloads every 6 h.
- **Migrations:** the app runs `alembic upgrade head` on start, and a rollback does not downgrade the schema. Keep migrations backward-compatible: add first, remove in a later release.
- **Metrics:** `/metrics` is blocked at nginx. Read it from inside the app container:
  ```bash
  sudo -u deploy docker exec hybrid-rag-app-1 python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())"
  ```

## 6. Backups (not automated yet)

Until automated backups exist, take a manual one before risky changes:

```bash
sudo -u deploy docker exec hybrid-rag-postgres-1 pg_dump -U rag -Fc rag > rag-$(date +%F).dump
```

Qdrant can be rebuilt from Postgres by re-ingesting. Postgres holds the documents, chunks, keys and chat logs, so it's the one to keep. Copy dumps off the VM, because Oracle may reclaim idle instances (section 1).

## 7. Security notes

- **Secrets live only in `/opt/hybrid-rag/secrets.env` on the VM** (and in `.env`, which is rendered from it, mode 600). None are in git, and none are in GitHub except the SSH deploy key.
- **The CI key:**
  - `restrict` (no shell, pty or forwarding) plus a forced command that accepts only `deploy <tag> <40-hex sha> <sha256 digest>`, `rollback` or `status`, each validated by regex.
  - It only ever runs scripts fetched from this repository at the given commit.
  - `authorized_keys` is root-owned, so the `deploy` user can't loosen it.
- **The `deploy` user is in the `docker` group, which is root-equivalent on that host.** The forced command is what limits the CI key. A leaked CI key could still deploy any commit or tag of this public repo, so protect the `production` environment, and add required reviewers for extra safety.
- **The VM's SSH host key is pinned** in `DEPLOY_SSH_KNOWN_HOSTS` (`StrictHostKeyChecking yes`).
- **Web UI sessions:**
  - Users sign in with their **own** API key; there is no shared key.
  - The key is checked against `/me`, then stored only inside the session cookie, encrypted (Fernet) and signed with `FRONTEND_SECRET_KEY`.
  - The cookie is `HttpOnly; Secure; SameSite=Strict` and expires after 12 h.
  - Every POST needs an `X-Requested-With` header (CSRF).
  - Pages carry a nonce-based Content-Security-Policy with no `unsafe-inline`.

## 8. Teardown

1. Terminate the instance in the Oracle console. Choose to delete the boot volume too; that deletes all data.
2. Delete the VCN.
3. Delete the DuckDNS subdomain.
4. Delete both GHCR packages.
5. Delete the `production` environment in GitHub.
