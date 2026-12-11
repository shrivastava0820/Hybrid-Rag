#!/usr/bin/env bash
# One-time setup of the Hybrid RAG host: Oracle Cloud Always Free Ampere A1 VM
# running Canonical Ubuntu 24.04 (arm64; also works on amd64). Run as root:
#
#   sudo bash bootstrap.sh --repo OWNER/REPO --duckdns SUBDOMAIN \
#        --ci-pubkey "ssh-ed25519 AAAA... github-deploy" [--ref <git-sha>]
#
# It prompts for the DuckDNS token (never pass it on the command line).
# Safe to re-run: every step checks before changing anything.
#
# What it does:
#   - installs Docker Engine + the compose plugin from Docker's apt repository
#   - opens 80/443 in the host firewall (Oracle images REJECT everything but 22)
#   - creates the "deploy" user; the CI key may ONLY run /opt/hybrid-rag/bin/ssh-entry
#   - creates /opt/hybrid-rag and a secrets file (DB password and HMAC secret
#     generated here; you add the Gemini key yourself)
#   - keeps <subdomain>.duckdns.org pointed at this VM (systemd timer, every 5 min)
#   - disables SSH password logins
set -euo pipefail

REPO="" SUBDOMAIN="" CI_PUBKEY="" REF="main"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --duckdns) SUBDOMAIN="$2"; shift 2 ;;
    --ci-pubkey) CI_PUBKEY="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

die() { echo "bootstrap: ERROR: $*" >&2; exit 1; }
log() { echo "bootstrap: $*"; }

[[ $EUID -eq 0 ]] || die "run as root (sudo)"
[[ "$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die "--repo OWNER/REPO is required"
[[ "$SUBDOMAIN" =~ ^[a-z0-9-]{1,63}$ ]] || die "--duckdns SUBDOMAIN (the part before .duckdns.org) is required"
[[ "$CI_PUBKEY" =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+(\ .*)?$ ]] || die "--ci-pubkey must be an ssh-ed25519 public key"
[[ "$REF" =~ ^[A-Za-z0-9._/-]+$ ]] || die "bad --ref"

APP_DIR=/opt/hybrid-rag
DOMAIN="$SUBDOMAIN.duckdns.org"
OWNER_LC="$(tr '[:upper:]' '[:lower:]' <<<"${REPO%%/*}")"
IMAGE_REPO="ghcr.io/$OWNER_LC/hybrid-rag-api"
FRONTEND_IMAGE_REPO="ghcr.io/$OWNER_LC/hybrid-rag-frontend"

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
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $codename stable" \
    >/etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -yq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  systemctl enable --now docker
fi
docker compose version

# --- Swap (small safety margin; the A1 shape has plenty of RAM) ------------------
if [[ -z "$(swapon --show --noheadings)" ]]; then
  log "adding 2 GB swap"
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi

# --- Host firewall: allow 80/443 before Oracle's catch-all REJECT ------------------
# (The VCN security list must ALSO allow them: see docs/DEPLOY.md.)
for port in 80 443; do
  if ! iptables -C INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT 2>/dev/null; then
    reject_at="$(iptables -L INPUT --line-numbers -n | awk '$2 == "REJECT" {print $1; exit}')"
    iptables -I INPUT "${reject_at:-1}" -p tcp --dport "$port" -m state --state NEW -j ACCEPT
    log "opened tcp/$port in iptables"
  fi
done
if command -v netfilter-persistent >/dev/null; then netfilter-persistent save; fi

# --- deploy user: docker access, CI key restricted to one command ----------------
# Note: membership of the docker group is root-equivalent on this host. The
# forced command below is what limits the CI key to deploy/rollback/status.
id deploy >/dev/null 2>&1 || useradd --create-home --shell /bin/bash deploy
usermod -aG docker deploy
install -d -m 0755 -o root -g root /home/deploy/.ssh
# root-owned so the deploy user cannot loosen its own key restrictions
printf 'restrict,command="%s/bin/ssh-entry" %s\n' "$APP_DIR" "$CI_PUBKEY" >/home/deploy/.ssh/authorized_keys
chown root:root /home/deploy/.ssh/authorized_keys
chmod 0644 /home/deploy/.ssh/authorized_keys

# --- App directories -----------------------------------------------------------
install -d -m 0750 -o deploy -g deploy "$APP_DIR" "$APP_DIR/releases" "$APP_DIR/state"
install -d -m 0755 -o deploy -g deploy "$APP_DIR/letsencrypt" "$APP_DIR/certbot-www"
install -d -m 0755 -o root -g root "$APP_DIR/bin"
# The forced command is the trust anchor: root-owned, fetched at the pinned ref.
curl -fsSL --retry 3 "https://raw.githubusercontent.com/$REPO/$REF/deploy/ssh-entry.sh" -o "$APP_DIR/bin/ssh-entry.new"
bash -n "$APP_DIR/bin/ssh-entry.new"
install -m 0755 -o root -g root "$APP_DIR/bin/ssh-entry.new" "$APP_DIR/bin/ssh-entry"
rm -f "$APP_DIR/bin/ssh-entry.new"

cat >/etc/hybrid-rag.env <<EOF
GITHUB_REPO=$REPO
IMAGE_REPO=$IMAGE_REPO
FRONTEND_IMAGE_REPO=$FRONTEND_IMAGE_REPO
EOF
chmod 0644 /etc/hybrid-rag.env

SECRETS="$APP_DIR/secrets.env"
if [[ ! -f "$SECRETS" ]]; then
  log "creating $SECRETS (fill in GEMINI_API_KEY, GEMINI_MODEL, LETSENCRYPT_EMAIL)"
  install -m 0600 -o deploy -g deploy /dev/null "$SECRETS"
  cat >"$SECRETS" <<EOF
# Read by deploy.sh on every deploy. Mode 600, owner deploy. Never commit this.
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
EOF
fi

# Older secrets files (before the web UI was deployed) lack this key.
if ! grep -q '^FRONTEND_SECRET_KEY=.' "$SECRETS"; then
  printf 'FRONTEND_SECRET_KEY=%s
' "$(openssl rand -hex 32)" >>"$SECRETS"
  log "added FRONTEND_SECRET_KEY to $SECRETS"
fi

# --- DuckDNS: keep the name pointed at this VM's public IP -----------------------
install -d -m 0700 -o root -g root /etc/duckdns
if [[ ! -s /etc/duckdns/curl.conf ]]; then
  read -rsp "DuckDNS token for $DOMAIN: " token; echo
  [[ "$token" =~ ^[A-Za-z0-9-]{20,64}$ ]] || die "that does not look like a DuckDNS token"
  # curl reads the URL (with the token) from this root-only file, so the token
  # never appears in a process list or shell history.
  install -m 0600 -o root -g root /dev/null /etc/duckdns/curl.conf
  printf 'url = "https://www.duckdns.org/update?domains=%s&token=%s&ip="\n' "$SUBDOMAIN" "$token" >/etc/duckdns/curl.conf
  unset token
fi
cat >/etc/systemd/system/duckdns.service <<'EOF'
[Unit]
Description=Update DuckDNS record
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'test "$(curl -fsS --max-time 20 -K /etc/duckdns/curl.conf)" = OK'
EOF
cat >/etc/systemd/system/duckdns.timer <<'EOF'
[Unit]
Description=Update DuckDNS record every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now duckdns.timer
systemctl start duckdns.service || die "DuckDNS update failed: check the subdomain and token (journalctl -u duckdns)"
log "DuckDNS updated: $DOMAIN"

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
  1. sudo -u deploy nano $SECRETS     # fill GEMINI_API_KEY, GEMINI_MODEL, LETSENCRYPT_EMAIL
  2. In GitHub > Settings > Environments > production > Variables, set:
       DEPLOY_DOMAIN           = $DOMAIN
       DEPLOY_SSH_KNOWN_HOSTS  = $DOMAIN $(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)
EOF
