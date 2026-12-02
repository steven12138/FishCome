"""wxkit command line.

    wxkit sandbox start|stop|status|restart [name]     manage a sandboxed client (default name: agent)
    wxkit sandbox config [name] --dbus host --bind ~/x  change its directory map / bus
    wxkit sandbox config [name] --display virtual --vnc-port 5900 --novnc-port 6080
                                                       headless: private Xvfb, watched over (no)VNC
    wxkit sandbox screenshot [name] [--out a.png]      what the virtual screen shows
    wxkit login [--instance sandbox:agent] [--watch]   print the login QR in the terminal
                [--click | --switch]               remembered account: click Log In / Switch Account
    wxkit check [--instance ...]                       process, account, keys, native objects
    wxkit keys [--instance ...] --trap 300 [--click]   capture database keys at login (breakpoint)
    wxkit chats|contacts [--instance ...]              list the chat list / contacts
    wxkit send --to NAME --text TEXT [--image PATH] [--at NAME ...] [--quote ID]
                                                    send as the logged-in account (--at: real @ in a
                                                    group, by wxid or name/pinyin; --quote: reply to
                                                    the message with that local id)
    wxkit watch [--instance ...]                       print incoming messages (wechaty-style loop)
    wxkit serve [--instance ...] [--port 8790]         HTTP + SSE API for other bots
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time


def _instance(args):
    from .instance import Instance
    return Instance.parse(args.instance, args.host_data_root)


def _print(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def cmd_sandbox(args):
    from .sandbox import Sandbox, sandboxes
    if args.action == "list":
        _print({name: Sandbox(name).status() for name in sandboxes()})
        return 0
    box = Sandbox(args.name)
    if args.action == "supervise":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        return box.supervise()
    if args.action == "start":
        _print(box.start())
    elif args.action == "stop":
        _print(box.stop())
    elif args.action == "restart":
        box.stop()
        _print(box.start())
    elif args.action == "status":
        _print(box.status())
    elif args.action == "screenshot":
        from .launcher import screenshot
        display = box.state().get("x_display")
        if not display:
            print("这个沙盒没在用虚拟屏幕（display=virtual 才有）", file=sys.stderr)
            return 1
        from pathlib import Path
        print(screenshot(display, Path(args.out or f"{box.name}-screen.png")))
    elif args.action == "config":
        config = box.config()
        if args.dbus:
            config.dbus = args.dbus
        if args.ime:
            config.ime = args.ime
        if args.bind:
            config.binds = sorted(set(config.binds) | set(args.bind))
        if args.unbind:
            config.binds = [b for b in config.binds if b not in set(args.unbind)]
        for name in ("display", "launcher", "screen", "vnc_port", "novnc_port", "vnc_listen"):
            if getattr(args, name) is not None:
                setattr(config, name, getattr(args, name))
        box.save_config(config)
        _print({"config": config.__dict__, "note": "重启沙盒后生效：wxkit sandbox restart " + box.name})
    return 0


def cmd_login(args):
    from .qr import ScanStatus, confirm_login, login_qr, switch_account
    instance = _instance(args)
    if args.switch:
        print(f"已点击：{switch_account(instance)}", flush=True)
        time.sleep(1.5)
    last = None
    while True:
        qr = login_qr(instance, use_screenshot=args.screenshot)
        if qr.status == ScanStatus.Confirmed:
            print(f"已登录：{instance.label}（{instance.owner_of(instance.storage())}）")
            return 0
        if qr.status == ScanStatus.Cancel:
            print(f"{instance.label} 没有在运行；先 wxkit sandbox start")
            return 1
        if qr.url and qr.url != last:
            print(qr.ascii())
            print(f"用手机微信扫码登录 {instance.label}（{qr.url}）", flush=True)
            last = qr.url
        elif not qr.url and qr.button and args.click and last != "clicked":
            print(f"已点击：{confirm_login(instance)}，请在手机上确认", flush=True)
            last = "clicked"
        elif not qr.url and last is None:
            print(f"没有二维码，窗口上是“{qr.button}”：加 --click 自动点它（然后在手机上确认），"
                  "或 --switch 换账号扫码。" if qr.button else
                  "没有找到二维码：加 --screenshot 从窗口截图识别。", flush=True)
            last = ""
        if not args.watch:
            return 0 if qr.url else 2
        time.sleep(2)


def cmd_check(args):
    from .native import WeChatNative
    native = WeChatNative(_instance(args))
    _print(native.doctor())
    return 0


def cmd_keys(args):
    from .keys import capture, db_salt, load_keys, needed_dbs, trap_keys
    instance = _instance(args)
    if args.trap:
        from .native import LOGIN_LABELS
        lacking = trap_keys(instance, args.trap, LOGIN_LABELS if args.click else None)
        print("密钥齐全" if not lacking else f"仍缺：{lacking}")
    elif args.watch:
        found = capture(instance, args.watch)
        print(f"新找到 {len(found)} 个密钥")
    keys = {}
    for cache in instance.key_files():
        keys.update(load_keys(cache))
    storage = instance.storage()
    _print({str(p.relative_to(storage)): db_salt(p) in keys for p in needed_dbs(storage) if p.exists()})
    return 0


def cmd_list(args):
    from .native import WeChatNative
    native = WeChatNative(_instance(args))
    if args.command == "chats":
        _print([{"id": r.chat, "name": native.display_name(r.chat), "unread": r.unread,
                 "time": r.timestamp, "summary": r.summary[:60]} for r in native.session_list(args.limit)])
    else:
        _print([{"id": k, **v} for k, v in native.contacts().items()][:args.limit])
    return 0


async def cmd_send(args):
    from .client import Bot, FileBox
    bot = Bot(_instance(args))
    target = await bot.find(args.to)
    if target is None:
        similar = await bot.find_like(args.to)
        names = [bot.display_name(a) for a in similar[:10]]
        print(f"找不到唯一的 {args.to}" + (f"，匹配到 {len(similar)} 个：{names}" if similar else ""))
        return 1
    if args.at or args.quote is not None:
        if args.image or (args.at and not target.id.endswith("@chatroom")):
            print("--at / --quote 只能和 --text 一起用；--at 只能发到群里")
            return 1
        message = await bot.say(target.id, args.text, mentions=args.at, quote=args.quote)
    else:
        message = await target.say(FileBox.from_file(args.image) if args.image else args.text)
    _print({"to": target.id, "id": message.id if message else None})
    return 0


async def cmd_watch(args):
    from .client import Bot, ScanStatus
    bot = Bot(_instance(args))

    @bot.on("scan")
    def on_scan(qrcode, status, *_):
        if status == ScanStatus.Waiting:
            from .qr import render_text
            print(render_text(qrcode), flush=True)

    @bot.on("login")
    def on_login(user):
        print(f"登录：{user.name()} ({user.id})", flush=True)

    @bot.on("message")
    async def on_message(msg):
        room = msg.room()
        where = f"[{await room.topic()}] " if room else ""
        print(f"{msg.date():%H:%M:%S} {where}{msg.talker().name()}{'(我)' if msg.self() else ''}: "
              f"[{msg.type().name}] {msg.text()}", flush=True)

    @bot.on("error")
    def on_error(error):
        print(f"错误：{error}", file=sys.stderr, flush=True)

    await bot.start()
    try:
        await bot.wait()
    finally:
        await bot.stop()
    return 0


def cmd_serve(args):
    import uvicorn

    from .server import create_app
    app = create_app(_instance(args), token=args.token)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="wxkit", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--instance", default="host", help="host | sandbox:<name>")
    parser.add_argument("--host-data-root", default="~/Documents/WeChat_Data/xwechat_files")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    box = sub.add_parser("sandbox")
    box.add_argument("action", choices=["start", "stop", "restart", "status", "config", "list", "supervise",
                                        "screenshot"])
    box.add_argument("name", nargs="?", default="agent")
    box.add_argument("--dbus", choices=["private", "host"])
    box.add_argument("--ime", choices=["none", "fcitx", "ibus"])
    box.add_argument("--bind", action="append", help="extra host path visible inside (same path)")
    box.add_argument("--unbind", action="append")
    box.add_argument("--display", choices=["auto", "host", "virtual"], help="desktop window or private Xvfb")
    box.add_argument("--launcher", choices=["auto", "system", "bwrap", "direct"])
    box.add_argument("--screen", help="virtual screen size, e.g. 1280x860")
    box.add_argument("--vnc-port", dest="vnc_port", type=int, help="virtual screen over VNC (0 = off)")
    box.add_argument("--novnc-port", dest="novnc_port", type=int, help="... and noVNC in a browser (0 = off)")
    box.add_argument("--vnc-listen", dest="vnc_listen", help="address VNC/noVNC listen on (default 127.0.0.1)")
    box.add_argument("--out", help="screenshot: output PNG path")

    login = sub.add_parser("login")
    login.add_argument("--watch", action="store_true", help="keep printing new QR codes until logged in")
    login.add_argument("--screenshot", action="store_true", help="fall back to a window screenshot")
    login.add_argument("--click", action="store_true", help="click 'Log In' for the remembered account")
    login.add_argument("--switch", action="store_true", help="click 'Switch Account' first to get a QR code")

    sub.add_parser("check")
    keys = sub.add_parser("keys")
    keys.add_argument("--watch", type=float, default=0, help="legacy: scan memory for x'...' strings")
    keys.add_argument("--trap", type=float, default=0, metavar="SECONDS",
                      help="hold the SQLCipher breakpoint until login brings every key (arm before logging in)")
    keys.add_argument("--click", action="store_true", help="with --trap: click 'Log In' from inside the trap")
    for name in ("chats", "contacts"):
        sub.add_parser(name).add_argument("--limit", type=int, default=50)
    send = sub.add_parser("send")
    send.add_argument("--to", required=True)
    send.add_argument("--text", default="")
    send.add_argument("--image")
    send.add_argument("--at", action="append", default=[], help="@ a group member (wxid or name); repeatable")
    send.add_argument("--quote", type=int, help="reply to the message with this local id (must be on screen)")
    sub.add_parser("watch")
    serve = sub.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8790)
    serve.add_argument("--token", default="", help="require 'Authorization: Bearer <token>'")

    args = parser.parse_args(argv)
    # Instance flags may also follow the subcommand.
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.command == "sandbox":
        return cmd_sandbox(args)
    if args.command == "login":
        return cmd_login(args)
    if args.command == "check":
        return cmd_check(args)
    if args.command == "keys":
        return cmd_keys(args)
    if args.command in ("chats", "contacts"):
        return cmd_list(args)
    if args.command == "send":
        if not args.text and not args.image:
            parser.error("send 需要 --text 或 --image")
        return asyncio.run(cmd_send(args))
    if args.command == "watch":
        return asyncio.run(cmd_watch(args))
    if args.command == "serve":
        return cmd_serve(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
