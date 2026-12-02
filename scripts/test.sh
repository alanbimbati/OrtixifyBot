#!/usr/bin/env bash
# Runs the tests on the Pi, inside the bot's image (same Python and libraries as production).
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose build -q ortixify-bot
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD:/src:ro" -w /src --entrypoint sh ytdownloader-ortixify-bot \
    -c "pip install -q --root-user-action=ignore pytest && python -m pytest -q -p no:cacheprovider tests"
