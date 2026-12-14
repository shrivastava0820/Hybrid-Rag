# Deploying Hybrid RAG to Azure (Azure for Students)

One small Azure VM runs the whole stack with Docker Compose. Images are built by GitHub Actions and stored on GitHub Container Registry (GHCR). A `v*` tag deploys over SSH. The VM is **deallocated by default** to save credit; start it when you need it.

| | |
|---|---|
| VM | `hybrid-rag-vm`: Standard_B2als_v2 (2 vCPU, 4 GiB, x64), Ubuntu, admin user `azureuser` |
| Resource group / region | `hybrid-rag-rg` / Central India |
| URL | `https://rag-priyanshu.centralindia.cloudapp.azure.com/` (the web UI; API routes on the same host) |
| Images | `ghcr.io/shrivastava0820/hybrid-rag-api` and `…/hybrid-rag-frontend`, linux/amd64, public |
| TLS | Let's Encrypt via certbot (webroot), renewed automatically |
| Secrets | only on the VM in `~/app/.env` (mode 600); never in git, never in GitHub |

```
Internet ── 80/443 ──> nginx ──> frontend (Flask UI, "/") ──> app (FastAPI) ──> postgres, qdrant
                                └─> app (/ask, /ingest, /me, /health, /docs) ┘
GitHub Actions ── SSH (key restricted to deploy/ssh-entry.sh) ──> ~/app/releases/<sha>/deploy.sh
```

Contents:

1. [Cost](#1-cost)
2. [Sizing](#2-sizing)
3. [One-time setup](#3-one-time-setup)
4. [Daily use: start and stop the VM](#4-daily-use-start-and-stop-the-vm)
5. [Releasing](#5-releasing)
6. [Operations](#6-operations)
7. [Backups](#7-backups)
8. [Security notes](#8-security-notes)
9. [Teardown](#9-teardown)

## 1. Cost

Prices are pay-as-you-go list prices for Central India, from the Azure Retail Prices API (`prices.azure.com`), checked 2026-12-11. Azure for Students credit pays for them.

| Item | Price | Billed when |
|---|---|---|
| VM compute, B2als v2 Linux | **$0.0246 / hour** (≈ $0.59/day, ≈ $18/month if never stopped) | only while the VM is **running** (or stopped *without* deallocating) |
| Public IP, Standard static IPv4 | $0.005 / hour (≈ $3.65/month) | **always**, also while deallocated |
| OS disk, 30 GiB | Standard SSD E4: $2.64/month · Premium SSD P4: $5.28/month | **always**, also while deallocated |
| Outbound traffic | the first 100 GB/month are free | a demo app stays far below that |
| GitHub Actions, GHCR, Let's Encrypt, Gemini free tier | $0 | public repo and public packages |

**Fixed cost while deallocated:** about $6.30 to $8.90 per month, depending on the disk type. To see which disk you have, open the VM in the portal and go to *Disks*. From 11 Dec 2026 to the end of February 2027 (about 80 days), that's roughly **$17 to $24** spent whether or not the VM runs.

**What's left for running time:** with $36 to $45 of credit, about $12 to $28 remains for compute. That's roughly **500 to 1,100 VM-hours**, or about 6 to 14 hours a day on average. Left running around the clock, the VM costs about $47 over the same period, more than the credit. Hence:

- **Use `scripts/vm-stop.sh` (deallocate) when you're done, every time.** "Stop" from inside the OS (`sudo shutdown`) leaves the VM *allocated*, and it keeps billing compute.
- The deploy workflow deallocates the VM again after a release if it was deallocated before (section 5).
- **Set a budget alert yourself:** portal → *Cost Management* → *Budgets*, for example at $10 and $25. Budgets are free; I haven't created one.
- **Gemini:** use a key from a Google Cloud project **without billing enabled**. The free tier is then a hard limit, and calls past it fail instead of costing money.
- Check the remaining credit at https://www.microsoftazuresponsorships.com/Balance. Azure for Students subscriptions are disabled when the credit runs out, unless you upgrade them yourself, so nothing is charged to a card. Confirm this for your subscription on the same page.

## 2. Sizing

Measured on the same images locally (Docker stats, after one query):

| Container | Memory |
|---|---|
| app (FastAPI + embedder + reranker loaded) | ~1.0 GiB (about 490 MiB before the first query) |
| postgres, qdrant | not measured separately; they have 512 MiB and 768 MiB limits |
| frontend | 76 MiB |
| nginx | 17 MiB |

The whole stack measured about 1.2 GiB with one small PDF ingested, on a 4 GiB VM, plus 2 GiB of swap from `bootstrap.sh` for ingest spikes. B-series VMs are *burstable*: short bursts run at full speed, but sustained CPU (a large PDF ingest) uses up CPU credits and then slows down.

**The first question after a start is slow** (about 18 s measured locally), because the reranker model loads on first use.

## 3. One-time setup

The VM, resource group, public IP and DNS name already exist. Nothing below creates or deletes Azure resources, except the optional steps in 3.6, which you run yourself.

### 3.1 Network security group: allow HTTP and HTTPS

In the portal, go to VM → *Networking* → *Network settings*. Inbound rules must allow:

| Port | Why |
|---|---|
| 22/tcp | your SSH, and GitHub Actions (runner IPs change, so this can't be narrowed to a fixed IP; password login is off, see 3.3) |
| 80/tcp | Let's Encrypt HTTP-01 validation, and redirect to HTTPS |
| 443/tcp | the app |

If 80 or 443 is missing, add an inbound rule (*Add inbound port rule*, source *Any*, the port, *Allow*). It's free. Do it yourself in the portal, or tell me and I'll give you the exact `az` command to run.

### 3.2 Create the CI deploy key (on your PC)

Use a **separate** key for GitHub. Don't reuse `hybrid-rag-vm_key.pem`; that's your admin key and stays unrestricted.

```bash
ssh-keygen -t ed25519 -N "" -C github-deploy -f ~/.ssh/hybrid-rag-deploy
# ~/.ssh/hybrid-rag-deploy      -> private key: goes into the GitHub secret SSH_PRIVATE_KEY (3.4)
# ~/.ssh/hybrid-rag-deploy.pub  -> public key: passed to bootstrap.sh (3.3)
```

### 3.3 Bootstrap the VM

Start the VM (`scripts/vm-start.sh`, or *Start* in the portal), then:

```bash
ssh -i ~/.ssh/hybrid-rag-vm_key.pem azureuser@rag-priyanshu.centralindia.cloudapp.azure.com

# on the VM:
curl -fsSLO https://raw.githubusercontent.com/shrivastava0820/Hybrid-Rag/main/deploy/bootstrap.sh
less bootstrap.sh          # read it before running it with sudo
sudo bash bootstrap.sh --repo shrivastava0820/Hybrid-Rag \
  --domain rag-priyanshu.centralindia.cloudapp.azure.com \
  --ci-pubkey "ssh-ed25519 AAAA... github-deploy"      # contents of hybrid-rag-deploy.pub
```

It makes only these changes, all on the VM:

- installs Docker and adds 2 GB of swap;
- creates `~/app` with `~/app/.env`, generating the database password, API-key HMAC secret and session secret;
- adds the CI key to `~/.ssh/authorized_keys` **restricted to one command**;
- turns off SSH password login.

It's safe to run again.

Then fill in the rest of the secrets:

```bash
nano ~/app/.env
#   LETSENCRYPT_EMAIL=you@example.com   (expiry notices)
#   GEMINI_API_KEY=...                  (from a project without billing)
#   GEMINI_MODEL=...                    (a model with a free tier)
#   GEMINI_FALLBACK_MODEL=...           (optional)
```

The output ends with the `SSH_KNOWN_HOSTS` value for 3.4.

### 3.4 GitHub: the `production` environment

Go to repo → *Settings* → *Environments* → **New environment** `production`.

1. **Deployment branches and tags:** *Selected* → add the tag rule `v*`.
2. **Environment secrets:**

   | Name | Value |
   |---|---|
   | `SSH_HOST` | `rag-priyanshu.centralindia.cloudapp.azure.com`. Use the DNS name, not the IP: it's also the TLS name and the health-check URL. |
   | `SSH_USER` | `azureuser` |
   | `SSH_PRIVATE_KEY` | the whole content of `~/.ssh/hybrid-rag-deploy` (the private key). Delete your local copy afterwards if you like. |

3. **Environment variables:**

   | Name | Value |
   |---|---|
   | `SSH_KNOWN_HOSTS` | **recommended.** The line `bootstrap.sh` printed (`rag-priyanshu… ssh-ed25519 AAAA…`). It pins the VM's host key; without it, the workflow warns and trusts whatever answers. |
   | `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` | optional, from 3.6. They let the workflow start the VM. Without them, start the VM yourself before tagging. |
   | `VM_KEEP_RUNNING` | optional. Set it to `true` to leave a VM that the workflow started running after the deploy. |

### 3.5 Gemini limits

The app caps its own outbound Gemini calls, so users get a clear 429 before the key hits Google's quota. The defaults are sized for a free-tier key:

| Variable | Default | Meaning |
|---|---|---|
| `LLM_GLOBAL_MAX_CALLS_PER_MINUTE` | `8` | Calls per rolling minute, all users together |
| `LLM_PER_KEY_MAX_CALLS_PER_MINUTE` | `4` | Calls per rolling minute for one API key, so one user can't take the whole budget |
| `LLM_GLOBAL_MAX_CALLS_PER_DAY` | `200` | Calls per rolling 24 hours, all users together |

- **Where they come from.** `bootstrap.sh` writes these three lines into a new `~/app/.env`. If a line is missing or empty, `docker-compose.prod.yml` falls back to the same values, and so does the app itself (`src/config.py`). A missing setting can never mean "no cap". `0` disables a cap, but only when you set it explicitly.
- **What counts.** Every HTTP attempt to Gemini counts, including retries and the fallback model, so one `/ask` can use more than one call when Gemini is struggling.
- **Changing them.** Compare them with the limits AI Studio shows for your model (*Rate limits*) and keep each one at or below the quota. Edit `~/app/.env`, then run `redeploy` (section 6).
- **Limits of the daily cap.** It is counted in memory and resets when the API container restarts (no Redis in this setup). Gemini's own quota remains the hard limit. With a key from a project without billing, going over it fails instead of costing money.
- **VMs bootstrapped earlier.** Check with `grep LLM_ ~/app/.env`. A missing line already gets the default, so nothing is needed unless you want different values.

### 3.6 Optional: let the workflow start and stop the VM (Azure OIDC)

This setup has GitHub log in to Azure with a short-lived OIDC token, so no Azure secret is stored anywhere. The identity can only read, start and deallocate this one VM.

**These commands create an Entra app registration, a custom role and a role assignment. All are free, and you run them yourself** (Cloud Shell or `az login`). Some student tenants block app registrations; in that case skip this section and start the VM yourself before releasing.

```bash
SUB=$(az account show --query id -o tsv)
TENANT=$(az account show --query tenantId -o tsv)
VM_ID=$(az vm show -g hybrid-rag-rg -n hybrid-rag-vm --query id -o tsv)

APP_ID=$(az ad app create --display-name hybrid-rag-deploy --query appId -o tsv)
az ad sp create --id "$APP_ID"
# Only workflow jobs that use the "production" environment of this repo can log in:
az ad app federated-credential create --id "$APP_ID" --parameters '{
  "name": "github-production",
  "issuer": "https://token.actions.githubusercontent.com",
  "subject": "repo:shrivastava0820/Hybrid-Rag:environment:production",
  "audiences": ["api://AzureADTokenExchange"]
}'

az role definition create --role-definition '{
  "Name": "Hybrid RAG VM power",
  "Description": "Read, start and deallocate the Hybrid RAG VM",
  "Actions": [
    "Microsoft.Compute/virtualMachines/read",
    "Microsoft.Compute/virtualMachines/instanceView/read",
    "Microsoft.Compute/virtualMachines/start/action",
    "Microsoft.Compute/virtualMachines/deallocate/action"
  ],
  "AssignableScopes": ["/subscriptions/'"$SUB"'/resourceGroups/hybrid-rag-rg"]
}'
az role assignment create --assignee "$APP_ID" --role "Hybrid RAG VM power" --scope "$VM_ID"

echo "AZURE_CLIENT_ID=$APP_ID  AZURE_TENANT_ID=$TENANT  AZURE_SUBSCRIPTION_ID=$SUB"
```

Put the three printed values in the `production` environment's **variables** (they're identifiers, not secrets).

**Not verified yet:** whether `az vm start` needs one more permission (`Microsoft.Compute/locations/operations/read`) to wait for the operation to finish. If the first release fails with `AuthorizationFailed`, add that action to the role (`az role definition update`). Avoid the built-in *Virtual Machine Contributor* role instead: it also allows *Run Command*, which is root on the VM.

## 4. Daily use: start and stop the VM

You need the [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli), logged in with `az login`. These scripts only start and deallocate the existing VM.

```bash
scripts/vm-start.sh     # starts the VM if needed and waits until https://…/health says ok
scripts/vm-stop.sh      # deallocates it: compute billing stops, disk and data are kept
```

All containers have `restart: unless-stopped`, so starting the VM brings the last deployed release back by itself (it takes about 1 to 3 minutes). The public IP is static, so the DNS name and certificate stay valid across restarts.

To override the defaults, set `AZURE_RESOURCE_GROUP`, `AZURE_VM_NAME` or `DEPLOY_DOMAIN`.

## 5. Releasing

```bash
git checkout main && git pull           # the commit must have passed CI on main
git tag v0.1.0 && git push origin v0.1.0
```

`.github/workflows/deploy.yml` then runs these steps:

1. **ci-gate:** waits for a green `ci.yml` run on that exact commit.
2. **build (api, frontend):** builds linux/amd64 images and pushes `ghcr.io/shrivastava0820/hybrid-rag-{api,frontend}:v0.1.0`. Layers are cached in the GitHub Actions cache.
3. **deploy:**
   - **Start the VM if needed.** With the Azure variables from 3.6, it reads the VM's power state and starts it if it's deallocated.
   - **Wait.** It waits for SSH, then for the currently installed release's `/health`.
   - **Deploy.** It runs `ssh azureuser@… "deploy v0.1.0 <sha> <api-digest> <frontend-digest>"`. On the VM, `ssh-entry` first checks with GitHub that tag `v0.1.0` points to exactly `<sha>` in this repo. It then fetches `deploy/` at that commit and runs `deploy.sh`.
   - **On the VM, `deploy.sh`:**
     - pulls both images by digest, so a re-pushed tag can't change what runs, and starts the stack;
     - waits for every container health check, plus `https://<domain>/health` (API) and `https://<domain>/` (UI) through nginx;
     - on the first deploy, obtains the TLS certificate;
     - if the new release is unhealthy, **rolls back to the previous release on its own**.
   - **Public health check.** It checks `https://<domain>/health` from GitHub's network, and if that fails it runs `rollback` over SSH.
   - **Deallocate again.** If the workflow started the VM, it deallocates it again, even when the deploy fails (unless `VM_KEEP_RUNNING=true`).

**First release only, two possible snags:**

- **Private GHCR packages.** New packages may be created **private**, and then the VM can't pull them. If the deploy fails with `image pull failed … (are both GHCR packages public?)`:
  1. Open github.com/shrivastava0820 → *Packages*.
  2. For **both** `hybrid-rag-api` and `hybrid-rag-frontend`: *Package settings* → *Change visibility* → **Public**.
  3. Re-run the failed jobs.

  The images contain only code and public models, no secrets.
- **Let's Encrypt refuses the first certificate.** `cloudapp.azure.com` is not on the Public Suffix List, so Let's Encrypt counts every Azure customer's `*.cloudapp.azure.com` certificate against one shared `azure.com` limit (50 new certificates a week). Forum reports show this limit is sometimes exhausted. The log then says *too many certificates*. Options:
  - Wait a few hours and re-run the failed job. The limit refills continuously, and renewals don't count against it.
  - Use **ZeroSSL** instead, which is free with no shared limit for this name. Get EAB credentials once:
    ```bash
    curl -s https://api.zerossl.com/acme/eab-credentials-email --data "email=you@example.com"
    # -> {"success":true,"eab_kid":"...","eab_hmac_key":"..."}
    ```
    Put them in `~/app/.env` as `ACME_SERVER=https://acme.zerossl.com/v2/DV90`, `ACME_EAB_KID=…` and `ACME_EAB_HMAC_KEY=…`, then re-run the job. Certbot stores the server in its renewal config, so renewals keep using ZeroSSL.

### Create API keys (one per person)

```bash
ssh -i ~/.ssh/hybrid-rag-vm_key.pem azureuser@rag-priyanshu.centralindia.cloudapp.azure.com
docker exec -it hybrid-rag-app-1 python src/auth.py create --owner alice --name "alice laptop"
# prints the X-API-Key once; only its HMAC hash is stored
```

Give each person their own key. They sign in at `https://<domain>/` with it and only ever see their own documents. To revoke a key, run `python src/auth.py revoke --id <id>`; the user's next request then signs them out.

Scripts can call the API directly with the same key: `curl -H "X-API-Key: …" https://<domain>/ask …`.

## 6. Operations

All of these run as `azureuser` on the VM:

```bash
R="$(cut -d' ' -f2 ~/app/state/current)"                     # current release dir
bash "$R/deploy.sh" status
docker compose -p hybrid-rag --env-file ~/app/.env --env-file ~/app/state/release.env \
  -f "$R/docker-compose.prod.yml" logs -f app                # JSON logs with request_id
```

- **Manual rollback:** run `bash "$R/deploy.sh" rollback` on the VM, or `ssh … rollback` with the CI key.
- **Rotate a secret:** edit `~/app/.env`, then run `bash "$R/deploy.sh" redeploy`, which restarts the same images with the new values. Some secrets have side effects:
  - Changing `POSTGRES_PASSWORD` in the file does **not** change the existing database user's password. Run `ALTER USER rag PASSWORD '…'` in Postgres first.
  - Changing `API_KEY_HASH_SECRET` invalidates every API key.
  - Changing `FRONTEND_SECRET_KEY` signs everyone out of the web UI.
- **Rotate the CI key:**
  1. Create a new key pair.
  2. Remove the old `github-deploy` line from `~/.ssh/authorized_keys`.
  3. Re-run `bootstrap.sh` with the new `--ci-pubkey`.
  4. Update `SSH_PRIVATE_KEY` in GitHub.
- **Update `ssh-entry`:** re-run `bootstrap.sh --ref <sha>`. A deploy never changes `~/app/bin/ssh-entry`.
- **Certificates:** the `certbot` container renews every 12 h when due, and nginx reloads every 6 h. While the VM is deallocated nothing renews, but certbot catches up within 12 h of a start, and certificates are valid for 90 days.
- **Migrations:** the app runs `alembic upgrade head` on start, and a rollback does not downgrade the schema. Keep migrations backward-compatible: add first, remove in a later release.
- **Metrics:** `/metrics` is blocked at nginx. Read it from inside the app container:
  ```bash
  docker exec hybrid-rag-app-1 python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())"
  ```

## 7. Backups

Backups are **not automated yet**. Take a manual one before risky changes, and before the credit runs out:

```bash
docker exec hybrid-rag-postgres-1 pg_dump -U rag -Fc rag > ~/rag-$(date +%F).dump
# then, on your PC:
scp -i ~/.ssh/hybrid-rag-vm_key.pem azureuser@rag-priyanshu.centralindia.cloudapp.azure.com:rag-*.dump .
```

Postgres holds the documents, chunks, keys and chat logs. Qdrant can be rebuilt from it by re-ingesting. **When the credit ends, the subscription is disabled, and Azure can later delete its resources,** so copy dumps off the VM in time.

## 8. Security notes

- **Secrets live only in `~/app/.env` on the VM** (mode 600). None are in git. GitHub holds only the SSH deploy key, plus the VM's name and user.
- **The CI key:**
  - `restrict` (no shell, pty or forwarding) plus a forced command, `~/app/bin/ssh-entry`, that accepts only `deploy <tag> <40-hex sha> <digest> <digest>`, `rollback` or `status`, each validated by regex.
  - Before fetching anything, it checks with the GitHub API that the tag points to exactly that commit **in this repository**. Without that check, a commit pushed only to a fork could be fetched through this repo's URLs.
  - So a leaked CI key can only (re)deploy releases that someone with write access tagged here, or roll back.
- **What deployed code can do:** `deploy.sh` and the containers run as `azureuser`, which (like every Azure image's admin user) has passwordless sudo and is in the `docker` group. Anything merged and tagged effectively runs as root on the VM, so protect `main` and the `production` environment, and add required reviewers for extra safety.
- **SSH host key:** pinned via `SSH_KNOWN_HOSTS` (`StrictHostKeyChecking yes`). Without it, every run trusts the first key it sees.
- **Azure access:** OIDC, limited to jobs in this repo's `production` environment, with a custom role that can only read, start and deallocate this VM. No Azure secret is stored.
- **Web UI sessions:**
  - Users sign in with their **own** API key; there is no shared key.
  - The key is checked against `/me`, then stored only inside the session cookie, encrypted (Fernet) and signed with `FRONTEND_SECRET_KEY`.
  - The cookie is `HttpOnly; Secure; SameSite=Strict` and expires after 12 h.
  - Every POST needs an `X-Requested-With` header (CSRF).
  - Pages carry a nonce-based Content-Security-Policy with no `unsafe-inline`.

## 9. Teardown

Do this only when you're finished with the project. It is destructive, so do it yourself in the portal:

1. Take a backup (section 7).
2. Delete the resource group `hybrid-rag-rg`. That removes the VM, disk, IP and NSG, and billing stops completely.
3. If you did 3.6: delete the app registration `hybrid-rag-deploy` and the custom role.
4. Delete both GHCR packages and the `production` environment in GitHub.
