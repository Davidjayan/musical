#!/usr/bin/env bash
# Pull the latest commit and restart Musical, safely.
#
#   ./deploy/redeploy.sh              pull, restart, verify
#   ./deploy/redeploy.sh --force      restart even with jobs in flight
#   ./deploy/redeploy.sh --restart    restart even if there is nothing to pull
#   ./deploy/redeploy.sh --check      report what would happen, change nothing
#
# What it will not do on its own:
#   * clobber uncommitted changes on the server (it aborts instead)
#   * touch nginx - those files affect the other sites on this box, so a change
#     there is reported and left for a human
#
# On a failed health check it rolls back to the previous commit and restarts,
# so a bad push leaves the last working version running rather than nothing.

set -euo pipefail

cd "$(dirname "$0")/.."

APP_NAME="${MUSICAL_PM2_NAME:-musical}"
# Model load makes the first response take ~10s; a long transcription can hold
# the drain for minutes. Both are overridable for slower boxes and for testing.
HEALTH_TIMEOUT="${MUSICAL_HEALTH_TIMEOUT:-90}"
DRAIN_TIMEOUT="${MUSICAL_DRAIN_TIMEOUT:-600}"
FORCE=0
CHECK_ONLY=0
RESTART_ONLY=0

# Records the commit the running process was actually started on. Without it
# the script can only see whether the *fetch* moved anything, so a checkout
# made some other way (a manual git pull, say) leaves the old code serving
# from memory and a redeploy reports "nothing to do".
STATE_FILE="data/.deployed-commit"

for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    --restart) RESTART_ONLY=1 ;;
    --check) CHECK_ONLY=1 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m /!\\\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mfail\033[0m %s\n' "$*" >&2; exit 1; }

PORT="$(grep -E '^PORT=' .env 2>/dev/null | cut -d= -f2 | tr -d '[:space:]' || true)"
PORT="${PORT:-5001}"
HEALTH_URL="http://127.0.0.1:${PORT}/api/health"

health_json() { curl -fsS --max-time 5 "$HEALTH_URL" 2>/dev/null || true; }

active_jobs() {
  local body; body="$(health_json)"
  # Absent or unparseable means the app isn't answering; report 0 so the
  # caller falls through to the health check, which gives a clearer error.
  printf '%s' "$body" | grep -oE '"activeJobs"[: ]+[0-9]+' | grep -oE '[0-9]+$' || echo 0
}

wait_for_health() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT))
  while (( SECONDS < deadline )); do
    if [ -n "$(health_json)" ]; then return 0; fi
    sleep 2
  done
  return 1
}

# ---------------------------------------------------------------- pre-flight

command -v git >/dev/null || die "git not found"
command -v pm2 >/dev/null || die "pm2 not found"
[ -x venv/bin/pip ] || die "no virtualenv - run ./setup.sh first"

if [ -n "$(git status --porcelain)" ]; then
  git status --short >&2
  die "uncommitted changes on the server. Commit, stash or discard them first -
     redeploying would overwrite them."
fi

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
PREVIOUS="$(git rev-parse HEAD)"

say "fetching origin/$BRANCH"
git fetch --quiet origin "$BRANCH"
TARGET="$(git rev-parse "origin/$BRANCH")"

DEPLOYED="$(cat "$STATE_FILE" 2>/dev/null || true)"

if [ "$PREVIOUS" = "$TARGET" ]; then
  if [ "$DEPLOYED" = "$TARGET" ] && [ "$RESTART_ONLY" = 0 ]; then
    say "already up to date at ${PREVIOUS:0:7} and running - nothing to do"
    exit 0
  fi
  # Checked out but never restarted on this commit: the process is still
  # serving the previous code, templates and all. Restart rather than
  # reporting success and leaving the site stale.
  if [ -z "$DEPLOYED" ]; then
    say "at ${PREVIOUS:0:7}; no record of a restart on it - restarting"
  elif [ "$DEPLOYED" != "$TARGET" ]; then
    say "code is at ${PREVIOUS:0:7} but the app is running ${DEPLOYED:0:7} - restarting"
  else
    say "restart requested at ${PREVIOUS:0:7}"
  fi
fi

# Without this, a local commit that never reached origin makes `git merge
# --ff-only` a silent no-op against an ancestor: the script would report a
# successful deploy while the code never moved.
if ! git merge-base --is-ancestor "$PREVIOUS" "$TARGET"; then
  die "origin/$BRANCH (${TARGET:0:7}) is not a descendant of HEAD (${PREVIOUS:0:7}).
     The server has commits that aren't on origin, or the branch was rewritten.
     Resolve by hand - this script will not discard commits."
fi

if [ "$PREVIOUS" != "$TARGET" ]; then
  say "updating ${PREVIOUS:0:7} -> ${TARGET:0:7}"
  git --no-pager log --oneline "$PREVIOUS..$TARGET" | sed 's/^/      /'
fi

CHANGED="$(git diff --name-only "$PREVIOUS" "$TARGET")"
DEPS_CHANGED=0
NGINX_CHANGED=0
grep -qx 'requirements.txt' <<<"$CHANGED" && DEPS_CHANGED=1
grep -q '^deploy/nginx-' <<<"$CHANGED" && NGINX_CHANGED=1

if [ "$CHECK_ONLY" = 1 ]; then
  say "check only - stopping here"
  [ "$DEPS_CHANGED" = 1 ]  && say "would reinstall dependencies"
  [ "$NGINX_CHANGED" = 1 ] && warn "nginx config changed in this range - see below"
  say "in-flight jobs: $(active_jobs)"
  exit 0
fi

# ------------------------------------------------------- wait for quiet time

RUNNING="$(active_jobs)"
if [ "$RUNNING" -gt 0 ]; then
  if [ "$FORCE" = 1 ]; then
    warn "$RUNNING job(s) in flight - restarting anyway (--force); they will be lost"
  else
    say "waiting up to $((DRAIN_TIMEOUT / 60))m for $RUNNING transcription(s) to finish"
    deadline=$((SECONDS + DRAIN_TIMEOUT))
    while [ "$(active_jobs)" -gt 0 ] && (( SECONDS < deadline )); do
      sleep 5
    done
    RUNNING="$(active_jobs)"
    [ "$RUNNING" -gt 0 ] && die "$RUNNING job(s) still running after $((DRAIN_TIMEOUT / 60))m.
     Re-run with --force to restart anyway."
  fi
fi

# ------------------------------------------------------------------- deploy

say "checking out ${TARGET:0:7}"
git merge --ff-only "$TARGET" >/dev/null

if [ "$DEPS_CHANGED" = 1 ]; then
  say "requirements.txt changed - reinstalling dependencies"
  ./venv/bin/pip install --quiet -r requirements.txt \
    || die "dependency install failed. The old code is still running; fix and re-run."
fi

say "restarting pm2 process '$APP_NAME'"
pm2 restart "$APP_NAME" --update-env >/dev/null 2>&1 \
  || pm2 start deploy/ecosystem.config.js >/dev/null

say "waiting for the app to answer on $HEALTH_URL"
if wait_for_health; then
  mkdir -p "$(dirname "$STATE_FILE")"
  printf '%s\n' "$TARGET" > "$STATE_FILE"
  say "healthy at ${TARGET:0:7}"
else
  warn "no healthy response within ${HEALTH_TIMEOUT}s - rolling back to ${PREVIOUS:0:7}"
  git reset --hard "$PREVIOUS" >/dev/null
  [ "$DEPS_CHANGED" = 1 ] && ./venv/bin/pip install --quiet -r requirements.txt || true
  pm2 restart "$APP_NAME" --update-env >/dev/null 2>&1 || true
  if wait_for_health; then
    mkdir -p "$(dirname "$STATE_FILE")"
    printf '%s\n' "$PREVIOUS" > "$STATE_FILE"
    die "deploy failed; rolled back to ${PREVIOUS:0:7}, which is healthy.
     Check: pm2 logs $APP_NAME --lines 50"
  fi
  die "deploy failed AND rollback is not answering. The site is down.
     Check: pm2 logs $APP_NAME --lines 50"
fi

# ------------------------------------------------------------------ notices

if [ "$NGINX_CHANGED" = 1 ]; then
  warn "nginx config changed in this range:"
  grep '^deploy/nginx-' <<<"$CHANGED" | sed 's/^/       /' >&2
  warn "not applied automatically - these files also affect the other sites here."
  warn "to apply, copy the file into place then:  nginx -t && systemctl reload nginx"
fi

say "done"
