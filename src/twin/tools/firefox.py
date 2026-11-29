"""The owner's own Firefox logins, lent to the agent's browser.

Reads cookies.sqlite from the owner's Firefox profile (a copy, so a running Firefox is not
disturbed) and turns them into Playwright cookies for the shared Chromium context: 知乎, 小红书,
B 站 … open logged in. The owner asked for this explicitly; it hands the agent every session the
profile has.
"""

from __future__ import annotations

import configparser
import logging
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

log = logging.getLogger(__name__)
ROOTS = [Path.home() / ".mozilla/firefox", Path.home() / ".var/app/org.mozilla.firefox/.mozilla/firefox",
         Path.home() / "snap/firefox/common/.mozilla/firefox"]
SAMESITE = {0: "None", 1: "Lax", 2: "Strict"}


def profile_dir(setting: str = "") -> Path | None:
    """An explicit path, a profile name from profiles.ini, or (empty) the profile whose cookies
    changed most recently — the one actually in use."""
    if setting:
        path = Path(setting).expanduser()
        if path.is_dir():
            return path
    candidates: list[Path] = []
    for root in ROOTS:
        ini = root / "profiles.ini"
        if not ini.exists():
            continue
        parser = configparser.ConfigParser()
        parser.read(ini)
        for section in parser.sections():
            if not section.startswith("Profile"):
                continue
            rel = parser[section].get("IsRelative", "1") == "1"
            path = (root / parser[section]["Path"]) if rel else Path(parser[section]["Path"])
            if setting and parser[section].get("Name") == setting:
                return path
            candidates.append(path)
        candidates += [p for p in root.iterdir() if p.is_dir() and (p / "cookies.sqlite").exists()]
    with_cookies = [p for p in dict.fromkeys(candidates) if (p / "cookies.sqlite").exists()]

    def changed(p: Path) -> float:
        wal = p / "cookies.sqlite-wal"
        return max((p / "cookies.sqlite").stat().st_mtime, wal.stat().st_mtime if wal.exists() else 0)
    return max(with_cookies, key=changed, default=None)


def changed_at(profile: Path) -> float:
    files = [profile / "cookies.sqlite", profile / "cookies.sqlite-wal"]
    return max((f.stat().st_mtime for f in files if f.exists()), default=0.0)


def cookies(profile: Path) -> list[dict]:
    """Playwright cookie dicts from a copy of the profile's cookie store (unexpired, non-partitioned)."""
    now = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("cookies.sqlite", "cookies.sqlite-wal", "cookies.sqlite-shm"):
            if (profile / name).exists():
                shutil.copy2(profile / name, Path(tmp) / name)
        db = sqlite3.connect(Path(tmp) / "cookies.sqlite")
        try:
            rows = db.execute("SELECT name, value, host, path, expiry, isSecure, isHttpOnly, sameSite, originAttributes "
                              "FROM moz_cookies").fetchall()
        finally:
            db.close()
    out, seen = [], set()
    for name, value, host, path, expiry, secure, http_only, same_site, origin in rows:
        if not name or value is None or "partitionKey" in (origin or ""):
            continue
        expires = float(expiry or 0)
        if expires > 1e11:                    # newer Firefox stores milliseconds
            expires /= 1000
        if expires and expires < now:
            continue
        key = (name, host, path)
        if key in seen:                       # container tabs may hold the same cookie twice
            continue
        seen.add(key)
        site = SAMESITE.get(int(same_site or 0), "Lax")
        if site == "None" and not secure:
            site = "Lax"                      # Chromium refuses SameSite=None without Secure
        out.append({"name": name, "value": value, "domain": host, "path": path or "/",
                    "expires": expires if expires else -1, "httpOnly": bool(http_only),
                    "secure": bool(secure), "sameSite": site})
    return out
