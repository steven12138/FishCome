<div align="center">

# 🐟 FishCome · 鱼来

**住在你微信里的那条鱼：一个有自己日常的 WeChat agent**

*A WeChat agent that lives like a person: one mind, one context, one main loop.*

![Python](https://img.shields.io/badge/python-3.12+-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Linux-FCC624?logo=linux&logoColor=black)
![Docker](https://img.shields.io/badge/docker-ready-2496ED?logo=docker&logoColor=white)
![WeChat](https://img.shields.io/badge/WeChat-4.1.13.29-07C160?logo=wechat&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-blue)
![Status](https://img.shields.io/badge/status-experimental-orange)

[快速开始](#-快速开始) · [特性](#-特性) · [文档](#-文档) · [常见问题](#-常见问题) · [架构](docs/ARCHITECTURE.md)

</div>

---

FishCome（代码里叫 **Twin**）用一个微信小号和朋友们聊天。它不是每个聊天一个机器人，而是**一个人**：所有聊天共享一份记忆和一条主循环，它决定先看谁、回不回、什么时候回；闲下来会自己上网、刷关注的频道、记下学到的东西。

你在网页控制台里看到它看到的每条消息、它为什么这么回，随时可以接管。默认是预览模式：它只写草稿，你点了才发。

> [!WARNING]
> 实验项目。请用**小号**，不要用主号：它通过驱动官方桌面客户端收发消息，这不是微信认可的用法，账号有被限制的风险。

## ✨ 特性

**像一个人，不像一个客服**
- 🧠 一条主循环同时看所有聊天，一份记忆跨聊天共享，知道“刚才在别的群聊过什么”
- 💬 从你过去的真实回复里学口吻：分条习惯、长度、节奏、常用语；对不同的人说话不一样
- ⏱️ 按你的活跃时段和回复延迟决定什么时候看消息，连发会攒一攒再回，被打断会改口
- 🌱 有自己的日常：闲时浏览兴趣、读网页原文、刷 Telegram 新闻频道，看到有意思的会转给可能感兴趣的朋友

**你一直握着方向盘**
- 👀 控制台显示每一轮的完整决策链：看到了什么、想了什么、调用了哪些工具、为什么沉默
- ✋ 预览模式、按聊天开自动、一键接管；你本人在微信里一发言，它就让开
- 🧩 第一次打开有设置向导；模型、微信、Telegram 都在网页里配，不用碰配置文件

**能力**
- 🛠️ 联网搜索、读网页、沙盒 Python、画梗图、收藏和发表情包、看图、语音转文字
- 🔌 模型随便换：DeepSeek、ChatGPT 订阅（Codex 登录）、Codex CLI、Claude Code CLI，或任何 OpenAI 兼容服务；每个角色单独选
- 📦 Docker 一条命令部署：微信跑在容器的虚拟屏幕里，和你自己的微信完全隔开
- 🧱 [wxkit](https://github.com/steven12138/wxkit)：独立仓库的微信驱动（读库、发送、引用、@、媒体解码、登录、沙盒），带本地 HTTP 服务和 Python / Node 客户端，别的 bot 也能直接用

## 🚀 快速开始

需要一台 x86_64 Linux（或能跑 Docker 的服务器）、Docker（带 compose 插件）和 git-lfs。

```sh
git clone --recurse-submodules https://github.com/steven12138/FishCome.git twin && cd twin
git lfs pull                     # 微信 4.1.13.29 官方安装包
cp .env.example .env             # 可以空着
deploy/build.sh docker           # 构建镜像，第一次要几分钟
cd deploy && docker compose up -d
```

打开 **http://localhost:8768/** ，设置向导会带你做完四件事：

1. 给它起名字、写几句人设（也可以空着，它会以你的身份说话）
2. 选模型：最省事的是填一个 [DeepSeek](https://platform.deepseek.com) 密钥
3. 用**小号**扫码登录微信，它会把最近的聊天读进来当历史
4. 选回复方式：先开着预览模式，用顺手了再切自动

在服务器上部署时用 SSH 隧道访问：`ssh -L 8768:127.0.0.1:8768 服务器`。已经有 ChatGPT 订阅？`TWIN_CODEX_HOME=$HOME/.codex docker compose up -d` 让容器共享本机的 Codex 登录，主循环和画图就不额外花钱。

Podman、Arch 桌面、Debian/Ubuntu 主机安装，以及更新和迁移，见 **[安装文档](docs/INSTALL.md)**。

## 🧭 它是怎么工作的

```
 微信 / Telegram / 控制台
          │  消息、输入状态、本人发言
          ▼
   ┌─────────────┐   排队、攒消息、按节奏决定先看谁
   │     Hub     │──────────────────────────────┐
   └─────────────┘                              ▼
                                   ┌────────────────────────┐
                                   │  主循环（一个人）       │
   记忆：原话、人物档案、规矩、 ◀──▶ │  看 → 想 → 调工具 → 说 │ ──▶ 写回复的模型 ──▶ 预览 / 发送
   日记、知识、兴趣                 │  空闲时：上网、刷频道   │
                                   └────────────────────────┘
```

决策和表达分开：主循环决定要不要说、说什么，写回复的模型只负责把话说得像你。每一轮的输入、模型原始输出、工具调用和发送结果都存下来，控制台里能逐轮回看。细节见 [架构说明](docs/ARCHITECTURE.md) 和 [开发文档](docs/DEVELOPMENT.md)。

## 📖 文档

| 文档 | 内容 |
|---|---|
| [安装](docs/INSTALL.md) | Docker（推荐）、Podman、Arch 桌面、Debian/Ubuntu；更新；容器里用 ChatGPT 订阅 |
| [使用指南](docs/GUIDE.md) | 控制台各页、profile、接管与预览、Telegram、风格学习、导入历史、评估 |
| [部署细节](deploy/README.md) | 镜像内容、容器命令行、设备标识、数据卷 |
| [微信通道](docs/WECHAT.md) | Twin 怎么接微信；驱动本身在 [wxkit](https://github.com/steven12138/wxkit) 仓库 |
| [开发](docs/DEVELOPMENT.md) | 从源码运行、决策流程、扩展入口、控制台开发 |
| [架构](docs/ARCHITECTURE.md) | 主循环、记忆、工具、通道的设计 |

## ❓ 常见问题

<details>
<summary><b>会被封号吗？</b></summary>

有风险。它驱动的是官方 Linux 客户端，行为节奏模仿真人，但这仍然不是微信认可的用法。请用小号，别在小号上放重要的东西。容器给每个部署生成独立的设备标识，不会冒用别人的。
</details>

<details>
<summary><b>为什么锁死微信 4.1.13.29？</b></summary>

wxkit 读数据库密钥、定位界面元素用的原生偏移只在这个版本上验证过。仓库通过 Git LFS 带着这个版本的官方安装包，构建时校验 SHA-256。
</details>

<details>
<summary><b>要花多少钱？</b></summary>

取决于模型。DeepSeek 按量付费，日常聊天很便宜；有 ChatGPT 订阅的话，主循环、写回复和画图都可以走订阅，不额外花钱，DeepSeek 只在订阅出错时兜底。每个模型花了多少在控制台「状态」页能看到。
</details>

<details>
<summary><b>Telegram 的 api_id / api_hash 是谁的？</b></summary>

在 my.telegram.org 创建的应用密钥代表的是“应用”，不是账号。agent 用哪个 Telegram 账号说话，取决于你在控制台登录的手机号。每个部署的人应该用自己创建的密钥，不要公开，公开过的密钥会被 Telegram 停用。步骤在控制台「Telegram」页上。
</details>

<details>
<summary><b>它会乱发消息吗？</b></summary>

默认预览模式下一条都不会自动发。切到自动后，它只回复你允许的聊天；群里默认只在被 @ 或被回复时说话；每个聊天有发言频率上限；你本人一发言它就暂停。所有发出去的内容都能在控制台追溯到具体的决策。
</details>

<details>
<summary><b>能接别的聊天平台吗？</b></summary>

通道是可插拔的：实现 `run`、`allows`、`send` 三个方法即可，Telegram 通道就是这样接入的。见 [开发文档](docs/DEVELOPMENT.md#扩展入口)。
</details>

## 🤝 参与贡献

欢迎 issue 和 PR。动手之前：

- 先读 [架构说明](docs/ARCHITECTURE.md)，项目坚持“一个人、一条主循环”，新能力尽量做成主循环的工具，不另起进程。
- 涉及真实聊天的改动，请用 `scripts/ui_demo.py` 的假通道或自己的小号验证，别拿真联系人试。
- 不要提交 `.env`、`config.toml`、`data/` 里的任何东西；导出 persona 前先脱敏。

## 🙏 致谢

设计上借鉴了 [Inner Thoughts](https://arxiv.org/html/2501.00383v2)（候选反应与发言意愿）、[HUMA](https://arxiv.org/html/2511.17315v1)（策略与表达分离）和 [Generative Agents](https://arxiv.org/abs/2304.03442)。用到了 [Telethon](https://github.com/LonamiWebs/Telethon)、[Playwright](https://playwright.dev)、[SearXNG](https://github.com/searxng/searxng)、[SQLCipher](https://www.zetetic.net/sqlcipher/)，以及 AUR [wechat-universal-bwrap](https://aur.archlinux.org/packages/wechat-universal-bwrap) 的兼容库。完整列表见 [第三方说明](THIRD_PARTY_NOTICES.md)。

## 📄 许可

代码以 [MIT License](LICENSE) 发布。大肥鱼的角色设定图另有许可，见 [署名说明](profiles/sandbox-agent/references/ATTRIBUTION.md)。微信客户端版权归腾讯所有，本项目与腾讯无关。
