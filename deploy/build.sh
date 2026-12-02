#!/bin/sh
# Build the all-in-one image from locally cached WeChat sources.
#
#   deploy/build.sh [podman|docker]   (default: podman if installed)
#
# The verified client and AUR sources are checked out with the repository.
# (The console, console/web, is built inside the image.)
set -eu
usage() {
    cat <<'EOF'
用法：deploy/build.sh [podman|docker]

从 dist/ 中已缓存并校验的微信包构建 localhost/twin:latest；只构建，不启动微信。
默认优先使用 Podman，未安装时使用 Docker。共 5 个阶段：
  1. 校验本地微信安装包和 AUR 源码
  2. 打包微信运行文件
  3. 编译网页控制台
  4. 构建运行环境和完整镜像
  5. 验证最终镜像

克隆仓库时请安装 Git LFS，确保微信 .deb 已下载（git lfs pull）。
缺少本地文件时：deploy/fetch-wechat.sh
启动容器：cd deploy && podman compose up -d（Docker 用 docker compose up -d）
EOF
}
case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    ''|podman|docker) ;;
    *) printf '不支持的构建引擎：%s\n' "$1" >&2; usage >&2; exit 2 ;;
esac
if [ "$#" -gt 1 ]; then
    printf '参数过多\n' >&2
    usage >&2
    exit 2
fi
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENGINE="${1:-$(command -v podman >/dev/null && echo podman || echo docker)}"
if ! command -v "$ENGINE" >/dev/null 2>&1; then
    printf '找不到构建引擎 %s；请安装 Podman 或 Docker。\n' "$ENGINE" >&2
    exit 127
fi
cd "$ROOT"

if [ -t 1 ] && [ -z "${NO_COLOR:-}" ] && [ "${TERM:-}" != dumb ]; then
    CYAN="$(printf '\033[1;36m')"
    GREEN="$(printf '\033[1;32m')"
    RED="$(printf '\033[1;31m')"
    RESET="$(printf '\033[0m')"
else
    CYAN= GREEN= RED= RESET=
fi

step() {
    number="$1" description="$2"
    shift 2
    started="$(date +%s)"
    printf '\n%s[%s/5] %s%s\n' "$CYAN" "$number" "$description" "$RESET"
    if "$@"; then
        printf '%s[完成 %s/5] %s（%s 秒）%s\n' "$GREEN" "$number" "$description" "$(( $(date +%s) - started ))" "$RESET"
    else
        status="$?"
        printf '%s[失败 %s/5] %s（退出码 %s）%s\n' "$RED" "$number" "$description" "$status" "$RESET" >&2
        return "$status"
    fi
}

build_image() {
    target="$1" tag="$2"
    if [ "$ENGINE" = docker ]; then
        "$ENGINE" build --progress=plain --target "$target" -f deploy/Containerfile -t "$tag" .
    else
        "$ENGINE" build --target "$target" -f deploy/Containerfile -t "$tag" .
    fi
}

build_final() {
    printf '本阶段依次安装系统依赖、SearXNG、Python 包和 Chromium，然后整合应用。\n'
    if [ "$ENGINE" = docker ]; then
        "$ENGINE" build --progress=plain -f deploy/Containerfile -t localhost/twin:latest .
    else
        "$ENGINE" build -f deploy/Containerfile -t localhost/twin:latest .
    fi
}

verify_image() {
    size="$("$ENGINE" image inspect --format '{{.Size}}' localhost/twin:latest)" || return
    awk -v bytes="$size" 'BEGIN {printf "镜像大小：%.2f GiB\n", bytes / 1073741824}'
}

printf '构建 Twin 镜像 · 引擎：%s · 共 5 个阶段（只构建，不启动微信）\n' "$ENGINE"
step 1 '校验本地微信安装包和 AUR 源码' deploy/fetch-wechat.sh --check
step 2 '打包微信运行文件' build_image wechat localhost/twin:wechat-stage
step 3 '编译网页控制台' build_image console localhost/twin:console-stage
step 4 '构建运行环境和完整镜像' build_final
step 5 '验证最终镜像' verify_image
printf '\n%s构建完成。需要启动时：cd deploy && %s compose up -d%s\n' "$GREEN" "$ENGINE" "$RESET"
