# Twin 架构说明

> 截至 2026-11-29，描述的是**当前在跑的代码**（sandbox 小号 profile，`[agent] loop = "focus"`）。
> 设计取向写在最后一节；改动记录看 git log，早期的需求和调研在 [history/](history/)。

## 1. 一句话

Twin 是一个在微信里"像一个人一样活着"的 agent：**一个人、一份上下文、一个主循环**。它用一个独立的微信号（沙盒里的第二个微信客户端）收发消息，所有聊天共享同一条思路和同一份记忆；什么时候看手机、回不回、说什么、发不发表情、闲下来干什么，都由模型通过提示词和工具自己决定，代码只负责把信息摆到它面前、把它的决定执行出去。

---

## 2. 运行时全景

```
                       ┌─────────────────────────────── 宿主机 ───────────────────────────────┐
                       │                                                                       │
  手机/群友 ── 微信服务器 ── 沙盒微信客户端 (wxkit sandbox agent)                                │
                       │     bwrap 隔离 · 独立账号/数据 · 私有 D-Bus（屏蔽 portal）              │
                       │          ▲  只读内存 (/proc/pid/mem)          ▲ gdb 注入：选会话/填草稿/点发送 │
                       │          │  session.db（SQLCipher，密钥登录时截获）                       │
                       │  ┌───────┴──────────────────────────────────────────────────────┐    │
                       │  │ Twin 桥  `python -m twin api --root profiles/sandbox-agent`  :8768 │    │
                       │  │                                                              │    │
                       │  │  WeChat channel ─► Hub ─► FocusLoop（主循环）◄─ Life / Initiative │    │
                       │  │        ▲                    │  planner(LLM) ─ tools ─ writer(LLM) │    │
                       │  │        └──── deliver ◄──────┘                                 │    │
                       │  │  Store (SQLite: messages/traces/记忆/表情库/向量)               │    │
                       │  │  OpenAI 兼容接口 /v1 + 控制台 API /api/*                        │    │
                       │  └──────┬───────────────┬────────────────┬───────────────────────┘    │
                       │         │               │                │                            │
                       │  控制台（桥提供）:8768   浏览器容器 :8771   SearXNG :8772                │
                       │  (Twin 接管台：会话/主循环/  (Playwright Chromium， (本地元搜索，         │
                       │   日常/记忆/状态/设置)       带主人 Firefox cookie)  360/搜狗/Bing…)     │
                       └───────────────────────────────────────────────────────────────────────┘
                                         │
                         LLM：ChatGPT 订阅（codex_http）/ DeepSeek API / 本地 bge-small-zh（ONNX 向量）
```

| 组件 | 进程 / 位置 | 端口 | 谁启动 |
|---|---|---|---|
| 沙盒微信 | `wxkit sandbox` 的 supervisor + bwrap 里的 WeChat 4.1.13 | — | `python -m wxkit sandbox start agent`（独立于桥，重启桥不重启微信） |
| Twin 桥 | `python -m twin api --root profiles/sandbox-agent --channel wechat` | 8768 | `scripts/agent.sh start/reload`（经 `scripts/twin-sandbox.sh`） |
| 控制台 | `console/web`（React），构建产物由桥直接在 `/` 提供 | 8768 | 和桥一起（`cd console/web && npm run build` 后刷新即可） |
| 浏览器 | podman 容器 `twin-browser`（`browser/Dockerfile`，Playwright `launchServer`） | 8771 | `scripts/twin-browser.sh` |
| 搜索 | podman 容器 `twin-search`（SearXNG，`browser/searxng/settings.yml`） | 8772 | `scripts/twin-search.sh` |

主 profile（`scripts/twin.sh`，桥和控制台都在 8766、数据在 `./data`）是主人自己微信的那一套，开发目标是 sandbox profile（`TWIN_PROFILE=agent`，数据在 `profiles/sandbox-agent/data`）。

---

## 3. 代码地图

```
src/
├── twin/                    agent 本体
│   ├── __main__.py          CLI：twin api / wechat / web / import-wechat / wechat-keys …
│   ├── config.py            config.toml（行为）+ .env（密钥）→ Config 数据类
│   ├── settings.py          可编辑设置的单一 schema：控制台设置页、热生效 / 需重启、写回 config.toml
│   ├── events.py            Message：所有通道统一的消息类型
│   ├── hub.py               中枢：接通道、存消息、路由到主循环、deliver 发出、主人接管时钟
│   ├── openai_api.py        FastAPI：/v1/chat/completions（OpenAI 兼容）+ /api/*（控制台）
│   ├── brain.py             /api/brain/*、/api/focus/state、/api/tools/*（时间线、主循环状态、外部大脑接缝）
│   ├── focus/               ★ 主循环（当前在用）
│   │   ├── loop.py          FocusLoop：注意力、turn、planner 轮、reply/speak、排队、空闲任务
│   │   ├── context.py       MindContext：模块化的单一上下文（身份/人物/事实/摘要/屏幕/草稿/当下）
│   │   ├── tools.py         Toolbox：所有工具的 schema 与实现、能力组（discover_tools）
│   │   ├── replyer.py       "嘴"：按 planner 的意图、用主人的口吻写出要发的话
│   │   ├── gem.py           微调模型：主人聊天记录训练的本地模型（llama-server，跟着控制台开关起停）——给 planner 主人的第一反应、把定下的意思说成主人的话；和训练导出共用样本格式（docs/FINETUNE.md）
│   │   ├── prompts.py       planner / writer / 折叠摘要等提示词（源自 MaiBot Maisaka，GPL-3.0）
│   │   ├── humanize.py      去 AI 腔的写作规则（只告诉 writer，不改它的输出）
│   │   ├── memory.py        长期记忆：记忆流、想起来的事、人物档案、心情/温度、知识、规矩块、日记
│   │   ├── embed.py         本地向量（fastembed + bge-small-zh，ONNX，关掉空转）
│   │   ├── emoji.py         表情包库 Shelf：群里收的 / 收藏的 / 自己画的；“什么时候用”由后台模型按聊天上下文总结；两种发法：顺手发状态里常用的（按编号），或 browse_memes 打开表情面板（带编号的拼图，进主循环上下文）慢慢挑；attach_emoji 只写情绪时由后台模型看拼图挑
│   │   └── debounce.py      每个聊天的防抖（移植自 MaiBot）
│   ├── life.py              自己的一天：当前在干嘛（刷手机/科研/上网/吃饭/休息…），由模型选
│   ├── initiative.py        主动找人聊（只在确认值得时）
│   ├── stream.py            整个 agent 的一条思路：听到/说了/做了/想了；打算（stream_threads，见 INTENTIONS.md）
│   ├── vision.py            图片/表情 → 一行文字描述（按 md5 缓存）
│   ├── rhythm.py            反应时间、气泡间隔（学自主人的真实节奏）
│   ├── presence.py          主人通常几点在线（主循环里 presence=false 时不用）
│   ├── cat_mode.py          联系人可开启的猫娘模式
│   ├── takeover.py          接管闸门：控制台盯着时私聊先 hold，主人选接管/放行/忽略
│   ├── channels/            wechat（原生）/ wechat_notifications / telegram / api / web / console
│   ├── llm/                 后端：codex_http（ChatGPT 订阅）、DeepSeek/Anthropic/OpenAI 兼容、CLI；
│   │                        FallbackLLM（熔断降级）、MeteredLLM（计量 + 热切换）
│   ├── memory/              Store（SQLite）、主人风格学习、历史导入、卫生（排除别的 bot 的话）
│   ├── tools/               browser（Playwright）、firefox（cookie）、search（SearXNG/博查/Tavily/Bing）、
│   │                        python（bwrap 沙盒）、draw（Codex 生图）、runner、deepseek_search
│   └── agent.py / session.py / core.py / mind.py / group.py / lookup.py / interests.py
│                            旧的"每个聊天一个 actor"流水线（loop≠focus 时用，见 §12）
wxkit/（git 子模块，github.com/steven12138/wxkit）驱动 Linux 微信 4.1.13 的库，可单独用，src/wxkit/ 下：
    ├── sandbox.py           沙盒客户端：bwrap、目录映射、私有 D-Bus、supervisor、密钥断点
    ├── instance.py          区分宿主微信 / 沙盒微信进程与账号
    ├── native.py            底层：会话列表、读消息行（只读内存）、gdb 发送、新鲜度检查
    ├── _gdb_ops.py/_gdb_keys.py  gdb 侧脚本
    ├── keys.py / db.py      SQLCipher 密钥截获与只读查库
    ├── media.py             图片/视频/表情解密下载
    ├── client.py / server.py  Wechaty 风格 Bot API 与 HTTP+SSE 服务（Twin 不经过它）
    └── qr.py / errors.py / parse.py
```

---

## 4. 一条消息从进到出

```
沙盒微信 ──(1.5s 轮询 session.db)──► WeChat channel ──► Hub.receive ──► Store.add
                                         │                              │
                       有新行才打开会话、读原生消息行                    FocusLoop.offer
                       图片/表情：解密 + vision 描述                      │  进 pending[chat]
                                                                       │  Debouncer 记时
                                                                       ▼
                                                     FocusLoop.run：挑一个"到期"的聊天
                                                                       │
                                                         turn(chat, batch)：planner 多轮
                                                                       │  工具调用（查记录/上网/记忆/…）
                                                                       ▼
                                                     reply 工具 → writer 写稿 → 发前看一眼
                                                                       │
                                                         speak：反应延迟、气泡间隔
                                                                       ▼
                         Hub.deliver ──► WeChat channel.send_reply ──► native.send（gdb 填草稿、点发送、核对回执）
```

### 4.1 收消息（`channels/wechat.py`）

- 每 `poll_seconds`（1.5s）读一次会话列表（`session.db`，SQLCipher，密钥在登录时由 supervisor 的断点截获）。只有某个会话的 `local_id` 超过游标，才在 UI 锁里打开它、读原生消息模型（`native.read_new`，读进程内存，只读）。
- 读到的行转成 `Message`（`to_event`）：群里 `+0x160` 是真实发言人，`mentions_me/reply_to_me` 来自原生行。
- 图片/表情/视频：`media.py` 解密或按 CDN 下载并校验 md5，`vision.py` 描述成一句话写进 `text`（按文件名缓存，一张表情只描述一次）。语音可点"转文字"。
- 读失败按会话退避重试（最多 2 分钟），从不跳过未读。原生行的显示顺序和 `local_id` 顺序可能不一致（新好友的招呼语、重登后补拉的离线消息），读取时会越过游标再往前看 40 行，按 id 排序收齐。

### 4.2 Hub（`hub.py`）

- `receive`：先 `Store.add`（重复的直接丢弃），再交给 `FocusLoop.offer`。主人本人在微信里说话（外发且非 agent 发）会启动"主人刚说过话，先别插嘴"的暂停时钟。
- `deliver(target, text, fresh=…)`：dry_run/审批模式下写成 preview；否则调用通道的 `send_reply`。`fresh=True` 时把"我看到的最新一条"的 id 作为 `seen_id` 传下去，原生层发送前若发现之后有别人的新行就拒发（`StaleReply`）。

### 4.3 主循环收到消息（`focus/loop.py: offer`）

- 只有别人的消息唤醒循环；自己和主人的消息只是"屏幕上的内容"（都在 Store 里）。
- 每个聊天一个 `Debouncer`：一阵消息说完了才算"到期"（同一人续说、别人插话、单发图片等图注、纯表情可提前结束，@ 和整批都有硬上限）。正在"盯着"的聊天（刚发完话后的 60s/120s）用快速档。

---

## 5. 主循环（FocusLoop）

### 5.1 注意力：先看哪个

`run()` 是一个永不结束的协程：

0. 每圈开头先检查到点的打算（`check_intentions`）：到点的会给目标聊天塞一条内部笔记，让它排进待看的聊天。
1. `due_chats`：所有 pending 且防抖到期、并且"此刻会去看手机"的聊天。排序：正盯着的 > 私聊/@我 > 等得最久的。当前活动会加看手机延迟（`LOOK_DELAY`，比如在科研时看得慢一点）。
2. 没有到期的：做空闲事——反思写日记、整理记忆、更新表情库和向量索引、给还没写“什么时候用”的表情补上（每 5 分钟 10 张，后台模型看它在聊天里被发出来时前后的话；你在控制台写的不覆盖）、闲久了想找人聊（`maybe_urge`）——然后睡到下一个截止时间或被唤醒。
3. 有：`take(chat)` 取出这批消息，`mind.open(chat, batch)` 把屏幕切到这个聊天，跑一次 `turn`。之后刷新这个聊天里人的档案、保存上下文。

`internal(text, chat)` 让 Life / Initiative / 控制台以"内部念头"的方式要求看一眼某个聊天（或 `MAIN`：不开聊天，只是想事情）。

### 5.2 一份上下文（`focus/context.py`）

每次 planner 请求按这个顺序拼（稳定的在前，便于命中前缀缓存）：

| 模块 | 内容 | 何时变 |
|---|---|---|
| identity | persona、身份规则、能力说明（planner 的 system prompt） | 固定 |
| people | 当前聊天里每个人的小档案 + 规矩块 | 切换聊天时 |
| facts | 之前查到/想起的结论，按相关度挑，有预算 | 按需 |
| episodes | 今天发生的事：五段式摘要（话题/背景/进展/待办/约定）+ 新的片段笔记 | 超预算时折叠（一次 LLM 调用） |
| screen | 打开的聊天，从 Store 原样渲染（`HH:MM:SS[msg_id:…][说话人]内容`） | 切换聊天时重画 |
| scratch | 这次会话的思考、工具调用与结果、新来的行 | 离开聊天时压成一条片段笔记 + 事实，清空 |
| tail | 现在：时间、在干嘛、心情、相关知识、手边的表情包（常用的 10 张 + 贴别人最近几句的 3 张，每张写“什么时候用”）、其他聊天的横幅、本聊天排队中的条数、“我的打算”清单（全部未办完的，不按当前聊天筛） | 每次请求 |

聊天在提示词里用短编号 `c1、c9…`（`ChatIds`），工具参数都用它。

**新版记忆**（`mind.memory_v2`，默认开；关掉就是上表的原样，见 docs/LOOP_TOOLS.md §5）：
- 会话结束只记真的说了、做了什么（`_did`），旁听、没发成、只是翻看的会话不留片段；
- facts 段不显示；"想起来的事"只从日记和自我认识里挑，且不加强被想起次数；
- 摘要用第一人称，没有"未完事项"，过了凌晨 5 点收进日记；
- 屏幕按字数放，最多 120 条；记忆和屏幕分成两条消息；
- 片段段拆成「我之前在这个聊天里做过的」（跨天）和「今天别处的事」（12 小时；别处的私聊只在那个人也在屏幕上时出现）；
- 自我认识每次整张替换，主人的小档案写明是主人。

### 5.3 一次 turn

```
for round in range(MAX_ROUNDS=8 [+ 浏览步数，最多 +12]):
    request = mind.wire(system, people, tail)        # 上面那份上下文
    message = planner_llm.chat(request, tools)       # 原生 function calling
    没有工具调用 → 结束
    逐个 execute(tool_call)；reply/wait 可以让这一轮"暂停"（结束 turn）
    reply 期间吸收进来的新行在工具结果之后补进 scratch
```

- **排队，不打断**：turn 进行中，这个聊天新来的消息留在 `pending` 里，不会插进 planner 的思考；tail 只提示"又来了 N 条，还没点开看"。唯一会看新消息的时刻是发送前（见 5.5）。turn 结束后剩下的作为下一批按顺序处理。
- 同一工具同样参数连续失败 2 次、或内部异常 2 次，就不让再试并结束这轮。
- 每一步都写进 `traces` 表并发 `event`（控制台主循环视图实时显示）。

### 5.4 工具（`focus/tools.py`）

常驻（`Toolbox.SHOWN`，每轮都一样，好让工具定义一直命中缓存）：`reply`、`wait`、`note_todo / done_todo / postpone_todo / cancel_todo`、`tell_owner`、`recall`、`chat_history`、`send_meme`、`browse_memes`、`discover_tools`，开启时加 `cat_mode`、`read_news`。

按需打开（`discover_tools` 能力组，`CATALOG`）：`web`（搜索、读原文、浏览器操作）、`python`（沙盒执行）、`social`（`list_chats / open_chat / search_messages`，跨聊天）、`creative`（画图、收藏表情、发图到别的聊天）、`memory`（`note_knowledge / edit_memory / remember / feel`）。`pip_install / python_reset` 只在 python 报缺包时出现。不开聊天的 turn 自带 social；闲下来的 turn 和 `reply(research_query=…)` 之后自带 web。

每个调用先按工具自己的 schema 校验（必填、类型、枚举，`tools.check_args`；"3"→3 这类无害的会自动转），不过就把具体错误还给模型；模型输出被截断（`stop == "length"`）时这一步的工具调用一个都不执行。`reply` 的字段描述只说填什么，怎么填写在 system 的「# 发言」一节。

`allowed()` 是策略（能不能跑），`specs()` 是这一刻展示给模型的子集。

### 5.5 发言管线（`reply` → `replyer.write` → `speak`）

1. **reply 参数**：planner 填的是"意图"而不是原话——`chat_anlyze`（对局面的分析）、`other_intention / self_intention / speech_intention`、`dialogue_act`、`cognitive_mode`、`stance`、`effort`、`target_length`、`certainty`、`why_me`（含“办打算”）、可选 `todo`（在办哪条打算，发出去即记为办了）、`promise`（这句话里答应以后做的事，发出去即记成打算）、`news_id`（转发一条 Telegram 频道帖文：帖文原文整条贴、配图紧跟、自己的一两句反应在后，不贴链接；帖文的原文和配图由 `news.py` 抓取时存下）、`content`（必须原样发的代码/链接）、`attach_emoji`、`research_query`、`after_reply`。`chat` 写了别的聊天时不发送，转成打算，下一轮在那个聊天里看了再说。参数顺序有讲究：`why_me` 排在 `chat_anlyze`、`other_intention` 后面，模型按顺序生成参数，先分析局面再判断"这话和我有没有关系"。原来排在前面，它会先凭第一印象标"只是能接一句"，分析里明明写着"在调侃我"，话还是被闸门丢掉。
2. **群聊关系闸**：群里 `why_me` 必须是 `叫我 / 在说我 / 该我说 / 想聊这个` 之一才发（`想聊这个`：话不是冲我来的，但我对话题有兴趣、有自己的东西要加）；`只是能接一句` → 记为"旁听"，不发。主动开场不受此限。
3. **主动开场**（`spoke_first`）：没人在等时不允许"先说一句再去查"；要先查完、确认有意思才开口，writer 会拿到查到的东西。
4. **writer**（`replyer.py`）：只看目标聊天最近几句、planner 的分析与意图、主人真实说过的话（风格样例）、群里的常用梗、相关知识（回答类才给），以及 humanize 规则；按"一行一条消息"输出。输出为空 = 决定不说。
5. **发之前看一眼**：写稿期间这个聊天来了新消息（不管谁发的），把新消息和原稿一起再给 writer 看**一次**，由它决定照发、改、或不发（比如别人已经答了）。原生层在第一个气泡发出前也会做新鲜度检查；若微信里已有新行但本地还没读到，等 1.5s 后同样走这一次复查。看过一次之后就照发，不再无限重写。
6. **speak**：反应延迟按主人对这个人的真实回复延迟采样（扣掉已经思考的时间，上限 12s），气泡间隔按打字速度。第一个气泡之后剩下的不再做新鲜度检查，保证一句话不被截断。发完把这个聊天"盯着"60s（群）/120s（私聊）。
7. 主人接管、静音、主人刚说过话 → `blocked()` 直接拒发。

### 5.6 自己的一天（`life.py`）与主动性（`initiative.py`）

- `Life.run` 一直有一个"当前活动"（刷手机、科研、上网、游戏、吃饭、休息；`never_sleeps` 时不睡），用完就问模型下一件做什么：规则用英文写，经 `choose_activity` 工具回答（备注是中文，会带进聊天）；问的是"一个真人在这个钟点、过了这样的半天，此刻最可能在干嘛"。给它的事实：时间、主人作息、`today`（过去 12 小时每样各几小时——一件事在下一件开始时就算结束；正在连着做的那一段；上一顿好好吃的饭是多久前）、兴趣、待看消息数、`mind_recent`。
  - `mind_recent` 里去掉自己的活动记录（"做科研/写代码 60 分钟：…"、"本来在…被叫起来"）：那是 `today` 的事；当成"脑子里的事"读回去时，它会一直接着做同一件（2026-12-11 发现 36 小时里 41/48 次都选了科研）。
- 换活动时：主循环收到 `activity_changed`（想起还没做完的打算）和 `leisure`（空闲时刷新闻/查好奇的事，限频：一天 12 次、间隔 25 分钟）。
- `Initiative.consider` 在拿起手机等时刻给主循环一个内部念头："想想要不要主动找谁聊"，候选来自主人真实的亲近联系人和关系记忆；是否发、发什么仍由主循环决定，计入每日上限。
- 打算（`stream_threads`、`note_todo`）按 [INTENTIONS.md](INTENTIONS.md) 设计：打算是"去别处做事"的唯一通道（空闲时刷到想分享的、别人托的、自己答应的都先记成打算，到点把主循环带到目标聊天），清单常驻上下文，一次性/反复/条件三类各有生命周期。改这一块之前先看那份文档。

---

## 6. 模型分工（`llm/`、`focus/loop.py: _flash/_writer`）

| 角色 | 默认（sandbox） | 说明 |
|---|---|---|
| planner（主循环思考 + 工具调用） | `[llm] focus_backend`：`deepseek`（deepseek-flash）或 `codex_http`（ChatGPT 订阅，DeepSeek 兜底） | `focus_effort` 控制推理强度 |
| writer（写出去的话） | `[llm] writer_backend`：同主循环 / `deepseek` / `codex_http` | 可以和 planner 不同 |
| 微调模型 | `[gem] enabled` / `version`：本机 llama-server 跑主人数据微调的 gem 4 E4B | v2：writer 定下的意思由它换成主人的说法（只改说法，不定内容；第一反应已停用）；猫娘、原样代码和链接仍走 writer。v1（原版）：直接续写 |
| 其他调用（档案、折叠摘要、Life 选择、画图必要性判断…） | 主 LLM（`[llm] backend` + `fallback` 链） | |
| 看图 | `vision.py`：主 LLM 能看图就用，否则沿 fallback 找能看图的 | 按 md5 缓存 |
| 画图 | `tools/draw.py`：Codex 的内置生图 | 有冷却/每日上限/必要性检查 |
| 向量 | 本地 `BAAI/bge-small-zh-v1.5`（fastembed ONNX，4 线程、关空转） | 记忆、知识、表情 |

- `FallbackLLM`：按顺序试，401/402/403/余额不足会熔断一段时间直接走下一个。
- `MeteredLLM`：每次调用按实际应答的后端记 `llm_usage`（控制台"状态"页的用量）。planner 和 writer 都是 MeteredLLM 包着的，控制台切换模型时 `reload_models()` 原地替换内层后端，**不用重启**。

---

## 7. 记忆与存储

全部在 profile 的 `data/messages.sqlite3`（WAL）里。

| 表 | 内容 |
|---|---|
| `messages` | 所有消息（唯一真相源，不删）；payload 是 Message 的 JSON |
| `traces` | 每个 turn 的每一步（planner 请求/响应、工具、reply_request、glance…）——调试和控制台时间线都读它 |
| `focus_mind` | MindContext 的持久状态（摘要、片段、事实、屏幕、scratch） |
| `focus_memory` | 记忆流：片段、日记、事实、兴趣…（带重要度、被想起次数；只从"想起"中淡出，不删除） |
| `focus_people` | 人物小档案（后台按完整带标签的对话刷新，节流；"我"的各种名字明确排除） |
| `focus_mood` / `focus_warmth` | 心情（被夸/被逗/被骂推动，半衰期回落）；对每个人的热度 |
| `focus_knowledge` | 个人知识：话题、熟悉度、理解、来源、兴趣——决定"懂不懂"，没记录的不装懂 |
| `focus_blocks` | 规矩块（Letta 式，可编辑）：对某人/某聊天/自己的长期规矩 |
| `focus_vectors` | 向量（kind = memory / knowledge / meme） |
| `meme_shelf` | 表情包库（见下） |
| `focus_memes` | 画过的图的记录 |
| 其他 | `turns`、`previews`（审批草稿）、`takeover / owner_pause / send_mode`、`llm_usage`、`findings`（读过的网页）、`image_jobs` 等 |

- **想起来的事**：打开聊天时用屏幕和人物做线索，分数 = 相关度 × 新近度 × 重要度；相关度取字面重合与向量相似度中较高者。
- **主动回忆**：`recall` 工具搜记忆/事实/档案/读过的东西。
- **反思**：安静一段时间后把今天的片段写成日记；`consolidate_idle_minutes` 后做记忆整理。
- **表情包库**（`focus/emoji.py`）：只从聊天里进货——所有聊天里别人发过的表情（每分钟按 rowid 增量收，记见过几次、在哪些群）；`save_meme` 收藏的表情或群图（带自己的用法备注，私聊照片不收）；`draw_meme` 画的。按意思挑（向量，未加载时退回字面），tail 里列出最贴当前话题的几张（编号），`send_meme(id|query)`、`reply.attach_emoji` 都从这里取；6 小时内发过的不被自动挑中。

---

## 8. 微信接入层（wxkit）

- **沙盒**（`sandbox.py`）：用系统装的 `wechat-universal` bwrap 启动器跑第二个微信，数据在 `~/.local/share/wxkit/sandboxes/agent/`，只绑定列出的目录。默认起一个**私有 D-Bus 会话总线**（不往宿主桌面发托盘/通知）；总线配置由 `_bus_config()` 生成，servicedir 里过滤掉 `org.freedesktop.portal.*`，避免 portal 被拉起后空转吃满一个核。supervisor 常驻持有客户端，并在登录期间挂 SQLCipher 密钥派生的断点截获数据库密钥（`keys.py`）。
- **原生控制**（`native.py`，针对 4.1.13.29 校验过的偏移）：
  - 读：在 GLib 堆里定位 Qt 对象（会话列表、聊天视图、编辑框、发送按钮）并缓存地址；读消息模型尾部的行（发言人、时间、类型、内容、引用、媒体）。全部只读。
  - 发：gdb attach 到主线程，选中会话 → 写草稿 → 校验草稿 → 点发送 → 用原生行和 session.db 双重确认回执。发送前后都做 `_assert_reply_fresh`（有新行就 `StaleReply`）。微信在前台（主人在用）时暂停发送并恢复焦点。
  - 同一客户端的操作经 `_client_queue` 串行；ptrace_scope=1 下只有一个调试器能附着，偶发"已被另一个调试器占用"是重启/登录时的瞬时冲突。
- **媒体**（`media.py`）：图片 V2 容器（AES-ECB + XOR，密钥由 kvcomm 文件名推出并用真缩略图验证）、表情按 `<emoji>` XML 的 CDN 地址下载并校验 md5、视频直接读 mp4 和缩略图。

---

## 9. 工具基础设施

- **浏览器**（`tools/browser.py`）：连到容器里的 Playwright Chromium（`ws://127.0.0.1:8771/twin`），一个长期共享的 context；按 ARIA 快照操作元素。`firefox_cookies = true` 时从主人 Firefox profile 拷贝 `cookies.sqlite` 注入（知乎/小红书/B 站等直接是登录态），Firefox 的 cookie 变了会刷新。
- **搜索**（`tools/search.py`）：合并 博查/Tavily（有 key 时）、本地 SearXNG（360、搜狗）、浏览器里的 cn.bing.com；不打分不过滤，模型自己看标题摘要决定打开什么。
- **Python**（`tools/python.py`）：bubblewrap，无网络、无 home；可选持久 venv，装包只装 wheel 且装包本身也在 bwrap 里。
- **画图**（`tools/draw.py`）：Codex 生图；先让模型判断"现在有没有必要画"，有冷却、每日上限、并发保护。

---

## 10. 控制台与 HTTP 接口

桥同时是：

- **OpenAI 兼容模型** `/v1/chat/completions`：其他客户端可以把 Twin 当一个叫 `twin` 的模型，对话走 `api` 通道进同一个 Hub，决策链作为 `reasoning_content` 返回。
- **控制台 API**（`openai_api.py`、`brain.py`），只接受 loopback（`netguard.py` 防 DNS rebinding / CSRF）：
  - 会话与接管：`/api/inbox`、`/api/chat`、`/api/takeover*`、`/api/send_mode`、`/api/dry_run`、`/api/preview/send|discard`、`/api/reply`、`/api/send_image`
  - 主循环与状态：`/api/focus/state`、`/api/brain/timeline`、`/api/stream`、`/api/turn`、`/api/status`、`/api/usage`、`/api/life`
  - 记忆：`/api/memory_blocks`、`/api/memory_tidy`、`/api/remember`
  - 设置：`/api/settings`（GET 描述、POST 应用 + 写回 config.toml；模型切换类热生效，其余标注"需重启"）
- **前端**：`console/web/src`（React + Vite + Tailwind）——`App.tsx`（顶栏：桌面通知、自动发送/审批、在线状态；首次设置向导）、`ChatList/ChatPanel`（会话）、`LoopPanel`（主循环时间线 + 当前上下文）、`LifePanel`（日常；`IntentionsCard` 显示打算：顺序和 agent 每轮看到的一样，含状态、类型、到点/过期、要带的内容、谁提的，以及最近三天结束的）、`MemoryPanel`（规矩块）、`InitiativePanel`（主动）、`WeChatPanel`、`TelegramPanel`、`StatusPanel`（用量、通道）、`SettingsPanel`（模型服务、各页设置）、`TakeoverPrompt`、`TurnChain`。改完 `npm run build`，桥直接提供。

**发送模式**：`dry_run`（全局审批）/ 每个聊天的 send_mode / 接管（静音）/ 主人刚说过话的暂停，都在 Hub 和 `blocked()` 里统一生效。审批模式下 agent 的话变成 preview 草稿，由主人在控制台发或丢。

---

## 11. 运行与运维

```
scripts/agent.sh start | stop | restart | reload | status | logs [wechat|bridge|browser|search]
python -m wxkit sandbox start|stop|restart|status agent      # 沙盒微信本身，桥不碰它
(cd console/web && npm run build)                            # 重新构建控制台前端
```

- `reload`：只重启桥让 `src/` 改动生效（停之前最多等 60s 让正在发的话发完）；`status` 会提示"src 比正在跑的进程新"。
- 日志：`profiles/sandbox-agent/data/logs/bridge.log`、`browser.log`、`search.log`。
- 调试首选 `traces` 表：`stage` 有 `turn_start / planner_request / planner_response / tool / reply_request / speech / interrupted_rewrite / dropped_after_glance / stale_sent_anyway / turn_end` 等。
- 密钥：`.env`（`DEEPSEEK_API_KEY` 等）；ChatGPT 订阅用 `codex login` 留下的 `~/.codex/auth.json`。
- 没有 systemd，全部是后台进程 + pid 文件（`data/run/`）。

---

## 12. 旧路径与外围（仍在代码里，sandbox 不走）

- **每个聊天一个 actor 的流水线**：`session.py`（SessionActor：防抖、打断、接管）+ `agent.py`（decide → express）+ `core.py`（ReAct 工具循环）+ `mind.py / presence.py`（注意力队列）+ `group.py`（群相关度打分）+ `lookup.py`。`[agent] loop` 不是 `focus` 时 Hub 走这条。
- **外部大脑接缝** `brain.py`：`[brain] engine = "maibot"` 时把决策交给 MaiBot（SSE 推消息、`/api/brain/send` 回发，Twin 照样执行审批/接管/过期规则）。现在 MaiBot 只当参考代码，不作为运行部件。
- `web.py`：早期本地仪表盘（`twin web`）。`channels/telegram.py`：Telethon 用户号通道。`style_eval.py / style_report.py`：风格评估与报告。`interests.py`：旧的空闲探索心跳。

---

## 13. 设计取向（改代码前先看）

- **一个个体**：所有聊天共享一个循环、一份上下文、一套记忆；不为每个聊天起独立的"机器人"，也不拆出单独的大脑进程或插件。
- **模型决定，代码执行**：说不说、说什么、发不发表情、看完新消息还发不发、该不该删记忆——都通过提示词和工具交给模型。代码里不写关键词匹配、不按规则删改模型的输出、不硬编码"谁的话才算数"。代码只做事实性的约束（权限、隐私、防重复发同一张图、频率上限、发送安全）。
- **像人**：防抖、看手机延迟、按主人真实节奏的反应时间和气泡间隔、群里像普通群友（附和和接龙不接，感兴趣的讨论会加入）、发之前扫一眼、闲下来自己找事做。
- **隐私边界**：别人私聊里的东西不转到别处、私聊照片不进表情库；跨聊天操作要显式用 social 工具。
- **不做测试**：验证靠读代码和看线上 traces，不写/不跑测试与模拟。
- **用户偏好**：提交不加 co-author；只在要求时 commit；review/检查 = 只读报告。
