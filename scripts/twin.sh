#!/bin/sh
# One command for the whole Twin. No systemd, no systemd-run: plain background processes + pid files.
#
#   scripts/twin.sh start     start whatever isn't running (never restarts what already runs)
#   scripts/twin.sh reload    restart the bridge so edited src/ code takes effect (the usual dev action)
#   scripts/twin.sh restart   stop, then start (all parts, or the one named)
#   scripts/twin.sh stop      stop everything (waits for a reply in progress to finish, at most 60s)
#   scripts/twin.sh status    what's running + a warning when src/ is newer than the running bridge
#   scripts/twin.sh logs      follow the logs (Ctrl-C to quit)
#   add "wechat", "bridge", "webui", "browser", "search" or "brain" to act on one part only:
#   scripts/twin.sh reload bridge / restart webui / status bridge / stop wechat ...
#
# "start" deliberately does not restart a running bridge: after editing code run "reload".
# status/start flag a bridge whose process is older than src/, so a forgotten restart is visible.
#
# Profiles:
#   default              main profile: bridge 8766, console 3000, data in ./data
#   TWIN_PROFILE=agent   sandbox small account (wxkit sandbox:agent): bridge 8768, console 3001,
#                        data in profiles/sandbox-agent/data, plus the browser container on 8771.
#                        scripts/agent.sh is a shortcut for this.
#
# Approval (preview) mode is NOT changed here: it stays whatever you set in the console.
# WeChat: the profile's [wechat] instance decides. "sandbox:<name>" is started with the rest
# (wxkit sandbox start <name>, idempotent); a plain "stop" leaves it running, because a fresh
# client has to log in again; only "stop wechat" / "restart wechat" stop it. "host" is the
# owner's own client and is never touched.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# open-webui / uv live in ~/.local/bin, which non-login shells may not have on PATH.
PATH="$HOME/.local/bin:$PATH"; export PATH
cd "$ROOT"
BUILD="${TWIN_WEBUI_BUILD:-$HOME/Documents/ddd/open-webui/build}"
MAIBOT="${TWIN_MAIBOT_SRC:-$HOME/Documents/ddd/MaiBot}"
MAIBOT_WS="${TWIN_MAIBOT_WS:-$HOME/Documents/ddd/maibot-twin}"
BRAIN_PAT='python[^ ]* -m src\.cli\.tool run -d [^ ]*maibot'
BROWSER_PAT='podman run --rm --init --name twin-browser |docker run --rm --init --name twin-browser '
SEARCH_PAT='podman run --rm --init --name twin-search |docker run --rm --init --name twin-search '

case "${TWIN_PROFILE:-main}" in
    agent)
        PROFILE=agent
        CFG_ROOT="$ROOT/profiles/sandbox-agent"
        DATA="$CFG_ROOT/data"
        BRIDGE_PORT=8768; WEBUI_PORT=3001
        BRIDGE_PAT='^[^ ]*python[^ ]* -m twin api --root [^ ]*/profiles/sandbox-agent '
        WEBUI_PAT='^[^ ]*python[^ ]* [^ ]*/open-webui serve --host 127\.0\.0\.1 --port 3001$'
        PARTS="bridge webui browser search" ;;   # MaiBot (brain) is reference code now, not a running part
    main)
        PROFILE=main
        CFG_ROOT="$ROOT"
        DATA="$ROOT/data"
        BRIDGE_PORT=8766; WEBUI_PORT=3000
        BRIDGE_PAT='^[^ ]*python[^ ]* [^ ]*/bin/twin api'
        WEBUI_PAT='^[^ ]*python[^ ]* [^ ]*/open-webui serve --host 127\.0\.0\.1 --port 3000$'
        PARTS="bridge webui" ;;
    *) echo "TWIN_PROFILE 只能是 main 或 agent" >&2; exit 2 ;;
esac
RUN="$DATA/run"
LOGS="$DATA/logs"
mkdir -p "$RUN" "$LOGS"
[ "$PROFILE" = agent ] && ENTRY="scripts/agent.sh" || ENTRY="scripts/twin.sh"

# Which WeChat this profile drives: [wechat] instance in its config.toml (shipped default if none yet).
INSTANCE="$("$ROOT/.venv/bin/python" - "$CFG_ROOT" <<'PY' 2>/dev/null || echo host
import pathlib, sys, tomllib
root = pathlib.Path(sys.argv[1])
for name in ("config.toml", "config.default.toml"):
    if (root / name).exists():
        print(tomllib.loads((root / name).read_text(encoding="utf-8")).get("wechat", {}).get("instance", "host"))
        break
else:
    print("host")
PY
)"
case "$INSTANCE" in sandbox:?*) BOX="${INSTANCE#sandbox:}"; PARTS="wechat $PARTS" ;; *) BOX="" ;; esac
WXKIT_HOME_DIR="${WXKIT_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/wxkit}"

pids() {   # pids of one component: pid file first, then any stray match
    { [ -f "$RUN/$1.pid" ] && cat "$RUN/$1.pid"; pgrep -f "$2" || true; } 2>/dev/null |
        while read -r p; do [ -n "$p" ] && kill -0 "$p" 2>/dev/null && echo "$p"; done | sort -u
}

code_time() {   # newest Python source of this repo (epoch seconds)
    find "$ROOT/src" -name '*.py' -printf '%T@\n' 2>/dev/null | sort -n | tail -1 | cut -d. -f1
}

started_at() {  # when the process started (epoch seconds)
    elapsed="$(ps -o etimes= -p "$1" 2>/dev/null | tr -d ' ')"
    [ -n "$elapsed" ] && echo $(( $(date +%s) - elapsed ))
}

stale_hint() {  # pid [quiet] — say when src/ changed after this process started
    code="$(code_time)"; born="$(started_at "$1")"
    [ -n "$code" ] && [ -n "$born" ] && [ "$code" -gt "$born" ] || return 0
    echo "  ⚠ src 改动于 $(date -d "@$code" +%H:%M)，进程 $(date -d "@$born" +%H:%M) 启动：正在跑的还是旧代码，运行 $ENTRY reload 生效"
}

api() { curl -s -m 4 "http://127.0.0.1:$BRIDGE_PORT$1" 2>/dev/null || true; }

sandbox() { "$ROOT/.venv/bin/python" -m wxkit sandbox "$1" "$BOX" 2>>"$LOGS/wechat.log"; }

wechat_line() {   # prefix — one line from `wxkit sandbox status/start` JSON on stdin
    python3 -c 'import json, sys
prefix, box = sys.argv[1], sys.argv[2]
try:
    d = json.load(sys.stdin)
except Exception:
    print(prefix + "状态读不出来（看 wechat.log）"); sys.exit()
if not d.get("running"):
    print(prefix + "没在运行"); sys.exit()
pids = " ".join(str(p) for p in d.get("wechat_pids") or [])
if d.get("logged_in"):
    account = d.get("account")
    print(f"{prefix}运行中 pid {pids}，已登录 {account}")
else:
    print(f"{prefix}运行中 pid {pids}，还没登录（记住的账号会自动点登录，手机上可能要确认；"
          f"出二维码就运行 .venv/bin/python -m wxkit login --instance sandbox:{box}）")' "$1" "$BOX"
}

start_wechat() {
    current="$(sandbox status)"
    if printf '%s' "$current" | grep -q '"running": true'; then
        printf '%s' "$current" | wechat_line "沙盒微信 $BOX：已在运行，"
        return
    fi
    echo "沙盒微信 $BOX：启动中…"
    sandbox start | wechat_line "沙盒微信 $BOX："
}

stop_wechat() {
    sandbox stop | wechat_line "沙盒微信 $BOX：" | sed 's/：没在运行$/：已停止/'
}

start_bridge() {
    if [ -n "$(pids bridge "$BRIDGE_PAT")" ]; then
        echo "微信桥：已在运行"
        # The bridge loads src/ at start: running "start" again after an edit keeps the old code.
        for p in $(pids bridge "$BRIDGE_PAT"); do stale_hint "$p"; done
        return
    fi
    if [ "$PROFILE" = agent ]; then
        nohup "$ROOT/scripts/twin-sandbox.sh" >> "$LOGS/bridge.log" 2>&1 &
    else
        nohup "$ROOT/.venv/bin/twin" api --channel wechat --port 8766 --trace >> "$LOGS/bridge.log" 2>&1 &
    fi
    echo $! > "$RUN/bridge.pid"
    echo "微信桥：启动中（pid $!，日志 ${LOGS#"$ROOT"/}/bridge.log）"
}

start_webui() {
    if [ -n "$(pids webui "$WEBUI_PAT")" ]; then echo "控制台：已在运行"; return; fi
    if ! command -v open-webui >/dev/null 2>&1; then
        echo "控制台：open-webui 没装（uv tool install --python 3.12 open-webui），跳过" >&2; return
    fi
    if [ "$PROFILE" = agent ]; then
        nohup "$ROOT/scripts/twin-sandbox.sh" webui >> "$LOGS/webui.log" 2>&1 &
    else
        mkdir -p "$ROOT/data/open-webui"
        [ -f "$BUILD/index.html" ] && export FRONTEND_BUILD_DIR="$BUILD"
        DATA_DIR="$ROOT/data/open-webui" WEBUI_AUTH=False WEBUI_NAME=Twin ENABLE_OPENAI_API=True \
        OPENAI_API_BASE_URL=http://127.0.0.1:8766/v1 OPENAI_API_KEY=twin DEFAULT_MODELS=twin \
            nohup open-webui serve --host 127.0.0.1 --port 3000 >> "$LOGS/webui.log" 2>&1 &
    fi
    echo $! > "$RUN/webui.pid"
    echo "控制台：启动中（pid $!，日志 ${LOGS#"$ROOT"/}/webui.log）"
}

start_browser() {
    if [ -n "$(pids browser "$BROWSER_PAT")" ]; then echo "浏览器容器：已在运行"; return; fi
    TWIN_CONTAINER_ENGINE="${TWIN_CONTAINER_ENGINE:-podman}" \
        nohup "$ROOT/scripts/twin-browser.sh" run >> "$LOGS/browser.log" 2>&1 &
    echo $! > "$RUN/browser.pid"
    echo "浏览器容器：启动中（pid $!，日志 ${LOGS#"$ROOT"/}/browser.log）"
}

start_search() {
    if [ -n "$(pids search "$SEARCH_PAT")" ]; then echo "搜索容器：已在运行"; return; fi
    TWIN_CONTAINER_ENGINE="${TWIN_CONTAINER_ENGINE:-podman}" \
        nohup "$ROOT/scripts/twin-search.sh" run >> "$LOGS/search.log" 2>&1 &
    echo $! > "$RUN/search.pid"
    echo "搜索容器：启动中（pid $!，SearXNG http://127.0.0.1:8772，日志 ${LOGS#"$ROOT"/}/search.log）"
}

start_brain() {
    if [ -n "$(pids brain "$BRAIN_PAT")" ]; then echo "MaiBot：已在运行"; return; fi
    if [ ! -x "$MAIBOT/.venv/bin/python" ] || [ ! -d "$MAIBOT_WS" ]; then
        echo "MaiBot：没装（$MAIBOT / $MAIBOT_WS），跳过" >&2; return
    fi
    ( cd "$MAIBOT" && exec nohup "$MAIBOT/.venv/bin/python" -m src.cli.tool run -d "$MAIBOT_WS" ) \
        >> "$LOGS/brain.log" 2>&1 &
    echo $! > "$RUN/brain.pid"
    echo "MaiBot：启动中（pid $!，WebUI http://127.0.0.1:8001，日志 ${LOGS#"$ROOT"/}/brain.log）"
}

stop_one() {   # name pattern label
    list="$(pids "$1" "$2")"
    if [ -z "$list" ]; then echo "$3：没在运行"; rm -f "$RUN/$1.pid"; return; fi
    if [ "$1" = browser ] || [ "$1" = search ]; then
        "${TWIN_CONTAINER_ENGINE:-podman}" stop -t 5 "twin-$1" >/dev/null 2>&1 || true
    fi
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

has() { case " $PARTS " in *" $1 "*) [ "$WHAT" = all ] || [ "$WHAT" = "$1" ] ;; *) return 1 ;; esac; }

status() {
    b="$(pids bridge "$BRIDGE_PAT" | tr '\n' ' ')"; w="$(pids webui "$WEBUI_PAT" | tr '\n' ' ')"
    [ "$PROFILE" = agent ] && echo "（小号 $INSTANCE）"
    if [ -n "$BOX" ]; then sandbox status | wechat_line "沙盒微信 $BOX："
    else echo "微信：主机客户端（instance=host，脚本不管它）"; fi
    if [ -n "$b" ]; then echo "微信桥：运行中 pid $b"; else echo "微信桥：没在运行"; fi
    for p in $b; do stale_hint "$p"; done
    if [ -n "$w" ]; then echo "控制台：运行中 pid $w"; else echo "控制台：没在运行"; fi
    case " $PARTS " in *" browser "*)
        r="$(pids browser "$BROWSER_PAT" | tr '\n' ' ')"
        if [ -n "$r" ]; then echo "浏览器容器：运行中 pid $r"; else echo "浏览器容器：没在运行"; fi ;;
    esac
    case " $PARTS " in *" search "*)
        s="$(pids search "$SEARCH_PAT" | tr '\n' ' ')"
        if [ -n "$s" ]; then echo "搜索容器：运行中 pid $s"; else echo "搜索容器：没在运行"; fi ;;
    esac
    case " $PARTS " in *" brain "*)
        m="$(pids brain "$BRAIN_PAT" | tr '\n' ' ')"
        if [ -n "$m" ]; then echo "MaiBot：运行中 pid $m（WebUI http://127.0.0.1:8001）"; else echo "MaiBot：没在运行"; fi ;;
    esac
    [ -n "$b" ] && api /api/status | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin)
except Exception:
    print("  （桥还在启动，几秒后再看）"); sys.exit()
ch = (d.get("channels") or [{}])[0]
print("  全局审批：" + ("开（只出草稿，你批准才发；单独设成自动的对话除外）" if d.get("dry_run") else "关（自动发）"))
print("  微信：" + ("已连接" if ch.get("ready") else "没连上（" + str(ch.get("error") or "检查微信是否登录") + "）"))'
    [ -n "$w" ] && echo "打开控制台：http://127.0.0.1:$WEBUI_PORT/twin"
    return 0
}

WHAT="${2:-all}"            # all | wechat | bridge | webui | browser | search | brain
case "$WHAT" in all|wechat|bridge|webui|browser|search|brain) ;; *) echo "第二个参数只能是 all、wechat、bridge、webui、browser、search 或 brain" >&2; exit 2 ;; esac
if [ "$WHAT" = wechat ] && [ -z "$BOX" ]; then
    echo "这个 profile 的 [wechat] instance 是 $INSTANCE，不是沙盒：脚本不管主机微信" >&2; exit 2
fi
case "${1:-status}" in
    start)   has wechat && start_wechat
             has browser && start_browser
             has search && start_search
             has brain && start_brain
             has bridge && start_bridge
             has webui && { sleep 1; start_webui; }
             sleep 4; echo; status ;;
    stop)    if has bridge; then
                 [ -n "$(pids bridge "$BRIDGE_PAT")" ] && wait_idle
                 stop_one bridge "$BRIDGE_PAT" "微信桥"
             fi
             has webui && stop_one webui "$WEBUI_PAT" "控制台"
             has browser && stop_one browser "$BROWSER_PAT" "浏览器容器"
             has search && stop_one search "$SEARCH_PAT" "搜索容器"
             has brain && stop_one brain "$BRAIN_PAT" "MaiBot"
             if [ "$WHAT" = wechat ]; then stop_wechat
             elif [ "$WHAT" = all ] && [ -n "$BOX" ]; then echo "沙盒微信 $BOX：保持运行（要停：$ENTRY stop wechat）"; fi
             true ;;
    restart) "$0" stop "$WHAT"; "$0" start "$WHAT" ;;
    reload)  # edited code: restart the bridge only, unless a part was named
             if [ $# -ge 2 ]; then "$0" restart "$WHAT"; else "$0" restart bridge; fi ;;
    status)  status ;;
    logs)    set -- "$LOGS/bridge.log" "$LOGS/webui.log"
             case " $PARTS " in *" browser "*) set -- "$@" "$LOGS/browser.log" "$LOGS/brain.log" ;; esac
             [ -n "$BOX" ] && set -- "$@" "$WXKIT_HOME_DIR/sandboxes/$BOX/run/supervisor.log"
             exec tail -n 30 -F "$@" ;;
    *)       echo "用法：[TWIN_PROFILE=agent] $0 start|reload|stop|restart|status|logs [all|wechat|bridge|webui|browser|search|brain]" >&2
             echo "  改完 src/ 代码用 reload（默认只重启微信桥）；start 不会重启已在运行的进程" >&2
             exit 2 ;;
esac
