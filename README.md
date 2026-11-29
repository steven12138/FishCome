<div align="center">

# 🐟 FishCome · 鱼来

**住在你微信里的那条鱼 —— 一个像真人一样聊天、有自己日常的 WeChat agent**

*A WeChat agent that lives like a person: one mind, one context, one main loop.*

![Python](https://img.shields.io/badge/python-3.12+-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Linux-FCC624?logo=linux&logoColor=black)
![WeChat](https://img.shields.io/badge/WeChat-4.1.13%20Linux-07C160?logo=wechat&logoColor=white)
![LLM](https://img.shields.io/badge/LLM-DeepSeek%20%7C%20ChatGPT-412991)
![License](https://img.shields.io/badge/license-MIT-green)
![Status](https://img.shields.io/badge/status-experimental-orange)

[特性](#-特性) · [快速开始](#-快速开始) · [工作原理](#-工作原理) · [配置](#%EF%B8%8F-配置) · [控制台](#%EF%B8%8F-控制台) · [FAQ](#-faq) · [架构文档](docs/ARCHITECTURE.md)

</div>

---

FishCome（代码里叫 **Twin**）给一个微信小号装上"一个人"：它在所有聊天之间来回切换，用同一条思路、同一份记忆生活；该看手机时看手机，群里和自己无关就旁听，被逗了回个表情包，闲下来自己上网看看感兴趣的东西，答应别人的事会记着去做。

它不是"每个聊天一个机器人"，也不是关键词触发的自动回复。**说不说、说什么、发不发表情、看完新消息还发不发，都由模型通过提示词和工具自己决定**；代码只负责把信息摆到它面前、把它的决定安全地执行出去。

仓库自带一个完整的人格 **「大肥鱼」**（蓝色 Q 版鲸鱼娘，DeepSeek 的蓝鲸），clone 下来填好密钥、登录小号就能得到同样的它。

> ⚠️ 代码基本是 Claude 写的，多少照搬了或者抄袭了啥我也不知道，缝合怪，别生气💢

## ✨ 特性

- 🧠 **一个个体，一个主循环** —— 所有聊天共享一份上下文（身份 / 人物 / 事实 / 今天发生的事 / 屏幕 / 草稿 / 当下），按"手机响了"的方式逐个处理，而不是并发跑 N 个机器人。
- 👀 **像人一样看消息** —— 每个聊天独立防抖，等一阵话说完再看；正在想事情时新消息排队、不打断；发出去之前扫一眼，别人已经替它答了就不说。
- 🫧 **群聊有分寸** —— 群里默认旁听，只在被叫、被聊到、轮到自己时开口（模型自己填 `why_me`）。
- ✍️ **想和说分开** —— planner 决定意图，writer 用固定人格的口吻写出来，可以用不同的模型；节奏按真实的回复延迟和打字速度。
- 🗂️ **长期记忆** —— 记忆流 + 想起来的事（相关度 × 新近度 × 重要度）+ 人物小档案 + 个人知识（不懂的不装懂）+ 规矩块 + 心情 + 每日反思；本地向量检索（bge-small-zh，ONNX）。
- 🎨 **表情包** —— 从群里"进货"（别人发过的表情自动入库、`save_meme` 偷图）、自己画（ChatGPT 生图，自画像按设定图），按意思挑图。
- 🌱 **有自己的日常** —— 刷手机、做科研、上网闲逛、吃饭、休息，由模型自己选；空闲时读新闻、查聊天里让它好奇的事，确认有意思才主动找人分享。
- 🛠️ **工具** —— 翻聊天记录、跨聊天搜索、联网搜索（本地 SearXNG）、真浏览器（Playwright，可借本机 Firefox 登录态）、Python 沙盒（bubblewrap、无网络）、画图、待办、提醒主人。
- 🔒 **只用小号、可接管** —— 沙盒里跑第二个微信客户端，主号不受影响；控制台随时接管、审批、静音；你本人一说话它就先闭嘴。
- 📦 **wxkit** —— 独立可复用的 Linux 微信驱动库：沙盒、收发消息、图片/表情/视频解密、Wechaty 风格 Bot API 与 HTTP+SSE 服务。

## 🚀 快速开始

> 目前只支持 **Linux + 微信 4.1.13（`wechat-universal`）**，在 Arch Linux / Wayland 上开发和验证。请务必使用**小号**。

### 1. 准备

```sh
# 系统依赖
sudo pacman -S gdb bubblewrap sqlcipher podman qrencode   # 其他发行版装同名包
yay -S wechat-universal-bwrap                              # 微信 4.1.13 Linux 版（bwrap 启动器）

# Python 依赖（需要 uv）
git clone https://github.com/steven12138/FishCome.git && cd FishCome
uv sync --locked
uv tool install --python 3.12 open-webui                   # 控制台后端
```

### 2. 密钥与模型

```sh
cp .env.example .env        # 至少填 DEEPSEEK_API_KEY
codex login                 # 可选：ChatGPT 订阅（主 LLM 与画图）
```

### 3. 登录沙盒微信（小号）

```sh
uv run wxkit sandbox start agent                        # 常驻；重启 bot 不会重启微信
uv run wxkit --instance sandbox:agent login --watch     # 终端里扫码
uv run wxkit sandbox status agent                       # 确认已登录、密钥齐全
```

### 4. 启动

```sh
./scripts/twin-browser.sh build      # 第一次：构建浏览器容器
./scripts/agent.sh start             # 桥 8768 · 控制台 3001 · 浏览器 8771 · 搜索 8772
```

打开 **http://127.0.0.1:8768/open**（自动登录控制台）。首次启动会把 `profiles/sandbox-agent/config.default.toml` 复制成本地的 `config.toml`，并导入 `seed.json`。

### 5. 设成你的主人

编辑 `profiles/sandbox-agent/config.toml`：

```toml
[agent]
owner_ids = ["wxid_你的微信id"]     # 主人：agent 会更认真对待你的话
owner_names = ["你的群昵称"]
dry_run = true                      # 先用审批模式：agent 的话进控制台等你批准
```

改完 `./scripts/agent.sh reload`。确认它的表现符合预期后，再在控制台顶栏切到「自动发送」。

## 🧩 工作原理

```
 微信消息 ─► WeChat channel ─► Hub ─► FocusLoop（主循环）◄─ Life（日常）/ Initiative（主动）
                                         │
                       挑一个"到期"的聊天 → 打开 → planner 多轮（工具调用）
                                         │
                   reply：意图 → writer 写稿 → 发前扫一眼新消息 → 按真人节奏发出
                                         │
            Hub.deliver ─► wxkit.native：gdb 选会话、填草稿、点发送、核对回执
```

1. **注意到**：消息进来先入库，按聊天防抖；正盯着的聊天 > 私聊 / @我 > 等得最久的。
2. **读与想**：一份模块化上下文，稳定部分在前便于缓存；planner 用原生 function calling 调工具，最多 8 轮（浏览可再加）。
3. **说**：`reply` 里写的是意图（分析、对方意图、我的意图、语气、篇幅、`why_me`……），由 writer 按人格写出；输出为空即决定不说。
4. **发前看一眼**：写稿期间来的新消息和草稿一起给 writer 看**一次**，由它决定照发、改写或不发；之后按反应延迟与打字速度逐条发出。
5. **离开**：本次会话的草稿区压缩成一条片段笔记，当天的片段超预算时折叠成五段式摘要。

完整说明见 **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**（模块、数据表、模型分工、微信接入、接口）。

## ⚙️ 配置

行为在 `config.toml`（每个 profile 一份），密钥在 `.env`。控制台「设置」页能改绝大多数字段，保存即写回 `config.toml`。

| 配置 | 作用 |
|---|---|
| `[agent] persona` | 人格全文：身份、外观、性格、口头禅、说话方式、边界 |
| `[agent] self_identity` / `owner_*` | agent 自己是谁；谁是主人 |
| `[agent] loop = "focus"` | 使用主循环（推荐）；其他值走旧的每会话流水线 |
| `[agent] dry_run` | 审批模式：agent 的话先进控制台 |
| `[agent] web_access` / `python_tools` / `draw_memes` | 联网、Python 沙盒、画图 |
| `[agent] never_sleeps` | 日常活动不选睡觉 |
| `[llm] focus_backend` / `writer_backend` | 思考与写字分别用 `deepseek` 或 `codex_http`（ChatGPT 订阅），控制台可热切换 |
| `[llm] fallback` | 备用链，余额不足/鉴权失败自动熔断切换 |
| `[groups] mode` | `relevant`（看相关度）/ `mentions` / `observe` / `off` |
| `[wechat] instance` | `sandbox:agent`（沙盒小号）或 `host` |
| `[exploration] browser_ws` / `search_url` / `firefox_cookies` | 浏览器容器、本地 SearXNG、借用本机 Firefox 登录态 |
| `[exploration] interests` | 兴趣种子，之后会随它做的事自己生长 |

### 人格怎么随仓库走

| 文件 | 内容 | 进 git |
|---|---|---|
| `profiles/sandbox-agent/config.default.toml` | 脱敏的人格与设置，首次启动复制成 `config.toml` | ✅ |
| `profiles/sandbox-agent/seed.json` | 它自己长出来的部分：关于自己的规矩、兴趣、个人知识（只补缺、不覆盖） | ✅ |
| `profiles/sandbox-agent/references/self.png` | 自画像设定图（CC BY-NC-SA 4.0，见同目录 `ATTRIBUTION.md`） | ✅ |
| `profiles/sandbox-agent/config.toml` | 你本地正在用的配置 | ❌ |
| `profiles/sandbox-agent/data/` | 聊天记录、记忆、档案、媒体、日志 | ❌ |

把一只养好的鱼分享出去：`uv run twin persona-export --root profiles/sandbox-agent` 导出 `seed.export.json`（含真实昵称，不进 git），脱敏后覆盖 `seed.json`；配置改动脱敏后同步到 `config.default.toml`。

## 🖥️ 控制台

控制台是 [Open WebUI](https://github.com/open-webui/open-webui) 的 fork，加了一个 **Twin 接管台**：

- **会话**：每个聊天的消息时间线、agent 的预览草稿（发送 / 改了再发 / 丢弃）、以本人身份回复、接管与交还。
- **主循环**：实时时间线（注意到、打开聊天、思考、工具、发言、旁听）和"现在的上下文"。
- **日常 / 记忆 / 状态 / 设置**：当前活动、人物档案与规矩块、用量与通道、全部可调参数（含 planner / writer 一键切换）。

> fork 单独维护（`twin` 分支），构建：`./scripts/build-webui.sh`，或用 `TWIN_WEBUI_BUILD` 指向构建产物。
> 没有它也能用：桥自带设置页 `http://127.0.0.1:8768/config`，`/v1/chat/completions` 可接任何 OpenAI 兼容客户端。

## 🧰 命令速查

```sh
./scripts/agent.sh start | stop | restart | reload | status | logs [bridge|webui|browser|search]
uv run wxkit sandbox start|stop|restart|status agent
uv run wxkit --instance sandbox:agent check          # 进程、账号、密钥、原生对象
uv run twin usage --root profiles/sandbox-agent      # 各模型用量
uv run twin persona-export --root profiles/sandbox-agent
```

`reload` 只重启桥让代码改动生效（会等正在发的话发完）。日志在 `profiles/sandbox-agent/data/logs/`；排查行为时最有用的是数据库里的 `traces` 表（每轮每一步）。

## 📁 项目结构

```
src/twin/            agent 本体
├── focus/           ★ 主循环：loop · context · tools · replyer · memory · emoji · embed · seed
├── channels/        微信（原生）/ 桌面通知 / Telegram / API / Web
├── llm/             DeepSeek · ChatGPT 订阅 · Anthropic · OpenAI 兼容 · CLI；备用链与计量
├── tools/           浏览器 · Firefox cookie · 搜索 · Python 沙盒 · 画图
├── hub.py           中枢：入库、路由、发送、接管时钟
├── life.py          自己的一天        initiative.py  主动找人
└── openai_api.py    OpenAI 兼容接口 + 控制台 API
src/wxkit/           Linux 微信驱动库（可独立使用，见 docs/wxkit.md）
profiles/            人格 profile（配置、seed、设定图）
browser/             浏览器容器与 SearXNG 配置
scripts/             启停与构建脚本
docs/                架构、wxkit、开发日志、调研
```

## ❓ FAQ

<details>
<summary><b>会不会被封号？</b></summary>

有可能。这是用调试器驱动官方客户端的非官方自动化，违反微信的使用条款。只用小号，控制好主动发言频率，后果自负。
</details>

<details>
<summary><b>它会冒充我吗？</b></summary>

不会。内置人格明确是「用这个号聊天的大肥鱼」，被问到是不是 AI 会直说。你本人在微信里一说话，它会在这个聊天先暂停；控制台可以随时接管或静音。
</details>

<details>
<summary><b>别人的私聊会被转到群里吗？</b></summary>

不会。跨聊天操作必须显式用 social 工具；别人私聊里的照片不转发、不进表情库；人物档案只用于对应的人。
</details>

<details>
<summary><b>微信升级了还能用吗？</b></summary>

原生偏移绑定 4.1.13.29 的 Build ID，客户端升级后会拒绝运行，需要重新适配 `src/wxkit/native.py` 的偏移。
</details>

<details>
<summary><b>不想用 ChatGPT 订阅？</b></summary>

把 `[llm] backend`、`focus_backend`、`writer_backend` 都设成 `deepseek` 即可；画图依赖 Codex 登录，关掉 `draw_memes` 就行。
</details>

<details>
<summary><b>日志里偶尔出现"微信正被另一个调试器占用"？</b></summary>

ptrace 同一时间只允许一个调试器附着，沙盒重启/登录截获密钥时会短暂冲突，之后自动恢复。
</details>

## 📚 文档

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) —— 当前架构全览
- [docs/wxkit.md](docs/wxkit.md) —— 微信驱动库：沙盒、原生收发、媒体、Bot API、HTTP 服务
- [docs/DEVLOG.md](docs/DEVLOG.md) —— 开发日志：每次改动的动机和做法
- [docs/ai-companion-research-2026-11.md](docs/ai-companion-research-2026-11.md) —— 拟人 AI 陪伴的业界调研

## 🙏 致谢

- [MaiBot](https://github.com/Mai-with-u/MaiBot) —— 主循环借鉴了它的 Focus 模式（Maisaka）：planner / replyer 分工、reply / wait 工具、按聊天防抖、上下文压缩
- [Open WebUI](https://github.com/open-webui/open-webui) —— 控制台的上游
- [Generative Agents](https://arxiv.org/abs/2304.03442)、[Inner Thoughts](https://arxiv.org/html/2501.00383v2)、[HUMA](https://arxiv.org/html/2511.17315v1)、MemGPT / Letta —— 记忆流、反思、发言意愿与打断改写的思路
- 去 AI 腔规则改编自 [humanizer-zh](https://github.com/wangyuanchuan2022/humanizer-zh)、[humanizer-zh-cn](https://github.com/holygeek00/humanizer-zh-cn)、[humanizer](https://github.com/blader/humanizer)（MIT）；[fastembed](https://github.com/qdrant/fastembed) + [bge-small-zh](https://huggingface.co/BAAI/bge-small-zh-v1.5)；[SearXNG](https://github.com/searxng/searxng)；[Playwright](https://playwright.dev/)
- 大肥鱼形象：上善无形「溟月」原型，ZipZipPipe 二创，TreapGoGo 与社区维护的 Q 版三视图（CC BY-NC-SA 4.0）

## 📄 许可

[MIT](LICENSE)。例外与第三方说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)：

- `profiles/sandbox-agent/references/self.png` 是社区同人设定图，**CC BY-NC-SA 4.0**，仅限非商业使用，不在 MIT 范围内。
- 控制台（Open WebUI 的 fork）不在本仓库，遵守 Open WebUI 自身的许可（含品牌条款）。

本项目与腾讯、深度求索、OpenAI 均无关联。
