#!/bin/sh
# Pack the verified WeChat client (4.1.13.29) into one archive that the Debian installer and the
# container image install from, so neither needs the AUR package or a download of an old version.
#
#   scripts/pack-wechat.sh [OUT_DIR]          (default: dist/)
#
# Contents (paths inside the archive, extracted at /):
#   opt/wechat-universal/...                       the client itself (wxkit expects /opt/wechat-universal/wechat)
#   usr/lib/wechat-universal/etc/lsb-release       distro fixup the client checks (bound over /etc/lsb-release)
#   usr/lib/wechat-universal/usr/lib/license/      license shim library (bound over /usr/lib/license)
#
# The ELF build id is checked against the one wxkit's native offsets were verified on: a different
# build would start but could not be read or driven.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/dist}"
SRC_DIR="${WXKIT_WECHAT_DIR:-/opt/wechat-universal}"
EXTRA_DIR="${WXKIT_WECHAT_EXTRA:-/usr/lib/wechat-universal}"
VERSION=4.1.13.29
WANT_BUILD="$(sed -n 's/^BUILD_ID = "\(.*\)"/\1/p' "$ROOT/src/wxkit/native.py")"

[ -x "$SRC_DIR/wechat" ] || { echo "没有找到 $SRC_DIR/wechat" >&2; exit 2; }
[ -f "$EXTRA_DIR/etc/lsb-release" ] && [ -f "$EXTRA_DIR/usr/lib/license/libuosdevicea.so" ] ||
    { echo "没有找到 $EXTRA_DIR 下的 lsb-release / libuosdevicea.so" >&2; exit 2; }
BUILD="$(readelf -n "$SRC_DIR/wechat" | sed -n 's/.*Build ID: *\([0-9a-f]*\).*/\1/p' | head -1)"
if [ "$BUILD" != "$WANT_BUILD" ]; then
    echo "微信 Build ID 是 $BUILD，wxkit 只验证过 $WANT_BUILD（$VERSION），不打包" >&2
    exit 3
fi

mkdir -p "$OUT"
NAME="wechat-universal-$VERSION-x86_64.tar.zst"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/opt" "$STAGE/usr/lib/wechat-universal/etc" "$STAGE/usr/lib/wechat-universal/usr/lib/license"
# A copy, so the archive's paths are fixed whatever SRC_DIR is.
cp -a "$SRC_DIR" "$STAGE/opt/wechat-universal"
cp -a "$EXTRA_DIR/etc/lsb-release" "$STAGE/usr/lib/wechat-universal/etc/"
cp -a "$EXTRA_DIR/usr/lib/license/libuosdevicea.so" "$STAGE/usr/lib/wechat-universal/usr/lib/license/"
printf 'version=%s\nbuild_id=%s\n' "$VERSION" "$BUILD" > "$STAGE/opt/wechat-universal/.wxkit-build"
tar -C "$STAGE" --owner=0 --group=0 --numeric-owner -cf - opt usr | zstd -T0 -10 -q -o "$OUT/$NAME" -f
(cd "$OUT" && sha256sum "$NAME" > "$NAME.sha256")
ls -lh "$OUT/$NAME"
echo "打包好了：$OUT/$NAME（Build ID $BUILD）"
