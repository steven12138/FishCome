#!/bin/sh
# Container start: first-run profile, the sandbox's container settings, WeChat (supervisor), bridge.
#
#   twin-entrypoint            start everything (default)
#   twin-entrypoint wxkit ...  any wxkit command against the running client, e.g.
#                              podman exec twin twin-entrypoint wxkit login --instance sandbox:agent --watch
set -eu
PROFILE="${TWIN_PROFILE_DIR:-/data/profile}"
BOX_NAME="${TWIN_SANDBOX:-agent}"
BOX="$WXKIT_HOME/sandboxes/$BOX_NAME"

if [ "${1:-}" = "wxkit" ]; then
    shift
    exec python -m wxkit "$@"
fi

mkdir -p "$PROFILE" "$BOX"
# First start: the shipped profile (persona, seed, references). config.toml is created from
# config.default.toml by twin itself and edited from the console afterwards.
if [ ! -f "$PROFILE/config.default.toml" ]; then
    cp -r /app/profiles/sandbox-agent/. "$PROFILE/"
    echo "profile: 第一次启动，放好了默认 profile（$PROFILE）"
fi
# In here: direct launch on a virtual screen, VNC/noVNC listening inside (published to the host's
# loopback by compose). Kept if you changed it from the console.
if [ ! -f "$BOX/config.json" ]; then
    cat > "$BOX/config.json" <<EOF
{"dbus": "private", "binds": [], "ime": "none", "display": "virtual", "launcher": "direct",
 "screen": "${TWIN_SCREEN:-1280x860}", "vnc_port": ${TWIN_VNC_PORT:-5900}, "novnc_port": ${TWIN_NOVNC_PORT:-6080},
 "vnc_listen": "0.0.0.0"}
EOF
fi

# A leftover X lock from a container that was killed would make Xvfb pick another number: harmless,
# but clean stale ones so the display stays :90.
for lock in /tmp/.X*-lock; do
    [ -e "$lock" ] || continue
    pid="$(tr -d ' ' < "$lock" 2>/dev/null || true)"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null || rm -f "$lock" "/tmp/.X11-unix/X$(basename "$lock" | tr -dc 0-9)"
done

python -m wxkit sandbox start "$BOX_NAME"

stop() {
    kill -TERM "$bridge" 2>/dev/null || true
    wait "$bridge" 2>/dev/null || true
    python -m wxkit sandbox stop "$BOX_NAME" >/dev/null 2>&1 || true
    exit 0
}
trap stop TERM INT
TWIN_WECHAT_INSTANCE="sandbox:$BOX_NAME" python -m twin api --root "$PROFILE" --channel wechat \
    --host 0.0.0.0 --port "${TWIN_BRIDGE_PORT:-8768}" &
bridge=$!
wait "$bridge"
