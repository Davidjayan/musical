#!/usr/bin/env bash
# Create the virtualenv and install everything Musical needs.
set -euo pipefail

cd "$(dirname "$0")"

if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then
  echo "ffmpeg and ffprobe are required but were not found on PATH."
  echo "  Debian/Ubuntu:  sudo apt install ffmpeg"
  echo "  macOS:          brew install ffmpeg"
  exit 1
fi

PYTHON="${PYTHON:-python3}"
echo "==> creating virtualenv with $PYTHON"
"$PYTHON" -m venv venv
./venv/bin/pip install --upgrade pip --quiet

# basic-pitch pins numpy<1.24 and TensorFlow. We use its bundled ONNX model
# through onnxruntime instead, so install it without resolving those pins and
# let requirements.txt supply the packages it genuinely needs.
echo "==> installing basic-pitch (without its conflicting pins)"
./venv/bin/pip install --quiet --no-deps "basic-pitch==0.4.0"

echo "==> installing everything else (this pulls ~500 MB, give it a minute)"
./venv/bin/pip install --quiet -r requirements.txt

echo
echo "pip will have warned about two basic-pitch pins. Both are expected:"
echo "  * tensorflow is not installed - the model runs on onnxruntime instead."
echo "  * resampy 0.4.3 is newer than it asks for - older builds import"
echo "    pkg_resources, which modern setuptools no longer ships."
echo
echo "Done. Start the app with:  ./run.sh"
