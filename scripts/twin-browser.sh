#!/bin/sh
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
engine="${TWIN_CONTAINER_ENGINE:-docker}"
client="$("$ROOT/.venv/bin/python" -c 'from importlib.metadata import version; print(version("playwright"))')"
version="${TWIN_PLAYWRIGHT_SERVER_VERSION:-1.65.1}"
if [ "${client%.*}" != "${version%.*}" ]; then
    echo "Playwright 客户端 $client 与容器服务端 $version 的主次版本必须相同" >&2
    exit 2
fi
image="twin-browser:$version"

case "${1:-}" in
    build) exec "$engine" build --build-arg "PLAYWRIGHT_VERSION=$version" -t "$image" "$ROOT/browser" ;;
    run) exec "$engine" run --rm --init --name twin-browser --publish 127.0.0.1:8771:7777 \
             --cap-drop ALL --security-opt no-new-privileges --shm-size 256m --pids-limit 256 "$image" ;;
    *) echo "用法：$0 build|run（TWIN_CONTAINER_ENGINE 可设为 podman）" >&2; exit 2 ;;
esac
