#!/usr/bin/env bash
# On-host deploy script (run as root, via SSM Run Command from .github/workflows/deploy.yml).
#
#   deploy.sh deploy <image-tag>   pull + start <image-tag>; on failure roll back automatically
#   deploy.sh rollback             switch back to the previously recorded good release
#   deploy.sh status               print current/previous releases and container state
#
# Release files (this script, compose file, nginx template) live in
# /opt/hybrid-rag/releases/<git-sha>/, fetched by the workflow at the tagged commit.
# Secrets are read from SSM Parameter Store into /opt/hybrid-rag/.env (mode 600)
# at deploy time; they are never stored in git or in this script.
set -euo pipefail

APP_DIR=/opt/hybrid-rag
STATE_DIR="$APP_DIR/state"
ENV_FILE="$APP_DIR/.env"
RELEASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REQUIRED_PARAMS=(GEMINI_API_KEY GEMINI_MODEL POSTGRES_PASSWORD API_KEY_HASH_SECRET DOMAIN LETSENCRYPT_EMAIL)
HEALTH_TIMEOUT=300

# shellcheck source=/dev/null
source /etc/hybrid-rag.env # AWS_REGION, SSM_PREFIX, ECR_REGISTRY, ECR_REPOSITORY (written by user_data)
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION"

log() { printf '%s deploy: %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERROR: $*"; exit 1; }

compose() {
  docker compose --project-name hybrid-rag --env-file "$ENV_FILE" -f "$1/docker-compose.prod.yml" "${@:2}"
}

# Write $ENV_FILE from every parameter under $SSM_PREFIX (SecureStrings decrypted).
render_env() {
  local tag="$1" tmp
  tmp="$(mktemp "$APP_DIR/.env.XXXXXX")"
  chmod 600 "$tmp"
  aws ssm get-parameters-by-path --path "$SSM_PREFIX" --recursive --with-decryption \
    --query 'Parameters[].[Name,Value]' --output text |
    while IFS=$'\t' read -r name value; do
      key="${name##*/}"
      [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]] || continue
      printf '%s=%s\n' "$key" "$value"
    done >"$tmp"
  for key in "${REQUIRED_PARAMS[@]}"; do
    grep -q "^${key}=." "$tmp" || { rm -f "$tmp"; die "missing SSM parameter $SSM_PREFIX/$key"; }
  done
  printf 'ECR_REGISTRY=%s\nECR_REPOSITORY=%s\nIMAGE_TAG=%s\n' "$ECR_REGISTRY" "$ECR_REPOSITORY" "$tag" >>"$tmp"
  mv "$tmp" "$ENV_FILE"
}

env_value() { grep -m1 "^$1=" "$ENV_FILE" | cut -d= -f2-; }

ecr_login() {
  aws ecr get-login-password | docker login --username AWS --password-stdin "$ECR_REGISTRY" >/dev/null
}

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
  rm -rf "$live" "$APP_DIR/letsencrypt/archive/$domain" "$APP_DIR/letsencrypt/renewal/$domain.conf"
  compose "$release" run --rm --entrypoint certbot certbot certonly --webroot -w /var/www/certbot \
    -d "$domain" --email "$email" --agree-tos --no-eff-email --non-interactive
  compose "$release" exec nginx nginx -s reload
}

# Healthy = the app container's HEALTHCHECK passes (database + Qdrant) AND the
# full path through nginx/TLS answers /health.
healthy() {
  local release="$1" domain
  domain="$(env_value DOMAIN)"
  compose "$release" up -d --remove-orphans --wait --wait-timeout "$HEALTH_TIMEOUT" || return 1
  curl -fsS --max-time 10 --retry 5 --retry-delay 3 --retry-all-errors \
    --resolve "$domain:443:127.0.0.1" "https://$domain/health" >/dev/null
}

# Called as an `if` condition, where `set -e` is suspended: check every step.
switch_to() {
  local tag="$1" release="$2"
  log "starting image tag $tag (release $release)"
  [[ -f "$release/docker-compose.prod.yml" ]] || { log "release dir $release is missing"; return 1; }
  render_env "$tag" || return 1
  ecr_login || { log "ECR login failed"; return 1; }
  compose "$release" pull --quiet app || { log "image pull failed for $tag"; return 1; }
  ensure_certificate "$release" || { log "TLS certificate setup failed"; return 1; }
  healthy "$release" || { log "health checks failed for $tag"; return 1; }
}

record() { # record <tag> <release> as the current good release; previous keeps the old one
  if [[ -f "$STATE_DIR/current" ]]; then cp "$STATE_DIR/current" "$STATE_DIR/previous"; fi
  printf '%s %s\n' "$1" "$2" >"$STATE_DIR/current"
}

cmd_deploy() {
  local tag="${1:?usage: deploy.sh deploy <image-tag>}"
  local prev_tag="" prev_release=""
  mkdir -p "$STATE_DIR"
  if [[ -f "$STATE_DIR/current" ]]; then read -r prev_tag prev_release <"$STATE_DIR/current"; fi

  if switch_to "$tag" "$RELEASE_DIR"; then
    record "$tag" "$RELEASE_DIR"
    log "deployed $tag successfully"
    docker image prune -f >/dev/null || true
    return 0
  fi

  log "deploy of $tag FAILED health checks"
  compose "$RELEASE_DIR" logs --tail 50 app || true
  if [[ -n "$prev_tag" ]]; then
    log "rolling back to $prev_tag"
    switch_to "$prev_tag" "$prev_release" || die "ROLLBACK to $prev_tag ALSO FAILED - manual intervention needed"
    log "rolled back to $prev_tag"
  else
    log "no previous release to roll back to"
  fi
  exit 1
}

cmd_rollback() {
  [[ -f "$STATE_DIR/previous" ]] || die "no previous release recorded"
  local prev_tag prev_release
  read -r prev_tag prev_release <"$STATE_DIR/previous"
  switch_to "$prev_tag" "$prev_release" || die "rollback to $prev_tag failed health checks"
  printf '%s %s\n' "$prev_tag" "$prev_release" >"$STATE_DIR/current"
  rm -f "$STATE_DIR/previous" # never ping-pong back to the release we just abandoned
  log "rolled back to $prev_tag"
}

cmd_status() {
  echo "current:  $(cat "$STATE_DIR/current" 2>/dev/null || echo none)"
  echo "previous: $(cat "$STATE_DIR/previous" 2>/dev/null || echo none)"
  docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
}

case "${1:-}" in
  deploy) shift; cmd_deploy "$@" ;;
  rollback) cmd_rollback ;;
  status) cmd_status ;;
  *) die "usage: deploy.sh {deploy <tag>|rollback|status}" ;;
esac
