import argparse
import os
import asyncio
import json
import logging
import time

from .agent import Agent
from .channels.console import Console
from .channels.telegram import Telegram, client_for
from wxkit.native import NativeError

from .channels.wechat import WeChat, instance_for, native_for
from .config import load_config
from .hub import Hub
from .interests import Interests
from .llm import build_llm
from .memory.store import Store
from .memory.imports import import_telegram, import_wechat


def wechat_channel(cfg, store, source):
    if source == "native":
        return WeChat(cfg, store)
    if source == "notifications":
        from .channels.wechat_notifications import WeChatNotifications
        return WeChatNotifications(cfg, store)
    raise ValueError(f"unknown WeChat source {source!r}")


def server_channels(cfg, store, requested: list[str] | None, base) -> list:
    """The in-process channel plus whichever real channels this server should run."""
    channels = [base]
    requested = requested or [name for name, enabled in (("wechat", cfg.wechat.enabled),
                                                         ("telegram", cfg.telegram.enabled)) if enabled]
    for name in dict.fromkeys(requested):
        if name in ("wechat", "wechat-notifications"):
            source = cfg.wechat.source if name == "wechat" else "notifications"
            channels.append(wechat_channel(cfg, store, source))
        elif name == "telegram":
            channels.append(Telegram(client_for(cfg), cfg.telegram.reply_chats))
        else:
            raise ValueError(f"unknown channel {name!r}")
    if len({c.name for c in channels}) != len(channels):
        raise ValueError("请选择一种微信收件方式")
    return channels


async def supervise_channel(channel, hub):
    """Restart a failed channel task without taking the local bridge offline."""
    delay = 2
    logger = logging.getLogger(__name__)
    while not hub.closed:
        started = time.monotonic()
        try:
            await channel.run(hub)
            if hub.closed:
                return
            raise RuntimeError("通道任务意外退出")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if time.monotonic() - started > 60:
                delay = 2
            hub.channel_errors[channel.name] = (
                f"{type(error).__name__}: {error}，{delay} 秒后重新连接")
            logger.exception("channel %s stopped; retry in %ss", channel.name, delay)
            await asyncio.sleep(delay)
            hub.channel_errors.pop(channel.name, None)
            delay = min(30, delay * 2)


async def remember(cfg, agent: Agent, chats: list[str] | None):
    """Build or refresh relationship memory for the given chats (default: all real chats)."""
    keys = agent.store.chats()
    if chats:
        wanted = set(chats)
        keys = [k for k in keys if k[1] in wanted or ":".join(k) in wanted]
    for key in keys:
        text = await agent.reflect(key, force=True)
        print(f"== {':'.join(key)}\n{text or '（记录太少，未生成）'}\n", flush=True)


async def run(args):
    cfg = load_config(args.root)
    if args.command == "telegram-login":
        client = client_for(cfg)
        try:
            await client.start(phone=cfg.secret("TELEGRAM_PHONE") or (lambda: input("Telegram phone: ")))
            print("Telegram session authorized.")
        finally:
            await client.disconnect()
        return
    if args.command == "wechat-check":
        native = native_for(cfg)
        info = await asyncio.to_thread(native.doctor)
        if cfg.wechat.reply_chats:
            try:
                info["reply_chats"] = {name: native.resolve([name])[0]
                                       for name in cfg.wechat.reply_chats}
            except NativeError as error:
                info["reply_chats_error"] = str(error)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return
    if args.command == "wechat-send":
        if not args.chat or not args.text:
            raise ValueError("wechat-send 需要 --chat 和 --text")
        native = native_for(cfg)
        account = native.resolve([args.chat[0]])[0]
        receipt = await asyncio.to_thread(native.send, account, args.text)
        print(json.dumps({"chat": account, "local_id": receipt.local_id,
                          "confirmed": receipt.confirmed, "native": receipt.native},
                         ensure_ascii=False))
        if not receipt.confirmed:
            raise SystemExit(1)
        return
    if args.command == "wechat-keys":
        from wxkit.db import WeChatDB
        from wxkit.keys import watch_keys
        instance = instance_for(cfg)
        db = WeChatDB(instance)
        salts = db.all_salts()
        missing = {salt for salt in salts if salt not in db.keys}
        names = {salt: str(path.relative_to(db.storage)) for salt, path in salts.items()}
        print(f"已有 {len(salts) - len(missing)}/{len(salts)} 个数据库密钥；缺："
              + ("、".join(sorted(names[s] for s in missing)) or "无"))
        if missing and args.watch:
            print(f"开始监视 {args.watch:.0f} 秒：现在退出并重新打开微信（登录后进入聊天列表即可）。")
            needed = {s for s in missing if "message/message_" in names[s]} or missing
            found = await asyncio.to_thread(watch_keys, instance.pid, missing, args.watch, 1.0, print, needed)
            db.keys.update(found)
            db.save()
            print(f"新找到 {len(found)} 个：" + ("、".join(sorted(names[s] for s in found)) or "无"))
            if found and any("message/message_" in names[s] for s in found):
                print("下一步：uv run twin import-wechat-db")
        return
    if args.command == "import-wechat-db":
        from wxkit.db import WeChatDB
        from .memory.wechat_history import import_history
        store = Store(cfg.data_dir / "messages.sqlite3")
        try:
            counts = await asyncio.to_thread(import_history, store, WeChatDB(instance_for(cfg)),
                                             cfg.agent.owner_name, args.chat, args.per_chat)
        finally:
            store.db.close()
        print(f"导入 {sum(counts.values())} 条新消息，{len(counts)} 个会话。")
        return
    if args.command == "wechat-style":
        from .style_report import run_style_report
        result = await asyncio.to_thread(run_style_report, cfg, args.chats,
                                         args.per_chat, args.apply, args.from_store)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command.startswith("import-"):
        store = Store(cfg.data_dir / "messages.sqlite3")
        try:
            if args.command == "import-wechat" and args.file:
                count = import_wechat(args.file, store)
            elif args.command == "import-telegram" and args.chat:
                count = await import_telegram(cfg, store, args.chat)
            else:
                raise ValueError("Supply --file for WeChat or one --chat per Telegram private chat")
            print(f"导入 {count} 条新消息。")
        finally:
            store.db.close()
        return
    if args.backend and args.backend != cfg.llm.backend:
        # A different backend does not understand the configured model/effort names.
        from .config import LLMConfig
        cfg.llm.backend, cfg.llm.model, cfg.llm.effort = args.backend, "", LLMConfig().effort
    if args.model:
        model_field = {"deepseek": "deepseek_model", "codex_oauth": "codex_model"}.get(cfg.llm.backend, "model")
        setattr(cfg.llm, model_field, args.model)
    store = Store(cfg.data_dir / "messages.sqlite3")
    if args.command == "usage":
        from .llm.usage import format_usage
        try:
            since = time.time() - args.days * 86400
            print(format_usage(store.usage_summary(since), since))
        finally:
            store.db.close()
        return
    if args.command == "persona-export":
        from .focus import seed
        try:
            path = seed.write(store, cfg)
        finally:
            store.db.close()
        data = json.loads(path.read_text())
        print(f"{path}: {len(data['blocks'])} 个规矩块，{len(data['memories'])} 条自我记忆，"
              f"{len(data['knowledge'])} 条知识")
        return
    from .llm.usage import MeteredLLM
    agent = Agent(cfg, store, MeteredLLM(build_llm(cfg), store, kind="agent"))
    if args.command == "style-eval":
        from .style_eval import run as style_eval
        out = cfg.data_dir / f"style-eval-{int(time.time())}.json"
        try:
            report = await style_eval(cfg, store, agent.llm, args.chat, args.moments, args.ablate, out,
                                     limit=args.limit)
        finally:
            store.db.close()
        print(json.dumps(report.get("summary", report), ensure_ascii=False, indent=2))
        if report.get("moments", 1):
            print(f"明细: {out}")
        return
    if args.command == "remember":
        try:
            await remember(cfg, agent, args.chat)
        finally:
            store.db.close()
        return
    if args.command == "api":
        from .channels.api import API
        from .openai_api import serve

        if "wechat" in (args.channel or []) or (not args.channel and cfg.wechat.enabled):
            # Exactly one process may drive WeChat: a second controller would fight
            # over the same window. Hold an exclusive lock for the process lifetime.
            import fcntl
            lock = open(cfg.data_dir / "twin-api.lock", "w")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit("另一个 twin api 已经在控制微信（data/twin-api.lock 被占用），不再启动第二个。")
            lock.write(str(os.getpid()))
            lock.flush()
            cfg._wechat_lock = lock

        channels = server_channels(cfg, store, args.channel, API())
        from .takeover import TakeoverGate
        hub = Hub(agent, channels, gate=TakeoverGate(hold_seconds=cfg.wechat.confirm_seconds))
        tasks: list[asyncio.Task] = [hub.start_heartbeat()]

        port = args.port or 8766
        try:
            for channel in channels:
                if channel.name != "api":
                    tasks.append(asyncio.create_task(supervise_channel(channel, hub)))
            print(f"Twin OpenAI 桥: http://{args.host}:{port}/v1", flush=True)
            await serve(cfg, store, hub, args.host, port)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await hub.close()
            for channel in channels:
                if hasattr(channel, "close"):
                    await channel.close()
            store.db.close()
        return
    if args.command == "web":
        from .channels.web import Web
        from .web import Dashboard

        channels = server_channels(cfg, store, args.channel, Web())
        hub = Hub(agent, channels)
        tasks: list[asyncio.Task] = [hub.start_heartbeat()]
        dashboard = None

        async def serve(channel):
            dashboard.set_status(channel.name, "starting")
            if not hasattr(channel, "on_ready"):
                dashboard.set_status(channel.name, "running")
            try:
                await channel.run(hub)
                dashboard.set_status(channel.name, "stopped")
            except asyncio.CancelledError:
                dashboard.set_status(channel.name, "stopped")
                raise
            except Exception as error:
                dashboard.set_status(channel.name, f"error: {error}")
                logging.getLogger(__name__).exception("web channel %s failed", channel.name)

        try:
            try:
                dashboard = Dashboard(cfg, hub, asyncio.get_running_loop(),
                                      cfg.data_dir / "messages.sqlite3",
                                      args.host, args.port or 8765)
            except OSError as error:
                raise ValueError(f"无法监听 {args.host}:{args.port or 8765}: {error}") from error
            for channel in channels:
                if hasattr(channel, "on_ready"):
                    channel.on_ready = lambda name=channel.name: dashboard.set_status(name, "running")
            dashboard.start()
            print(f"Twin 观察台: {dashboard.url}", flush=True)
            tasks.extend(asyncio.create_task(serve(channel))
                         for channel in channels if channel.name != "web")
            await asyncio.Event().wait()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for channel in channels:
                if hasattr(channel, "close"):
                    await channel.close()
            if dashboard is not None:
                dashboard.stop()
            await hub.close()
            store.db.close()
        return
    if args.command == "wechat":
        channel = wechat_channel(cfg, store, cfg.wechat.source)
    elif args.command == "telegram":
        channel = Telegram(client_for(cfg), cfg.telegram.reply_chats)
    else:
        channel = Console()
    hub = Hub(agent, [channel])
    interests = Interests(agent)
    pulse = None
    try:
        if args.command == "explore":
            finding = await interests.visit(args.topic)
            if finding:
                print(f"{finding.quote}\n{finding.source}\n下次想看：{finding.next_question}")
            else:
                print("这次探索没有留下可核对的结果。")
            return
        if cfg.exploration.heartbeat:
            pulse = hub.start_heartbeat()
        await channel.run(hub)
        if args.command == "console":
            await hub.drain()
    finally:
        if pulse:
            pulse.cancel()
            await asyncio.gather(pulse, return_exceptions=True)
        if hasattr(channel, "close"):
            await channel.close()
        await hub.close()
        store.db.close()


def main():
    from pathlib import Path
    parser = argparse.ArgumentParser(prog="twin")
    parser.add_argument("command", choices=["console", "telegram", "telegram-login", "wechat",
                                            "wechat-check", "wechat-send", "wechat-style", "wechat-keys", "import-wechat-db",
                                            "web", "api", "explore", "remember", "style-eval", "usage",
                                            "persona-export",
                                            "import-wechat", "import-telegram"])
    parser.add_argument("--root", type=Path, help="directory containing config.toml and .env")
    parser.add_argument("--backend", help="override llm.backend for this run")
    parser.add_argument("--model", help="override llm.model for this run")
    parser.add_argument("--topic", help="interest to explore on this visit")
    parser.add_argument("--file", type=Path, help="WeChat JSONL export")
    parser.add_argument("--chat", action="append",
                        help="exact private dialog / WeChat recipient; remember: chat id or channel:chat")
    parser.add_argument("--channel", action="append",
                        help="web/api: run a channel in the server process (wechat, wechat-notifications, telegram)")
    parser.add_argument("--host", default="127.0.0.1", help="web/api bind address")
    parser.add_argument("--port", type=int, default=None,
                        help="web/api port (default: web 8765, api 8766)")
    parser.add_argument("--text", help="text for wechat-send")
    parser.add_argument("--chats", type=int, default=25, help="wechat-style: conversations to sample")
    parser.add_argument("--per-chat", type=int, default=200, help="wechat-style: messages per conversation")
    parser.add_argument("--from-store", action="store_true", help="wechat-style: use the local transcript")
    parser.add_argument("--apply", action="store_true", help="wechat-style: write persona to config.toml")
    parser.add_argument("--trace", action="store_true", help="show selected actions and motivation scores")
    parser.add_argument("--watch", type=float, default=0, help="wechat-keys: keep scanning this many seconds")
    parser.add_argument("--moments", type=int, default=6, help="style-eval: held-out replies per chat")
    parser.add_argument("--ablate", action="store_true", help="style-eval: also run without style memory")
    parser.add_argument("--limit", type=int, default=20, help="style-eval: total held-out replies")
    parser.add_argument("--days", type=float, default=7, help="usage: how many days back to total")
    args = parser.parse_args()
    if args.trace:
        logging.basicConfig(level=logging.WARNING)
        logging.getLogger("twin").setLevel(logging.INFO)
    try:
        asyncio.run(run(args))
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
