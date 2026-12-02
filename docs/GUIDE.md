# 使用指南

[← 返回 README](../README.md) · [安装](INSTALL.md) · [使用指南](GUIDE.md) · [微信通道](WECHAT.md) · [开发](DEVELOPMENT.md) · [架构](ARCHITECTURE.md)

控制台各页、profile、通道和进阶功能。安装见 [INSTALL.md](INSTALL.md)。

## Profile：starter 和大肥鱼

一个 profile 是一个目录：`config.toml`（控制台改的设置）、`.env`（可选的密钥）、`data/`（聊天记录、记忆、媒体、登录会话）。仓库带两份模板：

- `profiles/starter`：作者自己那套配置去掉角色和个人信息后的起点：一样的引擎和开关（群里按整段聊天判断要不要说话、不睡觉、空闲时自己上网、可以主动找熟人聊、有 ChatGPT 登录时偶尔画图），人设里是同样的行为规矩（该展开时展开、称呼跟着人走、不当客服、不阴阳、不懂就说不懂、政治装不懂）配一份通用的说话风格，`seed.json` 是一份通用的起始自我（群里别当复读机、几个兴趣）。为了第一次用着安心，它和作者的配置有几处不同：预览模式开着（你批准才发）、限制每个聊天的发言频率、模型全用 DeepSeek（一个密钥就够）、没有预设 Telegram 新闻频道。第一次打开控制台会出现设置向导。Docker 新部署默认用它。
- `profiles/sandbox-agent`：作者的小号「大肥鱼」，带完整（已脱敏）的人格。本机安装的脚本默认用它；Docker 里第一次启动前设 `TWIN_PROFILE_TEMPLATE=sandbox-agent`。

大肥鱼这份包括：

- `profiles/sandbox-agent/config.default.toml`：persona、模型、各项开关。第一次启动时复制成同目录的 `config.toml`（git 忽略），之后控制台设置页改的都写进 `config.toml`。
- `profiles/sandbox-agent/seed.json`：它自己长出来的部分（关于自己的规矩、兴趣、个人知识），第一次启动时导入，之后只补缺、不覆盖。
- `profiles/sandbox-agent/references/self.png`：画自画像用的设定图（CC BY-NC-SA 4.0，署名见同目录 `ATTRIBUTION.md`）。

聊天记录、人物档案、日记、媒体都不在仓库里，各自从零开始积累。架构见 [ARCHITECTURE.md](ARCHITECTURE.md)。

`firefox_cookies = true` 会读**本机**当前 Firefox 的登录态，不想要就关掉。

把当前这只的成长同步回仓库：`python -m twin persona-export --root profiles/sandbox-agent` 写出 `seed.export.json`（含真实昵称和 wxid，git 忽略），脱敏后覆盖 `seed.json` 再提交；配置同理，把 `config.toml` 的改动脱敏后同步到 `config.default.toml`。

## 控制台

控制台在 `console/web`（React + Vite + Tailwind），由桥直接提供（Docker 和小号 profile 是 http://localhost:8768/）。第一次打开时有设置向导。顶部标签页：

- **会话**：每个可回复的会话，显示最后一条、等你决定、待审批、我接管中、agent 思考中。点开能看到：
  - 消息时间线，区分对方、我、agent；
  - agent 每一轮的动作和意愿，点「决策链」看完整过程（场景、决策输入、模型原始输出、候选校验、表达、发送）；
  - 群消息的相关性分数和理由；
  - agent 的预览，可以直接发送、改完再发或丢弃；
  - 底部输入框，以你本人身份真实发出，并自动接管这个会话；
  - 按钮：我来接管（15 分钟到 1 天）、交还 agent、叫醒 agent（群里没 @ 也让它看一眼）、关系记忆（可重新整理）。
  - 拉黑：永久不聊也不看这个对话。新消息不记录，以前的记录移出 agent 能看到的范围（历史、搜索、记忆、主动找人都看不到）。在「设置 › 黑名单」恢复，恢复后以前的记录回来，拉黑期间的消息不补。
- **全局新消息提示**：开启控制台时，处于预览模式的私聊会弹出「我来接管 / 让 agent 回 / 忽略」。设为自动的会话直接交给 agent。可以开桌面通知，页面在后台时标题会闪。
- **状态**：发送模式、模型、群聊模式、通道（微信是否在前台、上次轮询、错误）、最近的接管决定、agent 最近的报错（比如模型余额不足）。
- **主循环 / 日常 / 记忆**：它此刻在想什么、在做什么、记住了哪些规矩。
- **主动**：哪些聊天允许它主动开话题，每个聊天爱聊什么（可改、可自动总结）。
- **微信**：沙盒微信的状态、登录二维码、启动/停止/重启、虚拟屏幕截图（可关）和按需开启的 noVNC、启动方式。
- **Telegram**：应用密钥、手机号登录、自动回复开关、参与的聊天和新闻频道，见下面「Telegram」。
- **设置**：按页分组（基本、模型与 API、说话与节奏、微信、能力与工具、主动与兴趣、旧引擎与高级）。「模型与 API」把内置服务（DeepSeek、ChatGPT 订阅、Codex CLI、Claude Code CLI）和你加的 OpenAI 兼容服务放在一个列表里，绿点表示能用；「谁来干什么」从这些模型里给每个角色选一个。保存会写进 `config.toml`（先备份）并立即生效；标 ↻ 的需要重启桥。关闭预览模式前会二次确认。
- 顶栏的「预览模式 / 自动发送中」可以一键切换。
- 不需要密码：桥只接受本机访问。


**不碰真联系人的演示**：

```sh
uv run python scripts/ui_demo.py            # 假微信通道（Alice、老王、一个群），端口 8767，临时数据目录
# 浏览器控制台：localStorage.twinApi = 'http://127.0.0.1:8767'
curl -s localhost:8767/demo/incoming -H 'content-type: application/json' -d '{"chat":"alice","text":"周末有空吗"}'
curl -s localhost:8767/demo/sent            # 看“发出去”的内容
```

它跑的是真实的 Hub、agent、接管 gate 和桥接，只有通道是假的；加 `--real-llm` 用 `config.toml` 里的模型。

同一个微信只能由一个进程控制。不要让 `twin api --channel wechat` 和 `twin wechat` 同时运行。旧的 `twin web` 观察台（8765）和 `http://127.0.0.1:8766/config` 独立设置页仍可用，设置页和接管台用同一份字段定义（`src/twin/settings.py`）。

## 提取个人风格

```sh
uv run twin wechat-style --chats 20 --per-chat 120 --apply
```

- 只读采样最近私聊里客户端已加载的文本，过滤联调消息、HTML/引用结构和官方账号。
- 消息写入本地 SQLite，供按会话的风格统计和 BM25 示例检索使用；同时写 `data/style-report.md`、`data/style-profile.json`、`data/style-persona.txt`。
- `--apply` 把生成的 persona 写进 `config.toml` 的 `[agent]`，写入前备份原文件。
- 新联系人、`api` 会话等本人样本不足的会话，会自动回退到全局风格样本；`Style.learn` 按会话切分 burst，不会把不同聊天的延迟混在一起。
- 报告的指标包括单条长度、气泡数、句末标点、语气词、emoji、英文比例、口头禅、回复间隔和按会话差异。

## 对不同的人说话不一样（按联系人的风格与关系记忆）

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

## 接管与控制 API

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

## 模型备用链

主循环和写回复选的服务出错时自动换 DeepSeek（有密钥时）；现在就不能用的服务（没密钥、没登录、没装 CLI）直接跳过。后台角色另有 `[llm] fallback = ["claude_cli"]`（「设置 › 模型与 API › 后台的备用」）：主后端报错时依次换下一个。余额不足、密钥失效这类硬错误会让主后端暂停 10 分钟，之后的回复直接走备用，不必每轮都先等一次失败。每轮决策链里会标出实际用的是哪个模型、主模型为什么失败。

## 微信完整历史

```sh
uv run twin wechat-keys                  # 看哪些数据库还缺密钥
uv run twin wechat-keys --watch 300      # 开始监视，然后退出并重新打开微信
uv run twin import-wechat-db             # 拿到 message_0.db 的密钥后导入全部私聊和群聊
uv run twin import-wechat-db --chat Amy --per-chat 5000
```

微信 4.1.13 只在打开数据库前后把 `x'…'` 原始密钥留在内存里，平时扫不到（notifier 当初就是挂在微信启动脚本上拿到的）。`--watch` 每秒重扫一次，并且会跟上重启后的新进程；拿到的密钥写进和 notifier 共用的缓存（`~/.local/state/wechat-universal-notify/keys`，权限 600）。导入沿用原生 `local_id` 当消息 id，和实时通道一致，重复导入不会重复；zstd 压缩的正文会解开，引用回复、链接、图片等按实时通道的同一套规则解析。

## 群聊里谁在说话、谁在回我

原生读取现在用消息行的真实发送者（`+0x160`）和群昵称（`+0x368`），以前群里每个人都被记成群本身。引用回复（appmsg type 57）以前会把整段 XML 当成文字收进来，现在只保留回复内容，被引用的人和原话放进 `quote`；被引用的是你本人时，`reply_to_me=true`，群聊相关性直接按“回复本人”处理。你在群里的昵称从你自己的消息里学到，`@群昵称` 也算点名你。

## 从你的修改里学

预览里你改过再发的话，算你本人的消息（进入风格样本），同时把「agent 草稿 → 你实际发的」存进 `corrections` 表。之后这个会话的表达阶段会看到最近 4 条修改，照你的改法调整长度、语气和用词。原样批准的预览仍记为 agent 发的，不计入你的风格。

## 像不像：留出评估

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

## 工具和兴趣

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

## 导入个人历史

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

## 日常行为


微信连接中断后，桥接仍可打开，状态页显示等待重连，通道每 8 秒重试。微信需要重新登录时，在微信客户端完成登录，桥接随后继续轮询。微信输入框已有草稿时会保留草稿，决策链显示本轮被拦并保存尝试发送的内容。输入框暂时定位不到会重试一次；回执不明确时，先检查微信里是否已经发出。

休息期间暂停主动上网和主动找人。私聊来信、群里的点名或接话继续处理。群聊相关性只决定要不要看一眼，是否开口由该回合结合近期对话判断。本人发言后，此微信会话默认暂停 30 秒，期间收到的新消息会排队。会话里用「我来接管」旁的时长选择器调整，手动接管和本人回复共用这个时长和倒计时。微信全局默认值可在「设置 → 微信」调整。

微信私聊对方可以说「开启猫娘模式」或「能陪我扮演小猫娘吗」来开启临时语气，说「退出猫娘模式」或「恢复正常说话」即可结束。默认 10 分钟后结束。接管台「设置 → 微信」可关闭入口或修改时长。这个模式只影响该私聊的自动文字回复，本人消息和其他会话继续照常处理。

打开 http://127.0.0.1:8766/ 就是控制台，不需要登录（桥只接受本机访问）。旧版设置页在 http://127.0.0.1:8766/config。

## 从微信桌面通知收件

在 DankMaterialShell 桌面上，将 `[wechat]` 的 `source` 设为 `"notifications"`，重启桥接后打开控制台的「会话」页。Twin 读取桌面通知正文，并根据本地聊天记录中的标题匹配会话。默认覆盖已知私聊。`scope = "all"` 也包括已知群聊，`scope = "list"` 限定为配置名单，`blocklist` 支持会话 ID 和标题。新标题或重名通知单独显示，每条只展示自己的正文。可点“让 agent 回”或“叫醒 agent”处理；无人操作就留在收件箱。没有系统通知的消息不会进入这条路径。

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

## Telegram

在控制台「Telegram」页完成，不用终端：

1. 在 [my.telegram.org/apps](https://my.telegram.org/apps) 创建一个应用，把 api_id / api_hash 填进页面（也可以写进 `.env` 的 `id=` / `hash=`）。这对密钥代表“应用”，不是账号；每个部署的人用自己的，别公开。
2. 填 agent 要用的账号的手机号 → 验证码（发在 Telegram App 里）→ 两步验证密码（如果开了）。会话保存在 profile 的 `data/telegram.session`。
3. 打开自动回复，在「参与的聊天」里填 `@用户名` 或数字 id；没列出的聊天只记录、不回复。新闻频道填在同一页，agent 闲下来会刷。

没登录时，agent 拿不到 Telegram 相关的工具（`read_news`），提示词里也不提 Telegram。命令行登录仍然可用：`uv run twin telegram-login`。
