"""Configuration: `config.toml` for behaviour, `.env` for secrets.

`.env` accepts plain `key=value` lines. For Telegram the short forms `id=` and
`hash=` are accepted as aliases of TELEGRAM_API_ID / TELEGRAM_API_HASH.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ENV_ALIASES = {
    "id": "TELEGRAM_API_ID",
    "api_id": "TELEGRAM_API_ID",
    "hash": "TELEGRAM_API_HASH",
    "api_hash": "TELEGRAM_API_HASH",
    "phone": "TELEGRAM_PHONE",
}


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip().strip('"').strip("'")
        values[ENV_ALIASES.get(key.lower(), key)] = value
    return values


@dataclass
class LLMConfig:
    backend: str = "codex_cli"
    model: str = ""               # empty = backend default
    effort: str = "low"
    base_url: str = ""            # openai_compat
    api_key_env: str = "OPENAI_API_KEY"
    timeout: float = 120.0
    max_tokens: int = 2048
    fallback: list[str] = field(default_factory=list)  # backends tried in order if this one fails
    deepseek_model: str = "deepseek-flash"
    codex_model: str = ""  # empty = default from the installed Codex CLI
    # The main loop (thinking + the writer): "deepseek" (paid API) or "codex_http" (ChatGPT
    # subscription through the Codex login, DeepSeek as fallback).
    focus_backend: str = "deepseek"
    focus_model: str = ""         # codex_http model; empty = llm.model or gpt-5.6-luna
    focus_effort: str = "low"     # GPT reasoning for the planner, independent of the writer
    writer_backend: str = ""      # the words that go out: "deepseek" / "codex_http", or "" = same as focus_backend
    # Backups per role, tried in order when the one before errors ("service:model" each). None = not
    # set yet: the main loop then falls back to DeepSeek (when there is a key), the writer to the
    # main loop's chain. `fallback` above is the background role's list.
    focus_fallback: list[str] | None = None
    writer_fallback: list[str] | None = None
    draw_model: str = ""          # draw_meme on the subscription; empty = focus_model
    draw_fallback: list[str] = field(default_factory=list)  # more subscription models to draw with, in order
    # What the owner changed about the built-in services (llm/services.py): {deepseek: {api_key, models}, ...}.
    services: dict = field(default_factory=dict)
    # OpenAI-compatible services the owner added in the console: [{name, base_url, api_key, models: [...]}].
    # A role (backend / focus_backend / writer_backend / fallback) then names "name" or "name:model".
    providers: list[dict] = field(default_factory=list)

    @property
    def selected_model(self) -> str:
        if self.backend == "deepseek":
            return self.deepseek_model or "deepseek-flash"
        if self.backend == "codex_oauth":
            return self.codex_model
        return self.model

    @property
    def selected_effort(self) -> str:
        return {"deepseek": "none", "codex_oauth": "low"}.get(self.backend, self.effort)


@dataclass
class TelegramConfig:
    enabled: bool = False
    session: str = "data/telegram"
    reply_chats: list[str] = field(default_factory=list)   # chat ids or @usernames allowed to auto-reply
    backfill: int = 200          # messages per chat imported on first sight
    news_channels: list[str] = field(default_factory=list)  # channels to read in free time (@name, link, id or title); never sent to


@dataclass
class WeChatConfig:
    enabled: bool = False
    source: str = "native"  # native | notifications (desktop previews only)
    poll_seconds: float = 1.5
    instance: str = "host"         # host: the owner's own client | sandbox:<name>: a client from `wxkit sandbox start <name>`
    data_root: str = "~/Documents/WeChat_Data/xwechat_files"   # host client's data (fallback when no process)
    reply_chats: list[str] = field(default_factory=list)  # display names or stable accounts
    backfill: int = 0             # messages imported per chat on first sight
    confirm_seconds: float = 20.0  # UI "take over?" hold per private message; 0 disables
    cat_mode_enabled: bool = True  # private chats can explicitly ask for this style
    cat_mode_minutes: float = 10  # expires after the most recent activation request (0: never by time)
    cat_mode_idle_hours: float = 3  # ...but a chat quiet this long ends it (0: never)
    owner_pause_seconds: float = 30  # per-chat pause after a human sends a message
    focus_hold_minutes: float = 2  # WeChat in the foreground pauses the agent this long
    flood_guard: bool = True       # cap how many messages the agent sends per chat per 5 min
    scope: str = "private"         # list: only reply_chats | private: every private chat | all: + groups
    sandbox_chat: str = "filehelper"  # native note-to-self messages exercise the configured reply path
    blocklist: list[str] = field(default_factory=list)  # never read or answer these (names or ids)
    media: bool = True             # decode pictures/stickers/video frames into data/media
    vision: bool = True            # describe them with the configured model (if it takes images)
    native_vision_reply: bool = False  # attach current WeChat images to the reply model as well
    sticker_download: bool = False  # fetch stickers from WeChat's CDN (the local cache format is not decoded)
    voice_transcribe: bool = True   # click WeChat's own "Convert to text" under incoming voice messages


@dataclass
class GroupConfig:
    """How the agent decides whether a group message concerns it."""
    mode: str = "mentions"        # mentions | relevant | observe | off
    threshold: float = 4.0
    window: int = 24              # messages of recent group context
    cooldown_minutes: float = 10  # after the agent spoke, require a stronger signal


@dataclass
class MindConfig:
    """The attention loop that decides which chat to look at next."""
    presence: bool = True          # follow the owner's usual hours (sleep at night)
    glance_seconds: float = 3.0    # base time to notice a new message while around
    max_defer_hours: float = 9.0
    # Memory (focus loop): semantic recall next to the n-gram match, and the idle-time pass that
    # turns what people asked of me into standing per-person rules (editable memory blocks).
    embeddings: bool = True
    embed_model: str = "BAAI/bge-small-zh-v1.5"   # local ONNX model via fastembed, downloaded once
    consolidate_idle_minutes: float = 4.0          # quiet this long → tidy memory blocks (0 = never)
    rewrite_on_interrupt: bool = True              # new lines while writing: rewrite once and send, don't drop
    # New memory and context (docs/LOOP_TOOLS.md §5): clean episodes, this chat's own past on screen,
    # recall only from curated memory, first-person summary that resets daily, longer screen.
    # False = the original behaviour, unchanged.
    memory_v2: bool = True


@dataclass
class AgentConfig:
    dry_run: bool = True           # log replies instead of sending
    setup_done: bool = True        # False (profiles/starter): the console opens the first-run wizard
    takeover_minutes: float = 15   # stay silent in a chat after the human types there
    context_messages: int = 30
    exemplars: int = 8
    owner_name: str = "我"
    self_identity: str = ""       # who the agent itself is (e.g. 大肥鱼); empty = speak as owner_name
    owner_ids: list[str] = field(default_factory=list)    # the owner's account(s): obey them in any chat
    owner_names: list[str] = field(default_factory=list)  # display-name fallback (ids are stable)
    initiative_mode: str = "auto"  # starting topics: auto (its own judgement) | list (only initiative_chats) | off
    initiative_chats: list[str] = field(default_factory=list)  # chats it may start a topic in, in list mode (id or title)
    persona: str = ""             # stable owner-provided traits and conversational preferences
    independent_persona: bool = False  # speak as the configured character instead of imitating the account owner
    natural_replies: bool = False  # give active conversations a less conservative reply threshold
    foreign_ai_markers: list[str] = field(default_factory=list)  # lines from another bot on this account
    # A bot that used to run on this account: its lines (with these markers, before this time)
    # stay out of history and style even after its markers became normal owner speech.
    legacy_bot_markers: list[str] = field(default_factory=list)
    legacy_bot_until: float = 0.0
    web_access: bool = False      # let the agent look things up on the web in real chats
    python_tools: bool = False    # allow WeChat turns to execute code inside the Python sandbox
    python_network: bool = False  # sandbox code may use the internet (own namespace via pasta; host loopback unreachable)
    draw_memes: bool = False      # use the logged-in Codex image tool for occasional WeChat replies
    never_sleeps: bool = False    # this persona never sleeps; life picks only awake activities
    draw_cooldown_minutes: float = 0.0   # no cooldown by default
    draw_daily_limit: int = 0      # 0 = no daily cap
    draw_retry_seconds: float = 10.0    # debounce after an attempt
    lookups: bool = False         # before deciding, let the model search history / other chats / memory / web
    self_review: bool = False     # the agent approves, edits or drops its own draft before sending
    core_loop: bool = False       # one agent handles each event with WeChat-as-tools (native tool calling)
    loop: str = ""                # "focus": the single main loop (twin/focus, after MaiBot); "" = per-chat sessions
    voice_pass: bool = False      # rewrite each reply's wording from the owner's real messages (same meaning)
    humanize: bool = True         # tell the writer how not to sound like an AI (prompt only, no output check)


@dataclass
class BrainConfig:
    """Who decides and writes replies: Twin's own agent, or MaiBot through /api/brain."""
    engine: str = "twin"          # twin | maibot
    chats: list[str] = field(default_factory=list)  # "channel:chat" or bare chat ids; empty = every chat
    stale_recheck: bool = True    # refuse a send when newer messages arrived after what the brain saw


@dataclass
class ExplorationConfig:
    interests: list[str] = field(default_factory=list)
    start_urls: list[str] = field(default_factory=list)
    heartbeat: bool = False
    contextual_heartbeat: bool = False  # choose what to investigate from current state
    interval_minutes: float = 60
    daily_limit: int = 3
    max_steps: int = 8
    browser_ws: str = ""       # optional endpoint for a separate Chromium container
    search_url: str = ""       # local SearXNG (scripts/twin-search.sh), e.g. http://127.0.0.1:8772
    firefox_cookies: bool = False  # lend the owner's Firefox logins to the agent's browser
    firefox_profile: str = ""      # profile dir or name; empty = the one whose cookies changed last


@dataclass
class GemConfig:
    """The fine-tuned mouth (docs/FINETUNE.md): a local llama-server with the owner-trained model."""
    enabled: bool = False          # write replies with it (switchable live from the console)
    version: str = "v2"            # v2: instinct + translate (docs/FINETUNE.md §6); v1: the first model, continue-only
    base_url: str = "http://127.0.0.1:8780/v1"
    model_file: str = "data/gem/gem-e4b-twin-v2-Q8_0.gguf"        # relative: profile dir, then repository
    mmproj_file: str = "data/gem/mmproj-gem-e4b-twin.gguf"
    stickers: str = "data/gem/stickers.json"               # the owner's named stickers (export.py)
    server_bin: str = "data/gem/llama.cpp/build/bin/llama-server"
    context: int = 16384        # a long chat with pictures can pass 12k tokens (seen in the held-out runs)
    threads: int = 6               # performance cores; the GPU does the work
    cache_ram_mb: int = 2048     # prompt cache in RAM; ~100MB a chat, so ~20 chats; 4096 held ~6GB RSS in a test
    idle_unload_minutes: float = 10  # the server frees VRAM after this long unused (0 = never)
    temperature: float = 0.8
    top_p: float = 0.95
    max_tokens: int = 320       # a long turn is ~150 tokens; the grammar keeps it to lines
    timeout: float = 60.0
    check: bool = True          # the background model answers 是/否 before gem's lines go out
    check_timeout: float = 20.0
    retries: int = 1            # another sample when the check says 否 or nothing usable came out


@dataclass
class Config:
    root: Path
    env: dict[str, str]
    llm: LLMConfig = field(default_factory=LLMConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    wechat: WeChatConfig = field(default_factory=WeChatConfig)
    groups: GroupConfig = field(default_factory=GroupConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    mind: MindConfig = field(default_factory=MindConfig)
    exploration: ExplorationConfig = field(default_factory=ExplorationConfig)
    brain: BrainConfig = field(default_factory=BrainConfig)
    gem: GemConfig = field(default_factory=GemConfig)
    rhythm: dict[str, Any] = field(default_factory=dict)
    contacts: dict[str, dict[str, Any]] = field(default_factory=dict)  # per-contact overrides: tier, notes, rhythm

    @property
    def data_dir(self) -> Path:
        d = self.root / "data"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def secret(self, name: str) -> str | None:
        """Environment, then .env, then a key saved in the console for a built-in service."""
        found = os.environ.get(name) or self.env.get(name)
        if not found and name == "DEEPSEEK_API_KEY":
            found = str((self.llm.services or {}).get("deepseek", {}).get("api_key") or "") or None
        return found


def _fill(obj: Any, values: dict[str, Any]) -> Any:
    for k, v in values.items():
        if hasattr(obj, k):
            setattr(obj, k, v)
    return obj


def load_config(root: Path | None = None) -> Config:
    root = (root or Path.cwd()).resolve()
    env = load_env(root / ".env")
    raw: dict[str, Any] = {}
    cfg_path = root / "config.toml"
    default = root / "config.default.toml"
    if not cfg_path.exists() and default.exists():
        # A fresh checkout: start from the profile's shipped config. config.toml is the local,
        # git-ignored copy the console edits from here on.
        import shutil
        shutil.copyfile(default, cfg_path)
    if cfg_path.exists():
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    cfg = Config(root=root, env=env)
    _fill(cfg.llm, raw.get("llm", {}))
    _fill(cfg.telegram, raw.get("telegram", {}))
    _fill(cfg.wechat, raw.get("wechat", {}))
    _fill(cfg.groups, raw.get("groups", {}))
    _fill(cfg.agent, raw.get("agent", {}))
    _fill(cfg.mind, raw.get("mind", {}))
    _fill(cfg.exploration, raw.get("exploration", {}))
    _fill(cfg.brain, raw.get("brain", {}))
    _fill(cfg.gem, raw.get("gem", {}))
    # Deployment overrides (deploy/compose.yaml): where the browser and search containers are.
    for name, section, key in (("TWIN_BROWSER_WS", cfg.exploration, "browser_ws"),
                               ("TWIN_SEARCH_URL", cfg.exploration, "search_url"),
                               ("TWIN_WECHAT_INSTANCE", cfg.wechat, "instance")):
        if os.environ.get(name):
            setattr(section, key, os.environ[name])
    cfg.rhythm = raw.get("rhythm", {})
    cfg.contacts = raw.get("contacts", {})
    return cfg
