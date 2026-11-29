"""Loopback-only checks shared by the local HTTP surfaces.

Both the OpenAI bridge and the legacy dashboard can change what the agent does
(dry_run, takeover, injected messages), so they accept only loopback Host
headers (blocks DNS rebinding) and refuse writes whose Origin/Referer is
another site (blocks CSRF from any page open in the browser).
"""

from urllib.parse import urlsplit

LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def loopback(value: str | None) -> bool:
    """True for `127.0.0.1:8766`-style Host values or `http://localhost:3000` origins."""
    if not value:
        return False
    try:
        host = urlsplit(value if "//" in value else f"//{value}").hostname
    except ValueError:
        return False
    return host in LOOPBACK


def refuse(method: str, host: str | None, origin: str | None, referer: str | None) -> str:
    """Return a reason to refuse the request, or "" to allow it."""
    if not loopback(host):
        return "loopback host required"
    if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        if origin and not loopback(origin):
            return "cross-site request refused"
        if not origin and referer and not loopback(referer):
            return "cross-site request refused"
    return ""
