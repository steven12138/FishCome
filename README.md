<div align="center">

# 🐟 FishCome · 鱼来

**住在你微信里的那条鱼 —— 一个有自己日常的 WeChat agent**

*A WeChat agent that lives like a person: one mind, one context, one main loop.*

![Python](https://img.shields.io/badge/python-3.12+-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Linux-FCC624?logo=linux&logoColor=black)
![WeChat](https://img.shields.io/badge/WeChat-4.1.13.29-07C160?logo=wechat&logoColor=white)
![Status](https://img.shields.io/badge/status-experimental-orange)

[特性](#-特性) · [安装](#-安装) · [配置](#-开箱即用大肥鱼sandbox-小号-profile) · [控制台](#twin-接管台console) · [工作原理](#拟人决策如何工作) · [架构文档](docs/ARCHITECTURE.md)

</div>

---

FishCome（代码里叫 **Twin**）用一个微信小号参与聊天。所有聊天共享一份记忆和一条主循环；它也会在空闲时探索兴趣。微信是否直接发送由 profile 中的 `dry_run` 控制；OpenAI 兼容入口（`/v1/chat/completions`）只写本地的 `api` 会话。

## ✨ 特性

- 🧠 **共享主循环与记忆**：在不同聊天之间切换，按消息和当下状态决定何时回应。
- 👀 **接管与预览**：控制台查看草稿、决策链和发送状态，随时接管会话。
- 🌱 **自己的日常**：空闲时浏览、检索和记录感兴趣的资料。
- 🛠️ **微信驱动与工具**：wxkit 连接独立小号，提供原生消息、媒体和浏览器等能力。
- 📦 **多种部署方式**：支持 Arch 桌面、Debian / Ubuntu 主机和容器。

## 🚀 安装

三种方式任选其一。它们共用同一套代码、同一个 profile（默认是小号「大肥鱼」，见下一节）和同一个控制台。

| 方式 | 适合 | 微信画在哪 |
|---|---|---|
| A. Arch 桌面 | 你自己的电脑，有 Wayland/X11 桌面 | 桌面窗口（也可以改成虚拟屏幕） |
| B. Debian / Ubuntu 主机 | 服务器或没有 AUR 的机器 | 没有桌面时自动用虚拟屏幕，网页 VNC 可看 |
| C. 容器（podman / docker） | 想一条命令部署、和宿主机隔开 | 容器里的虚拟屏幕，网页 VNC 可看 |

微信必须是 **4.1.13.29**：wxkit 读数据库、点按钮用的原生偏移只在这个版本上验证过。B 可用 `scripts/pack-wechat.sh` 从已安装的机器生成 `dist/wechat-universal-4.1.13.29-x86_64.tar.zst`；C 从仓库中 Git LFS 托管的官方 `.deb` 和 AUR 兼容库源码构建，不要求本机安装微信。

### A. Arch 桌面

```sh
sudo pacman -S --needed git podman gdb bubblewrap nodejs npm qrencode zbar
paru -S wechat-universal-bwrap          # 微信 4.1.13.29（AUR）
git clone https://github.com/steven12138/FishCome.git twin && cd twin
uv sync --locked
(cd console/web && npm install && npm run build)
cp .env.example .env                    # 填 DEEPSEEK_API_KEY 等，见下面「第一次启动」
TWIN_CONTAINER_ENGINE=podman scripts/twin-browser.sh build   # 浏览器容器（可选，读网页用）
scripts/agent.sh start
```

打开 http://127.0.0.1:8768/ 。

AUR 上的 `wechat-universal-bwrap` 可能已经升级到更新的版本。装完用 `readelf -n /opt/wechat-universal/wechat | grep 'Build ID'` 核对，应当是 `893653acb7746a5fc008abacf6aa380b7c26398d`；不对的话，用别处打包的 4.1.13.29 包解压到 `/`（`sudo tar --zstd -C / -xf dist/wechat-universal-*.tar.zst`）。

### B. Debian 12+ / Ubuntu 22.04+

```sh
git clone https://github.com/steven12138/FishCome.git twin && cd twin
# 把 pack-wechat.sh 打出来的包放进 dist/
scripts/install-debian.sh --vnc
```

脚本会做这些事：
- 装依赖：bubblewrap、Xvfb、x11vnc/noVNC、gdb、微信要的库、中文字体、podman，以及沙盒 Python 联网用的 passt。
- 把微信装到 `/opt/wechat-universal`。
- 装 uv 和 Python 依赖。
- 设置小号沙盒（加了 `--vnc` 就同时开 VNC 5900 和网页 VNC 6080）。
- 检查 user namespace 和 ptrace 能不能用：Ubuntu 24.04 默认限制 user namespace，脚本会告诉你要改哪个 sysctl。

然后按方式 A 的最后几步走：构建控制台、填 `.env`、`scripts/agent.sh start`。没有桌面时，微信自动画在虚拟屏幕上。

### C. 容器

```sh
git clone https://github.com/steven12138/FishCome.git twin && cd twin
git lfs pull                            # 克隆机须先安装 git-lfs；确保 .deb 不是 LFS 指针
cp .env.example .env                    # 先建好再启动：不存在的话 compose 会建一个同名目录
deploy/build.sh                         # 从仓库文件构建 localhost/twin:latest（不需要本机安装微信，约 3.8 GB）
cd deploy && podman compose up -d       # 或 docker compose up -d
```

一个容器里有微信（虚拟屏幕 + noVNC）、桥和控制台、Chromium、SearXNG，数据都在 `twin-data` 卷里。每个部署有自己随机生成的 machine-id。端口只开在本机回环：
- 8768：控制台和接口
- 6080：网页 VNC
- 5900：VNC

在服务器上，先用隧道转到本机：`ssh -L 8768:127.0.0.1:8768 -L 6080:127.0.0.1:6080 服务器`。

要搬到没有微信的机器：`podman save localhost/twin:latest | zstd > twin.tar.zst`，拷过去后执行 `zstd -d < twin.tar.zst | podman load`。更多见 [deploy/README.md](deploy/README.md)。

### 第一次启动

1. **密钥**（`.env`）：
   - 至少要有 `DEEPSEEK_API_KEY`。
   - 想用 ChatGPT 订阅跑主循环和画图，先在本机执行 `codex login`。容器里要把 `~/.codex` 挂进去，见 compose 里的注释。
   - 别的 OpenAI 兼容服务，在控制台「设置 › 模型与 API」里添加。
2. **登录微信**：用**你自己的小号**扫码，下面三种方式任选：
   - 控制台「微信」页会显示二维码；
   - 也可以打开网页 VNC 直接操作；
   - 或者用命令行：`.venv/bin/python -m wxkit login --instance sandbox:agent --watch`。容器里换成 `podman exec -it twin twin-entrypoint wxkit login --instance sandbox:agent --watch`。

   第一次登录时会自动抓数据库密钥。之后记住的账号会自动点登录，手机上确认一下就行。
3. **主人身份**：控制台「设置 › 基本」里填你自己的 wxid 和群昵称。
4. **开始发消息前**：仓库默认是预览模式（只出草稿，你批准才发）。顶栏可以切成自动发送，也可以在会话里单独给某个对话开自动。
5. **可选**：
   - 「主动」页决定它能在哪些聊天主动开话题。
   - 「设置 › 主动与兴趣」可以填 Telegram 新闻频道，Telegram 的登录步骤见下面「Telegram」一节。

### 更新

```sh
git pull && uv sync --locked && (cd console/web && npm install && npm run build)
scripts/agent.sh reload                 # 只重启桥；微信不动
# 容器：deploy/build.sh && cd deploy && podman compose up -d
```

## 🐟 开箱即用：大肥鱼（sandbox 小号 profile）

仓库里带着完整（已脱敏）的人格：

- `profiles/sandbox-agent/config.default.toml`：persona、模型、各项开关。第一次启动时复制成同目录的 `config.toml`（git 忽略），之后控制台设置页改的都写进 `config.toml`。
- `profiles/sandbox-agent/seed.json`：它自己长出来的部分（关于自己的规矩、兴趣、个人知识），第一次启动时导入，之后只补缺、不覆盖。
- `profiles/sandbox-agent/references/self.png`：画自画像用的设定图（CC BY-NC-SA 4.0，署名见同目录 `ATTRIBUTION.md`）。

聊天记录、人物档案、日记、媒体都不在仓库里，各自从零开始积累。架构见 `docs/ARCHITECTURE.md`。

安装和第一次启动见上面「安装」。

`firefox_cookies = true` 会读**本机**当前 Firefox 的登录态，不想要就关掉。

把当前这只的成长同步回仓库：`python -m twin persona-export --root profiles/sandbox-agent` 写出 `seed.export.json`（含真实昵称和 wxid，git 忽略），脱敏后覆盖 `seed.json` 再提交；配置同理，把 `config.toml` 的改动脱敏后同步到 `config.default.toml`。

## 🖥️ 在本机跑起来

在项目目录运行以下命令。

```sh
uv sync --locked
(cd console/web && npm install && npm run build)   # 控制台，第一次和改完前端时
./scripts/twin.sh start
```

不用 systemd 服务：启动、停止、查看状态都用 `scripts/twin.sh`（小号用 `scripts/agent.sh`）。

微信连接中断后，桥接仍可打开，状态页显示等待重连，通道每 8 秒重试。微信需要重新登录时，在微信客户端完成登录，桥接随后继续轮询。微信输入框已有草稿时会保留草稿，决策链显示本轮被拦并保存尝试发送的内容。输入框暂时定位不到会重试一次；回执不明确时，先检查微信里是否已经发出。

休息期间暂停主动上网和主动找人。私聊来信、群里的点名或接话继续处理。群聊相关性只决定要不要看一眼，是否开口由该回合结合近期对话判断。本人发言后，此微信会话默认暂停 30 秒，期间收到的新消息会排队。会话里用「我来接管」旁的时长选择器调整，手动接管和本人回复共用这个时长和倒计时。微信全局默认值可在「设置 → 微信」调整。

微信私聊对方可以说「开启猫娘模式」或「能陪我扮演小猫娘吗」来开启临时语气，说「退出猫娘模式」或「恢复正常说话」即可结束。默认 10 分钟后结束。接管台「设置 → 微信」可关闭入口或修改时长。这个模式只影响该私聊的自动文字回复，本人消息和其他会话继续照常处理。

打开 http://127.0.0.1:8766/ 就是控制台，不需要登录（桥只接受本机访问）。旧版设置页在 http://127.0.0.1:8766/config。

### 从微信桌面通知收件

在 DankMaterialShell 桌面上，将 `[wechat]` 的 `source` 设为 `"notifications"`，重启桥接后打开 `http://127.0.0.1:3000/twin`。Twin 读取桌面通知正文，并根据本地聊天记录中的标题匹配会话。默认覆盖已知私聊。`scope = "all"` 也包括已知群聊，`scope = "list"` 限定为配置名单，`blocklist` 支持会话 ID 和标题。新标题或重名通知单独显示，每条只展示自己的正文。可点“让 agent 回”或“叫醒 agent”处理；无人操作就留在收件箱。没有系统通知的消息不会进入这条路径。

接管台开着时，新私聊先弹出“我来接管 / 让 agent 回”。无人操作时，Twin 按本人发送消息的时段安排查看，把同一会话的连续消息攒在一起。几个会话同时到期时，模型从排序后的候选中选一个先看，再由该会话决定接话、等一等或保持安静。排队中的消息保存在本地 SQLite。通知模式的草稿可编辑、复制到微信；原生通道的审批发送仍由 `source = "native"` 启用。文件传输助手的本人消息在原生通道触发沙盒回合。

每轮会载入最近的对话、这个联系人的关系摘要，并按当前话题检索同一会话更早的原话。决策记录中可检查 `history`、`relationship` 和带消息 ID、日期的 `recalled`。兴趣来自显式配置，以及本人在不同会话或日期反复提到的预设话题。空闲探索使用 `exploration.heartbeat` 开关。

运行 `uv run twin wechat-style --from-store --per-chat 5000` 可以从已有聊天库重新生成风格报告。加 `--apply` 会备份配置并更新实际使用的 persona。

也可以先跑纯终端版本：

```sh
uv run twin console --trace
```

第一行消息可以输入“我打算坐周六的车”，紧接着输入“等等，改周日了，你记的是哪天？”。等回复后再发一句“那就这样，不用回了”，可以在 trace 里看它何时选择沉默。输入 `/typing` 或 `/me 我自己来回` 会触发本人的会话接管。`/quit` 退出，控制台会处理完已收到的输入。

默认模型由 `config.toml` 的 `[llm]` 决定；仓库里配的是 OpenCode 同款 DeepSeek V4.1 Flash。同一个入口支持 `--backend codex_cli`、`claude_cli`、`anthropic`、`openai_compat`。纯离线联调用 `--backend echo`，它按固定规则作答。API 模式读 `config.toml` 的 `[llm]` 和 `.env`。GPT 兼容服务需配置 `base_url` 与 `model`，服务不支持 `reasoning_effort` 时把 `effort` 设为空字符串。

下面是 OpenAI 兼容服务的配置示例；实际配置以本地 `config.toml` 为准：

```toml
[llm]
backend = "openai_compat"
base_url = "https://api.deepseek.com"
model = "deepseek-v4.1-flash-expires-on-0910"
effort = "none"          # 关闭思考链，单次约 0.5s
api_key_env = "DEEPSEEK_API_KEY"
```

密钥放在 `.env` 的 `DEEPSEEK_API_KEY=`。换回其他后端只需改 `backend`；CLI 后端使用它们自己的登录。

### Telegram

```sh
uv run twin telegram-login
uv run twin telegram --trace
```

在本机终端完成首次登录。项目目录的 `.env` 支持 `id=`、`hash=`，Telethon 将会话保存在 `data/`。将测试聊天的稳定 ID 或准确的 `@username` 加入 `[telegram].reply_chats`。未指定聊天时，接入的私聊和群聊消息只会落本地 SQLite。指定名单后，`dry_run = true` 会在终端预览，改成 `false` 才会通过该账号发送。这个命令会持续监听，Ctrl-C 退出。

```toml
[agent]
dry_run = true
takeover_minutes = 15
persona = ""   # 可填自己认可的表达习惯

[telegram]
reply_chats = []  # 例如 ["@exact_username"]，仅填希望参与的测试聊天
backfill = 200   # 每个指定会话单次历史导入的最近消息数
```

### wxkit：独立的微信模块和沙盒微信

微信的读取、发送、媒体解码和登录都在 `src/wxkit/` 里，不依赖 Twin，其他聊天 bot 也能直接用。Twin 的微信通道只是它的一个使用者。

**沙盒微信**：用已装的 `wechat-universal`（bwrap）再开一个微信，登录另一个账号。主号照常自己用，沙盒完全交给 agent，窗口在前台也不会让 agent 暂停。

```sh
uv run wxkit sandbox start agent            # 常驻，bot 重启不会影响它；幂等
uv run wxkit --instance sandbox:agent login --watch   # 终端里显示二维码，用手机扫
uv run wxkit sandbox status agent           # 进程、登录账号、缺哪些密钥
uv run wxkit sandbox stop agent
```

- 二维码直接从沙盒进程内存里读（`http://weixin.qq.com/x/…`），用 `qrencode` 重新生成，不截屏。`wxkit serve` 的首页也会显示二维码。
- 再次启动时，窗口显示上次的账号和 “Log In” 按钮：`wxkit --instance sandbox:agent login --click` 会替你点（和发送按钮同一套原生点击），然后在手机上确认；`--switch` 点 “Switch Account” 换成二维码。HTTP 是 `POST /login/confirm`、`POST /login/switch`。
- 目录映射：`~/.local/share/wxkit/sandboxes/<名字>/data/home` 映射为沙盒内的 `$HOME`，`data/xwechat_files` 和 `share/` 映射到同一路径。只有用 `wxkit sandbox config <名字> --bind <路径>` 加的目录会额外映射进去。主机的 `~/.config/wechat-universal/binds.list` **不使用**，因为里面有 `~/Documents`，沙盒能借此读到主号数据。
- 沙盒默认用独立的 D-Bus：不出现托盘图标，桌面通知不会混进主机，也不会被 Twin 的“桌面通知收件”读到。要用输入法时，执行 `--dbus host --ime fcitx` 后重启沙盒。
- 实例的区分方式：沙盒进程带有 `WXKIT_INSTANCE=<名字>` 环境变量，主号进程没有；账号目录取自该进程实际打开的数据库，而且必须在这个实例自己的数据目录下。每个实例有自己的密钥文件，所以两个微信同时开着也不会连错账号。
- 数据库密钥只在登录时打开数据库的那一刻存在：微信把口令交给 SQLCipher，SQLCipher 在上下文里只存一份 XOR 遮蔽过的副本，第一次读页派生出页密钥后立刻 `memset` 清掉，所以扫内存（旧的 `x'…'` 办法）在 4.1.13 上抓不到。supervisor 从微信启动起就用 gdb 在 `sqlcipher_cipher_ctx_key_derive` 里下断点（读完 salt、还原口令之前），取出口令、去掉遮蔽，用该库第 1 页的 HMAC 验证通过才写进这个实例的密钥文件；所有库（session、contact、message_N、media…）都在登录时打开，一次全部拿到，然后自动脱开。断点挂着时别的 gdb 操作会排队给它（点击按钮由它代点），发送要等它脱开。`status` 里 `keys.missing` 不为空时，重启沙盒并重新登录一次。
- 不用 supervisor 时（比如主号）：先让微信停在登录界面，再 `uv run wxkit keys --instance host --trap 300 --click`。

**作为库用**（参考 Wechaty / itchat 的接口）：

```python
from wxkit import Bot, MessageType, FileBox

bot = Bot("sandbox:agent")                 # 或 "host"

@bot.on("scan")
def scan(qrcode, status, data): print(data.ascii())

@bot.on("message")
async def on_message(msg):
    if msg.self(): return
    if msg.type() == MessageType.Image:
        (await msg.to_image().hd()).to_file("/tmp/pics/")
    elif msg.text() == "ding":
        await msg.say("dong")

@bot.msg_register(MessageType.Text, is_group_chat=True)    # itchat 风格：返回值即回复
def group(msg): return "收到" if msg.mention_self() else None

bot.run()
```

- `Bot`：`on(scan|login|logout|ready|message|error|heartbeat)`、`start/stop/run`、`user_self()`、`Contact.find/find_all`、`Room.find(topic=)`、`find(名字或id)`、`say(to, 文字或 FileBox)`、`chats()`、`messages(chat)`；itchat 别名有 `search_friends`、`get_friends`、`get_chatrooms`、`get_mps`、`send`、`send_image`。
- `Message`：`talker() room() listener() text() type() self() mention_self() quote() date() age() say() to_image().hd()/thumbnail() to_file_box() download(path) to_dict()`。
- 发送：文字按 150 字自动拆条；图片会先放进该实例的 `xwechat_files/wxkit-outbox/`，再按粘贴的方式发出。名片和非图片文件暂不支持。

**HTTP API**（给其他语言的 bot）：`uv run wxkit serve --instance sandbox:agent --port 8790 --token 密钥`

| 接口 | 作用 |
|---|---|
| `GET /` | 登录页：二维码和状态，自动刷新 |
| `GET /status`、`GET /login/qr`、`GET /login/qr.png` | 登录状态和二维码 |
| `GET /events` | SSE：scan、login、logout、ready、message、error |
| `GET /contacts?q=`、`GET /rooms?q=`、`GET /chats` | 联系人、群、会话列表 |
| `GET /chats/{id}/messages?limit=&after=` | 微信已加载的消息 |
| `GET /media/{chat}/{msg_id}?quality=hd\|thumb` | 图片、视频、表情或文件原件 |
| `POST /send` `{to, text}`、`POST /send/image` `{to, path}` 或 multipart | 发送 |

**让 Twin 用沙盒账号**：本机 `profiles/sandbox-agent/config.toml` 绑定 `sandbox:agent`，可以直接使用主号 `[agent].persona` 的口吻。小号有自己的数据目录和控制台，配置和消息库都位于 `profiles/sandbox-agent/`。用 `scripts/agent.sh`（即 `TWIN_PROFILE=agent scripts/twin.sh`）一键启停：它从 profile 的 `[wechat] instance` 读出沙盒名，连同桥、控制台和容器一起检查、补启动，不用 systemd。`stop` 不停沙盒微信（重新启动要重新登录），要停用 `stop wechat`；`instance = "host"` 时脚本不碰主机微信。

```sh
scripts/agent.sh start            # 沙盒微信 + 桥 8768 + 控制台 3001 + 浏览器容器 8771（缺哪个补哪个）
scripts/agent.sh restart bridge   # 只重启桥（会等正在发的回复说完）
scripts/agent.sh restart wechat   # 重启沙盒微信
scripts/agent.sh status | logs | stop
```

用 `http://localhost:8768/open` 打开小号控制台。已有其他程序连接这个沙盒微信时，先退出那个程序。小号的模型设置可在「设置 → 模型 → 模型服务」切换为 DeepSeek API 或 OpenAI（Codex / ChatGPT 登录）。两个模型字段分别保存。DeepSeek 用 `DEEPSEEK_API_KEY` 和 `deepseek-flash`。Codex 用 `codex login` 的 ChatGPT 会话，模型留空时用 CLI 默认值。配置「回复时直接看图」会在回复阶段传入这轮可用的图片、表情或视频抽帧。微信语音继续用客户端语音转文字。

开启 `[agent] web_access` 后，发来的公开链接及围绕链接的事实追问可以直接核对原文。`python_tools` 启用无联网的 Python 沙盒，`lookups` 允许先翻当前聊天和关系记忆。设置 `[exploration] browser_ws = "ws://127.0.0.1:8771/twin"` 后，浏览器工具在下列容器里运行，通过页面无障碍树选择链接、按钮和输入框。

```sh
./scripts/twin-browser.sh build
./scripts/twin-browser.sh run
```

用 Podman 时，在这两条命令前加 `TWIN_CONTAINER_ENGINE=podman`。在 `[exploration]` 同时开启 `heartbeat` 和 `contextual_heartbeat`，并填公开的 `interests`，agent 空闲时会自己挑主题查资料，把带出处的结果记到动态。

### 微信（本机原生控制）

微信通道直接驱动本机已登录的 Linux 微信 4.1.13.29：用 GDB 在后台读取原生消息模型，调用客户端自己的输入框和发送按钮。需要 niri 合成器、`gdb`、`sqlcipher`，以及 `wechat-universal-notify` 的密钥缓存。原生偏移绑定这个 Build ID，客户端升级后会拒绝运行。

```sh
uv run twin wechat-check       # 进程、Build ID、对象缓存、密钥、联系人和会话
uv run twin wechat --trace     # 持续监听并按 reply_chats 参与
uv run twin wechat-send --chat '文件传输助手' --text '发送链路自检'
```

```toml
[wechat]
enabled = true
reply_chats = ["文件传输助手"]   # 备注、昵称或稳定的 wxid
poll_seconds = 1.5
backfill = 30                   # 首次接入时导入最近消息作风格样本
max_chars = 140                 # 超过这个长度自动分条
```

- 轮询先读 `session.db` 的游标；只有会话出现新消息时才打开该会话读取原文。不会每条消息都扫内存或切会话。
- 消息方向从原生行里的发送者账号判断：本人消息会触发本会话接管，agent 自己发出的消息标记为 `by_agent`，不会误触发接管。
- 发送前核对会话、输入框归属、草稿和发送按钮；单条超过 150 字会拆开。默认 `dry_run = true` 只写预览，改成 `false` 才会真正发送。
- 原生操作只在微信处于后台时进行。会话选择如果短暂把微信带到前台，会立即把焦点还给原来的窗口；观察台和日志都会记录 `focus_unchanged`。
- 非文本消息也进入流水，agent 读到的是人看到的样子：
  - 图片：解密本地原图（有“查看原图”的 `_h` 用它，其次普通图，只有缩略图时等客户端下载几秒），缩到 1280px 后交给模型描述，显示成 `[图片：…]`。
  - 表情包：本地缓存的加密格式还没解开，默认只用 `data/media` 里已有的，否则显示 `[表情]`。`[wechat] sticker_download = true` 时按 `<emoji>` 里的 CDN 地址下载（与客户端相同的地址，按 md5 校验），动图拼成几帧，显示成 `[表情：…]`。
  - 引用：按服务器消息 ID 对回原消息，引用语音/图片/聊天记录时显示原内容。
  - 视频：本地有 mp4 时取 4 帧，否则用缩略图；语音：用微信自带的转文字，显示成 `[语音] …`。
  - 合并转发的聊天记录展开成逐条 `名字: 内容`；文件、链接、视频号、小程序、转账、红包、拍一拍、撤回提示都带标签。
  - 引用图片/表情时，引用里带上那张图的描述。
  - 解码结果和描述按 md5 缓存在 `data/media/`，同一张表情只下载、描述一次；历史同步只用缓存，不调模型。
  - 描述走 `[llm]` 配置的模型（DeepSeek 的接口支持图片）。`[wechat] media = false` 关掉解码，`vision = false` 只解码不描述。
- 群聊只有在文本里出现 `@所有人` 或 `@本人昵称` 时才参与（语音转写算文本）。
- 发图片：和粘贴文件一样交给输入框，再点微信自己的发送按钮，回读到图片消息才算成功。图片先复制到 `xwechat_files/twin-outbox/`（微信沙箱能读到）。主人可以用 `POST /api/send_image {"channel":"wechat","chat":"<wxid>","path":"/本地/图片.jpg"}`；agent 发的图片在预览模式下只生成预览。
- 完整历史：需要 `message_N.db` 的密钥，要在登录时用 `wxkit keys --trap` 抓（见上面 wxkit 一节）。主号目前只有 session/contact 两把（11-26 用旧办法抓到的），所以只能读会话库摘要和客户端已加载的原生消息。

### Twin 接管台（console/）

控制台在 `console/web`（React + Vite + Tailwind，外观沿用之前基于 Open WebUI 的版本），桥直接提供，顶部标签页：

- **会话**：每个可回复的会话，显示最后一条、等你决定、待审批、我接管中、agent 思考中。点开能看到：
  - 消息时间线，区分对方、我、agent；
  - agent 每一轮的动作和意愿，点「决策链」看完整过程（场景、决策输入、模型原始输出、候选校验、表达、发送）；
  - 群消息的相关性分数和理由；
  - agent 的预览，可以直接发送、改完再发或丢弃；
  - 底部输入框，以你本人身份真实发出，并自动接管这个会话；
  - 按钮：我来接管（15 分钟到 1 天）、交还 agent、叫醒 agent（群里没 @ 也让它看一眼）、关系记忆（可重新整理）。
- **全局新消息提示**：开启控制台时，处于预览模式的私聊会弹出「我来接管 / 让 agent 回 / 忽略」。设为自动的会话直接交给 agent。可以开桌面通知，页面在后台时标题会闪。
- **状态**：发送模式、模型、群聊模式、通道（微信是否在前台、上次轮询、错误）、最近的接管决定、agent 最近的报错（比如模型余额不足）。
- **主动**：哪些聊天允许它主动开话题，每个聊天爱聊什么（可改、可自动总结）。
- **微信**：沙盒微信的状态、登录二维码、启动/停止/重启、虚拟屏幕（noVNC）、启动方式。
- **设置**：按页分组（基本、模型与 API、说话与节奏、微信、能力与工具、主动与兴趣、旧引擎与高级）；「模型与 API」里可以添加 OpenAI 兼容服务。保存会写进 `config.toml`（先备份）并立即生效；标 ↻ 的需要重启桥。关闭预览模式前会二次确认。
- 顶栏的「预览模式 / 自动发送中」可以一键切换。
- 不需要密码：桥只接受本机访问。

构建和启动：

```sh
(cd console/web && npm install && npm run build)   # 控制台：React + Vite + Tailwind，产物 console/dist
./scripts/twin.sh start                            # 桥（8766）同时提供控制台
```

开发控制台时 `cd console/web && npm run dev`（5173 端口，`/api` 代理到 `TWIN_BRIDGE`，默认 8768）。

然后打开 **http://127.0.0.1:8766/**（小号是 8768）。控制台源码在 `console/web/src`：`App.tsx` 是外壳和标签页，`components/` 是各页，`lib/twin.ts` 是接口和共享状态。改完 `npm run build`，刷新页面就生效，不用重启桥。

聊天窗口里仍然可以选 **Twin** 模型直接对话，**Thought** 折叠块显示这一轮的决策链。

**不碰真联系人的演示**：

```sh
uv run python scripts/ui_demo.py            # 假微信通道（Alice、老王、一个群），端口 8767，临时数据目录
# 浏览器控制台：localStorage.twinApi = 'http://127.0.0.1:8767'
curl -s localhost:8767/demo/incoming -H 'content-type: application/json' -d '{"chat":"alice","text":"周末有空吗"}'
curl -s localhost:8767/demo/sent            # 看“发出去”的内容
```

它跑的是真实的 Hub、agent、接管 gate 和桥接，只有通道是假的；加 `--real-llm` 用 `config.toml` 里的模型。

同一个微信只能由一个进程控制。不要让 `twin api --channel wechat` 和 `twin wechat` 同时运行。旧的 `twin web` 观察台（8765）和 `http://127.0.0.1:8766/config` 独立设置页仍可用，设置页和接管台用同一份字段定义（`src/twin/settings.py`）。

### 提取个人风格

```sh
uv run twin wechat-style --chats 20 --per-chat 120 --apply
```

- 只读采样最近私聊里客户端已加载的文本，过滤联调消息、HTML/引用结构和官方账号。
- 消息写入本地 SQLite，供按会话的风格统计和 BM25 示例检索使用；同时写 `data/style-report.md`、`data/style-profile.json`、`data/style-persona.txt`。
- `--apply` 把生成的 persona 写进 `config.toml` 的 `[agent]`，写入前备份原文件。
- 新联系人、Open WebUI 的 `api` 会话等本人样本不足的会话，会自动回退到全局风格样本；`Style.learn` 按会话切分 burst，不会把不同聊天的延迟混在一起。
- 报告的指标包括单条长度、气泡数、句末标点、语气词、emoji、英文比例、口头禅、回复间隔和按会话差异。

### 对不同的人说话不一样（按联系人的风格与关系记忆）

同一个人对不同对象的说话方式不同，Twin 把风格和记忆按会话分开维护：

- **风格卡**（`memory/style.py`）：只用本人亲手发给这个人的消息，统计单条长度、每轮条数、句号/问号/emoji/笑声比例、回复延迟（分“正在聊”和“冷启动”两种），并找出本人对这个人明显多用、对别人少用的短语。这个人的样本少于 15 条时，自动用本人的全局习惯，`scope` 会标成 `blended` 或 `global`。
- **示例**：先检索本人真回过这个人的话（`this_chat`）。这个人的样本还少时，才借用回别人的短句（`other_chat`，每条不超过 16 字），而且只能参考语气，不能搬用其中的人和事。群聊和 `style_source` 借用的风格不会带入任何跨会话原文。
- **关系记忆**（`impressions` 表）：模型只根据聊天记录，整理称呼、亲疏和语气、本人对这个人的口头禅、常聊话题、进行中的约定。每轮结束后在后台检查，本人在这个会话新增 25 条消息后刷新一次。`config.toml` 里 `[contacts."wechat:xxx"].notes` 写的手工备注会和它一起注入。
- **节奏**：延迟从本人和这个人的真实回复间隔里抽样，正在聊时用短延迟、冷启动用长延迟，再加 ±20% 抖动，上限仍受 `[rhythm].max_latency` 约束。
- 去客服腔、去讨好：表达阶段会删掉“你说得对/太棒了/我理解你的感受/随时找我”这类句子，除非本人自己的消息里也这么说过。

```sh
uv run twin remember                      # 给所有真实会话生成或刷新关系记忆
uv run twin remember --chat wxid_xxx      # 只刷新一个会话
```

`文件传输助手` 以及 `api`、`console`、`web` 沙盒不计入风格和记忆。

### 接管与控制 API

`twin api` 会同时启动接管 gate，并提供给 UI 用的 JSON 接口，监听在 127.0.0.1:8766：

| 接口 | 作用 |
|---|---|
| `GET /api/inbox` | 所有可回复会话：最后一条消息、接管期限、预览、待决消息、关系记忆。调用这个接口即表示“有人在看” |
| `GET /api/chat?channel=&chat=` | 单个会话的消息、预览、动作记录、群聊相关性和关系记忆 |
| `POST /api/takeover/decide` `{id, action}` | 对待决消息选择 `takeover`（我来）、`agent`（让它回）或 `ignore`（不回） |
| `POST /api/takeover` `{channel, chat, minutes?}` | 手动接管一个会话 |
| `POST /api/resume` `{channel, chat}` | 交还 agent |
| `POST /api/reply` `{channel, chat, text}` | 以本人身份发送（计入本人风格样本），同时开始接管 |
| `POST /api/preview/send` `{channel, chat, id, text?}` | 批准 dry_run 预览，可先编辑再发 |
| `POST /api/preview/discard` `{channel, chat, id?}` | 丢弃一条或全部预览 |
| `POST /api/remember` `{channel, chat}` | 立即刷新这个会话的关系记忆 |
| `POST /api/wake` `{channel, chat}` | 让 agent 现在处理最后一条来信（解除接管；群里没 @ 也处理） |
| `GET /api/turn?id=` | 一轮的完整决策链（每个阶段的标题和 Markdown） |
| `GET /api/status` | 发送模式、模型、通道状态、24 小时内的 agent 报错 |
| `GET /api/settings` / `POST /api/settings` `{settings: {section: {key: value}}}` | 读取 / 校验并保存设置，返回需要重启的字段 |
| `POST /api/dry_run` `{dry_run}` | 切换预览模式（写入 config.toml） |

gate 的行为：

- 最近 15 秒内有 UI 拉取过 `/api/inbox` 时，新的私聊消息会挂起，最长 `[wechat].confirm_seconds` 秒（默认 20），等你选择；同一会话后续的消息并入同一个待决。
- 没人在看或超时，就交给 agent。
- 每个会话单独等待，不会卡住微信轮询或其他会话。
- 微信在前台时只暂停 `focus_hold_minutes`（默认 2 分钟）；你真的在微信里打字回复了，才进入完整接管（`takeover_minutes`）。

**本地安全**：桥接和旧观察台只接受回环地址的 Host（防 DNS rebinding），写操作的 Origin/Referer 来自其他站点时一律 403（防 CSRF）。所以浏览器里打开的任意网页都改不了 `dry_run`，也没法让 agent 发消息。控制台和接口同源，不需要 CORS；CORS 头只发给回环地址的来源（`npm run dev` 的开发服务器）。

### 模型备用链

`[llm] fallback = ["claude_cli"]`（设置页「模型 → 备用后端」）：主后端报错时依次换下一个。余额不足、密钥失效这类硬错误会让主后端暂停 10 分钟，之后的回复直接走备用，不必每轮都先等一次失败。每轮决策链里会标出实际用的是哪个模型、主模型为什么失败。

### 微信完整历史

```sh
uv run twin wechat-keys                  # 看哪些数据库还缺密钥
uv run twin wechat-keys --watch 300      # 开始监视，然后退出并重新打开微信
uv run twin import-wechat-db             # 拿到 message_0.db 的密钥后导入全部私聊和群聊
uv run twin import-wechat-db --chat Amy --per-chat 5000
```

微信 4.1.13 只在打开数据库前后把 `x'…'` 原始密钥留在内存里，平时扫不到（notifier 当初就是挂在微信启动脚本上拿到的）。`--watch` 每秒重扫一次，并且会跟上重启后的新进程；拿到的密钥写进和 notifier 共用的缓存（`~/.local/state/wechat-universal-notify/keys`，权限 600）。导入沿用原生 `local_id` 当消息 id，和实时通道一致，重复导入不会重复；zstd 压缩的正文会解开，引用回复、链接、图片等按实时通道的同一套规则解析。

### 群聊里谁在说话、谁在回我

原生读取现在用消息行的真实发送者（`+0x160`）和群昵称（`+0x368`），以前群里每个人都被记成群本身。引用回复（appmsg type 57）以前会把整段 XML 当成文字收进来，现在只保留回复内容，被引用的人和原话放进 `quote`；被引用的是你本人时，`reply_to_me=true`，群聊相关性直接按“回复本人”处理。你在群里的昵称从你自己的消息里学到，`@群昵称` 也算点名你。

### 从你的修改里学

预览里你改过再发的话，算你本人的消息（进入风格样本），同时把「agent 草稿 → 你实际发的」存进 `corrections` 表。之后这个会话的表达阶段会看到最近 4 条修改，照你的改法调整长度、语气和用词。原样批准的预览仍记为 agent 发的，不计入你的风格。

### 像不像：留出评估

```sh
uv run twin style-eval --ablate                       # 默认每个会话 6 条、总共 20 条
uv run twin style-eval --limit 12 --backend claude_cli # 换个后端跑（会重置为该后端默认模型）
uv run twin style-eval --chat wxid_xxx --moments 10
```

从你的私聊里挑「对方说完、你亲自回复」的时刻，把那之前的记录放进一个临时库重放：风格卡、全局习惯、示例检索都只用过去的数据，关系记忆和修改记录不参与，所以没有“偷看答案”。真实的 decide → express 流程跑完后和你实际的回复比较：

- `reply_rate`：你回了的时候 agent 也回的比例；
- `median_chars` / `bubbles`：长度和条数；
- `ending_match_rate`：句末标点类型一致的比例；
- `mean_bigram_f1`：字级二元组重合；
- `median_abs_log2_latency_ratio`：抽样延迟和你真实延迟的差距（0 = 一样，1 = 差一倍）。

`--ablate` 会再跑一遍不带风格记忆的版本做对照。明细存到 `data/style-eval-*.json`（本地隐私数据，不提交）。

### 工具和兴趣

在本地控制台输入“用 Python 核实一下 1 到 37 的平方和”，`--trace` 会显示工具调用。Python 使用 Linux 的 `bwrap`、`prlimit` 和 `/usr/bin/python3`，可运行循环和标准库计算。每次使用独立的进程、文件系统视图和网络命名空间，并限制运行时间、内存及输出。

```sh
uv run twin explore --trace
uv run twin explore --topic '天文观测' --trace
```

第一次浏览需要 Chromium，优先使用系统 `chromium`，也可运行 `uv run playwright install chromium` 安装 Playwright 浏览器。agent 会读取网页的无障碍树，按当前元素引用跟随链接、操作按钮或搜索框，也可以继续读下一段。浏览器使用独立的临时用户目录，读取范围由起始网址的主机名确定。默认兴趣是天文观测、计算机历史，均可替换。要让运行中的 Twin 在空闲时自己探索，可在项目目录的 `config.toml` 写入以下设置。

```toml
[exploration]
interests = ["天文观测", "计算机历史"]
start_urls = [
  "https://en.wikipedia.org/wiki/Astronomy",
  "https://en.wikipedia.org/wiki/History_of_computing",
]
heartbeat = true
interval_minutes = 60
daily_limit = 3
max_steps = 8
```

心跳有 ±20% 的时间抖动，已有聊天回合在运行时跳过本次探索。每次从最久没探索的兴趣开始，带上上次的摘录和想接着了解的问题。只有能够在已访问页面或 Python 输出中匹配到的原文才会入库。下次聊天提到相同的兴趣名称时，agent 可以引用这条资料。心跳本身只更新本地记录。

### 导入个人历史

个人数据可以在框架跑通后导入。Telegram 命令只处理明确点名且唯一匹配的私聊；重名时用稳定 ID 或 `@username`。

```sh
uv run twin import-telegram --chat friend-a --chat friend-b
uv run twin import-wechat --file /path/to/messages.jsonl
```

微信入口接收已有导出器生成的 UTF-8 JSONL，每行一条。下面是一条合成样例。时间是 Unix 秒，`outgoing` 必须由导出来源区分本人和对方。可选字段有 `is_group`、`by_agent` 和 `sender_name`。

```json
{"chat_id":"friend-a","msg_id":"42","sender_id":"owner","sender_name":"我","text":"周日吧","ts":1795700000,"outgoing":true}
```

历史导入只写本地存储，以通道、会话、消息 ID 去重。导入不会触发回复，也不会扩大 Telegram 回复名单。可以用 `[contacts."telegram:实际会话ID"]` 的 `notes` 设置关系备注，用 `style_source = "wechat:实际会话ID"` 显式引用另一个会话的风格和节奏统计。跨会话引用只使用统计量，同一会话内才能召回原文示例。

## 🧩 拟人决策如何工作

1. **接收与注意力**。通道先规范化事件，Hub 去重并记下原文。私聊把短时间的连发合为一轮。群聊只在收到提及或回复本人时排队，周围发言作为背景。
2. **理解当下**。Agent 读取人格备注、当前聊天的关系备注、近期原话、上轮动作和交流气氛。它从本人发出的历史消息统计分条、平均节奏与典型长度，用中文字符二元组 BM25 检索相关回复示例。很短的“嗯”“好”会连同前一句检索。agent 自己的输出、转发的文字都不计入本人的表达样本。
3. **决定是否值得说**。模型提出最多三个候选反应，每个带消息 ID、一个要点、动作和 1–5 的意愿评分。运行时验证目标和权限，选分数最高的候选。低于 3 整轮沉默，并列时优先沉默。阈值是此实现的初始参数。动作包括听着、等一句、简短接话、回答、澄清、接住情绪。本地控制台另可选择查资料或计算。
4. **把意图变成行动**。等待动作只允许一次定时复判。选择发言时才调用表达模型，联系人的历史延迟和分条速度控制发送节奏。紧张气氛最多两条，简短接话或澄清最多一条。气氛留在本会话，半小时后恢复中性。
5. **允许改口和接管**。私聊追加消息会取消旧生成、等待或未发出的后续气泡。若一次网络发送已开始，actor 等待回执，把已发送的文字纳入上下文，再合并新消息重判。群聊在当前轮结束后处理下一批。收到可归属本人的输入状态或本人发言时，仅暂停当前聊天；接管期限跨重启保留。Telegram 私聊中可靠的接管信号是本人的已发消息，输入状态取决于平台实际投递。
6. **区分观察和结果**。真实发送以通道返回的消息 ID 入库，回流事件按该 ID 去重。`dry_run` 生成的预览只写本地 `previews` 表，不会出现在对方可见的聊天历史里，Open WebUI 的 Thought 面板和旧观察台都会把它和真实消息分开展示。模型返回无效动作或无效焦点时，运行时结束本轮。每轮的候选动作、意愿、气氛和要点会写进 `turns`，完整输入/原始输出/候选校验会写进 `traces`，可在 Open WebUI 或旧观察台逐轮回看。

策略与表达分开借鉴了 HUMA，候选反应与发言意愿借鉴了 Inner Thoughts；群聊的提及门槛、分数阈值和动作数量是本项目的选择。已实现的记忆限于原文、检索、轻量会话状态和有出处的探索笔记。[Inner Thoughts](https://arxiv.org/html/2501.00383v2) · [HUMA](https://arxiv.org/html/2511.17315v1) · [Generative Agents](https://arxiv.org/abs/2304.03442)

## 🧰 扩展入口

| 部件 | 入口 | 约定 |
|---|---|---|
| 消息通道 | `channels/base.py`、`channels/wechat.py`、`channels/wechat_native.py`、`channels/api.py`、`hub.py` | 实现 `run(inbox)`、`allows`、`send`。收发都用稳定的原生消息 ID |
| 每会话循环 | `session.py`、`rhythm.py` | debounce、可打断的生成、有界等待、单一发送序列 |
| 决策和表达 | `agent.py` | `observe → decide → express`；意愿、收件焦点和实际出站结果可分别检查 |
| 模型 | `llm/base.py`、`llm/__init__.py` | 后端提供 `complete(system, prompt)`，文本接口也可通过结构化 JSON 驱动工具 |
| 工具与兴趣 | `tools/runner.py`、`tools/browser.py`、`tools/python.py`、`interests.py` | 宿主校验并执行有界工具调用，结果返回下一步。本机控制台和自己的探索可使用工具；Telegram 和微信聊天只能使用聊天动作 |
| 控制台 | `console/web`（React）、`openai_api.py` | 桥在 `/` 提供控制台、`/api/*` 是它用的接口；`/v1/chat/completions` 仍是 OpenAI 兼容入口，`/config` 是旧版设置页 |
| 风格画像 | `style_report.py`、`memory/style.py` | 采样本人消息、统计表达习惯、写 persona；新会话回退到全局样本 |
| 旧观察台 | `web.py`、`channels/web.py` | 轻量 HTTP + SQLite 只读视图；保留作调试和沙盒 |
| 持久化 | `memory/store.py`、`memory/style.py` | SQLite 原文、预览、接管期限、动作与意愿、决策链 traces、风格样本、微信游标、兴趣访问和发现 |

当前控制台在 `console/web`，由 Twin 桥提供；旧 Open WebUI 接入说明保留在历史文档中。

浏览器实现采用本地 Playwright 的 ARIA snapshot。Playwright MCP 也是基于无障碍结构的现成适配方式；Browser Use 提供了另一种由 agent 驱动浏览器的方案。[Playwright ARIA snapshots](https://playwright.dev/python/docs/aria-snapshots) · [Playwright MCP](https://github.com/microsoft/playwright-mcp) · [Browser Use](https://docs.browser-use.com/)

运行 `uv run --locked pytest -q` 可验证会话并发、打断、回执、接管、Telethon 原生事件、微信通道分条与方向识别、决策链 traces、风格画像、观察台读取、真实 Chromium 操作和隔离 Python。现阶段的测试衡量机制是否正确。个性还原度需要本人对匿名场景回复的偏好或真实留出样本来评估。

详细交接、当前运行状态和全量 fork Open WebUI 的接手步骤见 [docs/HANDOFF-2026-11-26.md](docs/HANDOFF-2026-11-26.md)；群聊动态相关性、接管状态机和分阶段 UI 计划见 [docs/PLAN-twin-ui.md](docs/PLAN-twin-ui.md)。

## 📚 文档与许可

- [架构说明](docs/ARCHITECTURE.md) · [部署说明](deploy/README.md) · [开发记录](NOTES.md)
- [MIT License](LICENSE) · [第三方说明](THIRD_PARTY_NOTICES.md) · [角色设定图署名](profiles/sandbox-agent/references/ATTRIBUTION.md)
