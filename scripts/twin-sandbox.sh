#!/bin/sh
# Run the small-account bridge (or "webui") in the foreground. Started in the background by scripts/agent.sh.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
if [ "${1:-}" = webui ]; then
    PATH="$HOME/.local/bin:$PATH"; export PATH
    FRONTEND_BUILD_DIR="${TWIN_WEBUI_BUILD:-$HOME/Documents/ddd/open-webui/build}"
    [ -f "$FRONTEND_BUILD_DIR/index.html" ] || { echo "请先构建 Open WebUI 源码" >&2; exit 2; }
    export FRONTEND_BUILD_DIR
    export DATA_DIR="$ROOT/profiles/sandbox-agent/data/open-webui"
    export WEBUI_AUTH=False WEBUI_NAME='Twin 小号' ENABLE_OPENAI_API=True
    export OPENAI_API_BASE_URL=http://127.0.0.1:8768/v1 OPENAI_API_KEY=twin DEFAULT_MODELS=twin
    export WEBUI_SECRET_KEY_FILE="$DATA_DIR/.webui_secret_key"
    mkdir -p "$DATA_DIR"
    cd "$DATA_DIR"
    exec open-webui serve --host 127.0.0.1 --port 3001
fi
exec "$ROOT/.venv/bin/python" - "$ROOT" <<'PY'
import os
from pathlib import Path
import sys

from twin.config import load_config, load_env

root = Path(sys.argv[1])
profile = root / "profiles" / "sandbox-agent"
cfg = load_config(profile)
if (cfg.wechat.instance, cfg.wechat.source) != ("sandbox:agent", "native"):
    raise SystemExit("小号配置必须使用原生通道 sandbox:agent")
if cfg.data_dir.resolve() != profile / "data":
    raise SystemExit("小号必须使用自己的 data 目录")

# Reuse only the model credential here. (The Telegram news reader takes the app id/hash from the
# project .env itself; its login session lives in the profile's data dir, separate from the main one.)
key = "DEEPSEEK_API_KEY"
token = cfg.secret(key) or load_env(root / ".env").get(key)
if token:
    os.environ[key] = token

os.execv(sys.executable, [sys.executable, "-m", "twin", "api", "--root", str(profile),
                         "--channel", "wechat", "--host", "127.0.0.1", "--port", "8768"])
PY
