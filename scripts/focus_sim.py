"""Offline run of the focus loop: a profile's config + a COPY of its message DB, fake WeChat.

    .venv/bin/python scripts/focus_sim.py --profile profiles/sandbox-agent --root /tmp/x --port 8791

POST /sim/inject {"chat", "who", "text", "kind", "group", "mentions_me", "quote", "title"}
GET  /sim/sent           what the agent "sent"
GET  /api/brain/timeline main-loop events
Nothing reaches WeChat.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).parent))
from brain_sim import FakeWeChat  # noqa: E402

from twin.agent import Agent  # noqa: E402
from twin.config import load_config, load_env  # noqa: E402
from twin.events import Message  # noqa: E402
from twin.hub import Hub  # noqa: E402
from twin.memory.store import Store  # noqa: E402
from twin.openai_api import Bridge  # noqa: E402


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", type=Path, required=True)
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--port", type=int, default=8791)
    ap.add_argument("--fresh", action="store_true", help="re-copy the DB")
    args = ap.parse_args()
    cfg = load_config(args.profile)
    key = cfg.secret("DEEPSEEK_API_KEY") or load_env(Path(__file__).parent.parent / ".env").get("DEEPSEEK_API_KEY")
    if key:
        os.environ["DEEPSEEK_API_KEY"] = key
    data = args.root / "data"
    data.mkdir(parents=True, exist_ok=True)
    db = data / "messages.sqlite3"
    if args.fresh or not db.exists():
        src = sqlite3.connect(cfg.data_dir / "messages.sqlite3")
        dst = sqlite3.connect(db)
        src.backup(dst)
        src.close()
        dst.close()
        with sqlite3.connect(db) as c:
            c.execute("DROP TABLE IF EXISTS focus_mind")
            c.execute("DROP TABLE IF EXISTS focus_chats")
    cfg.root = args.root
    cfg.agent.loop = "focus"
    cfg.agent.dry_run = False
    cfg.exploration.heartbeat = False
    store = Store(db)
    channel = FakeWeChat({})
    channel.native.owner = "wxid_nmen007mmc4e22"
    hub = Hub(Agent(cfg, store, hub_llm := __import__("twin.llm", fromlist=["build_llm"]).build_llm(cfg)), [channel])
    app = Bridge(cfg, store, hub).app
    counter = itertools.count(int(time.time() * 10))

    @app.post("/sim/inject")
    async def inject(body: dict):
        chat = body.get("chat", "sim@chatroom")
        group = body.get("group", chat.endswith("@chatroom"))
        who = body.get("who", "chi")
        outgoing = bool(body.get("outgoing"))
        m = Message("wechat", chat, str(next(counter)), channel.native.owner if outgoing else body.get("sender_id", f"wxid_{who}"),
                    "鱼" if outgoing else who, body.get("text", ""), ts=time.time(), outgoing=outgoing, is_group=group,
                    mentions_me=bool(body.get("mentions_me")), reply_to_me=bool(body.get("reply_to_me")),
                    kind=body.get("kind", "text"), chat_title=body.get("title", "测试群" if group else who),
                    quote=body.get("quote", ""), media=body.get("media", ""))
        hub.receive(m)
        return {"msg_id": m.msg_id}

    @app.get("/sim/sent")
    async def sent():
        return {"sent": channel.sent}

    print("focus sim ready", flush=True)
    await uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning")).serve()


if __name__ == "__main__":
    asyncio.run(main())
