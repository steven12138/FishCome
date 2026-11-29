"""Offline Twin bridge with a fake WeChat channel, for testing an outside brain (MaiBot).

    .venv/bin/python scripts/brain_sim.py --root /tmp/sim --port 8790

Nothing reaches WeChat. Inject messages with POST /sim/inject
{"chat": "g@chatroom", "who": "lin", "text": "...", "kind": "text", "media": "/path.jpg", "group": true,
 "mentions_me": false, "quote": ""}; see what the brain sent with GET /sim/sent.
The brain token is written to <root>/data/brain-token.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import time
from pathlib import Path

import uvicorn

from twin.agent import Agent
from twin.config import Config
from twin.events import Message
from twin.hub import Hub
from twin.memory.store import Store
from twin.openai_api import Bridge


class Native:
    owner = "wxid_self"


class FakeWeChat:
    name = "wechat"

    def __init__(self, hub_ref):
        self.native = Native()
        self.sent: list[dict] = []
        self.ids = itertools.count(10_000)
        self.hub_ref = hub_ref

    def allows(self, chat_id):
        return True

    def _receipt(self, target, text, kind="text", media=""):
        receipt = Message("wechat", target.chat_id, str(next(self.ids)), self.native.owner, "鱼", text,
                          ts=time.time(), outgoing=True, by_agent=True, is_group=target.is_group,
                          chat_title=target.chat_title, kind=kind, media=media)
        self.sent.append({"chat": target.chat_id, "text": text, "kind": kind, "media": media, "ts": receipt.ts,
                          "reply_to": target.msg_id})
        print(f"[SENT {target.chat_id}] {kind} {text} {media}", flush=True)
        return receipt

    async def send(self, target, text, by_agent=True):
        return self._receipt(target, text)

    async def send_image(self, target, path, by_agent=True, caption=""):
        return self._receipt(target, caption, "image", str(path))


class Silent:
    name = "silent"

    async def complete(self, system, prompt):
        return ""


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--port", type=int, default=8790)
    args = ap.parse_args()
    args.root.mkdir(parents=True, exist_ok=True)
    cfg = Config(args.root, {})
    cfg.brain.engine = "maibot"
    cfg.agent.dry_run = False
    cfg.agent.owner_name = "鱼"
    store = Store(cfg.data_dir / "messages.sqlite3")
    holder = {}
    channel = FakeWeChat(holder)
    hub = Hub(Agent(cfg, store, Silent()), [channel])
    app = Bridge(cfg, store, hub).app
    counter = itertools.count(int(time.time()))

    @app.post("/sim/inject")
    async def inject(body: dict):
        chat = body.get("chat", "g@chatroom")
        group = body.get("group", chat.endswith("@chatroom"))
        who = body.get("who", "lin")
        outgoing = bool(body.get("outgoing"))
        m = Message("wechat", chat, str(next(counter)), channel.native.owner if outgoing else f"wxid_{who}",
                    "鱼" if outgoing else who, body.get("text", ""), ts=time.time(), outgoing=outgoing,
                    is_group=group, mentions_me=bool(body.get("mentions_me")), kind=body.get("kind", "text"),
                    chat_title=body.get("title", "测试群" if group else who), quote=body.get("quote", ""),
                    media=body.get("media", ""))
        hub.receive(m)
        return {"msg_id": m.msg_id}

    @app.get("/sim/sent")
    async def sent():
        return {"sent": channel.sent}

    print(f"brain token file: {cfg.data_dir / 'brain-token'}", flush=True)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning"))
    await server.serve()


if __name__ == "__main__":
    asyncio.run(main())
