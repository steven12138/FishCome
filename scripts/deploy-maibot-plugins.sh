#!/bin/sh
# Copy Twin's MaiBot plugins (integrations/maibot/*) into the MaiBot workspace.
# MaiBot refuses symlinked plugin dirs; each plugin's config.toml stays in the workspace.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WS="${TWIN_MAIBOT_WS:-$HOME/Documents/ddd/maibot-twin}"
for src in "$ROOT"/integrations/maibot/*/; do
    name="$(basename "$src")"
    dst="$WS/plugins/$name"
    [ -L "$dst" ] && rm "$dst"
    mkdir -p "$dst"
    rsync -a --delete --exclude config.toml --exclude __pycache__ --exclude data "$src" "$dst/"
    echo "已部署 $name → $dst"
done
