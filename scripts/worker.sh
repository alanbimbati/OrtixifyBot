#!/usr/bin/env bash
# Starts this PC as a helper of @OrtixifyBot: same image as the bot, downloads and converts here.
# Usage: WORKER_TOKEN=... scripts/worker.sh [http://192.168.1.21:8766] [name]
set -euo pipefail
cd "$(dirname "$0")/.."
: "${WORKER_TOKEN:?set WORKER_TOKEN (same value as in the Pi .env)}"
URL="${1:-http://192.168.1.21:8766}"
NAME="${2:-$(hostname)}"
docker build -q -t ortixify-worker . >/dev/null
docker rm -f ortixify-worker >/dev/null 2>&1 || true
docker run -d --name ortixify-worker --restart unless-stopped \
    -e ORTIXIFY_URL="$URL" -e WORKER_TOKEN="$WORKER_TOKEN" -e WORKER_NAME="$NAME" \
    ortixify-worker python worker.py
echo "Helper $NAME started: docker logs -f ortixify-worker"
