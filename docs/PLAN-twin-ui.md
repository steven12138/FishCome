# Twin × Open WebUI 全量 fork：计划与思考

配套交接文档：`docs/HANDOFF-2026-11-26.md`。这份文档写“为什么这样拆、分几步、每步怎么验收、群聊相关性怎么想”。

---

## 1. 架构原则

1. **Twin 是运行时，Open WebUI 是壳。** 消息、决策、记忆、接管状态、微信原生控制都在 Twin；Svelte 只负责展示和发动作，不复制 agent 逻辑。
2. **聊天与操作分面。** Open WebUI 原生聊天/Thought 继续用于和 `twin` 模型对话；微信多会话的 Inbox、接管、审批放进 Twin 工作区。不要把微信 inbox 硬塞进单条聊天流。
3. **人优先，超时兜底。** 新消息先问“是否接管”，没人回应才交给 agent；默认不改变现有自动回复能力。
4. **默认保守。** 群聊默认 `mentions`；`relevant` 要显式开启。真实发送默认 `dry_run=true`；预览审批后才发。
5. **可解释。** 每个“理/不理”“发/不发”的决定都要有 score/reasons/trace，UI 能展开看。
6. **本地单用户。** 无密码、只绑 127.0.0.1；不引入公网/多租户复杂度。
7. **上游可升级。** fork 只改 UI 层和少量 auth；Twin 后端通过 HTTP 对接，避免把 Open WebUI 的 Python 后端改烂。

---

## 2. 目标信息架构（Open WebUI fork 后）

```text
Twin (Open WebUI fork)
├── 接管台 /inbox            ← 默认落地页（有 pending 时）
│   ├── 会话列表：通道、未读、pending、接管状态、最后一条
│   ├── 待处理提示：谁、哪个群/私聊、原文、时间
│   │   └── [我来接管] [让 agent 回] [忽略]
│   ├── 会话时间线：对方/本人/agent/预览
│   ├── Agent 预览审批：候选气泡、动作、意愿、cue
│   │   └── [发送] [编辑后发送] [丢弃] [我接管]
│   ├── 手动回复：以本人身份发送
│   └── 接管状态：[交还 agent] [延长/缩短]
├── 聊天 /                   ← Open WebUI 原生聊天 + Thought
├── Agent /agent             ← 最近决策、工具、兴趣、风格样本
├── 设置 /settings           ← Twin 配置（/config 字段内嵌或代理）
└── 诊断 /diagnostics        ← 微信 Build ID、缓存、焦点、游标、通道状态
```

全局层：

- `TakeoverPrompt`：任何页面收到新 pending 都能弹 toast/modal；不阻塞页面。
- `NotificationStore`：未读角标、浏览器 Notification、标题闪烁；声音默认关。
- `TwinApi`：统一封装 `http://127.0.0.1:8766/api/*`，处理错误/重试/SSE。

---

## 3. 分阶段计划

**当前进度（2026-11-26 19:xx）**

- Phase 0：已完成。Twin API 已重启，`/open` 免密码入口可用，群聊 relevance 已加载，`pytest` 39 passed。
- Phase 1：未开始。`TakeoverGate` 核心和微信私有消息分支已有代码/测试，但还没有 FastAPI 端点和 UI；当前 gate 仍会阻塞 poll。
- Phase 2：未开始。Open WebUI 源码已浅克隆，未修改/构建。
- 群聊 relevance：核心已实现并测试，默认 `mentions`；UI/调参/LLM 边界判断待做。

### Phase 0：稳定现状（0.5h）

- 重启 Twin API，加载 `/open`、群聊 relevance、takeover gate 代码。
- 确认 `/health`、`/config`、`/open`、Open WebUI 可访问。
- 不删除 `data/*`，不启动第二个微信控制器。
- 验收：`uv run --locked pytest -q` 全过；Twin API 日志无异常；Open WebUI 能通过 `/open` 自动登录。

### Phase 1：Twin 接管后端（优先，2–4h）

目标：不依赖 UI 就能用 curl 完成“新消息 → 接管/agent/忽略 → 预览 → 发送/丢弃/交还”。

任务：

1. `TakeoverGate` 改进：
   - per-chat pending batch；不阻塞微信 poll。
   - `offer` 返回 future；channel 继续读后续消息；同一 chat 的 pending 合并成一批。
   - 超时默认 `agent`；显式 `takeover/ignore/agent`。
   - pending snapshot 含 channel/chat/title/sender/text/ts/remaining。
2. `WeChat`：
   - `send_as_owner(chat, text)`：复用 `ui` lock，native.send，写 `messages`，触发 takeover。
   - gate 决策回调：takeover/ignore 存消息不派发；agent 时 `inbox.receive`。
   - 群聊默认不进 gate；群聊 relevance 在 Hub 层。
3. `Store`：
   - `recent_previews(key, limit)`、`clear_previews(key)`。
   - `relevance` 查询已有；补 `inbox_summary()` 聚合。
   - `takeover` 已有；补 `resume(key)`。
4. FastAPI（`openai_api.py`）：
   - CORS 允许 3000。
   - `GET /api/inbox`：chats、pending、latest、mute、preview、relevance。
   - `GET /api/inbox/{channel}/{chat}`：messages、turns、traces、previews、relevance。
   - `GET /api/takeover`、`POST /api/takeover/decide`。
   - `POST /api/reply`、`POST /api/preview/send`、`POST /api/preview/discard`、`POST /api/resume`。
   - `GET /api/stream`（SSE）或 1s 轮询；先轮询也可以。
   - `__main__.py` 创建 gate，传给 WeChat 和 Bridge。
5. 测试：
   - `tests/test_takeover.py`：timeout、三种 action、snapshot、重复 decide。
   - `tests/test_groups.py`：见 Phase 4。
   - API 用 `httpx`/FastAPI TestClient 测。
   - 真实微信只用文件传输助手做安全发送测试。

验收：

- 手动构造 pending → `GET /api/takeover` 能看到 → decide takeover → 微信被静音。
- decide agent → agent 生成 preview → `GET /api/inbox` 能看到 → send-preview 真发到文件传输助手。
- reply 以本人身份发送成功。
- resume 后 agent 恢复。

### Phase 2：Open WebUI fork 的免登录 + 品牌（2–3h，含 build）

任务：

1. 在 `src/routes/auth/+page.svelte`（或 layout）加自动登录：
   - `$config?.features?.auth === false` 且无 user → 调用 `signIn('', '')`。
   - 成功后 `goto('/')`；失败时显示错误，不要死循环。
   - 需要确认 `signIn` 的 API 签名（`src/lib/apis/auths/index.ts`）。
2. 品牌：
   - `src/app.html` 标题、meta。
   - 侧边栏 logo/名称：`src/lib/components/layout/Sidebar.svelte` 或 `src/lib/components/layout/Sidebar/...`。
   - 主题色/欢迎文案/登录文案。
   - 不要改后端 License 头。
3. 构建：
   - `cd ~/Documents/ddd/open-webui && npm install`（或 pnpm；先看 lockfile）。
   - `npm run build`；备份并替换
     `~/.local/share/uv/tools/open-webui/lib/python3.12/site-packages/open_webui/build`。
   - 重启 Open WebUI，用 Playwright 验证根路径无登录。
4. 若 build 失败：保留 `/open` cookie 方案作为 fallback；先做 Phase 3/4 的后端。

验收：

- 打开 `http://127.0.0.1:3000/` 直接进聊天，无登录页。
- 名称/主题是 Twin；模型 `twin` 默认。
- 原有 Open WebUI 聊天/Thought 不坏。

### Phase 3：Twin 工作区 Svelte（4–8h）

任务：

1. 新增路由 `src/routes/(app)/twin/+page.svelte`（或拆成 inbox/agent/settings 子路由）。
2. Sidebar 加入口 + 未读角标（可参考 `InboxBadge.svelte`）。
3. `src/lib/apis/twin/index.ts`：inbox/takeover/preview/reply/resume/stream。
4. `src/lib/stores/twin.ts`：
   - pending 列表、unread count、selected chat、agent previews、notification 状态。
   - 轮询 `GET /api/inbox`（1s）或 SSE；先轮询保证稳。
5. 组件：
   - `TwinInbox.svelte`：会话列表 + 待处理卡片。
   - `TwinConversation.svelte`：消息时间线；区分 incoming/owner/agent/preview。
   - `TwinPreview.svelte`：候选气泡、动作/意愿/cue、发送/编辑/丢弃/接管。
   - `TwinTakeoverPrompt.svelte`：全局 toast/modal，按钮三选一 + 倒计时。
   - `TwinComposer.svelte`：以本人身份回复。
   - `TwinRelevance.svelte`：群聊 score/reasons/features。
6. 无障碍/响应式：键盘、aria-live、窄屏堆叠；不要只靠颜色区分状态。
7. 通知：
   - 浏览器 Notification 权限只在用户点“开启通知”时请求。
   - 未读 badge + 标题 `(N) Twin` 闪烁；声音默认关。

验收：

- 新 pending 出现后 2s 内 UI 有提示；接管/agent/忽略生效。
- preview 能发送/编辑/丢弃；发送后时间线出现真实消息。
- 接管状态跨页面/刷新保持；resume 生效。
- 群聊 relevance 有“为什么”展开。

### Phase 4：群聊动态相关性 UI + 调参（3–4h）

任务：

1. 群会话卡片显示 mode（mentions/relevant/observe/off）、阈值、最近 score。
2. 每条/每批群消息的 relevance 卡片：score、reasons、features；按钮“这次叫醒 agent”“保持沉默”“改群模式”。
3. 群模式编辑：写入 `config.toml [groups]` 或 `[contacts]` 覆盖。
4. 调阈值：用真实测试群；记录误唤醒/漏唤醒。
5. 可选 LLM 二次判断：
   - 仅对 2.5–4 的边界分数调用。
   - 输入：最近 12 条消息、群名、本人 aliases、agent names。
   - 输出严格 JSON：`{"related":true/false,"confidence":0-1,"reason":"..."}`。
   - 异步、防抖、缓存；结果写 `relevance` 表，UI 展示。
6. 反馈学习（后续）：用户点“忽略/接管/让 agent 回”可以作为标签，调整阈值或 aliases。

验收：

- 直接 @/名字/问句/话题延续能唤醒；旁支聊天/表情/刷屏不唤醒。
- UI 能看到每条判断的理由；用户能手动覆盖。

### Phase 5：设置/诊断/群聊整合（2–3h）

- Twin 设置页接 `/config` 全部字段（或 iframe）。
- 诊断页：微信 Build ID、缓存、焦点、游标、通道状态、手动测试发送。
- 群聊列表/模式/aliases 编辑。
- 文档更新。

### Phase 6：测试与验收（2h）

- 单测：group、takeover、store、preview、send_as_owner（fake native）。
- 集成：Hub group relevance；FastAPI endpoints；SSE/轮询。
- Playwright：免登录、品牌、Inbox、提示、接管/交还、预览发送、群聊理由。
- 全量 `pytest`。
- 真实微信仅用文件传输助手 / 测试群；不要真实联系人自动发。

---

## 4. 群聊“和自己有没有关系”的深入思考

### 4.1 “有关”到底指什么

| 类型 | 例子 | 信号 |
|---|---|---|
| 直接对本人说 | “@张三 你怎么看” | @、回复、名字 |
| 对 agent 说 | “twin 在吗”“小助手查一下” | agent 名字、回复 agent |
| 对群里提问 | “有人知道这个怎么弄吗” | 问句、开头“有人/谁/大家” |
| 延续本人话题 | 本人刚说“周日去爬山”，别人接“几点集合” | bigram/主题重合、本人近期发言 |
| 群事件/约定 | “周六聚餐改到周日” | 时间/地点/人名/本人参与 |
| 需要本人决策 | “这个方案你选 A 还是 B” | 选择疑问、本人角色 |
| 情绪/求助 | “烦死了，有没有人懂” | 情绪词、求助；但要谨慎，不要抢话 |
| 旁支闲聊 | 两个人连续表情/哈哈 | 连续他人、短应和、刷屏 |
| @别人 | “@李四 你看” | @ 非本人 → 负分 |

核心不是“这句话像不像问题”，而是“这句话是否落在本人/agent 的参与范围”。所以需要三类上下文：

1. **身份上下文**：本人群昵称、aliases、agent 名字、关系备注。
2. **对话上下文**：最近谁说了什么、本人是否在场、agent 是否刚说过、是否在回复本人/agent。
3. **群规范上下文**：这个群是工作群/朋友群/家人群；是否允许 agent 插话；@ 文化；消息频率。

### 4.2 已有启发式（本轮实现）

见 `src/twin/group.py`。默认 `mentions`，可选 `relevant`。打分：

- 直接 @/回复本人：+6（直接唤醒）。
- 本人名字/aliases：+4；agent 名字：+4。
- 问句：+1.5；“有人/谁/大家/有没有人/哪位/请问”开头：+2。
- 与本人最近 5 条发言的 bigram 重合：≥0.35 +3，≥0.18 +2。
- 本人 10 分钟内说过话：+1.5；30 分钟内：+0.5。
- 连续他人发言 ≥4：-1.5；≥8：-3。
- 每分钟 ≥6 条：-1；≥12：-2。
- 只有表情/标点：-2；短应和：-1.5。
- @ 别人：-2；非文本：-3。
- agent 刚说过且不是直接点名：-2（cooldown）。

阈值默认 4.0；`mode=relevant` 时 score ≥ threshold 或 direct 才唤醒。每条判断写 `relevance` 表。

### 4.3 需要补的信号

- **回复关系**：Telegram 的 reply_to；微信群原生 reply/quote 结构（未定位）；如果回复的是 agent/本人，强信号。
- **线程/话题图**：把群消息按 reply/时间/相似度聚类；判断当前消息属于哪个 thread，本人是否在该 thread 里。
- **成员角色**：管理员/熟人/陌生人；本人是否被期待回答。
- **时间/场景**：深夜、工作时段；群活跃度。
- **群规范**：这个群是否欢迎 agent；是否只有被 @ 才说话；用户手动设置的 mode/阈值。
- **情绪/紧急度**：求助、冲突、@所有人；但要保守，避免 agent 在情绪场景乱插话。
- **历史反馈**：用户对 pending 的“接管/让 agent 回/忽略”就是标签；可以按群学习阈值/权重。
- **LLM 二次判断**：边界分数用一次小调用，输入最近窗口 + 身份 + 群规范，输出 related/confidence/reason。必须严格 JSON、异步、防抖、记录 trace；不要每条消息都调。
- **Embedding/BM25**：主题重合先用 bigram，后续可换 embedding 或 BM25；中文短句 bigram 足够起步。
- **多消息 burst**：群聊常常连发；按 2–5 秒窗口合并后再判断，避免逐条弹提示。
- **Agent 自身参与**：agent 刚回复后，别人接话可能是对 agent 的回应；cooldown 要能区分“回复 agent”与“旁支”。

### 4.4 误判与保守策略

- 误唤醒（false positive）比漏唤醒更烦；默认 `mentions`，`relevant` 先在小群测试。
- 群聊不自动发真实消息；先 preview + 人工审批。
- 直接 @/回复 agent 必须唤醒；其他高分也只生成 preview，等用户确认。
- 连续旁支、表情、@别人、刷屏要强负分。
- 群聊接管：只影响当前群；不要全局静音。
- 隐私：只监控 allow-list 群；`observe` 只记录不参与；`off` 后续应支持完全不记录。
- 如果用户忽略某条，不要立刻再次弹同一条；按 msg_id 去重/冷却。
- 如果 agent 刚在群里说错话，用户接管后应停止后续自动回复。

### 4.5 评估方法

- 在测试群构造 30–50 条样本，覆盖：直接 @、名字、问句、话题延续、旁支、表情、@别人、刷屏、回复 agent、情绪求助。
- 人工标注“该不该理”；对比 `mentions` vs `relevant` 的 precision/recall。
- 记录每次 score/reasons/最终 action；用用户实际“接管/忽略/让 agent 回”作为线上标签。
- 阈值按群调；不要一个全局阈值打天下。
- 目标：直接 @/回复 agent 100% 唤醒；旁支/表情误唤醒 <5%；话题延续召回 >70%（起步）。

---

## 5. 接管状态机与异步设计

### 5.1 当前实现

- `TakeoverGate.offer` 逐条等待，最多 `confirm_seconds`（默认 20s），阻塞微信 poll。
- 三种 action：takeover/agent/ignore；超时 agent。
- 仅在私有 incoming 上接入；群聊走 relevance。
- `WeChat` 已接受 gate 参数；`__main__`/FastAPI/UI 未接。

### 5.2 目标实现

- **per-chat pending batch**：同一会话的连续新消息合并成一个 pending（显示最新一条 + “还有 N 条”）；决定后按顺序派发。
- **非阻塞**：poll 继续读其他会话；pending 的 future 完成后再派发。
- **去重/冷却**：同一 msg_id 不重复 pending；用户 ignore 后短时间内不再弹。
- **优先级**：直接 @/回复 agent > 新私聊 > 群聊相关 > 其他。
- **超时**：默认 agent；可配置 20s/30s；UI 显示倒计时。
- **接管**：写 `takeover` 表；静音到 `now + takeover_minutes`；UI 可 resume。
- **预览**：dry_run 时生成 preview；UI 审批；发送后写 `messages` 并清 preview。
- **手动回复**：以本人身份发送；自动接管（mute）防止 agent 抢话。
- **错误**：发送失败/超时/微信在前台 → UI 显示，不假装成功。

### 5.3 数据/API 契约（建议）

```json
GET /api/inbox
{
  "chats": [{"channel":"wechat","chat":"filehelper","title":"文件传输助手",
             "unread":2,"pending":1,"muted_until":0,"last_ts":...,
             "last_text":"...","group":false,"mode":"mentions","score":null}],
  "pending": [{"id":"...","chat":"...","title":"...","sender":"...",
               "text":"...","ts":...,"remaining":18.2,"is_group":false}],
  "previews": [{"chat":"...","msg_id":"...","text":"...","ts":...}],
  "relevance": [{"chat":"...","msg_id":"...","score":5.5,"wake":true,
                 "reasons":["提到本人名字"],"features":{...}}]
}
```

```json
POST /api/takeover/decide {"id":"...","action":"takeover|agent|ignore"}
POST /api/reply {"chat":"...","text":"..."}
POST /api/preview/send {"chat":"...","text":"..."}   // 或 msg_id
POST /api/preview/discard {"chat":"..."}
POST /api/resume {"chat":"..."}
GET /api/stream  // SSE: pending/new/preview/takeover/relevance
```

### 5.4 UI 状态

- `pending`：待决定；倒计时；按钮。
- `muted`：已接管；显示截止；可 resume。
- `preview`：agent 已生成；可发送/编辑/丢弃。
- `sent`：真实回执；时间线显示。
- `ignored`：已读不回；不显示为未读。
- `error`：发送失败/微信前台/未确认；红条 + 重试。

---

## 6. Open WebUI fork 的具体改动点

### 6.1 免登录

- 首选：`src/routes/auth/+page.svelte` 在 `config.features.auth === false` 且没有 token 时自动 `signIn('', '')`；成功后 `goto('/')`。
- 需要看 `src/lib/apis/auths/index.ts` 的 `signIn` 签名；后端 `WEBUI_AUTH=False` 分支接受空 email/password，返回 token + cookie。
- 不要在前端硬编码 token；让后端默认 admin 流程生成。
- 失败时显示明确错误，不要无限重试。
- 如果自动 signIn 破坏 onboarding，可在 `onboarding === true` 时仍显示创建管理员；但本地无密码目标是不创建密码，直接默认 admin。
- 数据目录必须只有默认 `admin@localhost`；不要混入旧 `data/open-webui-auth-backup`。

### 6.2 品牌

- `WEBUI_NAME=Twin`（已有）。
- `src/app.html` 的 title/meta/theme-color。
- Sidebar 的 logo/name/版本号。
- 欢迎页文案（可保留 Open WebUI 的 suggested prompts，但改成 Twin 的）。
- 模型名 `Twin`；图标可用简单 SVG/字母 T。
- 自定义 CSS：暖纸色/深绿 accent，与旧观察台一致；不要用大面积渐变/玻璃拟态。

### 6.3 Sidebar

- `src/lib/components/layout/Sidebar.svelte` 加“微信接管”项，图标 + badge。
- 未读数来自 `twin` store；0 时隐藏 badge。
- 点击进 `/twin`（或 `/twin/inbox`）。
- 保留原生 New Chat/Chats/Workspace 等；不要破坏现有导航。

### 6.4 全局提示

- 在 `src/routes/(app)/+layout.svelte` 挂 `<TwinTakeoverPrompt />`。
- 使用 Svelte store + 轮询/SSE；收到新 pending 时 toast；可展开 modal。
- 倒计时环/条；点击“接管”立即 POST decide；成功后从 pending 移除。
- 不要在 `/auth` 或未登录页面挂。

### 6.5 Twin 页面

- 三栏：会话列表 / 对话 / Agent 决策/预览。
- 移动端堆叠。
- 复用 Open WebUI 的 Tailwind 样式/按钮/卡片，保持视觉一致。
- 不要引入新的重型 UI 库；用现有组件。
- 关键空状态：无 pending、无消息、未接管、无 preview。

### 6.6 通知

- `Notification.requestPermission()` 只在用户点击“开启桌面通知”后调用。
- 新 pending：`new Notification("微信新消息 · 张三", {body: text})`；点击聚焦窗口。
- 未读 badge + `document.title = "(N) Twin"` 闪烁；离开页面时暂停闪烁。
- 声音默认关；可配置。
- 不要对同一条消息反复通知。

---

## 7. 测试矩阵

| 层 | 测试 | 方式 |
|---|---|---|
| group | 直接 @/名字/问句/话题/旁支/表情/@别人/刷屏/cooldown | pytest 纯函数 |
| group | Hub 是否创建 actor、是否写 relevance | pytest + fake model |
| takeover | timeout/agent/takeover/ignore、重复 decide、snapshot | pytest asyncio |
| store | relevance 查询、preview 清理、resume | pytest |
| channel | 私有消息 gate 分支；group 不走 gate | fake inbox/native |
| API | inbox/takeover/preview/reply/resume | FastAPI TestClient/httpx |
| UI | 免登录、品牌、sidebar、pending、接管/交还、预览发送、群 relevance | Playwright `/usr/bin/chromium` |
| 真实微信 | 文件传输助手发送/预览；测试群相关性 | 手动，先确认 |

---

## 8. 风险与回滚

- **Open WebUI 构建失败**：保留 `/open` cookie 方案；先做后端 API；不要删原 build。
- **Svelte 改动导致聊天坏**：保留原 build 备份；出问题复制回去。
- **自动登录死循环**：加 guard/错误页；不要无脑 redirect。
- **gate 阻塞**：先保留阻塞版，但只用于测试；上线前改 per-chat 异步。
- **群聊误唤醒**：默认 `mentions`；`relevant` 只在测试群开；预览审批兜底。
- **真实发送**：`dry_run=true` 默认；预览发送也必须人工点。
- **数据丢失**：`data/` 不删；不要把 `data/open-webui-auth-backup` 和当前数据混用。
- **微信版本升级**：原生偏移失效；`wechat-check`/Build ID 会拒绝；不要硬改。
- **上游升级**：fork 后合并上游要重新应用 auth/品牌/侧边栏改动；记录 diff。

---

## 9. 需要用户确认的产品规则

1. 新消息默认等多久？（建议 20s；超时自动 agent）
2. “让 agent 回”后：先生成预览再人工发送（建议），还是直接发？
3. 接管：直到手动交还（建议），还是 N 分钟自动恢复？
4. Inbox 监控范围：只 `reply_chats`（建议），还是所有私聊？
5. 群聊提示：只在 @/名字/高分时提示（建议），还是所有群消息都进 Inbox？
6. 群聊 agent：只生成预览等审批（建议），还是高分直接发？
7. 预览多条气泡：整轮一起审批（建议），还是逐条？
8. 通知：浏览器通知 + badge（建议），声音默认关？
9. 群 aliases/agent names：是否由用户在设置里维护？
10. 真实发送：是否永远先预览，还是允许某些联系人/群自动发？

---

## 10. 结论

先做“能解释、能接管、能审批”的后端闭环，再把 Svelte 壳做漂亮。全量 fork 的价值在 UI 整合，不在重写 agent。群聊相关性要用“身份 + 对话 + 群规范”三类上下文，默认保守，靠真实群和用户反馈调阈值。不要为了 UI 牺牲 Twin 现有的可观测性和安全默认。
