#!/usr/bin/env bash
# On-host deploy script. Runs as the "deploy" user, started by the SSH forced
# command (deploy/ssh-entry.sh) that .github/workflows/deploy.yml connects to.
#
#   deploy.sh deploy <tag> <api-digest> <frontend-digest>
#                        pull + start both images; on failure roll back automatically
#   deploy.sh rollback   switch back to the previously recorded good release
#   deploy.sh redeploy   restart the current release (e.g. after editing secrets.env)
#   deploy.sh status     print current/previous releases and container state
#
# Release files (this script, compose file, nginx template) live in
# /opt/hybrid-rag/releases/<git-sha>/, fetched at the tagged commit.
# Secrets live only on this host in /opt/hybrid-rag/secrets.env (mode 600,
# created by bootstrap.sh); they are never stored in git or in GitHub.
set -euo pipefail

APP_DIR=/opt/hybrid-rag
STATE_DIR="$APP_DIR/state"
SECRETS_FILE="$APP_DIR/secrets.env"
ENV_FILE="$APP_DIR/.env"
RELEASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REQUIRED_PARAMS=(GEMINI_API_KEY GEMINI_MODEL POSTGRES_PASSWORD API_KEY_HASH_SECRET FRONTEND_SECRET_KEY DOMAIN LETSENCRYPT_EMAIL)
HEALTH_TIMEOUT=300

# shellcheck source=/dev/null
source /etc/hybrid-rag.env # GITHUB_REPO, IMAGE_REPO, FRONTEND_IMAGE_REPO (written by bootstrap.sh)

log() { printf '%s deploy: %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERROR: $*"; exit 1; }

compose() {
  docker compose --project-name hybrid-rag --env-file "$ENV_FILE" -f "$1/docker-compose.prod.yml" "${@:2}"
}

# Every required key must have a value; checked before anything is changed.
check_secrets() {
  local key
  [[ -f "$SECRETS_FILE" ]] || { log "missing $SECRETS_FILE (run bootstrap.sh)"; return 1; }
  for key in "${REQUIRED_PARAMS[@]}"; do
    grep -q "^${key}=." "$SECRETS_FILE" || { log "$key is empty in $SECRETS_FILE"; return 1; }
  done
}

# Write $ENV_FILE = the KEY=value lines of $SECRETS_FILE + the two image refs.
render_env() {
  local api_image="$1" frontend_image="$2" tmp
  check_secrets || return 1
  tmp="$(mktemp "$APP_DIR/.env.XXXXXX")"
  chmod 600 "$tmp"
  grep -E '^[A-Z][A-Z0-9_]*=' "$SECRETS_FILE" | grep -Ev '^(API_IMAGE|FRONTEND_IMAGE)=' >"$tmp" || true
  printf 'API_IMAGE=%s\nFRONTEND_IMAGE=%s\n' "$api_image" "$frontend_image" >>"$tmp"
  mv "$tmp" "$ENV_FILE"
}

env_value() { grep -m1 "^$1=" "$ENV_FILE" | cut -d= -f2-; }

# First deploy only: get a real Let's Encrypt certificate (nginx needs one to start).
ensure_certificate() {
  local release="$1" domain email live
  domain="$(env_value DOMAIN)"
  email="$(env_value LETSENCRYPT_EMAIL)"
  live="$APP_DIR/letsencrypt/live/$domain"
  if [[ -f "$live/fullchain.pem" ]] && ! grep -q "dummy" "$live/.source" 2>/dev/null; then
    return 0
  fi
  log "no certificate for $domain yet: bootstrapping Let's Encrypt"
  mkdir -p "$live"
  openssl req -x509 -nodes -newkey rsa:2048 -days 1 -subj "/CN=localhost" \
    -keyout "$live/privkey.pem" -out "$live/fullchain.pem" 2>/dev/null
  echo dummy >"$live/.source"
  compose "$release" up -d nginx
  # Through the certbot container: earlier certbot runs leave root-owned files.
  compose "$release" run --rm --no-deps --entrypoint rm certbot -rf \
    "/etc/letsencrypt/live/$domain" "/etc/letsencrypt/archive/$domain" "/etc/letsencrypt/renewal/$domain.conf"
  compose "$release" run --rm --entrypoint certbot certbot certonly --webroot -w /var/www/certbot \
    -d "$domain" --email "$email" --agree-tos --no-eff-email --non-interactive
  compose "$release" exec nginx nginx -s reload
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
  render_env "$api_image" "$frontend_image" || return 1
  # Public GHCR packages: no registry login needed on the host.
  compose "$release" pull --quiet app frontend ||
    { log "image pull failed for $tag (are both GHCR packages public?)"; return 1; }
  ensure_certificate "$release" || { log "TLS certificate setup failed"; return 1; }
  healthy "$release" || { log "health checks failed for $tag"; return 1; }
}

# State files hold one line: "<tag> <release-dir> <api-image> <frontend-image>".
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

# Re-render .env from secrets.env and restart the current release (after rotating a secret).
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
