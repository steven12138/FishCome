"""Holdout evaluation: how close are the agent's replies to what the owner really said?

For each held-out moment (a burst from the other person followed by the owner's
own reply) the agent is replayed with only the history *before* that moment:
messages from every chat up to that time are copied into a scratch in-memory
store, so the per-contact style, the global baseline and the retrieved examples
contain no future data, and relationship memory / corrections (built from the
whole transcript) are left out. The real decide → express pipeline then runs and
the result is compared with the owner's actual reply.

Metrics per moment:

* replied        – the agent chose to speak (the owner did)
* chars          – total characters, agent vs owner
* bubbles        – number of chat bubbles
* ending_match   – same ending punctuation class on the last bubble
* bigram_f1      – character-bigram F1 against the owner's reply (lexical overlap)
* latency        – sampled reply delay vs the owner's real delay (log2 ratio)

`--ablate` also runs each moment without style/examples to show what the
style memory contributes. Results stay local (printed, and saved under data/).
"""

from __future__ import annotations

import json
import math
import random
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from statistics import mean, median

from .agent import Agent, Decision
from .config import Config
from .events import Message
from .memory.store import Store
from .memory.style import BURST_GAP, Style
from .rhythm import Rhythm

SILENT = {"listen", "wait"}
ENDINGS = {"。": "period", ".": "period", "？": "question", "?": "question",
           "！": "exclaim", "!": "exclaim", "~": "tilde", "～": "tilde", "…": "ellipsis"}


def _ending(text: str) -> str:
    return ENDINGS.get(text.strip()[-1:], "none") if text.strip() else "none"


def _bigrams(text: str) -> Counter[str]:
    s = "".join(text.split())
    return Counter(s[i:i + 2] for i in range(len(s) - 1)) if len(s) > 1 else Counter(s)


def bigram_f1(guess: str, truth: str) -> float:
    a, b = _bigrams(guess), _bigrams(truth)
    if not a or not b:
        return 0.0
    overlap = sum((a & b).values())
    if not overlap:
        return 0.0
    p, r = overlap / sum(a.values()), overlap / sum(b.values())
    return 2 * p * r / (p + r)


@dataclass
class Moment:
    key: tuple[str, str]
    incoming: list[Message]
    reply: list[Message]
    latency: float

    @property
    def ts(self) -> float:
        return self.incoming[0].ts


@dataclass
class Result:
    chat: str
    incoming: str
    owner: list[str]
    agent: list[str]
    action: str
    replied: bool
    chars: tuple[int, int]
    bubbles: tuple[int, int]
    ending_match: bool | None
    bigram_f1: float | None
    latency: tuple[float, float]
    variant: str = "style"
    extra: dict = field(default_factory=dict)


def moments(history: list[Message], per_chat: int, min_prior_owner: int = 5) -> list[Moment]:
    """The last `per_chat` (incoming burst → owner reply) moments of every chat."""
    by_chat: dict[tuple[str, str], list[Message]] = {}
    for m in sorted(history, key=lambda m: m.ts):
        if m.kind == "text" and m.text and not m.by_agent:
            by_chat.setdefault(m.key, []).append(m)
    found: list[Moment] = []
    for key, items in by_chat.items():
        if key[1].endswith("@chatroom"):
            continue  # group replies depend on who was addressed; evaluate private chats
        bursts: list[list[Message]] = []
        for m in items:
            last = bursts[-1][-1] if bursts else None
            if last is None or last.outgoing != m.outgoing or m.ts - last.ts > BURST_GAP:
                bursts.append([])
            bursts[-1].append(m)
        chat_moments = []
        owner_seen = 0
        for prev, cur in zip(bursts, bursts[1:]):
            if not prev[0].outgoing and cur[0].outgoing:
                gap = cur[0].ts - prev[-1].ts
                if 0 <= gap <= 6 * 3600 and owner_seen >= min_prior_owner:
                    chat_moments.append(Moment(key, prev, cur, gap))
            if prev[0].outgoing:
                owner_seen += len(prev)
        found.extend(chat_moments[-per_chat:])
    return found


class _NoStyleAgent(Agent):
    """Same pipeline, but no learned style, examples or relationship memory."""

    def style_for(self, key, history):
        style = Style(scope="global")
        return style, {"scope": "none"}


def _scratch(history: list[Message], before: float) -> Store:
    store = Store(Path(":memory:"))
    with store.db:
        store.db.executemany(
            "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?)",
            [(*m.key, m.msg_id, m.ts, json.dumps(asdict(m), ensure_ascii=False))
             for m in history if m.ts < before])
    return store


async def replay(cfg: Config, llm, history: list[Message], moment: Moment, variant: str = "style",
                 seed: int = 0) -> Result:
    store = _scratch(history, moment.ts)
    try:
        for m in moment.incoming:
            store.add(m)
        agent_cls = _NoStyleAgent if variant == "none" else Agent
        agent = agent_cls(cfg, store, llm)
        agent.now = lambda t=moment.incoming[-1].ts: t + 20
        scene = agent.observe(moment.incoming, True)
        decision: Decision = await agent.decide(scene, followup=False)
        if decision.action == "wait":
            decision = await agent.decide(scene, followup=True)
        lines = [] if decision.action in SILENT else await agent.express(scene, decision)
        random.seed(seed)
        rhythm = Rhythm(dict(cfg.rhythm, max_latency=6 * 3600))
        sampled = rhythm.latency(scene.style, scene.active)
    finally:
        store.db.close()
    owner = [m.text for m in moment.reply]
    agent_text, owner_text = "".join(lines), "".join(owner)
    return Result(
        chat=moment.key[1], incoming=" / ".join(m.text for m in moment.incoming)[:200],
        owner=owner, agent=lines, action=decision.action, replied=bool(lines),
        chars=(len(agent_text), len(owner_text)), bubbles=(len(lines), len(owner)),
        ending_match=(_ending(lines[-1]) == _ending(owner[-1])) if lines else None,
        bigram_f1=round(bigram_f1(agent_text, owner_text), 3) if lines else None,
        latency=(round(sampled, 1), round(moment.latency, 1)), variant=variant,
    )


def summarize(results: list[Result]) -> dict:
    spoke = [r for r in results if r.replied]
    if not results:
        return {"moments": 0}

    def ratio(r: Result) -> float:
        return math.log2((r.chars[0] + 1) / (r.chars[1] + 1))

    return {
        "moments": len(results),
        "reply_rate": round(len(spoke) / len(results), 2),
        "median_chars_agent": median([r.chars[0] for r in spoke]) if spoke else None,
        "median_chars_owner": median([r.chars[1] for r in results]),
        "median_abs_log2_length_ratio": round(median([abs(ratio(r)) for r in spoke]), 2) if spoke else None,
        "bubbles_agent": round(mean([r.bubbles[0] for r in spoke]), 2) if spoke else None,
        "bubbles_owner": round(mean([r.bubbles[1] for r in results]), 2),
        "ending_match_rate": round(mean([r.ending_match for r in spoke]), 2) if spoke else None,
        "mean_bigram_f1": round(mean([r.bigram_f1 for r in spoke]), 3) if spoke else None,
        "median_abs_log2_latency_ratio": round(median(
            [abs(math.log2((r.latency[0] + 1) / (r.latency[1] + 1))) for r in results]), 2),
    }


async def run(cfg: Config, store: Store, llm, chats: list[str] | None, per_chat: int,
              ablate: bool, out: Path | None = None, printer=print, limit: int = 0) -> dict:
    history = store.style_history(20000)
    picked = moments(history, per_chat)
    if chats:
        wanted = set(chats)
        picked = [m for m in picked if m.key[1] in wanted or ":".join(m.key) in wanted
                  or (m.incoming[-1].chat_title in wanted)]
    if limit and len(picked) > limit:
        # Prefer the chats with the most owner messages (the best-learned styles),
        # taking moments round-robin so one chat does not fill the budget.
        owned = Counter(m.key for m in history if m.outgoing and not m.by_agent)
        queues: dict[tuple[str, str], list[Moment]] = {}
        for m in picked:
            queues.setdefault(m.key, []).append(m)
        order = sorted(queues, key=lambda k: -owned[k])
        chosen: list[Moment] = []
        while len(chosen) < limit and any(queues.values()):
            for k in order:
                if queues[k] and len(chosen) < limit:
                    chosen.append(queues[k].pop())
        picked = sorted(chosen, key=lambda m: (m.key, m.ts))
    if not picked:
        printer("没有可评估的片段：需要私聊里对方发言后你亲自回复、且之前至少有 5 条你的消息。")
        return {"moments": 0}
    variants = ["style", "none"] if ablate else ["style"]
    results: list[Result] = []
    errors = 0
    for i, moment in enumerate(picked):
        for variant in variants:
            try:
                result = await replay(cfg, llm, history, moment, variant, seed=i)
            except Exception as error:  # one failed call should not lose the whole run
                printer(f"[{i + 1}/{len(picked)}] {variant} 失败：{type(error).__name__}: {str(error)[:200]}")
                errors += 1
                if errors >= 3 and not results:
                    raise
                continue
            results.append(result)
            if variant == "style":
                title = moment.incoming[-1].chat_title or moment.key[1]
                printer(f"[{i + 1}/{len(picked)}] {title}  对方：{result.incoming}")
                printer(f"    本人：{' / '.join(result.owner)}   ({result.latency[1]:.0f}s)")
            printer(f"    agent{'' if variant == 'style' else '(无风格)'}：{' / '.join(result.agent) or '（不回）'}"
                    f"   [{result.action}, f1={result.bigram_f1}, {result.latency[0]:.0f}s]")
    summary = {variant: summarize([r for r in results if r.variant == variant]) for variant in variants}
    report = {"created": time.time(), "llm": getattr(llm, "name", "?"), "errors": errors, "summary": summary,
              "results": [r.__dict__ for r in results]}
    if out:
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=list), encoding="utf-8")
    return report
