"""Which WeChat process and which account a client talks to.

Two WeChat processes can run side by side: the owner's own client ("host") and
any number of sandboxed ones started by :mod:`wxkit.sandbox`.  They run the
same binary, so the executable path alone cannot tell them apart.  Every
sandboxed process carries ``WXKIT_INSTANCE=<name>`` in its environment; the
host client is the one without it.  The account directory is taken from the
database files the process actually has open, never from "the newest folder".
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .errors import NativeError

WECHAT_EXE = Path(os.environ.get("WXKIT_WECHAT_DIR", "/opt/wechat-universal")) / "wechat"
ENV_MARK = "WXKIT_INSTANCE"
HOST_DATA_ROOT = "~/Documents/WeChat_Data/xwechat_files"
NOTIFIER_KEYS = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "wechat-universal-notify/keys"


def wxkit_home() -> Path:
    base = os.environ.get("WXKIT_HOME") or Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "wxkit"
    return Path(base).expanduser()


# ---------------------------------------------------------------------------
# Processes


def _cmd0(pid: int) -> bytes:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0]
    except OSError:
        return b""


def instance_of(pid: int) -> str | None:
    """The sandbox name of a WeChat process, or None for the host client."""
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return None
    prefix = f"{ENV_MARK}=".encode()
    for item in environ:
        if item.startswith(prefix):
            return item[len(prefix):].decode(errors="replace") or None
    return None


def wechat_processes() -> dict[int, str | None]:
    """Every main WeChat process: pid -> sandbox name (None for the host client)."""
    found: dict[int, str | None] = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit() and _cmd0(int(entry)) == str(WECHAT_EXE).encode():
            found[int(entry)] = instance_of(int(entry))
    return found


def _niri(*args: str) -> str:
    try:
        return subprocess.check_output(["niri", "msg", *args], text=True, timeout=3)
    except (OSError, subprocess.SubprocessError) as error:
        raise NativeError("niri 不可用") from error


def niri_windows() -> list[dict]:
    try:
        return json.loads(_niri("--json", "windows")) or []
    except (NativeError, json.JSONDecodeError):
        return []


def focused_window() -> tuple[int | None, str, int | None]:
    """(window id, app id, pid) of the focused window."""
    try:
        data = json.loads(_niri("--json", "focused-window")) or {}
    except (json.JSONDecodeError, NativeError):
        return None, "", None
    return data.get("id"), data.get("app_id", ""), data.get("pid")


def wechat_focused() -> bool:
    """Any WeChat window has focus (owner present on some WeChat)."""
    return focused_window()[1] == "wechat"


def starttime(pid: int) -> str:
    stat = Path(f"/proc/{pid}/stat").read_text()
    return stat[stat.rfind(")") + 2:].split()[19]


def open_storage(pid: int) -> Path | None:
    """The ``db_storage`` directory whose databases this process has open (= logged-in account)."""
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return None
    for fd in fds:
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        marker = target.find("/db_storage/")
        if marker > 0 and target.endswith(".db"):
            return Path(target[:marker + len("/db_storage")])
    return None


# ---------------------------------------------------------------------------
# Instances


@dataclass
class Instance:
    """One WeChat client: the owner's host client or a named sandbox."""

    name: str = "host"                       # "host" or the sandbox name
    data_root: Path = field(default_factory=lambda: Path(HOST_DATA_ROOT).expanduser())
    key_cache: Path = NOTIFIER_KEYS
    extra_key_caches: tuple[Path, ...] = ()

    @classmethod
    def host(cls, data_root: str | Path = HOST_DATA_ROOT) -> "Instance":
        return cls("host", Path(data_root).expanduser(), NOTIFIER_KEYS)

    @classmethod
    def sandbox(cls, name: str) -> "Instance":
        root = wxkit_home() / "sandboxes" / name
        return cls(name, root / "data/xwechat_files", root / "keys")

    @classmethod
    def parse(cls, spec: str | None, host_data_root: str | Path = HOST_DATA_ROOT) -> "Instance":
        """``"host"`` / ``""`` / ``None`` -> the owner's client; ``"sandbox:<name>"`` or ``"<name>"`` -> a sandbox."""
        spec = (spec or "host").strip()
        if spec == "host":
            return cls.host(host_data_root)
        name = spec.split(":", 1)[1] if spec.startswith("sandbox:") else spec
        if not name or "/" in name or name.startswith("."):
            raise ValueError(f"无效的微信实例名 {spec!r}")
        return cls.sandbox(name)

    @property
    def is_host(self) -> bool:
        return self.name == "host"

    @property
    def label(self) -> str:
        return "host" if self.is_host else f"sandbox:{self.name}"

    # -- process -----------------------------------------------------------
    def pids(self) -> list[int]:
        want = None if self.is_host else self.name
        return sorted(pid for pid, owner in wechat_processes().items() if owner == want)

    def pid(self) -> int:
        pids = self.pids()
        if self.is_host and len(pids) > 1:
            # Prefer the one that owns a window, like before.
            windowed = {int(w["pid"]) for w in niri_windows() if w.get("app_id") == "wechat" and w.get("pid")}
            pids = [pid for pid in pids if pid in windowed] or pids
        if len(pids) != 1:
            where = "本机微信" if self.is_host else f"沙盒微信 {self.name}"
            raise NativeError(f"需要恰好一个运行中的{where}进程，当前找到 {len(pids)} 个")
        pid = pids[0]
        try:
            # " (deleted)": the package was reinstalled under a running client (same version, e.g. a
            # pkgrel bump). The running image is still checked by its Build ID (native._build_matches).
            if str(Path(f"/proc/{pid}/exe").readlink()).removesuffix(" (deleted)") != str(WECHAT_EXE):
                raise NativeError("微信可执行文件与已验证版本不一致")
        except OSError as error:
            raise NativeError("无法读取微信进程信息") from error
        return pid

    def running(self) -> bool:
        return bool(self.pids())

    # -- account -----------------------------------------------------------
    def storage(self) -> Path:
        """The logged-in account's ``db_storage``: from the process's open files, else the newest under data_root."""
        try:
            pid = self.pid()
        except NativeError:
            pid = None
        if pid is not None:
            found = open_storage(pid)
            # Only an account under this instance's own data root counts (never another client's).
            if found is not None and found.resolve().is_relative_to(self.data_root.resolve()):
                return found
        roots = sorted(self.data_root.glob("wxid_*/db_storage"),
                       key=lambda p: (p / "session/session.db").stat().st_mtime
                       if (p / "session/session.db").exists() else 0)
        if not roots:
            raise NativeError(f"{self.data_root} 下没有找到微信 db_storage（还没登录？）")
        return roots[-1]

    def logged_in(self) -> bool:
        try:
            found = open_storage(self.pid())
        except NativeError:
            return False
        return found is not None and found.resolve().is_relative_to(self.data_root.resolve())

    @staticmethod
    def owner_of(storage: Path) -> str:
        return storage.parent.name.rsplit("_", 1)[0]

    def key_files(self) -> list[Path]:
        return [self.key_cache, *self.extra_key_caches]

    # -- windows and focus ---------------------------------------------------
    def window(self) -> dict | None:
        try:
            pid = self.pid()
        except NativeError:
            return None
        return next((w for w in niri_windows() if w.get("pid") == pid and w.get("app_id") == "wechat"), None)

    def focused(self) -> bool:
        """This client's window has focus: the owner is using it, so hands off."""
        _, app, pid = focused_window()
        if app != "wechat":
            return False
        if pid is None:
            return self.is_host
        mine = instance_of(pid)
        return mine is None if self.is_host else mine == self.name

    def restore_focus(self, before: tuple[int | None, str, int | None] | None) -> bool:
        """Undo an accidental activation of this client's window by a native selection."""
        if not before or before[0] is None or before[1] == "wechat":
            return False
        if not self.focused():
            return False
        subprocess.run(["niri", "msg", "action", "focus-window", "--id", str(before[0])],
                       check=False, timeout=3, capture_output=True)
        return True
