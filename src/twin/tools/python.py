import asyncio
import os
from pathlib import Path
import shutil
import tempfile


def available() -> bool:
    return bool(shutil.which("bwrap") and shutil.which("prlimit") and Path("/usr/bin/python3").exists())


async def evaluate(code: str) -> str:
    if not available():
        raise ValueError("Python tool requires bubblewrap, prlimit and /usr/bin/python3")
    if not code.strip() or len(code) > 6000:
        raise ValueError("Python source must contain 1 to 6000 characters")
    argv = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
            "--ro-bind", "/usr", "/usr"]
    for directory in ("/lib", "/lib64"):
        if Path(directory).exists():
            argv += ["--ro-bind", directory, directory]
    argv += ["--dev", "/dev", "--size", "16777216", "--tmpfs", "/tmp", "--dir", "/work",
             "--chdir", "/work", "--setenv", "PATH", "/usr/bin", "/usr/bin/prlimit",
             "--as=268435456", "--cpu=3", "--fsize=65536", "--nofile=48", "--nproc=32",
             "--", "/usr/bin/python3", "-ISB", "-"]
    with tempfile.TemporaryFile() as output:
        proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE, stdout=output,
                                                    stderr=asyncio.subprocess.STDOUT, env={"PATH": os.defpath})
        try:
            await asyncio.wait_for(proc.communicate(code.encode()), 6)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        output.seek(0)
        text = output.read(4096).decode(errors="replace")
    if proc.returncode:
        raise ValueError(f"Python exit {proc.returncode}: {text[:800]}")
    return text
