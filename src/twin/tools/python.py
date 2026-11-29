"""Python sandbox for the agent: bubblewrap, no network, no home directory.

Code runs with the system interpreter, or with a persistent venv the agent can add
packages to (``install``) and wipe (``reset``).  Installing is the only step with
network access, and it accepts wheels only (``--only-binary=:all:``) so no package
build script ever runs; the install itself also runs inside bubblewrap with just the
venv writable.
"""

import asyncio
import os
from pathlib import Path
import re
import shutil
import tempfile

ENV_DIR: Path | None = None   # set by configure(); None = system interpreter only
PACKAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}(\[[A-Za-z0-9,._-]+\])?([<>=!~]=?[A-Za-z0-9.*+!-]{1,40})?$")


def configure(data_dir: Path):
    global ENV_DIR
    ENV_DIR = data_dir / "python-env"


def available() -> bool:
    return bool(shutil.which("bwrap") and shutil.which("prlimit") and Path("/usr/bin/python3").exists())


def _base(network: bool = False) -> list[str]:
    argv = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
            "--ro-bind", "/usr", "/usr"]
    if network:
        argv += ["--share-net", "--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf",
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
    if not packages or len(packages) > 10 or not all(PACKAGE.match(p) for p in packages):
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
    argv = _base()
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
    code_, text = await _run(argv, code.encode(), timeout)
    if code_:
        raise ValueError(f"Python exit {code_}: {text[:1500]}")
    return text
