"""What an image looks like, in a line of text the agent can read.

Tries the configured model first, then the `[llm] fallback` entries, and uses the
first one that can read images: DeepSeek / Anthropic / OpenAI-compatible APIs
directly, Codex (ChatGPT login) through `codex exec --image`.  Results are cached
by file name, which is the media md5, so a repeated sticker costs one call ever.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from pathlib import Path

import httpx

from .config import Config
from .llm.base import LLMError

log = logging.getLogger(__name__)
MAX_IMAGE_BYTES = 8 * 1024 * 1024

PROMPTS = {
    "image": ("这是微信里朋友发来的一张图片。用中文一两句话说清楚图里是什么，像人扫一眼会注意到的："
              "主体、场景、在干嘛；图里有文字就照抄关键文字（截图要写出主要内容）。不超过 120 字，不要开场白。"),
    "sticker": ("这是微信表情包（可能是几帧动图拼在一起）。用中文一句话说它表达的情绪/意思和画面，"
                "有配字就原样写出配字。不超过 40 字，不要开场白。"),
    "video": ("这是微信视频里均匀截的几帧。用中文一两句话说视频大概拍了什么。不超过 80 字，不要开场白。"),
}


def image_block(path: Path) -> dict:
    """Build an OpenAI-compatible image block without exposing the file path."""
    from PIL import Image

    with path.open("rb") as stream:
        with Image.open(stream) as image:
            mime = Image.MIME.get(image.format)
        stream.seek(0)
        raw = stream.read(MAX_IMAGE_BYTES + 1)
    if mime not in {"image/jpeg", "image/png", "image/gif", "image/webp"} or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("unsupported image or image exceeds 8 MiB")
    data = base64.b64encode(raw).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}


class Vision:
    def __init__(self, cfg: Config, cache_path: Path | None = None, timeout: float = 25.0):
        self.cfg = cfg
        self.timeout = timeout
        self.cache_path = cache_path or cfg.data_dir / "media" / "descriptions.json"
        self._cache: dict[str, str] | None = None

    API_BACKENDS = ("deepseek", "anthropic", "openai_compat")
    CLI_BACKENDS = ("codex_cli", "codex_oauth")

    def candidates(self) -> list[tuple[str, str]]:
        """(backend, model) pairs that can look at a picture, primary first."""
        llm = self.cfg.llm
        backend, _, embedded = str(llm.backend).partition(":")     # the console saves "service:model"
        found = [(backend, embedded or llm.selected_model)]
        for entry in llm.fallback:
            name, _, model = str(entry).partition(":")
            found.append((name.strip(), model.strip()))
        usable = []
        for backend, model in found:
            if backend == "openai_compat" and not (model and llm.base_url.startswith("http")):
                continue
            if backend in self.API_BACKENDS + self.CLI_BACKENDS and (backend, model) not in usable:
                usable.append((backend, model))
        return usable

    @property
    def available(self) -> bool:
        return bool(self.candidates())

    def _load(self) -> dict[str, str]:
        if self._cache is None:
            try:
                self._cache = json.loads(self.cache_path.read_text())
            except (OSError, json.JSONDecodeError):
                self._cache = {}
        return self._cache

    def cached(self, path: Path, kind: str) -> str:
        return self._load().get(f"{kind}:{path.name}", "")

    async def describe(self, path: Path, kind: str = "image", context: str = "") -> str:
        key = f"{kind}:{path.name}"
        if found := self._load().get(key):
            return found
        if not self.available:
            return ""
        prompt = PROMPTS.get(kind, PROMPTS["image"])
        if context:
            prompt += f"\n（参考：{context[:200]}）"
        try:
            block = await asyncio.to_thread(image_block, path)
        except (OSError, ValueError) as error:
            log.warning("图片读不了 %s (%s)", path.name, type(error).__name__)
            return ""
        text = ""
        for backend, model in self.candidates():
            try:
                if backend in self.CLI_BACKENDS:
                    text = await self._codex(prompt, path, backend, model)
                else:
                    text = await asyncio.wait_for(self._call(prompt, block, backend, model), self.timeout)
            except (OSError, httpx.HTTPError, KeyError, IndexError, ValueError, LLMError,
                    asyncio.TimeoutError) as error:
                log.warning("图片描述失败 %s via %s (%s: %s)", path.name, backend, type(error).__name__,
                            str(error)[:200])
                continue
            if text.strip():
                break
        text = " ".join(text.split()).strip()
        if text:
            self.put(key, text)
        return text

    def put(self, key: str, text: str):
        cache = self._load()
        if cache.get(key) == text:
            return
        cache[key] = text
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False))
            tmp.replace(self.cache_path)
        except OSError as error:
            log.warning("图片描述缓存写入失败: %s", error)

    async def _codex(self, prompt: str, path: Path, backend: str, model: str) -> str:
        from .llm.cli_backends import CodexCLI

        llm = self.cfg.llm
        if not model and backend == llm.backend:
            model = llm.selected_model
        codex = CodexCLI(self.cfg.data_dir / "llm-workdir", model, "low", max(self.timeout, 60.0),
                         oauth=backend == "codex_oauth")
        system = "你是看图的眼睛，只描述图片，不聊天、不加开场白。"
        return await codex.complete_with_images(system, prompt, [("图片", path)])

    async def _call(self, prompt: str, block: dict, backend: str, model: str) -> str:
        llm = self.cfg.llm
        if not model and backend == llm.backend:
            model = llm.selected_model
        if backend == "anthropic":
            import anthropic
            key = self.cfg.secret(llm.api_key_env)
            client = anthropic.AsyncAnthropic(api_key=key) if key else anthropic.AsyncAnthropic()
            header, data = block["image_url"]["url"].split(",", 1)
            mime = header.removeprefix("data:").removesuffix(";base64")
            response = await client.messages.create(
                model=model or "claude-opus-5-5", max_tokens=300,
                messages=[{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}},
                    {"type": "text", "text": prompt}]}])
            return "".join(block.text for block in response.content if block.type == "text")
        # A described picture needs no deliberation; thinking would eat the token budget.
        body = {"model": model, "max_tokens": 400, "reasoning_effort": "none",
                "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}, block]}]}
        if backend == "deepseek":
            model = model or llm.deepseek_model or "deepseek-flash"
            url, key = "https://api.deepseek.com", self.cfg.secret("DEEPSEEK_API_KEY")
        else:
            url, key = llm.base_url, self.cfg.secret(llm.api_key_env)
        endpoint = url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            response = await http.post(endpoint, json=body, headers=headers)
            if response.status_code == 400 and "reasoning" in response.text:
                body.pop("reasoning_effort")
                response = await http.post(endpoint, json=body, headers=headers)
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"] or ""
