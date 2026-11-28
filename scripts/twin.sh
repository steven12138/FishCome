#!/bin/sh
# One command for the whole Twin (WeChat bridge on 8766 + console on 3000). No systemd.
#
#   scripts/twin.sh start     start whatever isn't running
#   scripts/twin.sh stop      stop both (waits for a reply in progress to finish, at most 60s)
#   scripts/twin.sh restart   stop, then start
#   scripts/twin.sh status    what's running, approval on/off, WeChat connected
#   scripts/twin.sh logs      follow both logs (Ctrl-C to quit)
#   add "bridge" or "webui" to act on one part only, e.g. scripts/twin.sh restart bridge
#
# Approval (preview) mode is NOT changed here: it stays whatever you set in the console.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# open-webui / uv live in ~/.local/bin, which non-login shells may not have on PATH.
PATH="$HOME/.local/bin:$PATH"; export PATH
cd "$ROOT"
RUN="$ROOT/data/run"
LOGS="$ROOT/data/logs"
BUILD="${TWIN_WEBUI_BUILD:-$HOME/Documents/ddd/open-webui/build}"
BRIDGE_PAT='^[^ ]*python[^ ]* [^ ]*/bin/twin api'
WEBUI_PAT='^[^ ]*python[^ ]* [^ ]*/open-webui serve --host 127\.0\.0\.1 --port 3000$'
mkdir -p "$RUN" "$LOGS"

pids() {   # pids of one component: pid file first, then any stray match
    { [ -f "$RUN/$1.pid" ] && cat "$RUN/$1.pid"; pgrep -f "$2" || true; } 2>/dev/null |
        while read -r p; do [ -n "$p" ] && kill -0 "$p" 2>/dev/null && echo "$p"; done | sort -u
}

api() { curl -s -m 4 "http://127.0.0.1:8766$1" 2>/dev/null || true; }

start_bridge() {
    if [ -n "$(pids bridge "$BRIDGE_PAT")" ]; then echo "微信桥：已在运行"; return; fi
    nohup "$ROOT/.venv/bin/twin" api --channel wechat --port 8766 --trace >> "$LOGS/bridge.log" 2>&1 &
    echo $! > "$RUN/bridge.pid"
    echo "微信桥：启动中（pid $!，日志 data/logs/bridge.log）"
}

start_webui() {
    if [ -n "$(pids webui "$WEBUI_PAT")" ]; then echo "控制台：已在运行"; return; fi
    if ! command -v open-webui >/dev/null 2>&1; then
        echo "控制台：open-webui 没装（uv tool install --python 3.12 open-webui），跳过" >&2; return
    fi
    mkdir -p "$ROOT/data/open-webui"
    [ -f "$BUILD/index.html" ] && export FRONTEND_BUILD_DIR="$BUILD"
    DATA_DIR="$ROOT/data/open-webui" WEBUI_AUTH=False WEBUI_NAME=Twin ENABLE_OPENAI_API=True \
    OPENAI_API_BASE_URL=http://127.0.0.1:8766/v1 OPENAI_API_KEY=twin DEFAULT_MODELS=twin \
        nohup open-webui serve --host 127.0.0.1 --port 3000 >> "$LOGS/webui.log" 2>&1 &
    echo $! > "$RUN/webui.pid"
    echo "控制台：启动中（pid $!，日志 data/logs/webui.log）"
}

stop_one() {   # name pattern label
    list="$(pids "$1" "$2")"
    if [ -z "$list" ]; then echo "$3：没在运行"; rm -f "$RUN/$1.pid"; return; fi
    # shellcheck disable=SC2086
    kill $list 2>/dev/null || true
    i=0
    while [ $i -lt 20 ] && [ -n "$(pids "$1" "$2")" ]; do sleep 1; i=$((i + 1)); done
    left="$(pids "$1" "$2")"
    # shellcheck disable=SC2086
    [ -n "$left" ] && kill -9 $left 2>/dev/null || true
    rm -f "$RUN/$1.pid"
    echo "$3：已停止"
}

wait_idle() {   # don't cut a reply in half
    i=0
    while [ $i -lt 20 ]; do
        busy="$(api /api/inbox | python3 -c 'import json,sys
try: print(sum(c["busy"] for c in json.load(sys.stdin)["chats"]))
except Exception: print(0)')"
        [ "$busy" = "0" ] && return
        [ $i -eq 0 ] && echo "agent 正在回一条消息，等它说完…"
        sleep 3; i=$((i + 1))
    done
}

status() {
    b="$(pids bridge "$BRIDGE_PAT" | tr '\n' ' ')"; w="$(pids webui "$WEBUI_PAT" | tr '\n' ' ')"
    if [ -n "$b" ]; then echo "微信桥：运行中 pid $b"; else echo "微信桥：没在运行"; fi
    if [ -n "$w" ]; then echo "控制台：运行中 pid $w"; else echo "控制台：没在运行"; fi
    [ -n "$b" ] && api /api/status | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin)
except Exception:
    print("  （桥还在启动，几秒后再看）"); sys.exit()
ch = (d.get("channels") or [{}])[0]
print("  全局审批：" + ("开（只出草稿，你批准才发；单独设成自动的对话除外）" if d.get("dry_run") else "关（自动发）"))
print("  微信：" + ("已连接" if ch.get("ready") else "没连上（" + str(ch.get("error") or "检查微信是否登录") + "）"))'
    [ -n "$w" ] && echo "打开控制台：http://127.0.0.1:3000/twin"
    return 0
}

WHAT="${2:-all}"            # all | bridge | webui
case "$WHAT" in all|bridge|webui) ;; *) echo "第二个参数只能是 all、bridge 或 webui" >&2; exit 2 ;; esac
case "${1:-status}" in
    start)   [ "$WHAT" != webui ] && start_bridge
             [ "$WHAT" != bridge ] && { sleep 1; start_webui; }
             sleep 4; echo; status ;;
    stop)    if [ "$WHAT" != webui ]; then
                 [ -n "$(pids bridge "$BRIDGE_PAT")" ] && wait_idle
                 stop_one bridge "$BRIDGE_PAT" "微信桥"
             fi
             [ "$WHAT" != bridge ] && stop_one webui "$WEBUI_PAT" "控制台"
             true ;;
    restart) "$0" stop "$WHAT"; "$0" start "$WHAT" ;;
    status)  status ;;
    logs)    exec tail -n 30 -F "$LOGS/bridge.log" "$LOGS/webui.log" ;;
    *)       echo "用法：$0 start|stop|restart|status|logs" >&2; exit 2 ;;
esac
