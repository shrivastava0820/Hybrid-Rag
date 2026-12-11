#!/usr/bin/env bash
# One-time setup of the Hybrid RAG host: the Azure VM (Ubuntu, x64) whose admin
# user is azureuser. Run it ON the VM with sudo:
#
#   sudo bash bootstrap.sh --repo OWNER/REPO \
#        --domain rag-priyanshu.centralindia.cloudapp.azure.com \
#        --ci-pubkey "ssh-ed25519 AAAA... github-deploy" [--user azureuser] [--ref <git-sha>]
#
# Safe to re-run: every step checks before changing anything. It changes only
# this VM; Azure resources (NSG rules, IPs, disks) are not touched.
#
# What it does:
#   - installs Docker Engine + the compose plugin from Docker's apt repository
#   - adds 2 GB swap (the VM has 4 GiB RAM)
#   - creates ~/app (owned by the admin user) with a secrets file ~/app/.env:
#     DB password and HMAC/session secrets generated here; you add the Gemini key
#   - authorizes the CI deploy key for ONE command: ~/app/bin/ssh-entry
#     (deploy / rollback / status). Your own admin key keeps full access.
#   - disables SSH password logins
set -euo pipefail

REPO="" DOMAIN="" CI_PUBKEY="" REF="main" TARGET_USER="${SUDO_USER:-azureuser}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --domain) DOMAIN="$2"; shift 2 ;;
    --ci-pubkey) CI_PUBKEY="$2"; shift 2 ;;
    --user) TARGET_USER="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

die() { echo "bootstrap: ERROR: $*" >&2; exit 1; }
log() { echo "bootstrap: $*"; }

[[ $EUID -eq 0 ]] || die "run with sudo"
[[ "$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die "--repo OWNER/REPO is required"
[[ "$DOMAIN" =~ ^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$ ]] || die "--domain (the VM's DNS name) is required"
[[ "$CI_PUBKEY" =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+(\ .*)?$ ]] || die "--ci-pubkey must be an ssh-ed25519 public key"
[[ "$REF" =~ ^[A-Za-z0-9._/-]+$ ]] || die "bad --ref"
[[ "$TARGET_USER" =~ ^[a-z_][a-z0-9_-]*$ && "$TARGET_USER" != root ]] || die "bad --user"
id "$TARGET_USER" >/dev/null 2>&1 || die "user $TARGET_USER does not exist"

USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
APP_DIR="$USER_HOME/app"
OWNER_LC="$(tr '[:upper:]' '[:lower:]' <<<"${REPO%%/*}")"
IMAGE_REPO="ghcr.io/$OWNER_LC/hybrid-rag-api"
FRONTEND_IMAGE_REPO="ghcr.io/$OWNER_LC/hybrid-rag-frontend"
as_user() { sudo -u "$TARGET_USER" -H "$@"; }

[[ "$(dpkg --print-architecture)" == amd64 ]] || die "images are built for amd64 only"

# --- Docker Engine + compose plugin (official apt repo, signed) ------------------
if ! docker compose version >/dev/null 2>&1; then
  log "installing Docker"
  apt-get update -q
  apt-get install -yq ca-certificates curl openssl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  # shellcheck source=/dev/null
  codename="$(. /etc/os-release && echo "$VERSION_CODENAME")"
  echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $codename stable" \
    >/etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -yq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker # also starts the stack again after the VM boots
docker compose version
# Note: the docker group is root-equivalent. The forced command below is what
# limits the CI key to deploy/rollback/status.
usermod -aG docker "$TARGET_USER"

# --- Swap: headroom for model loading / PDF ingest on a 4 GiB VM ----------------
if [[ -z "$(swapon --show --noheadings)" ]]; then
  log "adding 2 GB swap"
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi

# --- App directories + forced command ---------------------------------------------
as_user install -d -m 0750 "$APP_DIR" "$APP_DIR/releases" "$APP_DIR/state" "$APP_DIR/bin"
as_user install -d -m 0755 "$APP_DIR/letsencrypt" "$APP_DIR/certbot-www"
tmp="$(mktemp)"
curl -fsSL --retry 3 "https://raw.githubusercontent.com/$REPO/$REF/deploy/ssh-entry.sh" -o "$tmp"
bash -n "$tmp"
install -m 0755 -o "$TARGET_USER" -g "$TARGET_USER" "$tmp" "$APP_DIR/bin/ssh-entry"
rm -f "$tmp"

as_user tee "$APP_DIR/host.env" >/dev/null <<EOF
GITHUB_REPO=$REPO
IMAGE_REPO=$IMAGE_REPO
FRONTEND_IMAGE_REPO=$FRONTEND_IMAGE_REPO
EOF

# --- Secrets file ---------------------------------------------------------------
SECRETS="$APP_DIR/.env"
if [[ ! -f "$SECRETS" ]]; then
  log "creating $SECRETS (fill in GEMINI_API_KEY, GEMINI_MODEL, LETSENCRYPT_EMAIL)"
  as_user install -m 0600 /dev/null "$SECRETS"
  as_user tee "$SECRETS" >/dev/null <<EOF
# Read by deploy.sh on every deploy. Mode 600. Never commit or copy this file.
DOMAIN=$DOMAIN
LETSENCRYPT_EMAIL=
# Use a key from a Google Cloud project WITHOUT billing enabled: then the
# free tier is a hard limit and nothing can ever be charged.
GEMINI_API_KEY=
GEMINI_MODEL=
GEMINI_FALLBACK_MODEL=
# Generated here; changing POSTGRES_PASSWORD later does NOT change the existing
# database's password.
POSTGRES_PASSWORD=$(openssl rand -hex 24)
API_KEY_HASH_SECRET=$(openssl rand -hex 32)
# Encrypts/signs the web UI's session cookies; changing it signs everyone out.
FRONTEND_SECRET_KEY=$(openssl rand -hex 32)
# Set these at or below your model's free-tier limits (AI Studio > Rate limits).
LLM_GLOBAL_MAX_CALLS_PER_MINUTE=8
LLM_PER_KEY_MAX_CALLS_PER_MINUTE=4
LLM_GLOBAL_MAX_CALLS_PER_DAY=200
# Optional: a different ACME CA if Let's Encrypt refuses the first certificate
# (shared *.cloudapp.azure.com limit). See docs/DEPLOY.md.
ACME_SERVER=
ACME_EAB_KID=
ACME_EAB_HMAC_KEY=
EOF
fi
chmod 600 "$SECRETS"

# --- CI deploy key: may only run ssh-entry ----------------------------------------
AUTH_KEYS="$USER_HOME/.ssh/authorized_keys"
as_user install -d -m 0700 "$USER_HOME/.ssh"
[[ -f "$AUTH_KEYS" ]] || as_user install -m 0600 /dev/null "$AUTH_KEYS"
key_body="$(cut -d' ' -f1,2 <<<"$CI_PUBKEY")"
if grep -qF "$key_body" "$AUTH_KEYS"; then
  # Refuse to leave the CI key unrestricted (e.g. if it is also the admin key).
  grep -qv "^restrict,command=\"$APP_DIR/bin/ssh-entry\" " <<<"$(grep -F "$key_body" "$AUTH_KEYS")" &&
    die "that key is already in $AUTH_KEYS without the forced command; use a separate deploy key"
  log "CI key already authorized (restricted)"
else
  printf 'restrict,command="%s/bin/ssh-entry" %s\n' "$APP_DIR" "$CI_PUBKEY" | as_user tee -a "$AUTH_KEYS" >/dev/null
  log "authorized the CI key for ssh-entry only"
fi

# --- SSH: keys only ---------------------------------------------------------------
cat >/etc/ssh/sshd_config.d/10-hybrid-rag.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
EOF
sshd -t && systemctl reload ssh

cat <<EOF

bootstrap: done.

Next:
  1. nano $SECRETS     # fill GEMINI_API_KEY, GEMINI_MODEL, LETSENCRYPT_EMAIL
  2. GitHub > Settings > Environments > production:
       secrets: SSH_HOST=$DOMAIN  SSH_USER=$TARGET_USER  SSH_PRIVATE_KEY=<the CI private key>
       variable SSH_KNOWN_HOSTS (pins this VM's host key):
         $DOMAIN $(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)
EOF
