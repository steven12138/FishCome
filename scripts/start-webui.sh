#!/bin/sh
# Kept for old habits: everything now goes through scripts/twin.sh (no systemd).
exec "$(dirname "$0")/twin.sh" start "$@"
