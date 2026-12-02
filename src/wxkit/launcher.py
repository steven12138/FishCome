"""Starting a sandboxed WeChat client without the AUR launcher, with a real or a virtual screen.

Launchers (``SandboxConfig.launcher``):

- ``system``: ``/usr/bin/wechat-universal`` from the AUR package (what a desktop Arch install used).
- ``bwrap``: our own bubblewrap command, modelled on that launcher, but every host-specific bind
  (GPU, PulseAudio, fonts, Wayland, X11) is optional — it starts on a headless Debian server too.
- ``direct``: no bubblewrap. Inside a container the container is the sandbox (and nested user
  namespaces are usually not allowed there).
- ``auto``: ``direct`` in a container; else ``system`` when it exists and the client draws on the
  desktop; else ``bwrap``.

Screens (``SandboxConfig.display``):

- ``host``: the desktop's Wayland/X11 session, the window shows like any other app.
- ``virtual``: a private Xvfb. Nothing shows on a desktop; optionally exported over VNC (x11vnc) and
  in the browser (noVNC through websockify) for debugging or a manual fix.
- ``auto``: ``virtual`` in a container or when there is no desktop session, else ``host``.

The client is installed at ``WXKIT_WECHAT_DIR`` (default /opt/wechat-universal) with its two
fixups (lsb-release, license shim) under ``WXKIT_WECHAT_EXTRA`` (default /usr/lib/wechat-universal);
``scripts/pack-wechat.sh`` packs exactly that layout.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)

WECHAT_DIR = Path(os.environ.get("WXKIT_WECHAT_DIR", "/opt/wechat-universal"))
EXTRA_DIR = Path(os.environ.get("WXKIT_WECHAT_EXTRA", "/usr/lib/wechat-universal"))
SYSTEM_LAUNCHER = Path("/usr/bin/wechat-universal")
NOVNC_WEB = next((p for p in (Path("/usr/share/novnc"), Path("/usr/share/webapps/novnc")) if p.exists()),
                 Path("/usr/share/novnc"))


def in_container() -> bool:
    return bool(os.environ.get("WXKIT_CONTAINER") or Path("/run/.containerenv").exists()
                or Path("/.dockerenv").exists())


def has_desktop(env: dict) -> bool:
    return bool(env.get("WAYLAND_DISPLAY") or env.get("DISPLAY"))


def pick_display(choice: str, env: dict) -> str:
    if choice in ("host", "virtual"):
        return choice
    if in_container():
        return "virtual"
    # No desktop session: a virtual screen, if Xvfb is there (else try the host as before).
    return "virtual" if not has_desktop(env) and shutil.which("Xvfb") else "host"


def pick_launcher(choice: str, display: str) -> str:
    if choice in ("system", "bwrap", "direct"):
        return choice
    if in_container():
        return "direct"
    if SYSTEM_LAUNCHER.exists() and display == "host":
        return "system"
    return "bwrap"


# -- virtual screen -------------------------------------------------------------------------------
class VirtualScreen:
    """Xvfb for the sandbox; VNC processes are started only for a console session."""

    def __init__(self, size: str = "1280x860", vnc_port: int = 0, novnc_port: int = 0, listen: str = "127.0.0.1"):
        self.size, self.vnc_port, self.novnc_port, self.listen = size, vnc_port, novnc_port, listen
        self.number: int | None = None
        self.procs: list[subprocess.Popen] = []
        self.notes: list[str] = []

    @property
    def display(self) -> str:
        return f":{self.number}"

    def _free_number(self) -> int:
        for number in range(90, 140):
            if not Path(f"/tmp/.X{number}-lock").exists() and not Path(f"/tmp/.X11-unix/X{number}").exists():
                return number
        raise RuntimeError("没有空闲的 X 显示号")

    def start(self) -> str:
        if not shutil.which("Xvfb"):
            raise RuntimeError("虚拟显示需要 Xvfb（Debian: apt install xvfb）")
        self.number = self._free_number()
        xvfb = subprocess.Popen(["Xvfb", self.display, "-screen", "0", f"{self.size}x24", "-nolisten", "tcp",
                                 "-noreset"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        self.procs.append(xvfb)
        for _ in range(100):
            if Path(f"/tmp/.X11-unix/X{self.number}").exists():
                break
            if xvfb.poll() is not None:
                raise RuntimeError(f"Xvfb 起不来（退出码 {xvfb.returncode}）")
            time.sleep(0.1)
        if shutil.which("openbox"):
            # A window manager gives dialogs a sane place and lets you move windows over VNC.
            self.procs.append(subprocess.Popen(["openbox"], env={**os.environ, "DISPLAY": self.display},
                                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL))
        return self.display

    def start_vnc(self):
        if not shutil.which("x11vnc"):
            raise RuntimeError("没装 x11vnc")
        argv = ["x11vnc", "-display", self.display, "-forever", "-shared", "-quiet", "-noxdamage",
                "-rfbport", str(self.vnc_port), "-listen", self.listen]
        password = os.environ.get("WXKIT_VNC_PASSWORD", "")
        if password:
            argv += ["-passwd", password]
        else:
            argv += ["-nopw"]
        self.procs.append(subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))
        if self.novnc_port:
            if not shutil.which("websockify") or not NOVNC_WEB.exists():
                self.stop_vnc()
                raise RuntimeError("没装 novnc/websockify")
            self.procs.append(subprocess.Popen(
                ["websockify", "--web", str(NOVNC_WEB), f"{self.listen}:{self.novnc_port}",
                 f"127.0.0.1:{self.vnc_port}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        time.sleep(0.2)
        if any(proc.poll() is not None for proc in self.procs):
            self.stop_vnc()
            raise RuntimeError("VNC 没能启动（端口可能被占用）")

    def stop_vnc(self):
        for proc in reversed(self.procs):
            if proc.poll() is None:
                proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.procs.clear()

    def stop(self):
        self.stop_vnc()


def screenshot(display: str, out: Path) -> Path:
    """The whole virtual screen as PNG (ImageMagick `import`)."""
    if not shutil.which("import"):
        raise RuntimeError("截屏需要 ImageMagick（import）")
    subprocess.run(["import", "-display", display, "-window", "root", str(out)], check=True, timeout=15,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return out


# -- the client command ------------------------------------------------------------------------------
def environment(base: dict, *, display: str, x_display: str | None, ime: str) -> dict:
    env = dict(base)
    if display == "virtual":
        env.pop("WAYLAND_DISPLAY", None)
        env.pop("XAUTHORITY", None)
        env["DISPLAY"] = x_display or ":99"
        env["QT_QPA_PLATFORM"] = "xcb"
    elif "QT_QPA_PLATFORM" not in env:
        socket = _wayland_socket(env)
        env["QT_QPA_PLATFORM"] = "wayland" if socket and socket.exists() else "xcb"
    env["QT_AUTO_SCREEN_SCALE_FACTOR"] = "1"
    if ime == "fcitx":
        env.update(QT_IM_MODULE="fcitx", GTK_IM_MODULE="fcitx")
    elif ime == "ibus":
        env.update(QT_IM_MODULE="ibus", GTK_IM_MODULE="ibus", IBUS_USE_PORTAL="1")
    return env


def _wayland_socket(env: dict) -> Path | None:
    name = env.get("WAYLAND_DISPLAY")
    if not name:
        return None
    path = Path(name)
    return path if path.is_absolute() else Path(env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / name


def _bus_path(env: dict) -> str:
    address = env.get("DBUS_SESSION_BUS_ADDRESS", "")
    for part in address.removeprefix("unix:").split(","):
        if part.startswith("path="):
            return part[5:]
    return ""


def prepare_home(data: Path) -> tuple[Path, Path]:
    home, files = data / "home", data / "xwechat_files"
    files.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    link = home / "xwechat_files"
    if link.is_symlink() or not link.exists():
        if link.is_symlink() and Path(os.readlink(link)) == files:
            pass
        else:
            link.unlink(missing_ok=True)
            link.symlink_to(files)
    return home, files


def command(kind: str, *, data: Path, binds: list[str], env: dict, display: str, ime: str,
            binds_config: Path) -> tuple[list[str], dict]:
    """(argv, env) to start the client with launcher `kind`."""
    exe = WECHAT_DIR / "wechat"
    if kind == "system":
        return [str(SYSTEM_LAUNCHER), "--data", str(data), "--no-callout",
                "--binds-config", str(binds_config), "--ime", ime], env
    home, files = prepare_home(data)
    if kind == "direct":
        _install_fixups_direct()
        return [str(exe)], {**env, "HOME": str(home)}
    if not shutil.which("bwrap"):
        raise RuntimeError("bwrap 启动器需要 bubblewrap（Debian: apt install bubblewrap）")
    user_home = env.get("HOME") or str(Path.home())
    runtime = env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    argv = ["bwrap", "--unshare-user-try", "--unshare-pid", "--unshare-uts", "--unshare-cgroup-try",
            "--cap-drop", "ALL", "--die-with-parent", "--ro-bind", "/usr", "/usr"]
    for top in ("bin", "sbin", "lib", "lib64", "lib32"):
        path = Path("/" + top)
        if path.is_symlink():
            argv += ["--symlink", os.readlink(path), str(path)]
        elif path.is_dir():
            argv += ["--ro-bind", str(path), str(path)]
    lsblk = shutil.which("lsblk")
    if lsblk:
        argv += ["--ro-bind", shutil.which("true") or "/usr/bin/true", lsblk]   # the client probes disks
    argv += ["--dev", "/dev", "--dev-bind-try", "/dev/dri", "/dev/dri", "--tmpfs", "/dev/shm"]
    for node in sorted(Path("/dev").glob("nvidia*")) + sorted(Path("/dev").glob("video[0-9]*")):
        argv += ["--dev-bind", str(node), str(node)]
    argv += ["--proc", "/proc"]
    for item in ("machine-id", "passwd", "group", "nsswitch.conf", "resolv.conf", "localtime", "hosts"):
        argv += ["--ro-bind-try", f"/etc/{item}", f"/etc/{item}"]
    argv += ["--ro-bind-try", "/etc/fonts", "/etc/fonts", "--ro-bind-try", "/etc/ssl", "/etc/ssl",
             "--ro-bind-try", "/etc/ca-certificates", "/etc/ca-certificates"]
    argv += ["--dir", "/sys/dev", "--ro-bind-try", "/sys/dev/char", "/sys/dev/char",
             "--ro-bind-try", "/sys/devices", "/sys/devices"]
    argv += ["--tmpfs", "/tmp", "--ro-bind-try", "/tmp/.X11-unix", "/tmp/.X11-unix"]
    argv += ["--ro-bind", str(WECHAT_DIR), str(WECHAT_DIR)]
    argv += ["--ro-bind-try", str(EXTRA_DIR / "usr/lib/license"), "/usr/lib/license",
             "--ro-bind-try", str(EXTRA_DIR / "etc/lsb-release"), "/etc/lsb-release"]
    argv += ["--bind", str(home), user_home, "--bind", str(files), str(files)]
    for item in (".fontconfig", ".fonts", ".config/fontconfig", ".local/share/fonts", ".icons",
                 ".local/share/icons"):
        argv += ["--ro-bind-try", str(Path(user_home) / item), str(Path(user_home) / item)]
    argv += ["--dev-bind-try", "/run/dbus", "/run/dbus", "--ro-bind-try", "/run/systemd/userdb",
             "/run/systemd/userdb", "--ro-bind-try", f"{runtime}/pulse", f"{runtime}/pulse"]
    if env.get("XAUTHORITY"):
        argv += ["--ro-bind-try", env["XAUTHORITY"], env["XAUTHORITY"]]
    if bus := _bus_path(env):
        argv += ["--ro-bind-try", bus, bus]
    if display == "host" and (socket := _wayland_socket(env)) and socket.exists():
        argv += ["--ro-bind-try", str(socket), str(socket)]
    for bind in binds:
        argv += ["--bind", bind, bind]
    return argv + [str(exe)], {**env, "HOME": user_home}


def _install_fixups_direct():
    """No bubblewrap to bind them: in a container the image puts the fixups in place itself
    (deploy/Containerfile). On a host, direct mode only works if they are already there."""
    if not Path("/usr/lib/license/libuosdevicea.so").exists():
        log.warning("direct 模式：/usr/lib/license/libuosdevicea.so 不在，微信可能拒绝启动")
