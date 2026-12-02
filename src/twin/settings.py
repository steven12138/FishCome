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
from dataclasses import dataclass, field, replace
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
    id: str                      # unique per block in the form
    title: str
    fields: tuple[Field, ...]
    help: str = ""
    wide: bool = False
    page: str = "advanced"       # which tab of the settings page
    target: str = ""             # config section written to (default: id)

    @property
    def section(self) -> str:
        return self.target or self.id


PAGES = (("basic", "基本"), ("models", "模型与 API"), ("talk", "说话与节奏"), ("wechat", "微信"),
         ("tools", "能力与工具"), ("initiative", "主动与兴趣"), ("advanced", "旧引擎与高级"))


SCHEMA: tuple[Section, ...] = (
    Section("agent_identity", "身份", (
        Field("dry_run", "bool", "预览模式（只生成预览，你批准后才发送）"),
        Field("owner_name", "str", "本人称呼", "群里别人怎么叫你；用于判断是不是在叫你"),
        Field("owner_ids", "lines", "主人账号（wxid，一行一个）", "这些账号的指令优先执行；私聊和群里都认。"),
        Field("owner_names", "lines", "主人昵称（一行一个）", "显示名会变，优先用 wxid；填群昵称也能认。"),
        Field("self_identity", "str", "agent 自己是谁", "比如 大肥鱼；留空 = 以本人称呼的身份说话。"),
        Field("persona", "text", "人设（persona）", "描述角色口吻，也可以补充账号本人的表达习惯。"),
        Field("never_sleeps", "bool", "不睡觉（一直醒着）", "生活活动不会选 sleep；可以 rest 短暂休息（不主动玩/浏览，但照回消息）；作息按北京时间。"),
    ), page="basic", target="agent"),
    Section("agent_talk", "说话", (
        Field("natural_replies", "bool", "聊天中多接一句", "私聊和正在聊的群话题放宽发言门槛。"),
        Field("humanize", "bool", "去 AI 腔", "写回复时在提示词里带上聊天去 AI 味规则（翻译腔套话、总结升华、造词…）；只提醒，不检查、不改写。"),
        Field("context_messages", "int", "上下文消息数", "", min=4, max=200),
        Field("exemplars", "int", "检索示例数", "每轮给模型看几段你过去的真实回复", min=0, max=30),
    ), page="talk", target="agent"),
    Section("agent_tools", "能力", (
        Field("web_access", "bool", "允许联网查资料", "微信里有人请它查资料时可以联网。配置了 DeepSeek 密钥时优先用 DeepSeek 搜索。"),
        Field("python_tools", "bool", "启用沙盒 Python", "执行小段计算程序。自带 sympy、numpy、scipy、pandas、matplotlib、networkx 等，缺的包它可以自己装（只装现成 wheel）。"),
        Field("python_network", "bool", "沙盒 Python 可以联网", "代码能上外网（下载数据、调公开 API）。跑在单独的网络空间里，碰不到这台机器上的本地服务（桥、控制台、浏览器容器）；需要装 passt（pasta），没装时始终断网。"),
        Field("draw_memes", "bool", "偶尔画图玩梗", "使用本机 Codex 的 ChatGPT 登录。画过的图会存进表情包库，之后可以按心情复用。默认每天不限张数，只有 10 秒防抖和并发保护。"),
        Field("draw_cooldown_minutes", "float", "画图冷却（分钟）", "两次画图之间至少等多久；默认 0，不冷却；只保留 10 秒防抖。", min=0, max=1440),
        Field("draw_daily_limit", "int", "每天最多几张", "每 24 小时最多生成几张；0 = 不限，默认不限。", min=0, max=1000),
        Field("draw_retry_seconds", "float", "防抖等待（秒）", "刚画过/刚失败时，至少等多久再试；默认 10 秒。", min=0, max=600),
    ), page="tools", target="agent"),
    Section("agent_initiative", "主动开话题", (
        Field("initiative_mode", "select", "主动开话题", "auto：它自己挑（私聊熟人，加上它最近发过言、已经安静下来的群）；"
              "list：只在下面名单里的聊天；off：不主动找任何人。别人找它照常回。也可以在控制台「主动」页逐个勾选。",
              options=("auto", "list", "off")),
        Field("initiative_chats", "lines", "允许主动开话题的聊天（一行一个，list 模式用）",
              "wxid / xxx@chatroom，或者群名、好友备注/昵称。"),
    ), page="initiative", target="agent"),
    Section("agent_takeover", "接管", (
        Field("takeover_minutes", "float", "其他通道默认接管时长（分钟）", "会话可在接管时钟里单独设置。", min=0, max=1440),
    ), page="wechat", target="agent"),
    Section("agent_legacy", "回复引擎", (
        Field("loop", "select", "回复引擎", "focus：单一主循环（一个人同时看所有聊天）；留空：旧的每聊天一个会话。改完需重启桥。",
              options=("focus", ""), restart=True),
        Field("core_loop", "bool", "旧引擎：工具式单回合", "只在回复引擎留空时有用。", restart=True),
        Field("lookups", "bool", "旧引擎：决定前先查记录", "只在回复引擎留空时有用。"),
        Field("self_review", "bool", "旧引擎：发前自审", "只在回复引擎留空时有用。"),
        Field("voice_pass", "bool", "旧引擎：按本人原话改写措辞", "只在回复引擎留空时有用。"),
    ), page="advanced", target="agent"),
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
        Field("cat_mode_idle_hours", "float", "猫娘模式沉默结束（小时）", "开启后聊天安静这么久就结束；0 = 不按沉默结束。",
              min=0, max=48),
        Field("owner_pause_seconds", "float", "微信默认接管时长（秒）", "手动接管和本人回复共用时钟。会话可单独设置。", min=0, max=3600),
        Field("focus_hold_minutes", "float", "微信在前台时暂停（分钟）", "", min=0, max=60),
        Field("flood_guard", "bool", "限制群聊发言频率", "每 5 分钟每个聊天最多 8 条（私聊 6+对方条数），防止连续刷屏；关掉后不限制。"),
        Field("poll_seconds", "float", "轮询间隔（秒）", "", min=0.5, max=30),
        Field("backfill", "int", "首次导入历史条数", "", min=0, max=2000, restart=True),
        Field("max_chars", "int", "单条气泡上限（字）", "", min=1, max=150),
        Field("native_vision_reply", "bool", "回复时直接看图", "把本轮图片、可用的表情或视频帧交给当前模型。"),
        Field("media", "bool", "解码图片/表情/视频帧", "存到 data/media，看图和表情包库都靠它。", restart=True),
        Field("vision", "bool", "给图片写描述", "用「模型服务」及其备用里能看图的模型描述图片和表情。"),
        Field("sticker_download", "bool", "从微信 CDN 下载表情", "本地缓存格式解不开时用。"),
        Field("voice_transcribe", "bool", "语音自动转文字", "点微信自带的「转文字」。"),
    )),
    Section("mind", "查看消息的节奏", (
        Field("presence", "bool", "参考本人平时的活跃时段"),
        Field("glance_seconds", "float", "查看前的基础等待（秒）", min=0, max=600),
        Field("max_defer_hours", "float", "非活跃时段最多推迟（小时）", min=0, max=24),
        Field("embeddings", "bool", "按意思回想（本地向量）", "回想记忆时除了字面重合也按意思找；关掉只用字面匹配。改完需重启桥。",
              restart=True),
        Field("embed_model", "str", "向量模型", "fastembed 支持的模型名，第一次用会下载到 data/models。", restart=True),
        Field("consolidate_idle_minutes", "float", "空闲整理记忆（分钟）",
              "安静这么久后，把聊天里对方提的要求整理成对这个人的固定规矩；0 = 不整理。", min=0, max=240),
        Field("rewrite_on_interrupt", "bool", "被打断时改写后照发",
              "写回复时对方又发了消息：把新消息一起考虑进去重写一次再发，而不是扔掉草稿。"),
    )),
    Section("groups", "群聊", (
        Field("mode", "select", "群聊模式",
              "mentions：只在 @ 或有人回复你时；relevant：微信按整段群聊判断；observe：只记录；off：不参与",
              options=("mentions", "relevant", "observe", "off")),
        Field("threshold", "float", "其他通道的相关性阈值", "微信按整段群聊判断，不使用分数阈值。", min=0, max=20),
        Field("window", "int", "参考最近几条群消息", "", min=4, max=200),
        Field("cooldown_minutes", "float", "agent 发言后冷却（分钟）", "", min=0, max=240),
    )),
    Section("llm", "谁来干什么", (
        Field("focus_backend", "model", "主循环（思考、工具、读网页、记忆）",
              "codex_http：ChatGPT 订阅（不额外花钱，出错自动切回 DeepSeek）；deepseek：按量付费；也可以选你在上面加的服务。保存后下一次调用就换。"),
        Field("writer_backend", "model", "写回复（说出口的话）", "留空 = 和主循环同一个。"),
        Field("backend", "model", "后台（日常活动、主动找人、空闲探索、看图）"),
        Field("fallback", "lines", "后台的备用（一行一个）",
              "后台出错（余额不足、密钥失效、超时）时依次换用，写法同上，比如 deepseek:deepseek-flash 或 我的服务:模型名"),
    ), page="models"),
    Section("llm_models", "内置服务的模型", (
        Field("deepseek_model", "str", "DeepSeek 模型", "V4.1 Flash 填 deepseek-flash。"),
        Field("focus_model", "str", "ChatGPT 订阅模型", "主循环或写回复走 codex_http 时用；留空用 gpt-5.6-luna。"),
        Field("focus_effort", "select", "GPT 思考强度", "只用于主循环的 GPT 思考。", options=("low", "medium", "high")),
        Field("draw_model", "str", "画图模型（GPT 订阅）", "留空用上面的订阅模型。"),
    ), page="models", target="llm"),
    Section("llm_advanced", "模型（旧字段）", (
        Field("codex_model", "str", "Codex OAuth 模型", "留空用 Codex CLI 默认模型。"),
        Field("model", "str", "后台模型名（旧）", "后台选内置的 codex_cli / claude_cli 等时用。"),
        Field("base_url", "str", "openai_compat base_url（旧）", "建议改用「模型与 API」里的服务列表。"),
        Field("api_key_env", "str", "openai_compat 密钥环境变量名（旧）"),
        Field("effort", "str", "effort / reasoning", "如 none、low、medium、high"),
        Field("max_tokens", "int", "max_tokens", "", min=64, max=64000),
        Field("timeout", "float", "超时（秒）", "", min=5, max=600),
    ), page="advanced", target="llm"),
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
        Field("browser_ws", "str", "浏览器容器地址", "web_lookup 用的独立 Chromium（ws://…）；留空不能读网页原文。", restart=True),
        Field("search_url", "str", "本地搜索（SearXNG）地址", "scripts/twin-search.sh 起的元搜索，如 http://127.0.0.1:8772；"
              "和浏览器里的 Bing 一起查。.env 里有 BOCHA_API_KEY / TAVILY_API_KEY 时也会用。"),
        Field("firefox_cookies", "bool", "浏览器用我 Firefox 的登录", "把你 Firefox 里的 cookie 借给 agent 的浏览器（知乎、小红书、B 站等直接是登录状态）；Firefox 里的 cookie 变了一分钟内跟上。"),
        Field("firefox_profile", "str", "Firefox profile", "留空自动选最近在用的那个；也可以填目录或 profiles.ini 里的名字。"),
    )),
    Section("telegram", "Telegram", (
        Field("reply_chats", "lines", "参与的聊天（一行一个）",
              "数字 id 或 @用户名。只有这些聊天会自动回复；别的私聊和群消息只记下来。"),
        Field("news_channels", "lines", "空闲时看的频道（一行一个）",
              "@用户名、t.me 链接、数字 id，或者频道在你 Telegram 列表里显示的名字（如 风向旗）。只读不发。"),
    ), help="登录和开关在控制台「Telegram」页；保存后马上生效，不用重启。"),
)

_PAGE_OF = {"wechat": "wechat", "telegram": "initiative", "mind": "talk", "groups": "talk",
            "rhythm": "talk", "exploration": "initiative"}
SCHEMA = tuple(replace(sec, page=_PAGE_OF[sec.id]) if sec.id in _PAGE_OF else sec for sec in SCHEMA)

LIVE_SECTIONS = {"agent": "agent", "wechat": "wechat", "groups": "groups", "llm": "llm",
                 "exploration": "exploration", "mind": "mind", "telegram": "telegram"}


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
                    "value": _current(cfg, section.section, f.key), "restart": f.restart}
            if f.options:
                item["options"] = list(f.options)
            if f.kind == "model":
                choices = model_choices(cfg, allow_same=f.key == "writer_backend")
                item["options"] = [value for value, _ in choices]
                item["option_labels"] = dict(choices)
            if f.min is not None:
                item["min"] = f.min
            if f.max is not None:
                item["max"] = f.max
            fields.append(item)
        sections.append({"id": section.id, "title": section.title, "help": section.help,
                         "wide": section.wide, "fields": fields, "page": section.page,
                         "target": section.section})
    llm = cfg.llm
    needed = {"deepseek": "DEEPSEEK_API_KEY", "openai_compat": llm.api_key_env,
              "anthropic": "ANTHROPIC_API_KEY"}.get(llm.backend)
    return {"sections": sections, "pages": [{"id": i, "title": t} for i, t in PAGES],
            "secrets": {"llm": bool(cfg.secret(needed)) if needed else None}}


def backend_names(cfg: Config | None) -> list[str]:
    from .llm import provider_names
    return BACKENDS + (provider_names(cfg) if cfg is not None else [])


def model_choices(cfg: Config, allow_same: bool = False) -> list[tuple[str, str]]:
    """What a model role can be set to: the built-in services, then every model of every provider
    the owner added (as "provider:model")."""
    out = [("", "同主循环")] if allow_same else []
    out += [("deepseek", "DeepSeek API"), ("codex_http", "ChatGPT 订阅（Codex 登录）")]
    for p in getattr(cfg.llm, "providers", None) or []:
        if not isinstance(p, dict) or not p.get("name"):
            continue
        models = [m for m in p.get("models") or [] if m]
        if not models:
            out.append((p["name"], f"{p['name']}（没填模型）"))
        out += [(f"{p['name']}:{m}", f"{p['name']} · {m}") for m in models]
    out += [(b, BACKEND_LABELS.get(b, b)) for b in BACKENDS if b not in ("deepseek", "codex_http")]
    current = [cfg.llm.focus_backend, cfg.llm.writer_backend, cfg.llm.backend]
    for value in current:         # whatever is set now stays selectable, even if it's unusual
        if value and value not in dict(out):
            out.append((value, value))
    return out


def _coerce(f: Field, raw: Any, backends: list[str] | None = None) -> Any:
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
        if f.key == "fallback" and (bad := [v for v in values if v.partition(":")[0] not in (backends or BACKENDS)]):
            raise ValueError(f"{label} 里不认识的后端：{'、'.join(bad)}")
        return values
    if not isinstance(raw, str):
        raise ValueError(f"{label} 需要是文字")
    value = raw if f.kind == "text" else raw.strip()
    if f.kind == "model":
        if value == "" and f.key == "writer_backend":
            return value
        if value.partition(":")[0] not in (backends or BACKENDS):
            raise ValueError(f"{label}：不认识的服务 {value.partition(':')[0]!r}（先在「模型与 API」里加上）")
        return value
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


def validate(updates: dict, cfg: Config | None = None) -> Applied:
    """Coerce `{section: {key: value}}` — section is a form block id or a config section
    (agent, llm, …); values come back keyed by config section. Unknown keys are errors."""
    if not isinstance(updates, dict):
        raise ValueError("settings must be an object")
    by_block = {s.id: s for s in SCHEMA}
    by_target: dict[str, dict[str, Field]] = {}
    for sec in SCHEMA:
        for f in sec.fields:
            by_target.setdefault(sec.section, {})[f.key] = f
    backends = backend_names(cfg)
    result = Applied()
    for section, values in updates.items():
        if not isinstance(values, dict):
            raise ValueError(f"unknown settings section {section!r}")
        target = by_block[section].section if section in by_block else section
        if target not in by_target:
            raise ValueError(f"unknown settings section {section!r}")
        for key, raw in values.items():
            if key not in by_target[target]:
                raise ValueError(f"unknown setting {section}.{key}")
            result.values.setdefault(target, {})[key] = _coerce(by_target[target][key], raw, backends)
    return result


def apply(cfg: Config, updates: dict) -> Applied:
    """Validate and write onto the live config. Raises ValueError, changing nothing, on bad input."""
    result = validate(updates, cfg)
    restart_keys = {(s.section, f.key) for s in SCHEMA for f in s.fields if f.restart}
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


def _chain(llm) -> list[str]:
    """backend:model names an LLM object answers with, primary first (meter and fallback unwrapped)."""
    from .llm.usage import MeteredLLM
    while isinstance(llm, MeteredLLM):
        llm = llm.llm
    if llm is None:
        return []
    names = []
    for backend in getattr(llm, "backends", None) or [llm]:
        names += _chain(backend) if getattr(backend, "backends", None) else [str(getattr(backend, "name", backend))]
    return list(dict.fromkeys(names))


def models_overview(cfg: Config, hub=None) -> list[dict]:
    """Which model does what right now — read from the running objects when the bridge has them,
    so the panel shows what is actually answering, not only what the config says."""
    rows: list[dict] = []
    focus = getattr(hub, "focus", None) if hub is not None else None
    agent = getattr(hub, "agent", None) if hub is not None else None
    if focus is not None:
        mind = _chain(focus.llm)
        rows.append({"role": "主循环：思考、工具、读网页", "models": mind, "keys": ["llm.focus_backend", "llm.focus_model"]})
        rows.append({"role": "写回复（说出口的话）", "models": _chain(focus.writer), "keys": ["llm.writer_backend"]})
        rows.append({"role": "记忆：折叠、日记、人物档案、整理规矩", "models": mind, "keys": ["llm.focus_backend"]})
    if agent is not None:
        rows.append({"role": "日常活动、主动找人、空闲探索", "models": _chain(agent.llm),
                     "keys": ["llm.backend", "llm.model", "llm.fallback"]})
    try:
        from .vision import Vision
        seen = [f"{b}:{m}" if m else b for b, m in Vision(cfg).candidates()]
    except Exception:
        seen = []
    rows.append({"role": "看图写描述", "models": seen if cfg.wechat.vision else [], "note": "" if cfg.wechat.vision else "已关闭",
                 "keys": ["wechat.vision", "llm.backend", "llm.fallback"]})
    if cfg.agent.draw_memes:
        from .llm import codex_http
        model = cfg.llm.draw_model or cfg.llm.focus_model or cfg.llm.codex_model or "gpt-6-luna"
        rows.append({"role": "画图", "models": [f"codex_http:{model}" if codex_http.available() else "codex_cli"],
                     "keys": ["llm.draw_model"]})
    if cfg.agent.web_access:
        from .tools.deepseek_search import SEARCH_MODEL
        engines = [name for name, on in (("bocha", cfg.secret("BOCHA_API_KEY")), ("tavily", cfg.secret("TAVILY_API_KEY")),
                                          ("searxng/360+搜狗", cfg.exploration.search_url),
                                          ("浏览器 Bing", cfg.exploration.browser_ws)) if on]
        backup = [f"deepseek:{SEARCH_MODEL}（只有摘要）"] if cfg.secret("DEEPSEEK_API_KEY") else []
        rows.append({"role": "联网搜索（结果 + 自动读前两页）", "models": engines + backup,
                     "note": "" if engines else "只有 DeepSeek 摘要，建议开搜索容器",
                     "keys": ["agent.web_access", "exploration.search_url", "exploration.browser_ws"]})
    embedder = getattr(focus, "embedder", None) if focus is not None else None
    if cfg.mind.embeddings:
        state = ("已加载" if embedder.ready else (f"没加载：{embedder.failed}" if embedder.failed else "加载中")) \
            if embedder is not None else "重启桥后生效"
        rows.append({"role": "记忆向量（本地，按意思回想）", "models": [f"fastembed:{cfg.mind.embed_model}"], "note": state,
                     "keys": ["mind.embeddings", "mind.embed_model"]})
    return rows
