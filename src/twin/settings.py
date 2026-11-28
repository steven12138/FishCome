"""Editable settings: one schema for the console UI, `/config` page and config.toml.

`describe(cfg)` lists every editable field with its current value; `apply(cfg,
updates)` validates and coerces `{section: {key: value}}`, writes it onto the
live config, and reports which changes only take effect after a restart.
`persist(root, updates)` merges the same updates into config.toml (keeping a
timestamped backup), leaving sections and keys the UI does not know untouched.
"""

from __future__ import annotations

import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomli_w

from .config import Config

BACKENDS = ["deepseek", "codex_http", "codex_oauth", "codex_cli", "claude_cli", "anthropic", "openai_compat", "echo"]
BACKEND_LABELS = {"deepseek": "DeepSeek API", "codex_http": "ChatGPT 订阅（Codex 登录，HTTP 直连）", "codex_oauth": "OpenAI（Codex / ChatGPT 登录）"}
RHYTHM_DEFAULTS = {"quiet": 2.5, "active": 4.5, "cap": 10, "mentioned": 1, "followup": 4,
                   "latency": 1.5, "max_latency": 60, "max_gap": 5, "chars_per_second": 5}


@dataclass(frozen=True)
class Field:
    key: str
    kind: str                    # bool | int | float | str | text | lines | select
    label: str
    help: str = ""
    options: tuple[str, ...] = ()
    min: float | None = None
    max: float | None = None
    restart: bool = False        # takes effect after restarting `twin api`
    secret_hint: str = ""


@dataclass(frozen=True)
class Section:
    id: str
    title: str
    fields: tuple[Field, ...]
    help: str = ""
    wide: bool = False


SCHEMA: tuple[Section, ...] = (
    Section("agent", "Agent", (
        Field("dry_run", "bool", "预览模式（只生成预览，你批准后才发送）"),
        Field("owner_name", "str", "本人称呼", "群里别人怎么叫你；用于判断是不是在叫你"),
        Field("owner_ids", "lines", "主人账号（wxid，一行一个）", "这些账号的指令优先执行；私聊和群里都认。"),
        Field("owner_names", "lines", "主人昵称（一行一个）", "显示名会变，优先用 wxid；填群昵称也能认。"),
        Field("takeover_minutes", "float", "其他通道默认接管时长（分钟）", "会话可在接管时钟里单独设置。", min=0, max=1440),
        Field("context_messages", "int", "上下文消息数", "", min=4, max=200),
        Field("exemplars", "int", "检索示例数", "每轮给模型看几段你过去的真实回复", min=0, max=30),
        Field("persona", "text", "人设（persona）", "描述角色口吻，也可以补充账号本人的表达习惯。"),
        Field("web_access", "bool", "允许联网查资料", "微信里有人请它查资料时可以联网。配置了 DeepSeek 密钥时优先用 DeepSeek 搜索。"),
        Field("python_tools", "bool", "启用沙盒 Python", "执行小段计算程序。"),
        Field("draw_memes", "bool", "偶尔画图玩梗", "使用本机 Codex 的 ChatGPT 登录。画过的图会存进表情包库，之后可以按心情复用。默认每天不限张数，只有 10 秒防抖和并发保护。"),
        Field("never_sleeps", "bool", "不睡觉（一直醒着）", "生活活动不会选 sleep；可以 rest 短暂休息（不主动玩/浏览，但照回消息）；作息按北京时间。"),
        Field("draw_cooldown_minutes", "float", "画图冷却（分钟）", "两次画图之间至少等多久；默认 0，不冷却；只保留 10 秒防抖。", min=0, max=1440),
        Field("draw_daily_limit", "int", "每天最多几张", "每 24 小时最多生成几张；0 = 不限，默认不限。", min=0, max=1000),
        Field("draw_retry_seconds", "float", "防抖等待（秒）", "刚画过/刚失败时，至少等多久再试；默认 10 秒。", min=0, max=600),
        Field("natural_replies", "bool", "聊天中多接一句", "私聊和正在聊的群话题放宽发言门槛。"),
    )),
    Section("wechat", "微信", (
        Field("source", "select", "微信收件方式", "notifications 读取桌面通知并生成草稿",
              options=("native", "notifications"), restart=True),
        Field("reply_chats", "lines", "参与的会话（一行一个）", "显示名或微信号", restart=True),
        Field("scope", "select", "桌面通知覆盖范围", options=("list", "private", "all")),
        Field("blocklist", "lines", "忽略会话（一行一个）", "显示名或会话 ID"),
        Field("confirm_seconds", "float", "新消息等你决定（秒）",
              "接管台开着时，预览模式的私聊先等你选。超时交给 agent，设为 0 则直接处理。", min=0, max=300),
        Field("cat_mode_enabled", "bool", "允许聊天开启猫娘模式", "私聊和群聊都可以；对方明确说「变猫娘」之类才生效。"),
        Field("cat_mode_minutes", "float", "猫娘模式时长（分钟）", "到时自动回到平时的说话方式。",
              min=1, max=60),
        Field("owner_pause_seconds", "float", "微信默认接管时长（秒）", "手动接管和本人回复共用时钟。会话可单独设置。", min=0, max=3600),
        Field("focus_hold_minutes", "float", "微信在前台时暂停（分钟）", "", min=0, max=60),
        Field("flood_guard", "bool", "限制群聊发言频率", "每 5 分钟每个聊天最多 8 条（私聊 6+对方条数），防止连续刷屏；关掉后不限制。"),
        Field("poll_seconds", "float", "轮询间隔（秒）", "", min=0.5, max=30),
        Field("backfill", "int", "首次导入历史条数", "", min=0, max=2000, restart=True),
        Field("max_chars", "int", "单条气泡上限（字）", "", min=1, max=150),
        Field("native_vision_reply", "bool", "回复时直接看图", "把本轮图片、可用的表情或视频帧交给当前模型。"),
    )),
    Section("mind", "查看消息的节奏", (
        Field("presence", "bool", "参考本人平时的活跃时段"),
        Field("glance_seconds", "float", "查看前的基础等待（秒）", min=0, max=600),
        Field("max_defer_hours", "float", "非活跃时段最多推迟（小时）", min=0, max=24),
    )),
    Section("groups", "群聊", (
        Field("mode", "select", "群聊模式",
              "mentions：只在 @ 或有人回复你时；relevant：微信按整段群聊判断；observe：只记录；off：不参与",
              options=("mentions", "relevant", "observe", "off")),
        Field("threshold", "float", "其他通道的相关性阈值", "微信按整段群聊判断，不使用分数阈值。", min=0, max=20),
        Field("window", "int", "参考最近几条群消息", "", min=4, max=200),
        Field("cooldown_minutes", "float", "agent 发言后冷却（分钟）", "", min=0, max=240),
    )),
    Section("llm", "模型", (
        Field("backend", "select", "模型服务", "DeepSeek 用 DEEPSEEK_API_KEY。Codex OAuth 用本机的 ChatGPT 登录。", options=tuple(BACKENDS)),
        Field("focus_backend", "select", "主循环模型（思考+写回复）",
              "codex_http：用本机 Codex 的 ChatGPT 登录走订阅（不额外花钱），出错/额度用完自动切回 DeepSeek；deepseek：按量付费 API。改完需重启桥。",
              options=("deepseek", "codex_http")),
        Field("focus_model", "str", "主循环 Codex 模型", "留空用 gpt-5.6-luna。"),
        Field("writer_backend", "select", "写回复（说出口的话）",
              "deepseek：思考走订阅、说话仍用 DeepSeek（语气更像人）；留空：和主循环同一个模型。改完需重启桥。",
              options=("", "deepseek")),
        Field("deepseek_model", "str", "DeepSeek 模型", "V4.1 Flash 填 deepseek-flash。"),
        Field("codex_model", "str", "Codex OAuth 模型", "留空用 Codex CLI 默认模型，也可填账号支持的模型 ID。"),
        Field("model", "str", "其他后端模型名", "留空用对应后端默认值。"),
        Field("base_url", "str", "base_url", "openai_compat 用"),
        Field("api_key_env", "str", "密钥环境变量名", "密钥本身写在 .env，不在这里"),
        Field("effort", "str", "effort / reasoning", "如 none、low、medium、high"),
        Field("max_tokens", "int", "max_tokens", "", min=64, max=64000),
        Field("timeout", "float", "超时（秒）", "", min=5, max=600),
        Field("fallback", "lines", "备用后端（一行一个）",
              "主后端出错（余额不足、密钥失效、超时）时依次尝试，如 codex_cli:gpt-5.6-luna、claude_cli；冒号后是模型名"),
    )),
    Section("rhythm", "节奏（秒）", tuple(
        Field(key, "float", label, help, min=0, max=3600) for key, label, help in (
            ("quiet", "安静多久算说完", "对方停下多少秒后开始处理"),
            ("active", "聊得正热时的等待", ""),
            ("cap", "最长攒消息", "连发时最多等多久就开始处理"),
            ("mentioned", "被 @ 时的等待", ""),
            ("followup", "说完后追问窗口", ""),
            ("latency", "最短回复延迟", "没有你的历史延迟样本时用"),
            ("max_latency", "最长回复延迟", ""),
            ("max_gap", "多条气泡最大间隔", ""),
            ("chars_per_second", "打字速度（字/秒）", ""),
        )), help="真实回复延迟优先从你的历史聊天学习；这里是兜底和上限。", wide=True),
    Section("exploration", "兴趣与探索", (
        Field("interests", "lines", "兴趣（一行一个）"),
        Field("start_urls", "lines", "起始网址（一行一个）"),
        Field("heartbeat", "bool", "定时自己去逛"),
        Field("contextual_heartbeat", "bool", "空闲时主动找资料", "从最近的事和兴趣里挑值得查的公开话题，结果记到动态。"),
        Field("interval_minutes", "float", "间隔（分钟）", "", min=1, max=10080),
        Field("daily_limit", "int", "每天最多几次", "", min=0, max=100),
        Field("max_steps", "int", "每次最多几步", "", min=1, max=50),
    )),
)

LIVE_SECTIONS = {"agent": "agent", "wechat": "wechat", "groups": "groups", "llm": "llm",
                 "exploration": "exploration", "mind": "mind"}


def _target(cfg: Config, section: str):
    return getattr(cfg, LIVE_SECTIONS[section]) if section in LIVE_SECTIONS else None


def _current(cfg: Config, section: str, key: str) -> Any:
    if section == "rhythm":
        return cfg.rhythm.get(key, RHYTHM_DEFAULTS[key])
    return getattr(_target(cfg, section), key)


def describe(cfg: Config) -> dict:
    sections = []
    for section in SCHEMA:
        fields = []
        for f in section.fields:
            item = {"key": f.key, "kind": f.kind, "label": f.label, "help": f.help,
                    "value": _current(cfg, section.id, f.key), "restart": f.restart}
            if f.options:
                item["options"] = list(f.options)
            if section.id == "llm" and f.key == "backend":
                item["option_labels"] = BACKEND_LABELS
            if f.min is not None:
                item["min"] = f.min
            if f.max is not None:
                item["max"] = f.max
            fields.append(item)
        sections.append({"id": section.id, "title": section.title, "help": section.help,
                         "wide": section.wide, "fields": fields})
    llm = cfg.llm
    needed = {"deepseek": "DEEPSEEK_API_KEY", "openai_compat": llm.api_key_env,
              "anthropic": "ANTHROPIC_API_KEY"}.get(llm.backend)
    return {"sections": sections, "secrets": {"llm": bool(cfg.secret(needed)) if needed else None}}


def _coerce(f: Field, raw: Any) -> Any:
    label = f.label
    if f.kind == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.lower() in {"on", "true", "1", "yes"}:
            return True
        if isinstance(raw, str) and raw.lower() in {"", "off", "false", "0", "no"}:
            return False
        raise ValueError(f"{label} 需要是开/关")
    if f.kind in {"int", "float"}:
        if isinstance(raw, bool):
            raise ValueError(f"{label} 需要是数字")
        try:
            value = int(float(raw)) if f.kind == "int" else float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{label} 需要是数字") from None
        if (f.min is not None and value < f.min) or (f.max is not None and value > f.max):
            raise ValueError(f"{label} 需要在 {f.min if f.min is not None else '-∞'}–"
                             f"{f.max if f.max is not None else '∞'} 之间")
        return value
    if f.kind == "lines":
        items = raw.splitlines() if isinstance(raw, str) else raw
        if not isinstance(items, list):
            raise ValueError(f"{label} 需要是列表")
        values = [str(item).strip() for item in items if str(item).strip()]
        if f.key == "fallback" and (bad := [v for v in values if v.partition(":")[0] not in BACKENDS]):
            raise ValueError(f"{label} 里不认识的后端：{'、'.join(bad)}")
        return values
    if not isinstance(raw, str):
        raise ValueError(f"{label} 需要是文字")
    value = raw if f.kind == "text" else raw.strip()
    if f.kind == "select" and value not in f.options:
        raise ValueError(f"{label} 只能是 {' / '.join(f.options)}")
    if f.key == "owner_name" and not value:
        raise ValueError("本人称呼不能为空")
    return value


@dataclass
class Applied:
    values: dict[str, dict[str, Any]] = field(default_factory=dict)
    changed: list[str] = field(default_factory=list)
    restart: list[str] = field(default_factory=list)


def validate(updates: dict) -> Applied:
    """Coerce `{section: {key: value}}`; unknown sections/keys are errors."""
    if not isinstance(updates, dict):
        raise ValueError("settings must be an object")
    known = {s.id: {f.key: f for f in s.fields} for s in SCHEMA}
    result = Applied()
    for section, values in updates.items():
        if section not in known or not isinstance(values, dict):
            raise ValueError(f"unknown settings section {section!r}")
        for key, raw in values.items():
            if key not in known[section]:
                raise ValueError(f"unknown setting {section}.{key}")
            result.values.setdefault(section, {})[key] = _coerce(known[section][key], raw)
    return result


def apply(cfg: Config, updates: dict) -> Applied:
    """Validate and write onto the live config. Raises ValueError, changing nothing, on bad input."""
    result = validate(updates)
    restart_keys = {(s.id, f.key) for s in SCHEMA for f in s.fields if f.restart}
    for section, values in result.values.items():
        for key, value in values.items():
            if _current(cfg, section, key) == value:
                continue
            name = f"{section}.{key}"
            result.changed.append(name)
            if (section, key) in restart_keys:
                result.restart.append(name)
            if section == "rhythm":
                cfg.rhythm = {**cfg.rhythm, key: value}
            else:
                setattr(_target(cfg, section), key, value)
    return result


def persist(root: Path, values: dict[str, dict[str, Any]]):
    """Merge validated values into config.toml, keeping a timestamped backup."""
    if not values:
        return
    path = root / "config.toml"
    data = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for section, items in values.items():
        data.setdefault(section, {}).update(items)
    if path.exists():
        backup = root / f"config.toml.bak-{int(time.time())}"
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    path.write_text(tomli_w.dumps(data, multiline_strings=True), encoding="utf-8")
