#!/bin/sh
# Update a clean clone, rebuild the image, then recreate the container.
set -eu
usage() {
    printf '用法：deploy/update.sh [podman|docker]\n拉取 main 和 Git LFS 文件、重建镜像，然后重新创建容器。\n'
}
case "${1:-}" in
    -h|--help) usage; exit 0 ;;
esac
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENGINE="${1:-$(command -v podman >/dev/null && echo podman || echo docker)}"
case "$ENGINE" in
    podman|docker) ;;
    *) usage >&2; exit 2 ;;
esac
if [ "$#" -gt 1 ]; then
    usage >&2
    exit 2
fi
if [ "$(git -C "$ROOT" branch --show-current)" != main ]; then
    echo '只支持在 main 分支更新。' >&2
    exit 1
fi
command -v git-lfs >/dev/null 2>&1 || { echo '需要先安装 git-lfs' >&2; exit 1; }
if [ -n "$(git -C "$ROOT" status --porcelain)" ]; then
    echo '工作区有未提交改动；请先处理，更新不会覆盖它们。' >&2
    exit 1
fi
printf '[1/4] 拉取 main 的新提交\n'
git -C "$ROOT" pull --ff-only origin main
printf '[2/4] 下载 Git LFS 中的微信安装包\n'
git -C "$ROOT" lfs pull origin main
printf '[3/4] 重新构建镜像\n'
"$ROOT/deploy/build.sh" "$ENGINE"
printf '[4/4] 重建并启动容器\n'
cd "$ROOT/deploy"
"$ENGINE" compose up -d --force-recreate
