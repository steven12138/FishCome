"""Telegram from the console, no terminal: app keys, login (phone → code → 2FA password), on/off.

The app keys (api_id / api_hash, from my.telegram.org → API development tools) identify the *app*,
not an account: whichever phone number logs in here is the account the agent uses. Keys in the
environment or the profile's .env win; otherwise the console saves them to data/telegram-app.json
(in the container the .env is mounted read-only).

In the bridge process this object owns the one Telegram client. Login, the reply channel and the
news reader all use it, so nothing else opens the same session file at the same time.
"""

from __future__ import annotations

import asyncio
import logging

from . import telegram as tg

log = logging.getLogger(__name__)

ERRORS = {
    "PhoneNumberInvalidError": "手机号不对：带国家区号，比如 +8613800000000",
    "PhoneNumberBannedError": "这个手机号被 Telegram 封了",
    "PhoneCodeInvalidError": "验证码不对",
    "PhoneCodeExpiredError": "验证码过期了，重新发一个",
    "PhoneCodeEmptyError": "验证码是空的",
    "PasswordHashInvalidError": "两步验证密码不对",
    "ApiIdInvalidError": "api_id / api_hash 不对：去 my.telegram.org 复制自己应用的",
    "ApiIdPublishedFloodError": "这对 api_id / api_hash 被公开过、被 Telegram 停用了：去 my.telegram.org 换自己的",
    "SessionPasswordNeededError": "这个账号开了两步验证，要填密码",
}


def explain(error: Exception) -> str:
    name = type(error).__name__
    if name == "FloodWaitError":
        return f"请求太频繁，Telegram 要求等 {getattr(error, 'seconds', '?')} 秒再试"
    return ERRORS.get(name, f"{name}: {error}")


def mask_phone(phone: str) -> str:
    return phone[:3] + "****" + phone[-3:] if len(phone) > 7 else phone


class TelegramSetup:
    def __init__(self, hub):
        self.hub = hub
        self.cfg = hub.agent.cfg
        self.client = None
        self.authorized: bool | None = None     # None: not checked yet (no keys, or not connected)
        self.account = ""
        self.step = ""                          # "" | "code" | "password": where the login is
        self.phone = ""
        self.code_hash = ""
        self.error = ""
        self.channel_task: asyncio.Task | None = None
        self.news_task: asyncio.Task | None = None
        self.lock = asyncio.Lock()

    # -- lifecycle -------------------------------------------------------------------------------
    async def run(self):
        """Started with the hub's background jobs: connect if there are keys, start what's enabled."""
        delay = 10
        while True:
            try:
                async with self.lock:
                    await self._connect()
                    await self._apply()
                    self.error = ""
                break
            except Exception as error:     # offline at start: keep trying, the console shows why
                self.error = f"{explain(error)}（{delay} 秒后重试）"
                log.warning("telegram: %s", self.error)
                await asyncio.sleep(delay)
                delay = min(300, delay * 2)
        await asyncio.Event().wait()

    async def _connect(self):
        api_id, api_hash, _ = tg.app_keys(self.cfg)
        if not api_id or not api_hash:
            self.authorized = None
            return
        if self.client is None:
            self.client = tg.client_for(self.cfg)
        await self.client.connect()
        self.authorized = await self.client.is_user_authorized()
        if self.authorized:
            me = await self.client.get_me()
            self.account = tg.utils.get_display_name(me) + (f" @{me.username}" if me.username else "")

    async def _apply(self):
        """Bring the channel and the news reader in line with the config and the login."""
        cfg = self.cfg.telegram
        want_channel = bool(self.authorized and cfg.enabled)
        if want_channel and not self._running(self.channel_task):
            channel = tg.Telegram(self.client, cfg.reply_chats, owns_client=False)
            self.hub.channels["telegram"] = channel
            from ..hub import supervise_channel
            self.channel_task = asyncio.create_task(supervise_channel(channel, self.hub))
        elif not want_channel:
            await self._stop_channel()
        from .. import news
        want_news = bool(self.authorized and news.configured(self.cfg))
        if want_news and not self._running(self.news_task):
            self.hub.news = news.TelegramNews(self.cfg, self.hub.agent.store, self.client)
            self.news_task = asyncio.create_task(self.hub.news.run())
        elif not want_news:
            await self._stop_news()

    @staticmethod
    def _running(task) -> bool:
        return task is not None and not task.done()

    async def _stop_channel(self):
        if self.channel_task:
            self.channel_task.cancel()
            await asyncio.gather(self.channel_task, return_exceptions=True)
            self.channel_task = None
        # The entry stays (queued work looks channels up by name); it just lets nothing through.
        if channel := self.hub.channels.get("telegram"):
            channel.stop()
        self.hub.channel_errors.pop("telegram", None)

    async def _stop_news(self):
        if self.news_task:
            self.news_task.cancel()
            await asyncio.gather(self.news_task, return_exceptions=True)
            self.news_task = None
        self.hub.news = None

    async def restart(self):
        """Reply chats or news channels changed: pick them up without restarting the bridge."""
        async with self.lock:
            await self._stop_channel()
            await self._stop_news()
            await self._apply()

    async def close(self):
        await self._stop_channel()
        await self._stop_news()
        if self.client is not None:
            await self.client.disconnect()

    # -- what the console sees -----------------------------------------------------------------
    def status(self) -> dict:
        from .. import news
        api_id, _, source = tg.app_keys(self.cfg)
        channel = self.hub.channels.get("telegram")
        reader = self.hub.news
        cfg = self.cfg.telegram
        return {
            "keys": bool(api_id), "keys_source": source, "api_id": api_id or "",
            "authorized": self.authorized, "account": self.account,
            "step": self.step, "phone": mask_phone(self.phone),
            "error": self.error,
            "enabled": cfg.enabled, "reply_chats": cfg.reply_chats, "news_channels": cfg.news_channels,
            "channel": {"running": self._running(self.channel_task), "ready": bool(channel and channel.ready),
                        "error": self.hub.channel_errors.get("telegram", ""),
                        "chats": channel.status()["chats"] if channel else []},
            "news": {"running": self._running(self.news_task), "ready": news.connected(self.hub),
                     "following": [title for _, title, _ in reader.channels] if reader else [],
                     "error": reader.error if reader else ""},
            "dry_run": self.cfg.agent.dry_run,
        }

    # -- console actions -------------------------------------------------------------------------
    async def action(self, body: dict) -> dict:
        act = str(body.get("action") or "")
        async with self.lock:
            self.error = ""
            try:
                if act == "keys":
                    await self._save_keys(str(body.get("api_id") or "").strip(), str(body.get("api_hash") or "").strip())
                elif act == "send_code":
                    await self._send_code(str(body.get("phone") or "").replace(" ", "").replace("-", ""))
                elif act == "code":
                    await self._sign_in(code=str(body.get("code") or "").strip())
                elif act == "password":
                    await self._sign_in(password=str(body.get("password") or ""))
                elif act == "cancel":
                    self.step, self.phone, self.code_hash = "", "", ""
                elif act == "logout":
                    await self._logout()
                elif act == "enable":
                    self.cfg.telegram.enabled = bool(body.get("on"))
                    from .. import settings
                    settings.persist(self.cfg.root, {"telegram": {"enabled": self.cfg.telegram.enabled}})
                    await self._apply()
                else:
                    raise ValueError(f"不认识的操作 {act!r}")
            except ValueError:
                raise
            except Exception as error:
                raise ValueError(explain(error)) from error
        return self.status()

    async def _save_keys(self, api_id: str, api_hash: str):
        if tg.app_keys(self.cfg)[2] == "env":
            raise ValueError("api_id / api_hash 已经写在 .env 或环境变量里；要换就改那里")
        if not api_id.isdigit() or len(api_hash) != 32:
            raise ValueError("api_id 是一串数字，api_hash 是 32 位字母数字；都在 my.telegram.org 的应用页面上")
        await self._stop_channel()
        await self._stop_news()
        if self.client is not None:
            await self.client.disconnect()
            self.client = None
        tg.save_app_keys(self.cfg, api_id, api_hash)
        self.step, self.authorized, self.account = "", None, ""
        await self._connect()
        await self._apply()

    async def _send_code(self, phone: str):
        if not phone.startswith("+") or not phone[1:].isdigit():
            raise ValueError("手机号要带国家区号，比如 +8613800000000")
        if self.client is None:
            await self._connect()
            if self.client is None:
                raise ValueError("先填 api_id / api_hash")
        if self.authorized:
            raise ValueError("已经登录了")
        sent = await self.client.send_code_request(phone)
        self.phone, self.code_hash, self.step = phone, sent.phone_code_hash, "code"

    async def _sign_in(self, code: str = "", password: str = ""):
        from telethon.errors import SessionPasswordNeededError
        if self.client is None or not self.step:
            raise ValueError("先发验证码")
        try:
            if password:
                await self.client.sign_in(password=password)
            else:
                await self.client.sign_in(phone=self.phone, code=code, phone_code_hash=self.code_hash)
        except SessionPasswordNeededError:
            self.step = "password"
            return
        self.step, self.code_hash = "", ""
        await self._connect()
        await self._apply()

    async def _logout(self):
        await self._stop_channel()
        await self._stop_news()
        if self.client is not None and self.authorized:
            await self.client.log_out()      # ends the session on Telegram's side and deletes the file
        if self.client is not None:
            await self.client.disconnect()
        self.client, self.authorized, self.account, self.step = None, None, "", ""
        await self._connect()
