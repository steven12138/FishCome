#!/bin/sh
# Shortcut: run scripts/twin.sh against the sandbox small-account profile (bridge + console 8768, browser 8771).
# After editing code: scripts/agent.sh reload   (restarts the bridge; "start" leaves it running).
TWIN_PROFILE=agent exec "$(dirname "$0")/twin.sh" "$@"
