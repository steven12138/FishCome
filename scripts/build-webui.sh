#!/bin/sh
# Build the Twin fork of Open WebUI's frontend.
#
#   scripts/build-webui.sh [SRC_DIR]     (default: ~/Documents/ddd/open-webui)
#
# Build the Twin fork of Open WebUI (branch `twin`: the console is developed directly in its source).
# scripts/start-webui.sh serves its build using the installed Open WebUI backend.
set -eu
SRC="${1:-$HOME/Documents/ddd/open-webui}"
if [ ! -f "$SRC/src/lib/components/twin/TwinConsole.svelte" ]; then
    echo "Open WebUI 源码目录缺少 Twin 控制台：$SRC" >&2
    exit 2
fi
cd "$SRC"
if [ ! -d node_modules ]; then
    # Open WebUI pins node <=22; newer node works for the build. Lifecycle
    # scripts are skipped (sharp/onnxruntime native builds are not needed here).
    npm ci --no-audit --no-fund --engine-strict=false --ignore-scripts
fi
npm run build
echo
echo "built: $SRC/build — restart Open WebUI (scripts/start-webui.sh) to serve it"
