#!/usr/bin/env bash
# Starts this PC as a helper of @OrtixifyBot: same image as the bot, downloads, converts and sends from here.
# Usage: WORKER_TOKEN=... [TELEGRAM_API_ID=... TELEGRAM_API_HASH=...] scripts/worker.sh [http://192.168.1.21:8766] [name]
# With the Telegram API id/hash (same as the Pi's .env) a local Bot API server runs here too: uploads up to 2 GB
# instead of the official servers' 50 MB, so long videos stay on the helper as well.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${WORKER_TOKEN:?set WORKER_TOKEN (same value as in the Pi .env)}"
URL="${1:-http://192.168.1.21:8766}"
NAME="${2:-$(hostname)}"
docker build -q -t ortixify-worker . >/dev/null
docker network create ortixify-worker >/dev/null 2>&1 || true
docker rm -f ortixify-worker >/dev/null 2>&1 || true
API=()
if [[ -n "${TELEGRAM_API_ID:-}" && -n "${TELEGRAM_API_HASH:-}" ]]; then
    docker rm -f ortixify-worker-api >/dev/null 2>&1 || true
    docker run -d --name ortixify-worker-api --network ortixify-worker --restart unless-stopped \
        -e TELEGRAM_API_ID="$TELEGRAM_API_ID" -e TELEGRAM_API_HASH="$TELEGRAM_API_HASH" -e TELEGRAM_LOCAL=1 \
        -v ortixify-worker-api:/var/lib/telegram-bot-api aiogram/telegram-bot-api:latest >/dev/null
    API=(-e WORKER_BOT_API=http://ortixify-worker-api:8081)
fi
docker run -d --name ortixify-worker --network ortixify-worker --restart unless-stopped \
    -e ORTIXIFY_URL="$URL" -e WORKER_TOKEN="$WORKER_TOKEN" -e WORKER_NAME="$NAME" "${API[@]}" \
    ortixify-worker python worker.py >/dev/null
echo "Helper $NAME started: docker logs -f ortixify-worker"
