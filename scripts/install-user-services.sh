#!/bin/sh
set -eu
# The owner does not want systemd services for Twin (2026-11-27). Use scripts/twin.sh start|stop|status.
echo "不再用 systemd 服务。启动/停止请用：scripts/twin.sh start | stop | status" >&2
exit 1

root="$(cd "$(dirname "$0")/.." && pwd)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
webui="$(command -v open-webui)"
build="${TWIN_WEBUI_BUILD:-$HOME/Documents/ddd/open-webui/build}"
test -x "$root/.venv/bin/twin"
test -f "$build/index.html"
mkdir -p "$unit_dir" "$root/data/open-webui"

cat > "$unit_dir/twin-bridge.service" <<EOF
[Unit]
Description=Twin WeChat bridge
StartLimitIntervalSec=0

[Service]
WorkingDirectory=$root
Environment="PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart="$root/.venv/bin/twin" api --channel wechat --port 8766
Restart=always
RestartSec=3
TimeoutStopSec=15

[Install]
WantedBy=default.target
EOF

cat > "$unit_dir/twin-webui.service" <<EOF
[Unit]
Description=Twin Open WebUI
Wants=twin-bridge.service
After=twin-bridge.service
StartLimitIntervalSec=0

[Service]
WorkingDirectory=$root
Environment="DATA_DIR=$root/data/open-webui"
Environment="FRONTEND_BUILD_DIR=$build"
Environment=WEBUI_AUTH=False WEBUI_NAME=Twin ENABLE_OPENAI_API=True
Environment=OPENAI_API_BASE_URL=http://127.0.0.1:8766/v1 OPENAI_API_KEY=twin DEFAULT_MODELS=twin
ExecStart="$webui" serve --host 127.0.0.1 --port 3000
Restart=always
RestartSec=3
TimeoutStopSec=40

[Install]
WantedBy=default.target
EOF

cat > "$unit_dir/twin-health.service" <<EOF
[Unit]
Description=Check the Twin loopback HTTP endpoints

[Service]
Type=oneshot
ExecStart="$root/.venv/bin/python" "$root/scripts/check-twin-services.py"
TimeoutStartSec=25
EOF

cat > "$unit_dir/twin-health.timer" <<EOF
[Unit]
Description=Watch Twin for unresponsive services

[Timer]
OnActiveSec=20s
OnUnitInactiveSec=20s
AccuracySec=1s

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now twin-bridge.service twin-webui.service twin-health.timer
