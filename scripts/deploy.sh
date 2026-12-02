#!/usr/bin/env bash
# Deploys on the Pi: scripts/deploy.sh [--fresh] [service...] (default: ortixify-bot).
# --fresh also refreshes the Python dependencies (latest yt-dlp); the weekly cron uses it.
set -euo pipefail

wait_idle() {
    # The queue lives in memory: wait (max 20 min) until no link is queued or downloading.
    for _ in $(seq 1 120); do
        n=$(docker compose exec -T ortixify-bot sh -c \
            'echo $(( $(cat /tmp/ortixify-busy 2>/dev/null || echo 0) + $(ls "$DOWNLOAD_DIR" | grep -vc "^rich_") ))' \
            2>/dev/null || echo 0)
        [ "$n" = "0" ] && return 0
        sleep 10
    done
    echo "still busy after 20 minutes, restarting anyway"
}

main() {
    cd "$(dirname "$0")/.."
    local fresh=0
    if [ "${1:-}" = "--fresh" ]; then fresh=1; shift; fi
    local services=("$@")
    [ ${#services[@]} -eq 0 ] && services=(ortixify-bot)

    local git=(git -c safe.directory="$PWD")
    # The folder belongs to the syncthing user: git runs as that user when sudo allows it.
    local git_owner=("${git[@]}")
    sudo -n -u syncthing true 2>/dev/null && git_owner=(sudo -n -u syncthing "${git[@]}")
    "${git_owner[@]}" fetch -q origin
    "${git_owner[@]}" merge -q --ff-only origin/main
    # A pull once stopped halfway (files written, HEAD not moved): never build from such a tree.
    if [ "$("${git[@]}" rev-parse HEAD)" != "$("${git[@]}" rev-parse origin/main)" ] \
        || [ -n "$("${git[@]}" status --porcelain --untracked-files=no)" ]; then
        echo "checkout differs from origin/main, not deploying:"
        "${git[@]}" status --short --untracked-files=no
        exit 1
    fi
    echo "deploying $("${git[@]}" log --oneline -1)"

    # Build first, while the old container still serves: the bot is down only for the restart.
    local args=()
    [ $fresh -eq 1 ] && args=(--pull --build-arg "DEPS_REFRESH=$(date +%G%V)")
    docker compose build "${args[@]}" "${services[@]}"
    [[ " ${services[*]} " == *" ortixify-bot "* ]] && wait_idle
    docker compose up -d "${services[@]}"
    sleep 20
    docker compose ps "${services[@]}"
    for s in "${services[@]}"; do docker compose logs --since 1m --no-log-prefix "$s" | tail -3; done
}

# Everything above is only definitions: a pull that rewrites this file mid-run cannot change what runs.
main "$@"
