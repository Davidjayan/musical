#!/usr/bin/env bash
# Production entrypoint: load .env, then hand off to gunicorn.
#
# pm2 runs this rather than gunicorn directly, so the environment is loaded the
# same way regardless of which pm2 version is installed.
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
else
  echo "warning: no .env found - Turnstile will be disabled and uploads left open" >&2
fi

if [ ! -x venv/bin/gunicorn ]; then
  echo "gunicorn not found in venv. Run ./setup.sh first." >&2
  exit 1
fi

BIND="${HOST:-127.0.0.1}:${PORT:-5001}"

# --workers MUST be 1. Job state lives in memory, so a second worker would
# answer status polls for jobs it does not know about and return 404.
exec ./venv/bin/gunicorn \
  --workers 1 \
  --threads "${MUSICAL_THREADS:-8}" \
  --bind "$BIND" \
  --timeout 900 \
  --graceful-timeout 60 \
  --access-logfile - \
  --error-logfile - \
  app:app
