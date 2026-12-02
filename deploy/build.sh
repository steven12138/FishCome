#!/bin/sh
# Build the all-in-one image: packs the WeChat client into dist/ if needed, then builds.
#
#   deploy/build.sh [podman|docker]   (default: podman if installed)
#
# Inputs:
#   dist/wechat-universal-4.1.13.29-x86_64.tar.zst   scripts/pack-wechat.sh (needs the verified client here)
# (The console, console/web, is built inside the image.)
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENGINE="${1:-$(command -v podman >/dev/null && echo podman || echo docker)}"
cd "$ROOT"

if ! ls dist/wechat-universal-*-x86_64.tar.zst >/dev/null 2>&1; then
    echo "==> 打包微信"
    scripts/pack-wechat.sh
fi

echo "==> 构建镜像（$ENGINE）"
"$ENGINE" build -f deploy/Containerfile -t localhost/twin:latest .
echo "好了：cd deploy && $ENGINE compose up -d"
