#!/bin/sh
# Local SearXNG (metasearch) for the agent's web_search: 127.0.0.1:8772, JSON API, no key.
#   scripts/twin-search.sh run      (scripts/twin.sh starts/stops it as the "search" part)
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
engine="${TWIN_CONTAINER_ENGINE:-podman}"
image="${TWIN_SEARXNG_IMAGE:-docker.io/searxng/searxng:2026.11.12-de722ab1b}"   # pinned, not :latest
port="${TWIN_SEARCH_PORT:-8772}"
secret="$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')"
case "${1:-}" in
    run) exec "$engine" run --rm --init --name twin-search --publish "127.0.0.1:$port:8080" \
             --volume "$ROOT/browser/searxng/settings.yml:/etc/searxng/settings.yml:ro,Z" \
             --env "SEARXNG_SECRET=$secret" --security-opt no-new-privileges --pids-limit 256 "$image" ;;
    *) echo "用法：$0 run" >&2; exit 2 ;;
esac
