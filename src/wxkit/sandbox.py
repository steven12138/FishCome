"""Long-running sandboxed WeChat clients, managed apart from any bot.

A sandbox is a second WeChat (own account, own data) with its own data folder, its
own bind list and, by default, its own D-Bus session bus (no tray icon and no
desktop notifications leaking into the host session).  It starts through the AUR
launcher, wxkit's own bubblewrap command, or directly inside a container
(:mod:`wxkit.launcher`), and draws either on the desktop or on a private virtual
screen (Xvfb) that can be watched and used over VNC / noVNC in a browser.

``start`` spawns a detached supervisor that owns the client for its whole
life; bots and bridges only *attach* to it by instance name, so restarting a
bot never restarts WeChat.  The supervisor also holds a breakpoint on
SQLCipher's key derivation from client start until the login has opened every
database (see :class:`wxkit.keys.KeyTrap`), which is the only moment the keys
exist in memory.

Directory map (host path -> inside the sandbox)::

    <root>/data/home            -> $HOME            (client settings, .xwechat, kvcomm keys)
    <root>/data/xwechat_files   -> same path        (account data: db_storage, msg/attach, files)
    <root>/share                -> same path, rw    (exchange folder: files to send, saved downloads)
    extra binds (config.json)   -> same path        (only what you list; nothing else of $HOME)

``<root>`` is ``$WXKIT_HOME/sandboxes/<name>`` (default ``~/.local/share/wxkit``).
The host client's own ``~/.config/wechat-universal/binds.list`` is *not* used.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import NativeError
from .instance import Instance, open_storage, wxkit_home

log = logging.getLogger(__name__)



@dataclass
class SandboxConfig:
    dbus: str = "private"                         # private | host
    binds: list[str] = field(default_factory=list)  # extra host paths visible inside (same path)
    ime: str = "none"                             # none | fcitx | ibus (needs dbus=host)
    display: str = "auto"                         # auto | host | virtual (private Xvfb)
    launcher: str = "auto"                        # auto | system | bwrap | direct (see wxkit.launcher)
    screen: str = "1280x860"                      # virtual screen size
    vnc_port: int = 0                             # virtual screen over VNC (x11vnc); 0 = off
    novnc_port: int = 0                           # ... and in the browser (noVNC); 0 = off
    vnc_listen: str = "127.0.0.1"                 # where VNC/noVNC listen (0.0.0.0 inside a container)


class Sandbox:
    def __init__(self, name: str = "agent"):
        if not name or "/" in name or name.startswith(".") or name == "host":
            raise ValueError(f"无效的沙盒名 {name!r}")
        self.name = name
        self.root = wxkit_home() / "sandboxes" / name
        self.instance = Instance.sandbox(name)

    # -- paths -------------------------------------------------------------
    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def share(self) -> Path:
        return self.root / "share"

    @property
    def run_dir(self) -> Path:
        return self.root / "run"

    @property
    def state_path(self) -> Path:
        return self.run_dir / "state.json"

    @property
    def log_path(self) -> Path:
        return self.run_dir / "supervisor.log"

    @property
    def bus(self) -> Path:
        return self.run_dir / "bus"

    # Activatable services the private bus must not start. WeChat asking the portal over this bus
    # brought up a second xdg-desktop-portal that can't place a bwrap'd, non-flatpak client and
    # spun one core at 100% for hours; without the portal, Qt falls back to its own dialogs.
    BUS_HIDDEN = ("org.freedesktop.portal.", "org.freedesktop.impl.portal.")

    def _bus_config(self) -> Path:
        """A session-bus config like the system's, but activating only from a filtered copy of
        the standard service dirs (rebuilt each start, so newly installed services show up)."""
        services = self.run_dir / "dbus-services"
        services.mkdir(parents=True, exist_ok=True)
        for old in services.iterdir():
            old.unlink()
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        dirs = [data_home] + [Path(d) for d in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":") if d]
        for base in dirs:
            src = base / "dbus-1" / "services"
            if not src.is_dir():
                continue
            for f in src.glob("*.service"):
                target = services / f.name
                if not f.name.startswith(self.BUS_HIDDEN) and not target.exists():
                    target.symlink_to(f)
        config = self.run_dir / "dbus-session.conf"
        config.write_text(f"""<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <keep_umask/>
  <listen>unix:path={self.bus}</listen>
  <auth>EXTERNAL</auth>
  <servicedir>{services}</servicedir>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
""", encoding="utf-8")
        return config

    def config(self) -> SandboxConfig:
        try:
            raw = json.loads((self.root / "config.json").read_text())
        except (OSError, json.JSONDecodeError):
            raw = {}
        known = SandboxConfig.__dataclass_fields__
        return SandboxConfig(**{k: v for k, v in raw.items() if k in known})

    def save_config(self, config: SandboxConfig):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "config.json").write_text(json.dumps(asdict(config), ensure_ascii=False, indent=2))

    def prepare(self) -> SandboxConfig:
        for path in (self.data / "home", self.data / "xwechat_files", self.share, self.run_dir):
            path.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        config = self.config()
        if not (self.root / "config.json").exists():
            self.save_config(config)
        binds = [str(self.share)]
        for raw in config.binds:
            path = Path(raw).expanduser().resolve()
            if path.exists():
                binds.append(str(path))
        (self.root / "binds.list").write_text("".join(f"{b}\n" for b in binds))
        return config

    # -- state ---------------------------------------------------------------
    def state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_state(self, **values):
        state = {**self.state(), **values, "updated": time.time()}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
        tmp.replace(self.state_path)

    def supervisor_pid(self) -> int | None:
        pid = self.state().get("supervisor_pid")
        if not isinstance(pid, int):
            return None
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return None
        return pid if b"wxkit" in cmd and b"supervise" in cmd and self.name.encode() in cmd else None

    def status(self) -> dict:
        state = self.state()
        pids = self.instance.pids()
        storage = open_storage(pids[0]) if len(pids) == 1 else None
        return {
            "name": self.name, "instance": self.instance.label, "root": str(self.root),
            "supervisor": self.supervisor_pid(), "wechat_pids": pids,
            "running": bool(pids), "logged_in": storage is not None,
            "account": Instance.owner_of(storage) if storage else None,
            "keys": state.get("keys", {}), "share": str(self.share),
            "dbus": self.config().dbus, "started": state.get("started"),
            "display": state.get("display"), "x_display": state.get("x_display"),
            "launcher": state.get("launcher"), "vnc_port": state.get("vnc_port") or 0,
            "novnc_port": state.get("novnc_port") or 0, "screen_notes": state.get("screen_notes") or [],
        }

    # -- control (any process) ---------------------------------------------------
    def start(self, wait: float = 20.0) -> dict:
        """Start the supervisor (and WeChat) unless it already runs. Idempotent."""
        if self.supervisor_pid() or self.instance.running():
            return self.status()
        self.prepare()
        package_parent = str(Path(__file__).resolve().parent.parent)
        env = {**os.environ, "PYTHONPATH": package_parent + os.pathsep + os.environ.get("PYTHONPATH", "")}
        with open(self.log_path, "ab") as out:
            subprocess.Popen([sys.executable, "-m", "wxkit", "sandbox", "supervise", self.name],
                             stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True, cwd=self.root, env=env)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if self.instance.running():
                break
            time.sleep(0.5)
        return self.status()

    def stop(self, wait: float = 15.0) -> dict:
        pid = self.supervisor_pid()
        targets = [pid] if pid else self.instance.pids()
        for target in targets:
            try:
                os.kill(target, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and (self.instance.running() or self.supervisor_pid()):
            time.sleep(0.5)
        for target in self.instance.pids():
            try:
                os.kill(target, signal.SIGKILL)
            except OSError:
                pass
        return self.status()

    # -- supervisor (runs detached) --------------------------------------------
    def supervise(self, key_seconds: float = 300.0):
        config = self.prepare()
        lock = open(self.run_dir / "supervisor.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log.error("沙盒 %s 已有 supervisor 在运行", self.name)
            return 1
        if self.instance.running():
            log.error("沙盒 %s 的微信已经在运行（没有 supervisor）", self.name)
            return 1
        env = dict(os.environ)
        for name in ("WECHAT_MULTIPLE_INSTANCE", "WECHAT_CUSTOM_BINDS", "WECHAT_NO_CALLOUT"):
            env.pop(name, None)
        env.update({
            "WXKIT_INSTANCE": self.name,
            "WECHAT_DATA_DIR": str(self.data),
            "WECHAT_CUSTOM_BINDS_CONFIG": str(self.root / "binds.list"),
            "WECHAT_IME_WORKAROUND": config.ime,
        })
        bus = None
        if config.dbus == "private":
            self.bus.unlink(missing_ok=True)
            bus = subprocess.Popen(["dbus-daemon", f"--config-file={self._bus_config()}", "--nofork", "--nopidfile",
                                    f"--address=unix:path={self.bus}"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=False)
            for _ in range(50):
                if self.bus.exists():
                    break
                time.sleep(0.1)
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={self.bus}"
        from . import launcher as launchers
        display = launchers.pick_display(config.display, env)
        kind = launchers.pick_launcher(config.launcher, display)
        screen = None
        if display == "virtual":
            screen = launchers.VirtualScreen(config.screen, config.vnc_port, config.novnc_port, config.vnc_listen)
            try:
                screen.start()
            except Exception:
                if bus:
                    bus.terminate()
                raise
        env = launchers.environment(env, display=display, x_display=screen.display if screen else None,
                                    ime=config.ime)
        binds = [line for line in (self.root / "binds.list").read_text().splitlines() if line.strip()]

        def launch():
            argv, child_env = launchers.command(kind, data=self.data, binds=binds, env=env, display=display,
                                                ime=config.ime, binds_config=self.root / "binds.list")
            return subprocess.Popen(argv, env=child_env, stdin=subprocess.DEVNULL, cwd=str(self.data / "home"))

        try:
            launcher = launch()
        except Exception:
            if screen:
                screen.stop()
            if bus:
                bus.terminate()
            raise
        self._write_state(supervisor_pid=os.getpid(), launcher_pid=launcher.pid, started=time.time(),
                          dbus=config.dbus, keys={}, account=None, logged_in=False,
                          display=display, launcher=kind, x_display=screen.display if screen else None,
                          vnc_port=(config.vnc_port if screen else 0), novnc_port=(config.novnc_port if screen else 0),
                          screen_notes=screen.notes if screen else [])
        log.info("沙盒 %s 显示：%s%s，启动方式：%s", self.name, display,
                 f"（{screen.display}）" if screen else "", kind)
        log.info("沙盒 %s 已启动 launcher=%s", self.name, launcher.pid)

        stopping = threading.Event()

        def on_term(*_):
            stopping.set()
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)

        # Keys exist only while the databases are opened (login): hold the trap from the start.
        self._login_at = 0.0
        key_thread = threading.Thread(target=self._trap_keys, args=(stopping, key_seconds), daemon=True)
        key_thread.start()
        account = None
        launched_at = time.time()
        clicked_at = 0.0
        restarts: list[float] = []
        try:
            while not stopping.is_set():
                if launcher.poll() is not None:
                    # WeChat went away without being asked to (a crash): bring it back, with backoff,
                    # but never loop forever on a client that keeps crashing.
                    now = time.time()
                    restarts = [t for t in restarts if t > now - 3600]
                    if len(restarts) >= 5:
                        log.error("沙盒 %s 的微信一小时内崩溃 %d 次，不再自动重启", self.name, len(restarts))
                        break
                    delay = (10, 30, 60, 120, 300)[len(restarts)]
                    log.warning("沙盒 %s 的微信退出了（code %s），%d 秒后自动重启", self.name, launcher.returncode, delay)
                    self._write_state(wechat_pid=None, account=None, logged_in=False, crashed=now)
                    if stopping.wait(delay):
                        break
                    restarts.append(time.time())
                    account = None
                    launcher = launch()
                    launched_at = time.time()
                    self._write_state(launcher_pid=launcher.pid, restarted=launched_at, restarts=len(restarts))
                    log.info("沙盒 %s 已重启 launcher=%s", self.name, launcher.pid)
                    if not key_thread.is_alive():
                        key_thread = threading.Thread(target=self._trap_keys, args=(stopping, key_seconds),
                                                      daemon=True)
                        key_thread.start()
                    continue
                pids = self.instance.pids()
                storage = open_storage(pids[0]) if len(pids) == 1 else None
                now_account = Instance.owner_of(storage) if storage else None
                if now_account != account:
                    account = now_account
                    self._write_state(wechat_pid=pids[0] if pids else None, account=account,
                                      logged_in=bool(account))
                    log.info("沙盒 %s 账号：%s", self.name, account or "未登录")
                    self._login_at = time.time() if account else 0.0
                    if not account and not key_thread.is_alive():
                        # Logged out: arm the trap again for whoever logs in next.
                        key_thread = threading.Thread(target=self._trap_keys, args=(stopping, key_seconds),
                                                      daemon=True)
                        key_thread.start()
                if (not account and len(pids) == 1 and time.time() - launched_at > 6
                        and time.time() - clicked_at > 30):
                    clicked_at = time.time()
                    self._auto_login()
                stopping.wait(2.0)
        finally:
            if launcher.poll() is None:
                for pid in self.instance.pids():
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                try:
                    launcher.wait(10)
                except subprocess.TimeoutExpired:
                    launcher.kill()
            if bus:
                bus.terminate()
            if screen:
                screen.stop()
            self._write_state(supervisor_pid=None, wechat_pid=None, logged_in=False, stopped=time.time(),
                              x_display=None)
            log.info("沙盒 %s 已停止", self.name)
        return 0

    def _auto_login(self):
        """The remembered-account window shows "Log In": click it like a person would
        (the phone may still be asked to confirm). A QR window is left alone."""
        try:
            from .qr import confirm_login, login_button
            label = login_button(self.instance)
            if not label:
                return
            result = confirm_login(self.instance)
            log.info("沙盒 %s 自动点了登录按钮「%s」：%s", self.name, label, result)
            self._write_state(auto_login=time.time(), auto_login_result=str(result)[:200])
        except Exception as error:   # never let a UI hiccup take the supervisor down
            log.warning("沙盒 %s 自动点登录失败：%s", self.name, error)

    def _trap_keys(self, stopping: threading.Event, seconds: float):
        """Hold the SQLCipher derive breakpoint until the account has all needed keys."""
        from .keys import KeyTrap, missing

        def lacking_now():
            try:
                return missing(self.instance)
            except (NativeError, OSError):
                return None
        while not stopping.is_set() and not self.instance.pids():
            stopping.wait(0.5)
        stopping.wait(3.0)                         # let the client finish starting
        if stopping.is_set() or (self.instance.logged_in() and lacking_now() == []):
            return
        trap = KeyTrap(self.instance)
        try:
            trap.start()
        except NativeError as error:
            log.warning("沙盒 %s 密钥断点挂不上：%s", self.name, error)
            return
        log.info("沙盒 %s 密钥断点已挂上，等待登录", self.name)
        try:
            while not stopping.is_set() and self.instance.pids():
                stopping.wait(1.0)
                if not self._login_at:
                    continue
                lacking = lacking_now()
                if lacking is not None:
                    self._write_state(keys={"missing": lacking})
                if lacking == []:
                    stopping.wait(3.0)             # the message databases open right after
                    break
                if time.time() - self._login_at > seconds:
                    break
        finally:
            trap.stop()
        lacking = lacking_now()
        self._write_state(keys={"missing": lacking})
        if lacking:
            log.warning("沙盒 %s 缺少密钥 %s：重启沙盒并重新登录一次（wxkit sandbox restart %s）",
                        self.name, lacking, self.name)
        else:
            log.info("沙盒 %s 密钥齐全，密钥断点已脱开", self.name)


def sandboxes() -> list[str]:
    root = wxkit_home() / "sandboxes"
    return sorted(p.name for p in root.iterdir() if p.is_dir()) if root.exists() else []
