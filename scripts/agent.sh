#!/bin/sh
# Shortcut: run scripts/twin.sh against the sandbox small-account profile (bridge 8768, console 3001, browser 8771).
TWIN_PROFILE=agent exec "$(dirname "$0")/twin.sh" "$@"
