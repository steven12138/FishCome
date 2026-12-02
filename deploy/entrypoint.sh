#!/bin/sh
# The all-in-one container: device identity, first-run profile, then every part of Twin.
#
#   twin-entrypoint              start everything (default)
#   twin-entrypoint wxkit ...    a wxkit command against the running client, e.g.
#                                podman exec -it twin twin-entrypoint wxkit login --instance sandbox:agent --watch
#   twin-entrypoint status       what is running
#
# Logs: /data/logs/<part>.log (bridge, webui, browser, search; WeChat's supervisor log is under /data/wxkit).
set -eu
PROFILE="${TWIN_PROFILE_DIR:-/data/profile}"
BOX_NAME="${TWIN_SANDBOX:-agent}"
BOX="$WXKIT_HOME/sandboxes/$BOX_NAME"
LOGS=/data/logs

case "${1:-}" in
    wxkit) shift; exec python -m wxkit "$@" ;;
    status)
        python -m wxkit sandbox status "$BOX_NAME"
        ps -eo pid,etime,args | grep -E "twin api|open-webui|run-server|searx|wechat$|Xvfb|x11vnc|websockify" | grep -v grep
        exit 0 ;;
esac

mkdir -p "$PROFILE" "$BOX" "$LOGS" /data/device /data/open-webui

# -- device identity ---------------------------------------------------------------------------------
# What WeChat reports as "this device": a machine id of its own (random, made once per deployment and
# kept in the volume — never someone else's), the hostname (compose: TWIN_HOSTNAME), and the system
# name from os-release (an Arch desktop like the original setup, unless TWIN_OS_RELEASE=debian).
# Network interfaces are hidden by compose (an empty volume over /sys/class/net).
if [ ! -s /data/device/machine-id ]; then
    od -An -N16 -tx1 /dev/urandom | tr -d ' \n' > /data/device/machine-id
    echo >> /data/device/machine-id
    echo "device: 新生成了这台部署自己的 machine-id"
fi
cp /data/device/machine-id /etc/machine-id
mkdir -p /var/lib/dbus && cp /data/device/machine-id /var/lib/dbus/machine-id
if [ "${TWIN_OS_RELEASE:-arch}" != debian ]; then
    src=/data/device/os-release
    [ -s "$src" ] || cp /app/deploy/device/os-release "$src"     # editable in the volume
    rm -f /etc/os-release
    cp "$src" /etc/os-release
    cp "$src" /usr/lib/os-release
fi

# -- first start: the shipped profile ----------------------------------------------------------------------
if [ ! -f "$PROFILE/config.default.toml" ]; then
    cp -r /app/profiles/sandbox-agent/. "$PROFILE/"
    echo "profile: 第一次启动，放好了默认 profile（$PROFILE）"
fi
if [ ! -f "$BOX/config.json" ]; then
    cat > "$BOX/config.json" <<EOF
{"dbus": "private", "binds": [], "ime": "none", "display": "virtual", "launcher": "direct",
 "screen": "${TWIN_SCREEN:-1280x860}", "vnc_port": ${TWIN_VNC_PORT:-5900}, "novnc_port": ${TWIN_NOVNC_PORT:-6080},
 "vnc_listen": "0.0.0.0"}
EOF
fi
# Locks of a container that was killed: Xvfb would otherwise pick another display number.
for lock in /tmp/.X*-lock; do
    [ -e "$lock" ] || continue
    pid="$(tr -d ' ' < "$lock" 2>/dev/null || true)"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null || rm -f "$lock" "/tmp/.X11-unix/X$(basename "$lock" | tr -dc 0-9)"
done

# -- the parts ---------------------------------------------------------------------------------------------
keep() {   # run a part in the background, restarting it if it exits
    name="$1"; shift
    (
        while :; do
            "$@" >> "$LOGS/$name.log" 2>&1 || true
            echo "$(date '+%F %T') $name 退出了，3 秒后重启" >> "$LOGS/$name.log"
            sleep 3
        done
    ) &
}

keep browser python -m playwright run-server --host 127.0.0.1 --port 7777 --path /twin
[ -s /data/device/searxng-secret ] || od -An -N24 -tx1 /dev/urandom | tr -d ' \n' > /data/device/searxng-secret
keep search env SEARXNG_SETTINGS_PATH=/app/browser/searxng/settings.yml \
    SEARXNG_SECRET="$(cat /data/device/searxng-secret)" SEARXNG_BIND_ADDRESS=127.0.0.1 SEARXNG_PORT=8080 \
    /opt/searxng/.venv/bin/python -m searx.webapp
keep webui env FRONTEND_BUILD_DIR=/opt/twin-webui DATA_DIR=/data/open-webui \
    WEBUI_SECRET_KEY_FILE=/data/open-webui/.webui_secret_key WEBUI_AUTH=False WEBUI_NAME="${TWIN_WEBUI_NAME:-Twin}" \
    ENABLE_OPENAI_API=True OPENAI_API_BASE_URL=http://127.0.0.1:8768/v1 OPENAI_API_KEY=twin DEFAULT_MODELS=twin \
    ENABLE_OLLAMA_API=False RAG_EMBEDDING_MODEL_AUTO_UPDATE=False \
    open-webui serve --host 0.0.0.0 --port 3001

python -m wxkit sandbox start "$BOX_NAME" > /dev/null

stop() {
    # tini -g already sent SIGTERM to every process; wait for the bridge (a reply in progress), make
    # sure WeChat is down, and leave. (No "kill 0": it would signal this shell again — a loop.)
    trap - TERM INT
    kill -TERM "$bridge" 2>/dev/null || true
    wait "$bridge" 2>/dev/null || true
    python -m wxkit sandbox stop "$BOX_NAME" > /dev/null 2>&1 || true
    exit 0
}
trap stop TERM INT
echo "twin: 控制台 http://localhost:3001/twin · noVNC http://localhost:6080/vnc.html · 日志 $LOGS"
TWIN_WECHAT_INSTANCE="sandbox:$BOX_NAME" TWIN_BROWSER_WS=ws://127.0.0.1:7777/twin TWIN_SEARCH_URL=http://127.0.0.1:8080 \
    python -m twin api --root "$PROFILE" --channel wechat --host 0.0.0.0 --port "${TWIN_BRIDGE_PORT:-8768}" &
bridge=$!
wait "$bridge"
