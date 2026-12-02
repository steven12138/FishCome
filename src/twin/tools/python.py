"""Python sandbox for the agent: bubblewrap, no home directory.

Code runs with the system interpreter, or with a persistent venv the agent can add
packages to (``install``) and wipe (``reset``). The venv starts with the usual maths and
data packages (``BASE``: sympy, numpy, scipy, …), installed in the background at startup.
Installs accept wheels only (``--only-binary=:all:``) so no package build script ever runs.

Network: with ``[agent] python_network`` the code may reach the internet. It runs in its own
network namespace from ``pasta`` (passt) with no route to the host: services on the machine's
loopback (the bridge API, the console, the browser and search containers) stay unreachable,
and only DNS is forwarded to the host's resolver. Without pasta, or with the option off,
code runs with no network at all; installing always has network (same namespace when pasta exists).
"""

import asyncio
import os
from pathlib import Path
import re
import shutil
import tempfile

ENV_DIR: Path | None = None   # set by configure(); None = system interpreter only
CFG = None                    # live config (python_network), set by configure()
BASE = ["sympy", "mpmath", "numpy", "scipy", "pandas", "matplotlib", "networkx", "pillow", "requests"]
DNS_ADDR = "169.254.0.53"     # what the sandbox thinks its nameserver is; pasta forwards it to the host's
PACKAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}(\[[A-Za-z0-9,._-]+\])?([<>=!~]=?[A-Za-z0-9.*+!-]{1,40})?$")


def configure(data_dir: Path, cfg=None):
    global ENV_DIR, CFG
    ENV_DIR = data_dir / "python-env"
    CFG = cfg


def network_on() -> bool:
    return bool(CFG is not None and getattr(CFG.agent, "python_network", False) and isolated_net())


def isolated_net() -> bool:
    return bool(shutil.which("pasta"))


def _host_dns() -> str:
    try:
        for line in Path("/etc/resolv.conf").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "nameserver":
                return parts[1]
    except OSError:
        pass
    return "127.0.0.53"


def _resolv() -> Path:
    path = (ENV_DIR.parent if ENV_DIR else Path(tempfile.gettempdir())) / "sandbox-resolv.conf"
    text = f"nameserver {DNS_ADDR}\noptions edns0\n"
    if not path.exists() or path.read_text() != text:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return path


def _pasta() -> list[str]:
    """A fresh network namespace with outbound internet only: no ports forwarded in, the gateway
    not mapped to the host, DNS forwarded to the host's resolver."""
    return ["pasta", "--config-net", "--quiet", "--no-map-gw", "-t", "none", "-u", "none", "-T", "none",
            "-U", "none", "--dns-forward", DNS_ADDR, "--dns-host", _host_dns(), "--"]


def available() -> bool:
    return bool(shutil.which("bwrap") and shutil.which("prlimit") and Path("/usr/bin/python3").exists())


def _base(network: bool = False) -> list[str]:
    isolated = network and isolated_net()
    argv = (_pasta() if isolated else []) + [
        "bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv", "--ro-bind", "/usr", "/usr"]
    if network:
        # --share-net here shares pasta's namespace (isolated) or, without pasta, the host's (install only).
        argv += ["--share-net", "--ro-bind", str(_resolv()) if isolated else "/etc/resolv.conf", "/etc/resolv.conf",
                 "--ro-bind-try", "/etc/ssl", "/etc/ssl", "--ro-bind-try", "/etc/ca-certificates",
                 "/etc/ca-certificates"]
    for directory in ("/lib", "/lib64"):
        if Path(directory).exists():
            argv += ["--ro-bind", directory, directory]
    return argv + ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]


async def _run(argv: list[str], stdin: bytes, timeout: float, limit: int = 4096) -> tuple[int, str]:
    with tempfile.TemporaryFile() as output:
        proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE, stdout=output,
                                                    stderr=asyncio.subprocess.STDOUT, env={"PATH": os.defpath})
        try:
            await asyncio.wait_for(proc.communicate(stdin), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            output.seek(0)
            return -9, output.read(limit).decode(errors="replace") + "\n[超时被终止]"
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        output.seek(0)
        return proc.returncode or 0, output.read(limit).decode(errors="replace")


def env_ready() -> bool:
    return bool(ENV_DIR and (ENV_DIR / "bin" / "python").exists())


async def ensure_env() -> Path:
    if ENV_DIR is None:
        raise ValueError("Python 环境目录未配置")
    if not env_ready():
        ENV_DIR.parent.mkdir(parents=True, exist_ok=True)
        code, out = await _run(["/usr/bin/python3", "-m", "venv", str(ENV_DIR)], b"", 120)
        if code:
            raise ValueError(f"创建 Python 环境失败: {out[:500]}")
    return ENV_DIR


async def install(packages: list[str]) -> str:
    """pip install wheels into the agent's venv (network on for this step only)."""
    if not available():
        raise ValueError("Python tool requires bubblewrap, prlimit and /usr/bin/python3")
    packages = [p.strip() for p in packages if p and p.strip()]
    if not packages or len(packages) > 12 or not all(PACKAGE.match(p) for p in packages):
        raise ValueError("包名不合法（每次 1–10 个，形如 scipy 或 numpy==2.3）")
    env = await ensure_env()
    argv = _base(network=True) + [
        "--bind", str(env), str(env), "--setenv", "PATH", f"{env}/bin:/usr/bin",
        "--setenv", "HOME", "/tmp", "--setenv", "PIP_DISABLE_PIP_VERSION_CHECK", "1",
        "--", "/usr/bin/prlimit", "--as=2147483648", "--fsize=1073741824", "--nproc=64",
        "--", f"{env}/bin/python", "-m", "pip", "install", "--only-binary=:all:", "--no-input",
        "--progress-bar", "off", *packages]
    code, out = await _run(argv, b"", 300, limit=20000)
    tail = "\n".join(out.strip().splitlines()[-8:])
    if code:
        raise ValueError(f"安装失败: {tail[-1500:]}")
    return tail


async def prepare() -> str:
    """Startup: make sure the venv has the base packages (once; again after a reset)."""
    if not available() or ENV_DIR is None:
        return ""
    marker = ENV_DIR / ".base"
    if env_ready() and marker.exists() and marker.read_text() == " ".join(BASE):
        return ""
    out = await install(BASE)
    marker.write_text(" ".join(BASE))
    return out


async def reset() -> str:
    """Throw away the agent's venv (installed packages included); the next install recreates it."""
    if ENV_DIR is not None and ENV_DIR.exists():
        shutil.rmtree(ENV_DIR)
    return "Python 环境已重置"


async def evaluate(code: str, timeout: float = 20.0) -> str:
    if not available():
        raise ValueError("Python tool requires bubblewrap, prlimit and /usr/bin/python3")
    if not code.strip() or len(code) > 20000:
        raise ValueError("Python source must contain 1 to 20000 characters")
    network = network_on()
    argv = _base(network=network)
    if env_ready():
        assert ENV_DIR is not None
        python = [f"{ENV_DIR}/bin/python", "-IB", "-"]
        argv += ["--ro-bind", str(ENV_DIR), str(ENV_DIR)]
    else:
        python = ["/usr/bin/python3", "-ISB", "-"]
    argv += ["--dir", "/work", "--chdir", "/work", "--setenv", "PATH", "/usr/bin", "--setenv", "HOME", "/work",
             "--setenv", "OPENBLAS_NUM_THREADS", "1", "--setenv", "OMP_NUM_THREADS", "1",
             "--setenv", "MPLBACKEND", "Agg",
             "/usr/bin/prlimit", "--as=1073741824", "--cpu=15", "--fsize=16777216", "--nofile=64",
             "--nproc=32", "--", *python]
    code_, text = await _run(argv, code.encode(), timeout + (20 if network else 0))
    if code_:
        raise ValueError(f"Python exit {code_}: {text[:1500]}")
    return text
