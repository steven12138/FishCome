"""Backends that drive the official Claude Code / Codex CLIs headlessly.

They use whatever login those CLIs already have (Claude / ChatGPT subscription),
without copying OAuth tokens into this program: each completion is one
`claude -p` / `codex exec` process. Slower to start than a raw API call
(a few seconds), which the rhythm layer hides inside the reply latency anyway.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path

from .base import LLMError


async def _run(argv: list[str], stdin: str, cwd: Path, timeout: float) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode()), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


class ClaudeCLI:
    """`claude -p` with no tools, no MCP, no settings, in an empty working dir."""

    def __init__(self, workdir: Path, model: str = "", effort: str = "low", timeout: float = 120.0,
                 binary: str = "claude"):
        self.name = f"claude_cli:{model or 'default'}"
        self.workdir = workdir
        self.model, self.effort, self.timeout, self.binary = model, effort, timeout, binary
        workdir.mkdir(parents=True, exist_ok=True)

    async def complete(self, system: str, prompt: str) -> str:
        argv = [
            self.binary, "-p",
            "--output-format", "json",
            "--tools", "",
            "--strict-mcp-config",
            "--setting-sources", "",
            "--no-session-persistence",
            "--system-prompt", system,
        ]
        if self.model:
            argv += ["--model", self.model]
        if self.effort:
            argv += ["--effort", self.effort]
        code, out, err = await _run(argv, prompt, self.workdir, self.timeout)
        try:
            data = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
        except json.JSONDecodeError as e:
            raise LLMError(f"claude -p returned non-JSON (exit {code}): {out[-300:]} {err[-300:]}") from e
        if code != 0 or data.get("is_error"):
            raise LLMError(f"claude -p failed (exit {code}): {data.get('result') or err[-500:]}")
        return str(data.get("result", ""))


class CodexCLI:
    """`codex exec` read-only, ephemeral; the final message is read from -o FILE."""

    def __init__(self, workdir: Path, model: str = "", effort: str = "low", timeout: float = 180.0,
                 binary: str = "codex", profile: str = "", oauth: bool = False):
        self.name = f"{'codex_oauth' if oauth else 'codex_cli'}:{model or 'default'}"
        self.oauth = oauth
        self.workdir = workdir
        self.model, self.effort, self.timeout, self.binary, self.profile = model, effort, timeout, binary, profile
        workdir.mkdir(parents=True, exist_ok=True)

    async def complete(self, system: str, prompt: str) -> str:
        return await self.complete_with_images(system, prompt, [])

    async def complete_with_images(self, system: str, prompt: str, images: list[tuple[str, Path]]) -> str:
        if self.oauth:
            code, out, err = await _run([self.binary, "login", "status"], "", self.workdir, 10)
            if code or "Logged in using ChatGPT" not in out + err:
                raise LLMError("Codex 尚未以 ChatGPT 登录。请在终端运行 codex login。")
        fd, out_path = tempfile.mkstemp(prefix="codex-last-", suffix=".txt", dir=self.workdir)
        os.close(fd)
        argv = [
            self.binary, "exec",
            "--skip-git-repo-check", "--ephemeral",
            "-s", "read-only",
            "--color", "never",
            "-o", out_path,
        ]
        if self.model:
            argv += ["-m", self.model]
        if self.effort:
            argv += ["-c", f'model_reasoning_effort="{self.effort}"']
        if self.profile:
            argv += ["-p", self.profile]
        else:
            argv.append("--ignore-user-config")
        if self.oauth:
            argv += ["-c", 'force_login_method="chatgpt"']
        for _, image in images:
            argv += ["--image", str(image)]
        argv += ["--disable", "shell_tool", "--disable", "unified_exec",
                 "--disable", "apps", "--disable", "plugins", "-c", 'web_search="disabled"']
        argv.append("-")
        stdin = f"<instructions>\n{system}\n</instructions>\n\n{prompt}\n\n遵循上面的输出格式，不要运行任何命令。"
        if images:
            stdin += "\n图片按顺序对应这些资料标签：" + "、".join(label for label, _ in images)
        try:
            code, out, err = await _run(argv, stdin, self.workdir, self.timeout)
            text = Path(out_path).read_text(encoding="utf-8").strip()
        finally:
            Path(out_path).unlink(missing_ok=True)
        if code != 0 or not text:
            raise LLMError(f"codex exec failed (exit {code}): {err[-500:]}")
        return text
