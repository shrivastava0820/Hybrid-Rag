#!/usr/bin/env bash
# Forced command for the CI deploy key (installed by bootstrap.sh as
# /opt/hybrid-rag/bin/ssh-entry, root-owned). sshd runs this instead of whatever
# the client asked for; the request arrives in $SSH_ORIGINAL_COMMAND and only
# these forms are accepted:
#
#   deploy <tag> <git-sha> <api-image-digest> <frontend-image-digest>
#   rollback
#   status
#
# For deploy, the release files (deploy.sh, compose file, nginx template) are
# fetched from the public repo at exactly <git-sha>, so the key can only ever
# run code that is in the repository.
set -euo pipefail

APP_DIR=/opt/hybrid-rag
# shellcheck source=/dev/null
source /etc/hybrid-rag.env # GITHUB_REPO

die() { echo "ssh-entry: $*" >&2; exit 2; }

read -r -a args <<<"${SSH_ORIGINAL_COMMAND:-}"

current_release() {
  local tag release _image
  [[ -f "$APP_DIR/state/current" ]] || die "no release deployed yet"
  read -r tag release _image <"$APP_DIR/state/current"
  [[ "$release" =~ ^$APP_DIR/releases/[0-9a-f]{40}$ && -f "$release/deploy.sh" ]] || die "bad state/current"
  echo "$release"
}

case "${args[0]:-}" in
  deploy)
    [[ ${#args[@]} -eq 5 ]] || die "usage: deploy <tag> <git-sha> <api-digest> <frontend-digest>"
    tag="${args[1]}" sha="${args[2]}" api_digest="${args[3]}" frontend_digest="${args[4]}"
    [[ "$tag" =~ ^v[0-9A-Za-z._-]{1,64}$ ]] || die "bad tag"
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || die "bad git sha"
    [[ "$api_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || die "bad api image digest"
    [[ "$frontend_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || die "bad frontend image digest"
    release="$APP_DIR/releases/$sha"
    mkdir -p "$release/nginx"
    base="https://raw.githubusercontent.com/$GITHUB_REPO/$sha/deploy"
    for f in docker-compose.prod.yml deploy.sh nginx/default.conf.template; do
      curl -fsSL --retry 3 "$base/$f" -o "$release/$f"
    done
    exec bash "$release/deploy.sh" deploy "$tag" "$api_digest" "$frontend_digest"
    ;;
  rollback)
    [[ ${#args[@]} -eq 1 ]] || die "usage: rollback"
    exec bash "$(current_release)/deploy.sh" rollback
    ;;
  status)
    [[ ${#args[@]} -eq 1 ]] || die "usage: status"
    exec bash "$(current_release)/deploy.sh" status
    ;;
  *)
    die "allowed: deploy <tag> <git-sha> <api-digest> <frontend-digest> | rollback | status"
    ;;
esac
