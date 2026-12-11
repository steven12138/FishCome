"""Per-API token accounting.

Every model call is recorded with the provider/model that actually answered (a fallback chain
reports the backend it used), so usage can be read per API instead of guessed. HTTP backends
report prompt/completion/cache tokens; CLI backends only count calls.

Prices are per 1M tokens (cache-hit input, cache-miss input, output), USD, and only used for a
rough estimate: they are public list prices, easy to adjust here.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import time

log = logging.getLogger(__name__)

PRICES: dict[str, tuple[float, float, float]] = {
    "deepseek-flash": (0.028, 0.28, 0.42),
    "deepseek-chat": (0.028, 0.28, 0.42),
}


# What the current call is for ("想（第 2 轮）", "写回复", …), set around a call by its caller. A call
# without one is labelled by the first line of its system prompt.
PURPOSE: contextvars.ContextVar[str] = contextvars.ContextVar("model_purpose", default="")


@contextlib.contextmanager
def doing(label: str):
    token = PURPOSE.set(label)
    try:
        yield
    finally:
        PURPOSE.reset(token)


def clip(text, most: int) -> str:
    """Head and tail of a long text: the instructions open a prompt, the actual question ends it."""
    text = text if isinstance(text, str) else str(text)
    if len(text) <= most:
        return text
    head = most // 3
    return f"{text[:head]}\n…（中间省略 {len(text) - most} 字）…\n{text[-(most - head):]}"


class MeteredLLM:
    """Wraps an LLM and writes each call's usage to the store, tagged with the answering API.
    With a `sink`, each call is also reported as it happens (the console's main-loop timeline):
    who answered, what for, how long, the tokens, and the raw output and reasoning."""

    def __init__(self, llm, store, kind: str = ""):
        self.llm = llm
        self.store = store
        self.kind = kind
        self.name = getattr(llm, "name", "llm")
        self.sink = None

    async def complete(self, system: str, prompt: str) -> str:
        return await self._call(self.llm.complete(system, prompt), system, prompt)

    async def complete_with_images(self, system: str, prompt: str, images: list) -> str:
        # The wrapper always has this method, so callers' hasattr() checks can't tell whether the
        # backend underneath sees pictures (CLI backends don't): fall back to text here.
        see = getattr(self.llm, "complete_with_images", None)
        call = see(system, prompt, images) if see else self.llm.complete(system, prompt)
        return await self._call(call, system, prompt, images=len(images) if see else 0)

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        system = next((m.get("content") for m in messages if m.get("role") == "system"), "") or ""
        last = messages[-1].get("content") if messages else ""
        if isinstance(last, list):
            last = "".join(p.get("text", "") if p.get("type") == "text" else "〈图片〉" for p in last)
        return await self._call(self.llm.chat(messages, tools), system if isinstance(system, str) else "",
                                last or "", chat=True,
                                size=sum(len(m.get("content") or "") if isinstance(m.get("content"), str) else 0
                                         for m in messages))

    async def _call(self, call, system: str, prompt: str, *, images: int = 0, chat: bool = False, size: int = 0):
        started = time.time()
        try:
            out = await call
        except Exception as error:
            self._report(system, prompt, None, started, images, chat, size, error)
            raise
        self._record()
        self._report(system, prompt, out, started, images, chat, size, None)
        return out

    def _report(self, system, prompt, out, started, images, chat, size, error):
        if self.sink is None:
            return
        try:
            usage = self.last_usage if error is None else {}
            purpose = PURPOSE.get() or next((line.strip() for line in (system or "").splitlines() if line.strip()),
                                            "")[:40]
            record = {"role": self.kind, "model": getattr(self.llm, "last_used", None) or self.name,
                      "purpose": purpose, "seconds": round(time.time() - started, 2),
                      "usage": {"prompt_tokens": usage.get("prompt_tokens"),
                                "completion_tokens": usage.get("completion_tokens"),
                                "cached_tokens": usage.get("cache_hit_tokens") or usage.get("cached_tokens")},
                      "system": clip(system or "", 3000), "input": clip(prompt or "", 6000),
                      "input_chars": size or len(system or "") + len(prompt or ""), "images": images}
            if chat and isinstance(out, dict):
                record["output"] = clip(out.get("content") or "", 8000)
                record["reasoning"] = clip(out.get("reasoning_content") or self.last_reasoning, 8000)
                record["tool_calls"] = [{"name": c["function"]["name"],
                                         "args": clip(c["function"].get("arguments") or "", 2000)}
                                        for c in out.get("tool_calls") or []]
            elif out is not None:
                record["output"] = clip(out, 8000)
                record["reasoning"] = clip(self.last_reasoning, 8000)
            if errors := getattr(self.llm, "last_errors", None):
                record["fallback_errors"] = [str(e)[:200] for e in errors[:3]]
            if error is not None:
                record["error"] = f"{type(error).__name__}: {error}"[:500]
            self.sink(record)
        except Exception:   # the log must never break a call
            log.exception("model call report failed")

    @property
    def last_usage(self) -> dict:
        return getattr(self.llm, "last_usage", {}) or {}

    @property
    def last_reasoning(self) -> str:
        return getattr(self.llm, "last_reasoning", "") or ""

    @last_reasoning.setter
    def last_reasoning(self, value: str):
        self.llm.last_reasoning = value

    def __getattr__(self, name):
        return getattr(self.llm, name)

    def _record(self):
        if self.store is None:
            return
        usage = self.last_usage
        # A fallback chain knows which backend answered; a plain backend is its own name.
        name = getattr(self.llm, "last_used", None) or self.name
        provider, _, model = str(name).partition(":")
        try:
            self.store.record_usage(provider or str(name), model,
                                    kind=self.kind,
                                    prompt=usage.get("prompt_tokens"),
                                    completion=usage.get("completion_tokens"),
                                    cache_hit=usage.get("cache_hit_tokens"),
                                    cache_miss=usage.get("cache_miss_tokens"))
        except Exception:   # accounting must never break a reply
            log.exception("usage record failed")


def estimate_usd(model: str, hit: int, miss: int, completion: int) -> float | None:
    price = PRICES.get(model)
    if price is None:
        return None
    hit_price, miss_price, out_price = price
    return (hit * hit_price + miss * miss_price + completion * out_price) / 1_000_000


def format_usage(rows: list[dict], since: float) -> str:
    """A plain-text table for the `twin usage` command."""
    days = max(1, round((time.time() - since) / 86400))
    lines = [f"近 {days} 天 token 用量（按实际答话的 API/模型）", ""]
    header = f"{'服务商/模型':<34}{'调用':>6}{'输入':>12}{'缓存命中':>11}{'未命中':>10}{'输出':>10}{'命中率':>8}{'估算':>10}"
    lines += [header, "-" * len(header)]
    total = [0, 0, 0, 0, 0]
    usd = 0.0
    priced = True
    for row in rows:
        calls, prompt, completion = row["calls"], row["prompt"], row["completion"]
        hit, miss = row["hit"], row["miss"]
        silent = row["quiet"] == calls          # a CLI backend: calls counted, tokens not reported
        if silent:
            prompt_s = hit_s = miss_s = completion_s = rate = "—"
        else:
            prompt_s, hit_s = f"{prompt:,}", f"{hit:,}"
            miss_s, completion_s = f"{miss:,}", f"{completion:,}"
            rate = f"{hit / (hit + miss):.0%}" if hit + miss else "—"
        cost = estimate_usd(row["model"], hit, miss, completion)
        if cost is None:
            cost_text = "—" if silent or not prompt else "?"
            priced = priced and (silent or not prompt)
        else:
            cost_text, usd = f"${cost:.4f}", usd + cost
        name = f"{row['provider']}/{row['model'] or '默认'}"
        lines.append(f"{name:<34}{calls:>6}{prompt_s:>12}{hit_s:>11}{miss_s:>10}{completion_s:>10}{rate:>8}{cost_text:>10}")
        total[0] += calls
        total[1] += prompt
        total[2] += hit
        total[3] += miss
        total[4] += completion
    if rows:
        rate = f"{total[2] / (total[2] + total[3]):.0%}" if total[2] + total[3] else "—"
        cost = f"${usd:.4f}" if priced and usd else ("—" if priced else "?")
        lines.append("-" * len(header))
        lines.append(f"{'合计':<34}{total[0]:>6}{total[1]:>12,}{total[2]:>11,}{total[3]:>10,}{total[4]:>10,}{rate:>8}{cost:>10}")
    else:
        lines.append("（这段时间没有模型调用）")
    quiet = [r for r in rows if r["prompt"] == 0 and r["quiet"]]
    if quiet:
        lines += ["", "注：CLI 后端（codex/claude）不上报 token，只计调用次数；— 表示没有可统计的输入。"]
    return "\n".join(lines)
