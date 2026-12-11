# Deploying to AWS: one EC2 host with Docker Compose

```
            Internet
               │  80/443 (22 only from your IP, optional)
        ┌──────▼──────────────────────── EC2 (Elastic IP) ───────────────┐
        │  nginx ── TLS (Let's Encrypt, certbot renews) ──► app (FastAPI)│
        │                                                   │      │     │
        │                                            postgres   qdrant   │
        └────────────────────────────────────────────────────────────────┘
  GitHub Actions ──OIDC──► AWS: push image to ECR, SSM Run Command → deploy.sh
  Secrets: SSM Parameter Store (SecureString) → /opt/hybrid-rag/.env (mode 600) at deploy time
```

| File | Purpose |
| :--- | :--- |
| `infra/` | Terraform: security group, EC2, Elastic IP, instance IAM role, ECR repository, GitHub OIDC deploy role |
| `deploy/docker-compose.prod.yml` | Production stack: nginx, certbot, app, Postgres, Qdrant; restart policies, named volumes, memory caps, log rotation |
| `deploy/nginx/default.conf.template` | HTTPS reverse proxy; `/metrics` blocked; SSE not buffered |
| `deploy/deploy.sh` | On-host deploy: renders `.env` from SSM, pulls the image, gets the first certificate, waits for health, rolls back automatically |
| `.github/workflows/deploy.yml` | On a `v*` tag: wait for green CI → build and push to ECR → deploy via SSM → public `/health` → roll back on failure |

> **Nothing here has been applied.** Running `terraform apply` creates billable resources (EC2, EBS, Elastic IP, ECR storage). See the cost estimate below before you run it.

---

## 1. Sizing (measured, not guessed)

Container memory, measured with `docker stats` on the hardened images under Docker Desktop. These are container RSS figures; host and OS overhead is extra.

| Container | Idle, cold (just started) | Idle, warm (embedder + reranker loaded) |
| :--- | ---: | ---: |
| app (FastAPI + BGE small + BGE reranker base) | 493 MiB | **890 MiB** |
| qdrant | 84 MiB | 96 MiB |
| postgres | 58 MiB | 60 MiB |
| nginx + certbot | ~20 MiB (expected; not measured) | — |
| **Stack total** | ~0.65 GiB | **~1.07 GiB** |

On top of that: the Amazon Linux 2023 OS and Docker daemon (roughly 0.4–0.5 GiB), plus spikes during reranking and while embedding large PDFs.

- **1 GiB (t3.micro / free tier)** does not fit. The warm stack alone exceeds it.
- **2 GiB (t3.small)** leaves about 0.4 GiB headroom, so it is at risk of the OOM killer during ingest.
- **4 GiB (t3.medium)**, the default, leaves about 2.5 GiB headroom, plus a 2 GiB swap file created by `user_data`.

The compose memory caps (`app` 2 GiB, `qdrant` 768 MiB, `postgres` 512 MiB) keep one service from starving the others.

**CPU.** The first hybrid query took 5.8 s in the rerank stage, which includes loading the reranker. After that, reranking 20 candidates takes from a few hundred ms to a few seconds on CPU. A t3.medium's baseline is 20% of 2 vCPUs. Under sustained traffic the CPU credits run out and the instance is throttled; `cpu_credits = "standard"` avoids surprise charges. If `rag_stage_duration_seconds{stage="rerank"}` climbs under steady load, move to a compute instance such as `c7i.large`.

The API image is 2.77 GB, mostly the CPU-only torch venv (1.4 GB) and the baked-in models (1.2 GB). The 30 GB root volume holds several releases plus data.

## 2. Cost estimate

Approximate prices: us-east-1, on-demand, Linux, 730 h/month. They come from AWS public pricing as I know it and may have changed, so check the [AWS Pricing Calculator](https://calculator.aws/) for your region before applying.

| Item | Rate | Monthly |
| :--- | :--- | ---: |
| EC2 t3.medium | ~$0.0416/h | ~$30.4 |
| EBS gp3 30 GB | ~$0.08/GB-month | ~$2.4 |
| Public IPv4 (Elastic IP, attached) | ~$0.005/h | ~$3.7 |
| ECR storage (shared layers, ~3–5 GB; lifecycle keeps 10 tags) | ~$0.10/GB-month | ~$0.3–0.5 |
| SSM Parameter Store (standard tier) + `aws/ssm` KMS key | free | $0 |
| SSM Run Command, Session Manager | free | $0 |
| Data transfer out | first 100 GB/month free | $0 at low traffic |
| GitHub Actions | free for public repos | $0 |
| **Total** | | **≈ $37/month** |

Alternatives: t3.large (8 GiB) is about $67/month; a 1-year Savings Plan cuts EC2 by roughly 30–40%. Not included above: Gemini API usage (billed by Google), EBS snapshots or backups if you enable them, and your domain name.

---

## 3. One-time setup

### 3.1 Permissions for the person running Terraform

These are needed for `terraform apply` and `destroy`. A user with `AdministratorAccess` works. Least privilege is:
- **EC2:** security groups and rules, `RunInstances`/`TerminateInstances`, `Describe*`, `AllocateAddress`/`AssociateAddress`/`ReleaseAddress`, `CreateTags`.
- **IAM:** `CreateRole`/`DeleteRole`, `PutRolePolicy`/`DeleteRolePolicy`, `AttachRolePolicy`/`DetachRolePolicy`, `CreateInstanceProfile` and related, `PassRole` on `hybrid-rag-instance`, `CreateOpenIDConnectProvider`/`GetOpenIDConnectProvider`.
- **ECR:** `CreateRepository`, `PutLifecyclePolicy`, `DeleteRepository`, `Describe*`.
- **SSM:** `GetParameter` on `/aws/service/ami-amazon-linux-latest/*`.
- **STS:** `GetCallerIdentity`.

### 3.2 Create the infrastructure (billable)

```bash
cd infra
cp terraform.tfvars.example terraform.tfvars    # set ssh_cidr to $(curl -s https://checkip.amazonaws.com)/32, or leave "" for SSM-only access
terraform init
terraform plan -out tf.plan                     # review: 1 EC2, 1 EIP, 1 SG, 2 IAM roles, 1 ECR repo, OIDC provider
terraform apply tf.plan
terraform output                                # public_ip, instance_id, ecr_repository, github_deploy_role_arn
```

If your account already has GitHub's OIDC provider, set `create_github_oidc_provider = false`. State is local by default; use a remote backend (S3 + DynamoDB lock) for team use.

### 3.3 Put secrets and settings in SSM Parameter Store

These never go in git, tfvars or Terraform state. `deploy.sh` reads everything under `/hybrid-rag/prod/`.

```bash
P=/hybrid-rag/prod; R=us-east-1
# Secrets -> SecureString (encrypted with the AWS-managed aws/ssm key). `read -s` keeps them out of shell history.
read -rs GEMINI_KEY && aws ssm put-parameter --region $R --name $P/GEMINI_API_KEY --type SecureString --value "$GEMINI_KEY" && unset GEMINI_KEY
aws ssm put-parameter --region $R --name $P/POSTGRES_PASSWORD   --type SecureString --value "$(openssl rand -hex 32)"
aws ssm put-parameter --region $R --name $P/API_KEY_HASH_SECRET --type SecureString --value "$(openssl rand -hex 32)"
# Non-secret settings -> String
aws ssm put-parameter --region $R --name $P/GEMINI_MODEL       --type String --value "<gemini model id>"
aws ssm put-parameter --region $R --name $P/DOMAIN             --type String --value "rag.example.com"
aws ssm put-parameter --region $R --name $P/LETSENCRYPT_EMAIL  --type String --value "you@example.com"
# Optional: GEMINI_FALLBACK_MODEL, LLM_GLOBAL_MAX_CALLS_PER_MINUTE, LLM_PER_KEY_MAX_CALLS_PER_MINUTE, RATE_LIMIT_REQUESTS
```

`POSTGRES_PASSWORD` is placed into a database URL, so use hex (as above) or URL-safe characters only. Changing `API_KEY_HASH_SECRET` later invalidates every issued API key.

### 3.4 DNS

Create an `A` record for your domain pointing to `terraform output public_ip`, and wait until `dig +short rag.example.com` returns it. Let's Encrypt validates over port 80 on the first deploy.

### 3.5 GitHub (no secrets needed: OIDC replaces AWS keys)

In **Settings → Environments**, create an environment named **`production`**:
- **Deployment branches and tags:** "Selected", with the tag rule `v*`.
- Optional: required reviewers, to approve each release.

The AWS role trusts only `repo:shrivastava0820/Hybrid-Rag:environment:production`.

In **Settings → Variables → Actions** (repository variables; none of these are secret):

| Variable | Value |
| :--- | :--- |
| `AWS_REGION` | e.g. `us-east-1` |
| `AWS_DEPLOY_ROLE_ARN` | `terraform output github_deploy_role_arn` |
| `ECR_REPOSITORY` | `terraform output ecr_repository` (`hybrid-rag-api`) |
| `EC2_INSTANCE_ID` | `terraform output instance_id` |
| `PUBLIC_BASE_URL` | `https://rag.example.com` |

**GitHub secrets required: none.** The workflow uses the built-in `GITHUB_TOKEN` (to read CI status) and OIDC (for AWS).

What the deploy role (`hybrid-rag-github-deploy`) is allowed to do, and nothing else:
- `ecr:GetAuthorizationToken` (on `*`).
- Push and pull on the `hybrid-rag-api` repository only: `BatchCheckLayerAvailability`, `InitiateLayerUpload`, `UploadLayerPart`, `CompleteLayerUpload`, `PutImage`, `BatchGetImage`, `GetDownloadUrlForLayer`, `DescribeImages`.
- `ssm:SendCommand` on this one instance, with the `AWS-RunShellScript` document only.
- `ssm:GetCommandInvocation` and `ssm:ListCommandInvocations` (these do not support resource scoping).

What the instance role (`hybrid-rag-instance`) is allowed to do:
- `AmazonSSMManagedInstanceCore`, for the SSM agent (Run Command and Session Manager).
- ECR pull on `hybrid-rag-api`.
- `ssm:GetParameter(s)` and `GetParametersByPath` on `/hybrid-rag/prod/*`.
- `kms:Decrypt`, only via SSM.

---

## 4. Releasing

```bash
git checkout main && git pull
git tag v0.1.0 && git push origin v0.1.0
```

`deploy.yml` then:
1. Waits for a successful `CI` run on that exact commit. Tag only commits that were pushed to `main`.
2. Builds the image and pushes `hybrid-rag-api:v0.1.0` to ECR. Tags are immutable, so a released tag always means the same image.
3. Sends `deploy.sh deploy v0.1.0` via SSM. The instance fetches `deploy/` at the tagged commit, renders `.env` from SSM, pulls the image, and on the first deploy obtains the TLS certificate. It then runs `docker compose up --wait`, which waits for every container's HEALTHCHECK, and checks `https://<domain>/health` through nginx.
4. If the on-host check fails, `deploy.sh` restarts the previous release itself and the job fails.
5. If the host was healthy but the public `GET $PUBLIC_BASE_URL/health` fails, the workflow sends `deploy.sh rollback` and the job fails.

The first release has nothing to roll back to.

## 5. Operations

```bash
aws ssm start-session --target <instance-id>          # shell without SSH
sudo bash "$(cut -d' ' -f2 /opt/hybrid-rag/state/current)/deploy.sh" status
cd "$(cut -d' ' -f2 /opt/hybrid-rag/state/current)"
sudo docker compose -p hybrid-rag --env-file /opt/hybrid-rag/.env -f docker-compose.prod.yml logs -f app     # JSON logs with request_id
sudo docker compose -p hybrid-rag --env-file /opt/hybrid-rag/.env -f docker-compose.prod.yml exec app python src/auth.py create --owner alice
```

- **Manual rollback:** `sudo bash "$(cut -d' ' -f2 /opt/hybrid-rag/state/current)/deploy.sh" rollback`.
- **Rotate a secret:** update the SSM parameter, then re-run the last release: `deploy.sh deploy <current tag>`.
- **Database migrations and rollback:** the app runs `alembic upgrade head` on start, and a rollback does not downgrade the schema. Keep migrations backward-compatible: add columns and tables first, and remove them in a later release.
- **Backups (not set up):** use `pg_dump` from the `postgres` container to S3, or EBS snapshots through Data Lifecycle Manager. Both add a small cost.
- **Metrics:** `/metrics` is blocked at nginx. To scrape it, use an SSM port-forward or add a private scrape path.
- **The frontend is not deployed.** It has no login and proxies every visitor through one shared API key.

## 6. Teardown

```bash
cd infra && terraform destroy      # removes EC2 (and its volume with all data), EIP, roles, ECR repo
aws ssm delete-parameters --names /hybrid-rag/prod/GEMINI_API_KEY /hybrid-rag/prod/POSTGRES_PASSWORD \
  /hybrid-rag/prod/API_KEY_HASH_SECRET /hybrid-rag/prod/GEMINI_MODEL /hybrid-rag/prod/DOMAIN /hybrid-rag/prod/LETSENCRYPT_EMAIL
```

`terraform destroy` fails on a non-empty ECR repository unless you delete the images first (`aws ecr batch-delete-image`).
