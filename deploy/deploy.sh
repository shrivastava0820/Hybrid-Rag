#!/usr/bin/env bash
# On-host deploy script for the Azure VM. Runs as the VM's admin user (azureuser),
# started by the SSH forced command (deploy/ssh-entry.sh) that
# .github/workflows/deploy.yml connects to.
#
#   deploy.sh deploy <tag> <api-digest> <frontend-digest>
#                        pull + start both images; on failure roll back automatically
#   deploy.sh rollback   switch back to the previously recorded good release
#   deploy.sh redeploy   restart the current release (e.g. after editing ~/app/.env)
#   deploy.sh status     print current/previous releases and container state
#
# Layout (APP_DIR, default ~/app):
#   .env                 secrets + settings; only on this VM (mode 600), never in git
#   host.env             GITHUB_REPO, IMAGE_REPO, FRONTEND_IMAGE_REPO (bootstrap.sh)
#   releases/<git-sha>/  this script, compose file and nginx template at that commit
#   state/current|previous  "<tag> <release-dir> <api-image> <frontend-image>"
#   state/release.env    API_IMAGE / FRONTEND_IMAGE / APP_DIR for the running release
#   letsencrypt/, certbot-www/  TLS certificates and the ACME webroot
set -euo pipefail

APP_DIR="${HYBRID_RAG_HOME:-$HOME/app}"
STATE_DIR="$APP_DIR/state"
SECRETS_FILE="$APP_DIR/.env"
RELEASE_ENV="$STATE_DIR/release.env"
RELEASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REQUIRED_PARAMS=(GEMINI_API_KEY GEMINI_MODEL POSTGRES_PASSWORD API_KEY_HASH_SECRET FRONTEND_SECRET_KEY DOMAIN LETSENCRYPT_EMAIL)
HEALTH_TIMEOUT=300

# shellcheck source=/dev/null
source "$APP_DIR/host.env" # GITHUB_REPO, IMAGE_REPO, FRONTEND_IMAGE_REPO (written by bootstrap.sh)

log() { printf '%s deploy: %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERROR: $*"; exit 1; }

# The release file comes last, so API_IMAGE/FRONTEND_IMAGE in .env can't override it.
compose() {
  docker compose --project-name hybrid-rag --env-file "$SECRETS_FILE" --env-file "$RELEASE_ENV" \
    -f "$1/docker-compose.prod.yml" "${@:2}"
}

# Every required key must have a value; checked before anything is changed.
check_secrets() {
  local key
  [[ -f "$SECRETS_FILE" ]] || { log "missing $SECRETS_FILE (run bootstrap.sh)"; return 1; }
  for key in "${REQUIRED_PARAMS[@]}"; do
    grep -q "^${key}=." "$SECRETS_FILE" || { log "$key is empty in $SECRETS_FILE"; return 1; }
  done
}

write_release_env() {
  local tmp
  tmp="$(mktemp "$STATE_DIR/release.env.XXXXXX")"
  printf 'API_IMAGE=%s\nFRONTEND_IMAGE=%s\nAPP_DIR=%s\n' "$1" "$2" "$APP_DIR" >"$tmp"
  mv "$tmp" "$RELEASE_ENV"
}

env_value() { grep -m1 "^$1=" "$SECRETS_FILE" | cut -d= -f2-; }

# First deploy only: get a real certificate (nginx needs one to start).
# Renewals run in the certbot container and are not affected by the
# per-domain issuance limit; see docs/DEPLOY.md about *.cloudapp.azure.com.
ensure_certificate() {
  local release="$1" domain email live server eab_kid eab_hmac
  domain="$(env_value DOMAIN)"
  email="$(env_value LETSENCRYPT_EMAIL)"
  server="$(env_value ACME_SERVER || true)"
  eab_kid="$(env_value ACME_EAB_KID || true)"
  eab_hmac="$(env_value ACME_EAB_HMAC_KEY || true)"
  live="$APP_DIR/letsencrypt/live/$domain"
  if [[ -f "$live/fullchain.pem" ]] && ! grep -q "dummy" "$live/.source" 2>/dev/null; then
    return 0
  fi
  local ca="Let's Encrypt"
  [[ -z "$server" ]] || ca="$server"
  log "no certificate for $domain yet: requesting one from $ca"
  # Called from switch_to's `if`, where `set -e` is off: check each step.
  mkdir -p "$live" || return 1
  openssl req -x509 -nodes -newkey rsa:2048 -days 1 -subj "/CN=localhost" \
    -keyout "$live/privkey.pem" -out "$live/fullchain.pem" 2>/dev/null || return 1
  echo dummy >"$live/.source"
  compose "$release" up -d nginx || return 1
  # Through the certbot container: earlier certbot runs leave root-owned files.
  compose "$release" run --rm --no-deps --entrypoint rm certbot -rf \
    "/etc/letsencrypt/live/$domain" "/etc/letsencrypt/archive/$domain" \
    "/etc/letsencrypt/renewal/$domain.conf" || return 1
  local args=(certonly --webroot -w /var/www/certbot -d "$domain" --email "$email"
              --agree-tos --no-eff-email --non-interactive)
  [[ -n "$server" ]] && args+=(--server "$server")
  [[ -n "$eab_kid" && -n "$eab_hmac" ]] && args+=(--eab-kid "$eab_kid" --eab-hmac-key "$eab_hmac")
  if ! compose "$release" run --rm --entrypoint certbot certbot "${args[@]}"; then
    log "certificate request failed. If the log says 'too many certificates', Let's Encrypt's"
    log "shared limit for azure.com was hit: retry later or set ACME_SERVER/ACME_EAB_* (docs/DEPLOY.md)."
    return 1
  fi
  compose "$release" exec nginx nginx -s reload || return 1
}

# Healthy = every container HEALTHCHECK passes (app: database + Qdrant) AND,
# through nginx/TLS, the API answers /health and the UI answers /.
healthy() {
  local release="$1" domain url
  domain="$(env_value DOMAIN)"
  compose "$release" up -d --remove-orphans --wait --wait-timeout "$HEALTH_TIMEOUT" || return 1
  for url in "https://$domain/health" "https://$domain/"; do
    curl -fsS --max-time 10 --retry 5 --retry-delay 3 --retry-all-errors \
      --resolve "$domain:443:127.0.0.1" "$url" >/dev/null || { log "$url is not answering"; return 1; }
  done
}

# Called as an `if` condition, where `set -e` is suspended: check every step.
switch_to() {
  local tag="$1" release="$2" api_image="$3" frontend_image="$4"
  log "starting $tag: $api_image + $frontend_image (release $release)"
  [[ -f "$release/docker-compose.prod.yml" ]] || { log "release dir $release is missing"; return 1; }
  check_secrets || return 1
  write_release_env "$api_image" "$frontend_image" || return 1
  # Public GHCR packages: no registry login needed on the host.
  compose "$release" pull --quiet app frontend ||
    { log "image pull failed for $tag (are both GHCR packages public?)"; return 1; }
  ensure_certificate "$release" || { log "TLS certificate setup failed"; return 1; }
  healthy "$release" || { log "health checks failed for $tag"; return 1; }
}

record() { # record the current good release; previous keeps the old one
  if [[ -f "$STATE_DIR/current" ]]; then cp "$STATE_DIR/current" "$STATE_DIR/previous"; fi
  printf '%s %s %s %s\n' "$@" >"$STATE_DIR/current"
}

cmd_deploy() {
  local usage="usage: deploy.sh deploy <tag> <api-digest> <frontend-digest>"
  local tag="${1:?$usage}" api_digest="${2:?$usage}" frontend_digest="${3:?$usage}"
  local api_image="$IMAGE_REPO:$tag@$api_digest" frontend_image="$FRONTEND_IMAGE_REPO:$tag@$frontend_digest"
  local prev_tag="" prev_release="" prev_api="" prev_frontend=""
  mkdir -p "$STATE_DIR"
  check_secrets || die "fix $SECRETS_FILE and deploy again (nothing was changed)"
  if [[ -f "$STATE_DIR/current" ]]; then
    read -r prev_tag prev_release prev_api prev_frontend <"$STATE_DIR/current"
  fi

  if switch_to "$tag" "$RELEASE_DIR" "$api_image" "$frontend_image"; then
    record "$tag" "$RELEASE_DIR" "$api_image" "$frontend_image"
    log "deployed $tag successfully"
    docker image prune -f >/dev/null || true
    return 0
  fi

  log "deploy of $tag FAILED health checks"
  compose "$RELEASE_DIR" logs --tail 50 app frontend || true
  if [[ -n "$prev_tag" ]]; then
    log "rolling back to $prev_tag"
    switch_to "$prev_tag" "$prev_release" "$prev_api" "$prev_frontend" ||
      die "ROLLBACK to $prev_tag ALSO FAILED - manual intervention needed"
    log "rolled back to $prev_tag"
  else
    log "no previous release to roll back to"
  fi
  exit 1
}

cmd_rollback() {
  [[ -f "$STATE_DIR/previous" ]] || die "no previous release recorded"
  local tag release api frontend
  read -r tag release api frontend <"$STATE_DIR/previous"
  switch_to "$tag" "$release" "$api" "$frontend" || die "rollback to $tag failed health checks"
  printf '%s %s %s %s\n' "$tag" "$release" "$api" "$frontend" >"$STATE_DIR/current"
  rm -f "$STATE_DIR/previous" # never ping-pong back to the release we just abandoned
  log "rolled back to $tag"
}

# Restart the current release with the current .env (after rotating a secret).
cmd_redeploy() {
  [[ -f "$STATE_DIR/current" ]] || die "nothing deployed yet"
  local tag release api frontend
  read -r tag release api frontend <"$STATE_DIR/current"
  check_secrets || die "fix $SECRETS_FILE first (nothing was changed)"
  switch_to "$tag" "$release" "$api" "$frontend" || die "redeploy of $tag failed health checks"
  log "redeployed $tag"
}

cmd_status() {
  echo "current:  $(cat "$STATE_DIR/current" 2>/dev/null || echo none)"
  echo "previous: $(cat "$STATE_DIR/previous" 2>/dev/null || echo none)"
  docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
}

case "${1:-}" in
  deploy) shift; cmd_deploy "$@" ;;
  rollback) cmd_rollback ;;
  redeploy) cmd_redeploy ;;
  status) cmd_status ;;
  *) die "usage: deploy.sh {deploy <tag> <api-digest> <frontend-digest>|rollback|redeploy|status}" ;;
esac
