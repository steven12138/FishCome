#!/bin/sh
# Install Twin + its sandboxed WeChat on Debian (12+) / Ubuntu, desktop or headless server.
# (For a container deployment see deploy/README.md instead.)
#
#   scripts/install-debian.sh [--wechat dist/wechat-universal-4.1.13.29-x86_64.tar.zst]
#                             [--vnc] [--no-apt] [--yes]
#
#   --wechat FILE   the packed client (scripts/pack-wechat.sh on a machine that has it);
#                   default: the newest dist/wechat-universal-*.tar.zst
#   --vnc           headless: give the agent's WeChat VNC on 127.0.0.1:5900 and noVNC on :6080
#   --no-apt        don't install system packages (you did it yourself)
#   --yes           don't ask before sudo steps
#
# What it does: system packages (bubblewrap, Xvfb, x11vnc/noVNC, gdb, the client's libraries, CJK
# fonts, podman for the browser/search containers, passt for the Python sandbox's network), the
# WeChat archive into /opt/wechat-universal + /usr/lib/wechat-universal, uv + the Python env, the
# agent sandbox's display settings, and checks that bubblewrap and ptrace will work.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ARCHIVE=""
VNC=0
APT=1
YES=0
while [ $# -gt 0 ]; do
    case "$1" in
        --wechat) ARCHIVE="$2"; shift ;;
        --vnc) VNC=1 ;;
        --no-apt) APT=0 ;;
        --yes|-y) YES=1 ;;
        -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
        *) echo "不认识的参数：$1" >&2; exit 2 ;;
    esac
    shift
done

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m!!\033[0m %s\n' "$*" >&2; }
ask() {
    [ "$YES" = 1 ] && return 0
    printf '%s [Y/n] ' "$1"; read -r answer
    case "$answer" in n|N|no) return 1 ;; *) return 0 ;; esac
}
SUDO=""
[ "$(id -u)" = 0 ] || SUDO="sudo"

[ "$(uname -m)" = x86_64 ] || { echo "只支持 x86_64（微信包是 x86_64 的）" >&2; exit 2; }
command -v apt-get >/dev/null || { echo "这个脚本给 Debian/Ubuntu 用（没有 apt-get）" >&2; exit 2; }

if [ -z "$ARCHIVE" ]; then
    ARCHIVE="$(ls -1 "$ROOT"/dist/wechat-universal-*-x86_64.tar.zst 2>/dev/null | sort | tail -1 || true)"
fi
[ -n "$ARCHIVE" ] && [ -f "$ARCHIVE" ] || {
    echo "没找到微信包。先在有微信 4.1.13.29 的机器上 scripts/pack-wechat.sh，把 dist/ 里的 .tar.zst 拷过来，" >&2
    echo "或者用 --wechat 指定路径。" >&2
    exit 2
}

# -- 1. system packages ---------------------------------------------------------------------------
PKGS="ca-certificates curl git zstd tini procps psmisc
bubblewrap dbus dbus-x11 xvfb x11vnc novnc websockify openbox x11-utils imagemagick
gdb binutils qrencode zbar-tools passt podman uidmap slirp4netns
fonts-noto-cjk fonts-noto-color-emoji fontconfig
libnss3 libnspr4 libxkbcommon0 libxkbcommon-x11-0 libxcb1 libxcb-icccm4 libxcb-image0 libxcb-keysyms1
libxcb-render-util0 libxcb-xinerama0 libxcb-xkb1 libxcb-randr0 libxcb-shape0 libxcb-xfixes0 libxcb-cursor0
libxcb-shm0 libxcb-sync1 libxcb-glx0 libxcb-util1 libx11-6 libx11-xcb1 libxext6 libxrender1 libxi6 libxfixes3
libxcomposite1 libxdamage1 libxrandr2 libxtst6 libxss1 libxshmfence1 libxkbfile1 libsm6 libice6 libgbm1
libdrm2 libegl1 libgl1 libgles2 libopengl0 libpulse0 libpango-1.0-0 libpangocairo-1.0-0 libcairo2
libgdk-pixbuf-2.0-0 libgtk-3-0 libatk1.0-0 libatk-bridge2.0-0 libatspi2.0-0 libcups2 libdbus-1-3 libglib2.0-0
libfontconfig1 libfreetype6 libharfbuzz0b libexpat1 libuuid1 libbz2-1.0 libsqlite3-0 libatomic1"
if [ "$APT" = 1 ]; then
    # libasound2 was renamed libasound2t64 on newer releases (Debian 13 / Ubuntu 24.04).
    if apt-cache show libasound2t64 >/dev/null 2>&1; then PKGS="$PKGS libasound2t64"; else PKGS="$PKGS libasound2"; fi
    say "安装系统包（apt）"
    ask "要用 $SUDO apt-get 安装约 80 个包，继续？" || exit 1
    $SUDO apt-get update
    # shellcheck disable=SC2086
    $SUDO apt-get install -y --no-install-recommends $PKGS
fi

# -- 2. the WeChat client --------------------------------------------------------------------------
if [ -f "$ARCHIVE.sha256" ]; then
    say "校验微信包"
    (cd "$(dirname "$ARCHIVE")" && sha256sum -c "$(basename "$ARCHIVE").sha256")
fi
WANT_BUILD="$(sed -n 's/^BUILD_ID = "\(.*\)"/\1/p' "$ROOT/src/wxkit/native.py")"
HAVE_BUILD=""
[ -x /opt/wechat-universal/wechat ] &&
    HAVE_BUILD="$(readelf -n /opt/wechat-universal/wechat | sed -n 's/.*Build ID: *\([0-9a-f]*\).*/\1/p' | head -1)"
if [ "$HAVE_BUILD" = "$WANT_BUILD" ]; then
    say "微信 4.1.13.29 已经装好了（/opt/wechat-universal）"
else
    say "安装微信到 /opt/wechat-universal"
    ask "要用 $SUDO 解压到 /opt 和 /usr/lib，继续？" || exit 1
    $SUDO rm -rf /opt/wechat-universal
    $SUDO tar --zstd -C / -xf "$ARCHIVE"
    HAVE_BUILD="$(readelf -n /opt/wechat-universal/wechat | sed -n 's/.*Build ID: *\([0-9a-f]*\).*/\1/p' | head -1)"
    [ "$HAVE_BUILD" = "$WANT_BUILD" ] || { echo "装上的微信 Build ID 不对：$HAVE_BUILD" >&2; exit 3; }
fi
missing="$(ldd /opt/wechat-universal/wechat 2>/dev/null | grep 'not found' || true)"
[ -z "$missing" ] || warn "微信还缺这些库（装上对应的包）：$missing"

# -- 3. kernel features the sandbox needs -----------------------------------------------------------
say "检查 bubblewrap / ptrace"
if ! bwrap --unshare-user --ro-bind / / true 2>/dev/null; then
    warn "bubblewrap 建不了 user namespace。"
    if [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)" = 1 ]; then
        warn "这是 Ubuntu 24.04+ 的 AppArmor 限制：sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0"
        warn "（永久：写进 /etc/sysctl.d/60-twin.conf），或者改用容器部署（deploy/）。"
    else
        warn "检查 kernel.unprivileged_userns_clone / user.max_user_namespaces。"
    fi
fi
scope="$(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null || echo 0)"
if [ "$scope" -ge 2 ]; then
    warn "kernel.yama.ptrace_scope=$scope：wxkit 用 gdb 读写微信，需要 ≤1"
    warn "  sudo sysctl kernel.yama.ptrace_scope=1   （永久：/etc/sysctl.d/60-twin.conf）"
fi

# -- 4. Python env ----------------------------------------------------------------------------------
if ! command -v uv >/dev/null && [ ! -x "$HOME/.local/bin/uv" ]; then
    say "安装 uv（https://astral.sh/uv）"
    curl -LsSf https://astral.sh/uv/install.sh | sh
fi
PATH="$HOME/.local/bin:$PATH"
say "安装 Python 依赖（uv sync）"
(cd "$ROOT" && uv sync --frozen)

# -- 5. the agent's sandbox -------------------------------------------------------------------------
say "设置小号沙盒（agent）"
ARGS="--display auto --launcher auto"
[ "$VNC" = 1 ] && ARGS="$ARGS --vnc-port 5900 --novnc-port 6080 --vnc-listen 127.0.0.1"
# shellcheck disable=SC2086
"$ROOT/.venv/bin/python" -m wxkit sandbox config agent $ARGS >/dev/null

cat <<EOF

装好了。接下来：
  1. 密钥写进 $ROOT/.env（DEEPSEEK_API_KEY=…；Telegram 的 id= / hash=）
  2. 浏览器/搜索容器（可选）：TWIN_CONTAINER_ENGINE=podman scripts/twin-browser.sh build
  3. 启动：scripts/agent.sh start
     没有桌面时微信画在虚拟屏幕上；$( [ "$VNC" = 1 ] && echo "网页 VNC：http://127.0.0.1:6080/vnc.html（服务器上先 ssh -L 6080:127.0.0.1:6080）" || echo "要网页 VNC 就加 --vnc 重跑，或者在控制台「微信」页里设置")
  4. 登录：控制台「微信」页扫码，或者命令行：
     .venv/bin/python -m wxkit login --instance sandbox:agent --watch
EOF
