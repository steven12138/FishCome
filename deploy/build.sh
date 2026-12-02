#!/bin/sh
# Build the all-in-one image: gathers its two inputs that live outside src/ into dist/, then builds.
#
#   deploy/build.sh [podman|docker]   (default: podman if installed)
#
# Inputs:
#   dist/wechat-universal-4.1.13.29-x86_64.tar.zst   scripts/pack-wechat.sh (needs the verified client here)
#   dist/webui-build/                                the Twin fork's frontend (TWIN_WEBUI_BUILD, default
#                                                    ~/Documents/ddd/open-webui/build; scripts/build-webui.sh)
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENGINE="${1:-$(command -v podman >/dev/null && echo podman || echo docker)}"
WEBUI="${TWIN_WEBUI_BUILD:-$HOME/Documents/ddd/open-webui/build}"
cd "$ROOT"

if ! ls dist/wechat-universal-*-x86_64.tar.zst >/dev/null 2>&1; then
    echo "==> 打包微信"
    scripts/pack-wechat.sh
fi
[ -f "$WEBUI/index.html" ] || { echo "没有找到控制台前端：$WEBUI（先 scripts/build-webui.sh 或设 TWIN_WEBUI_BUILD）" >&2; exit 2; }
echo "==> 复制控制台前端"
rm -rf dist/webui-build
mkdir -p dist
cp -a "$WEBUI" dist/webui-build

echo "==> 构建镜像（$ENGINE）"
"$ENGINE" build -f deploy/Containerfile -t localhost/twin:latest .
echo "好了：cd deploy && $ENGINE compose up -d"
