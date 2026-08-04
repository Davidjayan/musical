#!/usr/bin/env bash
# Start the Musical web app.
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -x venv/bin/python ]; then
  echo "No virtualenv found. Run ./setup.sh first."
  exit 1
fi

export PORT="${PORT:-5000}"
export HOST="${HOST:-127.0.0.1}"

exec ./venv/bin/python app.py
