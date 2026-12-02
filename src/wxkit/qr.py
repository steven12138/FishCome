"""The login QR code of a client that is waiting for a scan.

Primary source: the QR payload URL in the client's memory (no screen access,
works while the window is covered).  Fallback: a window screenshot through
niri, decoded with ``zbarimg``.  The payload is rendered again with
``qrencode`` (terminal text or PNG), so what you scan is always crisp.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

from .errors import NativeError
from .instance import Instance

# WeChat login payloads seen in clients: login.weixin.qq.com/l/<id>, weixin.qq.com/x/<id>
URL_RE = re.compile(rb"https?://(?:login\.weixin\.qq\.com/l/|weixin\.qq\.com/x/|login\.wx\.qq\.com/l/)[A-Za-z0-9_\-=]{6,64}")
CHUNK = 8 * 1024 * 1024
MAX_REGION = 256 * 1024 * 1024


class ScanStatus(IntEnum):
    """Same values as wechaty-puppet's ScanStatus."""
    Unknown = 0
    Cancel = 1
    Waiting = 2
    Scanned = 3
    Confirmed = 4
    Timeout = 5


@dataclass
class LoginQR:
    status: ScanStatus
    url: str = ""             # the QR payload ("qrcode" in wechaty's scan event)
    source: str = ""          # memory | screenshot
    at: float = 0.0
    button: str = ""          # no QR but the remembered-account window: "Log In" (see confirm_login)

    def ascii(self) -> str:
        return render_text(self.url) if self.url else ""

    def png(self, scale: int = 8) -> bytes:
        return render_png(self.url, scale) if self.url else b""


def memory_urls(pid: int) -> list[str]:
    """Login payload URLs in the client's anonymous memory, most frequent first."""
    counts: dict[str, int] = {}
    with open(f"/proc/{pid}/maps") as maps, open(f"/proc/{pid}/mem", "rb", buffering=0) as mem:
        for line in maps:
            parts = line.split()
            perms, path = parts[1], (parts[5] if len(parts) > 5 else "")
            if not perms.startswith("rw") or (path and not path.startswith("[")):
                continue
            start, end = (int(x, 16) for x in parts[0].split("-"))
            if end - start > MAX_REGION:
                continue
            tail, pos = b"", start
            while pos < end:
                try:
                    mem.seek(pos)
                    chunk = mem.read(min(CHUNK, end - pos))
                except OSError:
                    pos += 4096
                    tail = b""
                    continue
                if not chunk:
                    break
                for match in URL_RE.finditer(tail + chunk):
                    url = match.group(0).decode()
                    counts[url] = counts.get(url, 0) + 1
                tail = chunk[-96:]
                pos += len(chunk)
    return sorted(counts, key=counts.get, reverse=True)


def virtual_display(instance: Instance) -> str:
    """The private Xvfb a sandbox draws on, if any."""
    if instance.is_host:
        return ""
    from .sandbox import Sandbox
    return Sandbox(instance.name).state().get("x_display") or ""


def screenshot(instance: Instance, out: Path) -> Path:
    if display := virtual_display(instance):
        from .launcher import screenshot as grab
        try:
            return grab(display, out)
        except Exception as error:
            raise NativeError(f"虚拟屏幕截图失败：{error}") from error
    window = instance.window()
    if not window:
        raise NativeError("找不到这个微信实例的窗口")
    out.unlink(missing_ok=True)
    subprocess.run(["niri", "msg", "action", "screenshot-window", "--id", str(window["id"]),
                    "--write-to-disk", "true", "--path", str(out)],
                   check=False, timeout=5, capture_output=True)
    for _ in range(30):
        if out.exists() and out.stat().st_size:
            return out
        time.sleep(0.1)
    raise NativeError("窗口截图失败")


def decode_image(path: Path) -> str:
    if not shutil.which("zbarimg"):
        return ""
    run = subprocess.run(["zbarimg", "--raw", "-q", "--nodbus", str(path)],
                         capture_output=True, text=True, timeout=10)
    return run.stdout.strip().splitlines()[0] if run.returncode == 0 and run.stdout.strip() else ""


def login_qr(instance: Instance, use_screenshot: bool = False) -> LoginQR:
    """The current login state and, while waiting for a scan, the QR payload."""
    try:
        pid = instance.pid()
    except NativeError:
        return LoginQR(ScanStatus.Cancel, at=time.time())
    if instance.logged_in():
        return LoginQR(ScanStatus.Confirmed, at=time.time())
    urls = memory_urls(pid)
    if urls:
        return LoginQR(ScanStatus.Waiting, urls[0], "memory", time.time())
    # On a virtual screen a screenshot is cheap and always possible (no window manager to ask), and
    # some client states keep only the QR token (inside a protobuf), not the URL, in memory.
    if use_screenshot or virtual_display(instance):
        with tempfile.TemporaryDirectory() as directory:
            url = decode_image(screenshot(instance, Path(directory) / "window.png"))
        if url:
            return LoginQR(ScanStatus.Waiting, url, "screenshot", time.time())
    return LoginQR(ScanStatus.Unknown, at=time.time(), button=login_button(instance))


def _native(instance: Instance):
    from .native import WeChatNative
    return WeChatNative(instance)


def login_button(instance: Instance) -> str:
    """The visible "Log In" button of the remembered-account window, or ""."""
    from .native import LOGIN_LABELS
    try:
        return next((b["label"] for b in _native(instance).buttons()
                     if b["label"] in LOGIN_LABELS and b["visible"] and b["enabled"]), "")
    except (NativeError, OSError):
        return ""


def confirm_login(instance: Instance) -> str:
    """Click "Log In" for the remembered account; the phone then asks to confirm."""
    from .native import LOGIN_LABELS
    return _native(instance).click_button(LOGIN_LABELS)


def switch_account(instance: Instance) -> str:
    """Click "Switch Account" on the login window; a scannable QR code appears."""
    from .native import SWITCH_LABELS
    return _native(instance).click_button(SWITCH_LABELS)


class LoginWatcher:
    """Follows one client's login across QR refreshes (old payloads linger in memory).

    The current payload is the one that appeared most recently; a payload
    unchanged for ``expire`` seconds is reported as ``Timeout`` (click the QR
    in the window or restart the sandbox for a new one).
    """

    def __init__(self, instance: Instance, expire: float = 240.0):
        self.instance = instance
        self.expire = expire
        self.seen: dict[str, float] = {}
        self.current: LoginQR = LoginQR(ScanStatus.Unknown)

    def poll(self) -> tuple[LoginQR, bool]:
        """(state, changed since the last poll)."""
        before = (self.current.status, self.current.url)
        try:
            pid = self.instance.pid()
        except NativeError:
            self.current = LoginQR(ScanStatus.Cancel, at=time.time())
            self.seen.clear()
            return self.current, before != (self.current.status, self.current.url)
        if self.instance.logged_in():
            self.current = LoginQR(ScanStatus.Confirmed, at=time.time())
            self.seen.clear()
        else:
            now = time.time()
            urls = memory_urls(pid)
            for url in urls:
                self.seen.setdefault(url, now)
            if urls:
                url = max(urls, key=lambda u: self.seen[u])
                status = ScanStatus.Timeout if now - self.seen[url] > self.expire else ScanStatus.Waiting
                self.current = LoginQR(status, url, "memory", self.seen[url])
            elif self.current.url or self.current.status == ScanStatus.Scanned:
                # The payload vanished without a login: scanned, waiting for the phone to confirm.
                self.current = LoginQR(ScanStatus.Scanned, at=now)
            else:
                self.current = LoginQR(ScanStatus.Unknown, at=now)
        return self.current, before != (self.current.status, self.current.url)


def render_text(url: str) -> str:
    if shutil.which("qrencode"):
        run = subprocess.run(["qrencode", "-t", "ANSIUTF8", "-m", "2", url], capture_output=True, text=True)
        if run.returncode == 0:
            return run.stdout
    return url


def render_png(url: str, scale: int = 8) -> bytes:
    if not shutil.which("qrencode"):
        raise NativeError("需要 qrencode 生成二维码图片")
    run = subprocess.run(["qrencode", "-t", "PNG", "-s", str(scale), "-m", "2", "-o", "-", url], capture_output=True)
    if run.returncode:
        raise NativeError("qrencode 失败")
    return run.stdout
