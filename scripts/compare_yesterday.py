"""Replay the moments yesterday's bot answered, with today's agent, side by side.

Offline: each moment is replayed in a scratch in-memory store holding only the
history before it (style_eval's no-future-data rule); nothing is sent. The
report (private, under data/) lists what the other person said, what the old
bot answered, and what today's agent decides and writes, plus simple flags.

    uv run python scripts/compare_yesterday.py [--limit 30]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from twin.agent import Agent
from twin.config import load_config
from twin.llm import build_llm
from twin.memory.store import Store
from twin.style_eval import _scratch

BOT_LEAKS = ("喵", "主人", "替他", "我看不见", "看不了图", "我不是真人", "没有实体")


def bot_moments(store: Store, since: float) -> list[tuple]:
    moments = []
    for key in store.chats():
        if key[0] != "wechat":
            continue
        msgs = [m for m in store.recent(key, 3000) if m.ts >= since - 86400]
        for i, m in enumerate(msgs):
            if not (m.outgoing and m.by_agent and "喵" in m.text and m.ts >= since):
                continue
            if i and msgs[i - 1].outgoing:
                continue                       # only the first line of a bot reply burst
            burst = []
            j = i - 1
            while j >= 0 and not msgs[j].outgoing and m.ts - msgs[j].ts < 1800:
                burst.insert(0, msgs[j])
                j -= 1
            if not burst:
                continue
            reply = []
            k = i
            while k < len(msgs) and msgs[k].outgoing and msgs[k].ts - m.ts < 120:
                reply.append(msgs[k].text)
                k += 1
            moments.append((key, burst, reply))
    return moments


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=30)
    args = parser.parse_args()
    cfg = load_config()
    store = Store(cfg.data_dir / "messages.sqlite3")
    llm = build_llm(cfg)
    history = [m for key in store.chats() for m in store.recent(key, 3000)]
    yesterday = time.time() - 2 * 86400
    moments = bot_moments(store, yesterday)[-args.limit:]
    rows = []
    for key, burst, old in moments:
        scratch = _scratch(history, burst[0].ts)
        try:
            for m in burst:
                scratch.add(m)
            agent = Agent(cfg, scratch, llm)
            agent.now = lambda t=burst[-1].ts: t + 20      # replay as if 20s after the last message
            scene = agent.observe(burst, True)
            decision = await agent.decide(scene, followup=False)
            if decision.action == "wait":
                decision = await agent.decide(scene, followup=True)
            new = [] if decision.action in ("listen", "wait") else await agent.express(scene, decision)
        except Exception as error:
            new, decision = [f"（出错 {type(error).__name__}）"], None
        finally:
            scratch.db.close()
        rows.append({"chat": burst[-1].chat_title or key[1], "time": burst[-1].ts,
                     "incoming": [m.text for m in burst][-4:], "old": old, "new": new,
                     "action": decision.action if decision else "error",
                     "old_leaks": [w for w in BOT_LEAKS if any(w in x for x in old)],
                     "new_leaks": [w for w in BOT_LEAKS if any(w in x for x in new)]})
        print(f"[{len(rows)}/{len(moments)}] {rows[-1]['chat']}: {' / '.join(rows[-1]['incoming'])[:40]}", flush=True)
    store.db.close()
    old_leaky = sum(1 for r in rows if r["old_leaks"])
    new_leaky = sum(1 for r in rows if r["new_leaks"])
    silent = sum(1 for r in rows if not r["new"])
    lines = [f"# 昨天的机器人 vs 今天的 agent（{time.strftime('%Y-%m-%d %H:%M')}）", "",
             f"昨天机器人回过的 {len(rows)} 个时刻，用今天的 agent 按当时之前的记录离线重放（不发送）。", "",
             f"- 露出机器人痕迹（喵、主人、替他、看不见图…）：昨天 {old_leaky} 次 → 今天 {new_leaky} 次",
             f"- 今天选择不回的：{silent} 次（闲聊收尾、表情之类）",
             f"- 平均字数：昨天 {sum(len(''.join(r['old'])) for r in rows) / max(1, len(rows)):.1f} → "
             f"今天 {sum(len(''.join(r['new'])) for r in rows if r['new']) / max(1, len(rows) - silent):.1f}", ""]
    for r in rows:
        lines += [f"## {r['chat']} · {time.strftime('%m-%d %H:%M', time.localtime(r['time']))}",
                  f"- 对方：{' / '.join(r['incoming'])}",
                  f"- 昨天机器人：{' / '.join(r['old'])}",
                  f"- 今天 agent（{r['action']}）：{' / '.join(r['new']) or '（不回）'}", ""]
    out = cfg.data_dir / "morning-compare.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    (cfg.data_dir / "morning-compare.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    print(f"report: {out}")


if __name__ == "__main__":
    asyncio.run(main())
