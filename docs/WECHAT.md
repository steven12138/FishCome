# 微信通道

[← 返回 README](../README.md) · [安装](INSTALL.md) · [使用指南](GUIDE.md) · [微信通道](WECHAT.md) · [开发](DEVELOPMENT.md) · [架构](ARCHITECTURE.md)

微信的读取、发送、引用、@、媒体解码、登录和沙盒微信都由 **[wxkit](https://github.com/steven12138/wxkit)** 提供：它是单独的仓库，以 git 子模块放在 `wxkit/`，安装成可编辑依赖（改 `wxkit/` 里的代码立即生效）。wxkit 本身的用法（沙盒、登录、密钥、库接口、HTTP 服务和 Python / Node 客户端）见它的 [README](https://github.com/steven12138/wxkit#readme) 和 [参考文档](https://github.com/steven12138/wxkit/blob/main/docs/reference.md)。

这一页只讲 Twin 怎么用它。

改 wxkit 时：在 `wxkit/` 里提交并推到 wxkit 仓库，再回到本仓库提交子模块的新版本（`git add wxkit`）。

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

## 微信（本机原生控制）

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
