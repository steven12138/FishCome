#!/bin/sh
# Update a clean clone, build only when needed, then apply image/config changes.
set -eu
usage() {
    printf '用法：deploy/update.sh [podman|docker] [--rebuild]\n拉取 main；无新提交且镜像存在时跳过构建与重启。--rebuild 可手动重新检查构建缓存。\n'
}
ENGINE=
REBUILD=0
for argument do
    case "$argument" in
        -h|--help) usage; exit 0 ;;
        podman|docker)
            if [ -n "$ENGINE" ]; then usage >&2; exit 2; fi
            ENGINE="$argument" ;;
        --rebuild) REBUILD=1 ;;
        *) usage >&2; exit 2 ;;
    esac
done
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENGINE="${ENGINE:-$(command -v podman >/dev/null && echo podman || echo docker)}"
command -v "$ENGINE" >/dev/null 2>&1 || { printf '找不到构建引擎 %s\n' "$ENGINE" >&2; exit 127; }
if [ "$(git -C "$ROOT" branch --show-current)" != main ]; then
    echo '只支持在 main 分支更新。' >&2
    exit 1
fi
command -v git-lfs >/dev/null 2>&1 || { echo '需要先安装 git-lfs' >&2; exit 1; }
if [ -n "$(git -C "$ROOT" status --porcelain)" ]; then
    echo '工作区有未提交改动；请先处理，更新不会覆盖它们。' >&2
    exit 1
fi
before="$(git -C "$ROOT" rev-parse HEAD)"
printf '[1/4] 拉取 main 的新提交\n'
git -C "$ROOT" pull --ff-only origin main
git -C "$ROOT" submodule update --init --recursive      # wxkit
after="$(git -C "$ROOT" rev-parse HEAD)"
old_image="$("$ENGINE" image inspect --format '{{.Id}}' localhost/twin:latest 2>/dev/null || true)"
if [ "$before" = "$after" ] && [ -n "$old_image" ] && [ "$REBUILD" -eq 0 ]; then
    printf '已是最新提交，镜像存在；跳过 LFS、构建和容器重启。\n'
    exit 0
fi
printf '[2/4] 下载 Git LFS 中的微信安装包\n'
git -C "$ROOT" lfs pull origin main
printf '[3/4] 增量构建镜像\n'
"$ROOT/deploy/build.sh" "$ENGINE"
new_image="$("$ENGINE" image inspect --format '{{.Id}}' localhost/twin:latest)"
if [ -n "$old_image" ] && [ "$old_image" = "$new_image" ] && git -C "$ROOT" diff --quiet "$before" "$after" -- deploy/compose.yaml; then
    printf '[4/4] 镜像与 Compose 配置未变化；跳过容器重启。\n'
    exit 0
fi
printf '[4/4] 应用镜像或 Compose 配置变更\n'
cd "$ROOT/deploy"
"$ENGINE" compose up -d
