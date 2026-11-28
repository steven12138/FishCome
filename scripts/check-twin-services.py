"""Restart active Twin units after consecutive failed local HTTP probes."""

from http.client import HTTPException
import json
import os
from pathlib import Path
import subprocess
from urllib.request import build_opener, ProxyHandler

SERVICES = (
    ("twin-bridge.service", "http://127.0.0.1:8766/health", "ok"),
    ("twin-webui.service", "http://127.0.0.1:3000/health", True),
)
RESTART_AFTER = 3


def systemctl(*args, check=True):
    return subprocess.run(["systemctl", "--user", *args], check=check, timeout=5)


def healthy(url, expected):
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(url, timeout=2.5) as response:
            reply = json.load(response)
        return isinstance(reply, dict) and reply.get("status") == expected
    except (HTTPException, OSError, ValueError):
        return False


def check_service(state_dir, unit, url, expected):
    failures = state_dir / (unit + ".failures")
    if systemctl("is-active", "--quiet", unit, check=False).returncode != 0:
        failures.unlink(missing_ok=True)
        return
    if healthy(url, expected):
        if failures.exists():
            print(f"{unit}: HTTP health restored", flush=True)
            failures.unlink(missing_ok=True)
        return
    try:
        count = int(failures.read_text()) + 1
    except (FileNotFoundError, ValueError):
        count = 1
    failures.write_text(str(count))
    print(f"{unit}: HTTP health probe failed ({count}/{RESTART_AFTER})", flush=True)
    if count >= RESTART_AFTER:
        # try-restart never starts a unit the user stopped during the probe.
        systemctl("try-restart", "--no-block", unit)
        failures.unlink(missing_ok=True)


def main():
    state_dir = Path(os.environ["XDG_RUNTIME_DIR"]) / "twin-health"
    state_dir.mkdir(mode=0o700, exist_ok=True)
    failed = False
    for spec in SERVICES:
        try:
            check_service(state_dir, *spec)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"{spec[0]}: watchdog error: {error}", flush=True)
            failed = True
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
