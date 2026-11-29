"""Per-API token accounting.

Every model call is recorded with the provider/model that actually answered (a fallback chain
reports the backend it used), so usage can be read per API instead of guessed. HTTP backends
report prompt/completion/cache tokens; CLI backends only count calls.

Prices are per 1M tokens (cache-hit input, cache-miss input, output), USD, and only used for a
rough estimate: they are public list prices, easy to adjust here.
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger(__name__)

PRICES: dict[str, tuple[float, float, float]] = {
    "deepseek-flash": (0.028, 0.28, 0.42),
    "deepseek-chat": (0.028, 0.28, 0.42),
}


class MeteredLLM:
    """Wraps an LLM and writes each call's usage to the store, tagged with the answering API."""

    def __init__(self, llm, store, kind: str = ""):
        self.llm = llm
        self.store = store
        self.kind = kind
        self.name = getattr(llm, "name", "llm")

    async def complete(self, system: str, prompt: str) -> str:
        text = await self.llm.complete(system, prompt)
        self._record()
        return text

    async def complete_with_images(self, system: str, prompt: str, images: list) -> str:
        # The wrapper always has this method, so callers' hasattr() checks can't tell whether the
        # backend underneath sees pictures (CLI backends don't): fall back to text here.
        see = getattr(self.llm, "complete_with_images", None)
        text = await (see(system, prompt, images) if see else self.llm.complete(system, prompt))
        self._record()
        return text

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        message = await self.llm.chat(messages, tools)
        self._record()
        return message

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
