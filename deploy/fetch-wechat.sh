#!/bin/sh
# Cache the exact WeChat client and AUR packaging sources used by the image.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIST="$ROOT/dist"
DEB="$DIST/wechat-universal-4.1.13.29-x86_64.deb"
AUR="$DIST/wechat-universal-bwrap.tar.gz"
DEB_SHA=d5b21c6e21186a58b2c2fd41712a4ef90f9452735931a6b8500e85c5b0913b0b
AUR_SHA=64e86fbbf7ba14704f8b95ad486ed4e80dfcd1a9a8667531fed20f256c448041

verify() {
    [ -f "$DEB" ] && [ -f "$AUR" ] || return 1
    printf '%s  %s\n%s  %s\n' "$DEB_SHA" "$DEB" "$AUR_SHA" "$AUR" | sha256sum -c -
}

if [ "${1:-}" = --check ]; then
    verify || { echo "微信包缺失或校验失败；克隆仓库后先运行 git lfs pull，或运行 deploy/fetch-wechat.sh 重新下载" >&2; exit 1; }
    exit 0
fi

mkdir -p "$DIST"
if verify >/dev/null 2>&1; then
    echo "微信源码缓存已校验"
    exit 0
fi

TEMP_DEB="$(mktemp "$DIST/.wechat-deb.XXXXXXXX")"
TEMP_AUR="$(mktemp "$DIST/.wechat-aur.XXXXXXXX")"
trap 'rm -f "$TEMP_DEB" "$TEMP_AUR"' EXIT
curl -fL --retry 2 -o "$TEMP_DEB" 'https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_x86_64.deb'
curl -fL --retry 2 -o "$TEMP_AUR" 'https://aur.archlinux.org/cgit/aur.git/snapshot/wechat-universal-bwrap.tar.gz?h=wechat-universal-bwrap&id=a3596bdef86a160ac27a8c8662b115ed461334fa'
printf '%s  %s\n%s  %s\n' "$DEB_SHA" "$TEMP_DEB" "$AUR_SHA" "$TEMP_AUR" | sha256sum -c -
mv "$TEMP_DEB" "$DEB"
mv "$TEMP_AUR" "$AUR"
echo "微信源码已缓存到 dist/；之后构建不再下载微信"
