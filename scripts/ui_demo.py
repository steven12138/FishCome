"""Demo bridge for developing and testing the Twin console without real contacts.

Runs the real Hub / agent / takeover gate / OpenAI bridge against a fake
"wechat" channel with three chats, in a throwaway data directory, on :8767.
Nothing is sent anywhere: the fake channel just records what would be sent.

    uv run python scripts/ui_demo.py [--port 8767] [--real-llm] [--data DIR]

Point the forked Open WebUI at it from the browser console:

    localStorage.twinApi = 'http://127.0.0.1:8767'   // remove to go back to :8766

Inject an incoming message (as if a contact wrote on WeChat):

    curl -s localhost:8767/demo/incoming -H 'content-type: application/json' \
         -d '{"chat":"alice","text":"周末有空吗"}'

`--real-llm` uses the llm section and keys of ./config.toml / .env instead of
the offline echo model, so the agent's decisions and wording are realistic.
"""

from __future__ import annotations

import argparse
import asyncio
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import uvicorn
from fastapi import Request

from twin.agent import Agent
from twin.config import Config, load_config
from twin.events import Message
from twin.hub import Hub
from twin.llm import EchoLLM, build_llm
from twin.memory.store import Store
from twin.openai_api import Bridge
from twin.takeover import TakeoverGate

CHATS = {"alice": "Alice", "bob": "老王", "team@chatroom": "周末爬山群"}

SEED = [  # (chat, outgoing, sender, text, minutes ago)
    ("alice", False, "Alice", "今天下班早吗", 300),
    ("alice", True, "", "还行 六点吧", 298),
    ("alice", False, "Alice", "那一起吃饭？", 297),
    ("alice", True, "", "可以啊 吃啥", 296),
    ("alice", True, "", "火锅？", 296),
    ("alice", False, "Alice", "好 老地方", 290),
    ("alice", True, "", "行", 289),
    ("bob", False, "老王", "周报写了没", 200),
    ("bob", True, "", "写了 晚点发你", 190),
    ("bob", False, "老王", "好的 别忘了", 189),
    ("bob", True, "", "嗯嗯", 185),
    ("team@chatroom", False, "小李", "这周六去不去香山", 120),
    ("team@chatroom", False, "阿May", "我可以", 119),
    ("team@chatroom", True, "", "我看看天气", 110),
]


class FakeWeChat:
    name = "wechat"

    def __init__(self):
        self.allowed = set(CHATS)
        self.titles = dict(CHATS)
        self.sent: list[dict] = []
        self.ready = True

    def allows(self, chat_id: str) -> bool:
        return chat_id in self.allowed

    def status(self) -> dict:
        return {"ready": True, "focused": False, "last_poll": time.time(), "error": "",
                "chats": [{"chat": c, "title": t} for c, t in CHATS.items()],
                "configured": list(CHATS.values()), "poll_seconds": 1.5, "demo": True}

    async def run(self, inbox):
        await asyncio.Event().wait()

    async def send(self, target: Message, text: str, by_agent: bool = True) -> Message:
        await asyncio.sleep(0.2)
        self.sent.append({"chat": target.chat_id, "text": text, "by_agent": by_agent, "ts": time.time()})
        return Message("wechat", target.chat_id, f"sent-{uuid4().hex[:8]}", "owner", "我", text,
                       outgoing=True, by_agent=by_agent, is_group=target.chat_id.endswith("@chatroom"),
                       chat_title=CHATS.get(target.chat_id, target.chat_id))


def build(data: Path, real_llm: bool, repo: Path):
    cfg = Config(root=data, env={})
    cfg.agent.dry_run = True
    cfg.agent.owner_name = "我"
    cfg.groups.mode = "relevant"
    cfg.rhythm = {"quiet": 1.0, "active": 1.5, "cap": 4, "mentioned": 0.5, "followup": 1.5,
                  "latency": 0.5, "max_latency": 3, "max_gap": 1.5, "chars_per_second": 20}
    if real_llm:
        real = load_config(repo)
        cfg.llm, cfg.env = real.llm, real.env
        llm = build_llm(cfg)
    else:
        llm = EchoLLM()
    store = Store(data / "demo.sqlite3")
    if not store.recent(("wechat", "alice"), 1):
        now = time.time()
        for i, (chat, outgoing, sender, text, ago) in enumerate(SEED):
            store.add(Message("wechat", chat, f"seed{i}", "owner" if outgoing else sender,
                              "我" if outgoing else sender, text, ts=now - ago * 60,
                              outgoing=outgoing, is_group=chat.endswith("@chatroom"),
                              chat_title=CHATS[chat]))
    channel = FakeWeChat()
    gate = TakeoverGate(hold_seconds=20)
    hub = Hub(Agent(cfg, store, llm), [channel], output=lambda line: print(line, flush=True), gate=gate)
    bridge = Bridge(cfg, store, hub)

    async def incoming(request: Request):
        body = await request.json()
        chat = str(body.get("chat") or "alice")
        if chat not in CHATS:
            return {"ok": False, "error": f"chat must be one of {list(CHATS)}"}
        group = chat.endswith("@chatroom")
        sender = str(body.get("sender") or ("小李" if group else CHATS[chat]))
        text = str(body.get("text") or "在吗")
        message = Message("wechat", chat, f"in-{uuid4().hex[:8]}", sender, sender, text,
                          is_group=group, mentions_me=bool(body.get("at")),
                          chat_title=CHATS[chat])
        hub.receive(message)
        return {"ok": True, "watched": gate.watched, "message": message.msg_id}

    async def sent():
        return {"sent": channel.sent}

    bridge.app.post("/demo/incoming")(incoming)
    bridge.app.get("/demo/sent")(sent)
    return bridge, hub, store


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--real-llm", action="store_true")
    parser.add_argument("--data", type=Path)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parent.parent
    data = args.data or Path(tempfile.mkdtemp(prefix="twin-ui-demo-"))
    data.mkdir(parents=True, exist_ok=True)
    bridge, hub, store = build(data, args.real_llm, repo)
    print(f"Twin UI demo bridge: http://127.0.0.1:{args.port}  (data {data})", flush=True)
    server = uvicorn.Server(uvicorn.Config(bridge.app, host="127.0.0.1", port=args.port,
                                           log_level="warning", access_log=False))
    try:
        await server.serve()
    finally:
        await hub.close()
        store.db.close()


if __name__ == "__main__":
    asyncio.run(main())
