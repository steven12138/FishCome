"""Blind A/B: can a judge tell the owner's real reply from the agent's?

For held-out moments where the owner themself replied in a private chat, the
core loop generates a reply from only the earlier history (scratch store,
nothing sent). A judge model sees the context and both replies in random order
and guesses which one a human wrote, with a reason. 50% = indistinguishable.

    uv run python scripts/turing_eval.py [--n 20]
"""
import argparse, asyncio, json, random, time
from twin.agent import Agent
from twin.config import load_config
from twin.core import core_turn
from twin.llm import build_llm
from twin.memory.store import Store
from twin.rhythm import Rhythm
from twin.style_eval import _scratch, moments

OWNER_JUDGE = """samples 是某人本人平时发的微信消息（看他的说话习惯：长度、断句、标点、口头禅、称呼）。下面是一段私聊上下文，
最后有两种回复 A 和 B，一个是这个人本人发的，另一个是 AI 模仿的。判断哪个是本人。
只输出 JSON：{"human": "A" 或 "B", "confidence": 1-5, "reason": "一句话：另一个哪里不像本人"}"""
JUDGE = """下面是一段微信私聊的上下文，最后有两种回复 A 和 B，其中一个是真人本人发的，另一个是 AI 模仿的。
判断哪个是真人。只输出 JSON：{"human": "A" 或 "B", "confidence": 1-5, "reason": "一句话：另一个哪里像 AI"}"""


class FakeActor:
    version, preview, in_send = 0, False, False
    rhythm = Rhythm({"latency": 0, "max_latency": 0, "max_gap": 0, "chars_per_second": 1000})
    def __init__(self): self.sent = []
    async def deliver(self, target, text): self.sent.append(text)


class FakeHub:
    def __init__(self): self.channels = {"wechat": self}
    def allows(self, chat): return True


async def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--owner", action="store_true", help="judge 'which is this person' with samples of their messages")
    args = ap.parse_args()
    cfg = load_config(); cfg.agent.self_review = True
    store = Store(cfg.data_dir / "messages.sqlite3"); llm = build_llm(cfg)
    history = store.style_history(20000)
    picked = moments(history, 3)
    random.seed(args.seed); random.shuffle(picked); picked = picked[:args.n]
    rows = []
    for mo in picked:
        scratch = _scratch(history, mo.ts)
        for m in mo.incoming:
            scratch.add(m)
        agent = Agent(cfg, scratch, llm); agent.hub = FakeHub(); agent.now = lambda t=mo.incoming[-1].ts: t + 20
        actor = FakeActor()
        try:
            await core_turn(agent, actor, mo.incoming, "", agent.observe(mo.incoming, False, ""), 0, 0)
        except Exception as e:
            print("skip", type(e).__name__); scratch.db.close(); continue
        context = [("我" if m.outgoing else "对方") + ": " + m.text for m in scratch.recent(mo.key, 12)]
        scratch.db.close()
        real, fake = " / ".join(m.text for m in mo.reply), " / ".join(actor.sent) or "（不回）"
        a_is_real = random.random() < 0.5
        prompt = {"context": context, "A": real if a_is_real else fake, "B": fake if a_is_real else real}
        if args.owner:
            own = [m.text for m in history if m.outgoing and not m.by_agent and m.kind == "text" and m.ts < mo.ts]
            prompt["samples"] = own[-15:]
        raw = await llm.complete(OWNER_JUDGE if args.owner else JUDGE, json.dumps(prompt, ensure_ascii=False))
        try:
            v = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        except Exception:
            continue
        fooled = (v.get("human") == "A") != a_is_real
        rows.append({"chat": mo.incoming[-1].chat_title, "incoming": " / ".join(m.text for m in mo.incoming)[-80:],
                     "real": real, "agent": fake, "fooled": fooled, "confidence": v.get("confidence"),
                     "reason": v.get("reason", "")})
        print(f"[{'骗过' if fooled else '被识破'}] {rows[-1]['chat']}: {rows[-1]['incoming'][-40:]}\n   真人: {real}\n   agent: {fake}\n   judge: {v.get('reason', '')}", flush=True)
    rate = sum(r["fooled"] for r in rows) / max(1, len(rows))
    print(f"\nfooled the judge {sum(r['fooled'] for r in rows)}/{len(rows)} = {rate:.0%} (50% = indistinguishable)")
    (cfg.data_dir / f"turing-{int(time.time())}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2))


asyncio.run(main())
