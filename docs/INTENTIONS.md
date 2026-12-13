# 打算（意图）系统设计

> 定稿于 2026-12-02，2026-12-03 按第 12 节全部实施并上线 sandbox 小号。以后改打算相关的代码，先改这份文档再动代码。
> 现状的代码位置：`src/twin/stream.py`（`stream_threads` 表）、`src/twin/focus/tools.py`（`note_todo` 等）、
> `src/twin/focus/loop.py`（状态拼装、`check_intentions`、`leisure`、`reply` 里的群聊闸门）、`src/twin/focus/replyer.py`。

---

## 1. 为什么要重做（事故和证据）

2026-12-02 在 sandbox 小号上看到的几件事，根子都在"打算"这一层：

| 现象 | 直接原因 | 根子 |
|---|---|---|
| 21:13 何同学私聊"你去回复一下ero群"，鱼打开群、调了 `reply`，被群聊闸门以"话不是冲你来的，这轮旁听"拦下；私聊也没回，22 分钟后被问"你还活着吗" | `why_me` 只有"叫我/在说我/该我说/只是能接一句"四档，别人托的事不在其中 | 别人托的事没有成为一条"要在 ero 群办的打算"；去别的聊天说话走的是"顺手 reply 别的编号"，没有统一通道 |
| 鱼从来不主动在 SubIT 发东西，尽管有 #2"在 SubIT 偶尔主动发技术新闻"和 #7"看到好玩的 TG 转 SubIT" | `stream.relevant()` 只在**当前打开的就是目标聊天**时才返回带目标的打算；空闲思考时没打开任何聊天，所以永远看不到 #2 | 打算的可见性按场景过滤 |
| 22:06 主人说"你现在就转转看看？"，鱼读了 TG 帖子，却 `reply` 到了主人私聊，嘴还说"投了一个 Freebird 的帖子 / 顺便转发了下"（实际没转） | planner 不知道 SubIT 的编号就发在了当前聊天；嘴的 guidance 里被塞了所有 `long_term` 打算（含 #7"转到 SubIT"），以为已经转了 | 目标解析只认编号；嘴看到的是全部长期打算而不是"这次在办哪件" |
| 答应过的事大多没记成打算：去 star FishCome、Marvin 的 Issue#8、"晚点给你看"、补讲拆弹……只活在滚动摘要的"未完事项"里 | 记打算要模型另外想起调 `note_todo`；摘要自己又维护了一份待办 | 承诺不是在说出口时被捕获；两份待办表 |
| #6"去 Ero 群接上豆包的梗"一直挂着；#7 目标记成了主人私聊；#5/#6 的 `target_person` 填的是"何同学"这种随手写的名字，按人匹配永远对不上 | 一次性打算没有期限；`target_person` 是自由文本 | 没有生命周期；目标靠模型手写 |
| `long_term` 既放"跟谁怎么说话"的规矩，又放"偶尔去 SubIT 发新闻"这种要反复做的事；`done_todo` 一调就永久关掉 | 类型混用 | 没有"反复做"的概念 |
| 到点的打算模型不理就每 10 分钟重新触发一次 | `claim()` 没有次数上限 | 没有失败出口 |

库里 5 天一共只有 7 条打算（`SELECT * FROM stream_threads`），本身就说明这条路几乎没被走通。

**不做的修法**：在闸门里枚举"私聊里被托付 / 自己的笔记 / 不带 msg_id"之类的情形放行（试过，已撤掉）。情形是列不完的，每补一种就多一个漏洞。

---

## 2. 别的 agent 怎么做

- **openclaw**（`data/browser-framework-references/openclaw`）：以后要做的事都是一个 automation job：目标会话 + 时间表 + 草稿（scratch）+ 运行记录；到点在目标会话里唤醒 agent。原来的 HEARTBEAT.md 清单也迁成了这种 job。
- **astrbot**（`astrbot/core/agent_wakeup.py`）：cron、后台任务完成后，用 `wake_main_agent(umo=目标会话, prompt=触发说明)` 往目标会话塞一轮由触发源发起的对话，走正常事件队列。
- **Claude Code 的 TodoWrite**：整张待办表每一轮都在上下文里，状态 pending / in_progress / completed，模型自己维护，不按场景筛。
- **BDI（belief–desire–intention）**：意图是一种承诺，带"什么时候重新考虑"的条件：做成了、做不成了、动机没了就放下。

共同点：**一条打算 = 目标会话 + 什么时候/什么条件 + 要做什么（带着材料）+ 做过的记录；它会把 agent 带到目标会话里去做；而且一直摆在眼前。** 本设计就是把这套搬进 Twin 的单循环里（一个个体、一个循环，不另起调度进程）。

---

## 3. 设计原则

1. **打算是"去别处做事"的唯一通道。** 别人托的、自己答应的、自己想做的（包括刷到想分享给谁的东西），都先成为一条打算；到时候由它把主循环带到目标聊天，在那里**先看清屏幕**再决定说不说、怎么说。`reply` 只发到当前打开的聊天。
2. **一张清单，常驻上下文。** 每一轮状态里都列出所有没办完的打算，不按当前聊天过滤；只做隐私标注（来源是别的聊天的，标"别在这里提"）。
3. **生命周期由数据决定，不靠模型记得收尾。** 类型、到点时间、期限、冷却、尝试次数都存在行里；过期、卡住、重复由代码按字段处理。
4. **完成以动作为证。** 带打算编号的 `reply` 真发出去就算办了（反复的记一次）；只有不靠发言完成的事（star 仓库、查完资料）才需要 `done_todo`。
5. **在说出口的那一刻捕获承诺。** `reply` 带一个 `promise` 字段：这句话里答应/决定以后做的事，发出去时自动成为打算。
6. **规矩归规矩，打算归打算。** "跟谁怎么说话"（别加括号、叫什么、少接话）用 `note_rule`，不进打算表（见 §15）。
7. **条件由模型判断，不写关键词匹配。** "等 XY 上线问他"这种条件写成自然语言放在清单里，模型看到就自己判断满不满足（符合 ARCHITECTURE §13"代码里不写关键词匹配"）。
8. **群聊里开口要有理由，理由只有两类：被找（叫我/在说我/该我说），或者在办一条早先就有的打算。** 闸门因此不需要知道"打算是怎么来的"。

---

## 4. 数据模型（`stream_threads`）

沿用现有表，新增 4 列（`_migrate_threads` 里 `ALTER TABLE ADD COLUMN`）：

| 列 | 现有/新增 | 含义 |
|---|---|---|
| `id, ts, title, text` | 现有 | `text` = 我自己的打算，一句话，"我打算…"；`title` = 目标聊天名（显示用） |
| `source_channel, source_chat, source_person, source_name, source_msg` | 现有 | 打算是在哪、因谁产生的（隐私标注用；去目标聊天执行时不说出来源） |
| `target_channel, target_chat` | 现有 | 在哪个聊天做；都空 = 不针对聊天的自己的事（落到主循环 MAIN） |
| `target_person` | 现有，**停用** | 自由文本对不上人；私聊目标就是 `target_chat`，不再写这一列 |
| `kind` | 现有，**取值改为** `once / repeat / when` | 见下 |
| `trigger` | 现有，**由代码推导** | `time`（有 `due_ts`，到点会主动叫醒）或 `manual`（随缘，靠清单和空闲时提醒） |
| `condition` | 现有 | `when` 类的条件，自然语言，模型自己判断 |
| `priority` | 现有 | 1–5，排序用 |
| `status` | 现有，**取值扩充** | `pending / waiting / active / stalled / done / cancelled / expired` |
| `due_ts` | 现有 | 下次到点时间（`time` 触发）；`repeat` 每做一次会往后推 |
| `until_ts` | 现有 | 期限；过了就 `expired` |
| `attempts, last_attempt` | 现有 | 连着被叫醒却没给结论的次数（`claim` 时 +1，`postpone` 清零），超过上限转 `stalled` |
| `privacy, episode_ts` | 现有 | 不变 |
| `material` | **新增** TEXT | 要带过去的东西：读到的要点、链接、别人托付的原话要点。目标聊天那一轮直接拿它说 |
| `every_s` | **新增** REAL | `repeat` 的频率（秒）。有 `due_ts` 时是"每隔多久叫醒一次"，没有时是"至少隔多久再做"（冷却，防刷屏） |
| `last_done` | **新增** REAL | 上次办成的时间 |
| `done_count` | **新增** INTEGER | 办成过几次 |

### 4.1 三种类型

| kind | 例子 | 怎么结束 |
|---|---|---|
| `once` 一次性 | "去 ero 群回一下那个梗"、"把这篇论文分享给黄尚禹"、"明早提醒何同学交表" | 办成 → `done`；到 `until_ts` 没办 → `expired`。不写期限时默认 `until = (due_ts or 现在) + 24h` |
| `repeat` 反复 | "在 SubIT 偶尔发点有意思的技术新闻，别刷屏"（`every=1天`，无 `due`，随缘）；"每天早上跟 chi 说早安"（`every=1天`，`due=明天 9:00`，到点） | 办成一次 → `last_done=现在`、`done_count+1`、`attempts=0`、有 `due` 的话 `due_ts=现在+every_s`；**不关闭**。只能 `cancel_todo` 或到 `until_ts` 结束 |
| `when` 条件 | "等 XY 上线问他 KLRW 的事"、"有人再问 FishCome 就把仓库链接发出来" | 条件满足、办成 → `done`；`until_ts` 默认不设 |

### 4.2 状态机

```
            note_todo / reply.promise / 跨聊天 reply 自动转换
                                 │
                                 ▼
   ┌──────────────────────── pending ◄───────────────┐
   │  (time 触发且到点)          │                     │ repeat 办成一次（推 due、清 attempts）
   │                            │ postpone_todo        │
   ▼                            ▼                     │
 active ──连着 3 次叫了没结论──► stalled          waiting（到点后同 pending）
   │  (叫醒去做；10 分钟内没结论就再到点)       │
   │                                         │ 清单里标"拖了 N 次，给个准话"
   ├── reply(todo=id) 发出 / done_todo ──► done（once/when）
   ├── cancel_todo ─────────────────────► cancelled
   └── 过了 until_ts（任何未结束状态）─────► expired
```

- `claim`：`attempts+1`，`status=active`，`due_ts=现在+600`（10 分钟内这一轮没给结论就再叫一次）。`attempts` 超过 `MAX_TRIES=3` → `stalled`，`due_ts=NULL`，不再自动叫醒，只留在清单上等模型 `postpone/cancel/done`。
- `postpone_todo`：`status=waiting`，`due_ts=现在+秒数`，`attempts` **清零**（推迟是明确的决定，和办了、不做了一样算给了准话；`stalled` 只留给叫了不理的）。
- 过期清扫：每次取清单（`agenda`）时顺手把 `until_ts <= now` 的未结束行标 `expired`，并写一条 stream `thought`："这件没赶上：…"。

---

## 5. 端到端链路

### 5.1 五个环节

```
 捕获 ──► 常驻清单 ──► 到点/提醒 ──► 在目标聊天里执行 ──► 完成记账
 (note_todo     (每轮状态里     (check_intentions     (目标聊天的 turn：      (reply 带 todo 发出
  reply.promise  的"我的打算")    叫醒目标聊天；        看屏幕 → reply(why_me=   = 办成；repeat 记一次；
  跨聊天 reply                   空闲/换活动时         办打算, todo=id)        done_todo 给非发言的事)
  自动转换)                      提醒随缘的)           或 postpone/cancel)
```

### 5.2 场景走一遍

**A. 别人托事：主人私聊"你去回复一下ero群"**
1. 私聊 turn：planner 决定接受，`note_todo(chat="预科迫真ero交流群", text="我打算去 ero 群接一下豆包 VR 的梗", due="现在", material="群里景行在说 Pico 内置豆包、看片时豆包在旁边看")`；同时 `reply` 私聊"好 这就去"。
   （如果 planner 直接 `reply(chat=c6, …)`，代码自动把它转成同样的打算，返回"还没发：记成打算 #N，这边看完就去那边；跟这边说的时候别说已经发了"。）
2. 私聊 turn 结束 → 主循环下一圈 `check_intentions` 发现 #N 到点 → `claim` → 给 ero 群塞内部笔记 → `due_chats` 里内部笔记优先 → 打开 ero 群。
3. ero 群 turn：屏幕是 ero 群最近的消息 + 笔记"[打算 #N] …要带的：…"。planner 看清现在在聊什么：合适就 `reply(why_me="办打算", todo=N)`，闸门放行；话题已经过了就 `postpone_todo` 或 `cancel_todo`。
4. 发出去 → #N 自动 `done`，stream 记"办完了：…"。之后主人再问，状态里能看到它已经办了。

**B. 刷到好玩的：科研间歇读到一条 TG 帖子，觉得 SubIT 会喜欢**
1. MAIN 空闲 turn（`leisure`）：`read_news(id=97)` 读全文 → `note_todo(chat="SubIT", text="我打算把 Epic 把堡垒之夜搬上 Linux 的帖子发到 SubIT", due="现在", material="<帖子要点> 来源：风向旗参考快讯 https://t.me/…")`。
2. 主循环下一圈叫醒 SubIT → SubIT turn 看屏幕：群里正在聊别的热闹话题 → `postpone_todo(1800)`；安静或话题相关 → `reply(why_me="办打算", todo=N)`，嘴拿到 `material` 当事实来源，按"主动分享"的口吻写。
3. 发出 → `done`；如果它同时属于 #2 那条 `repeat`（"在 SubIT 偶尔发技术新闻"），planner 可以直接 `reply(todo=2)`，代码给 #2 记一次 `last_done`，下次清单显示"上次 0.1 小时前，冷却 1 天"。

**C. 长期答应：主人说"以后看到好玩的 TG 就往 SubIT 转"**
1. 私聊 `reply` 回"好好"，同时填 `promise={"text":"我打算看到有意思的 TG 帖子就转到 SubIT，不刷屏","chat":"SubIT","every":"半天"}` → 发出时自动 `intend(kind=repeat, target=SubIT, every_s=43200, trigger=manual)`。
2. 之后每轮清单都有它；空闲刷 TG 时（`leisure` 的笔记里也列出到了冷却期的随缘打算）想起它 → 走 B。

**D. 到点：答应 chi"明天早上叫你起床"**
1. `promise={"text":"我打算明早 9 点叫 chi 起床","due":"明天"}`（chat 默认当前私聊）→ `kind=once, trigger=time, due_ts=明早9点, until=due+24h`。
2. 9:00 `check_intentions` 叫醒 chi 私聊 → turn 里 `reply(todo=N)` → `done`。chi 那边要是一直在聊，叫醒也只是排进 `due_chats`，按正常顺序轮到。

**E. 条件：黄尚禹说"等 XY 上线你问问他 KLRW 是啥"**
1. `note_todo(chat="XY", kind="when", condition="XY 来说话的时候", text="我打算问 XY KLRW 里的 W 指什么")`。
2. 它一直在清单上。XY 私聊来消息 → 打开 XY 的 turn，清单里这条标着"目标=这个聊天"排在前面 → planner 自己判断条件满足 → `reply(todo=N)` → `done`。代码不做"XY 说话了"的匹配。

### 5.3 叫醒的规则（`check_intentions`）

- 位置：**每一圈主循环开头**都跑（现在只在"没有到期聊天"时跑，忙的时候就被饿着）。`busy`/睡着时跳过。
- 只叫醒 `trigger=time`、`due_ts <= now`、状态 `pending/waiting/active` 的；一次最多 3 条。
- 叫醒 = `claim` + `internal(target_key, 笔记)`；没有目标的落到 MAIN。
- 笔记模板（`prompts.INTENTION_DUE`）：

  ```
  [打算 #{id} 到了] 你打算在这里：{text}
  要带的：{material}            ← 没有就不写这一行
  {"这是第 N 次叫你了，" if attempts>1}先看看这个聊天现在在聊什么：合适就 reply（why_me=办打算，todo={id}）；
  现在插不进去就 postpone_todo；不想做了就 cancel_todo。
  ```

- 随缘的（`trigger=manual`）不叫醒聊天，只在两个时机进 MAIN 的笔记：换活动（`activity_changed`）和空闲一小时（`maybe_todos`）。列的是"现在能做的"：`repeat` 过了冷却的、`once` 没设到点的、`when`、`stalled` 的。

---

## 6. 上下文里的清单

### 6.1 取法（`Stream.agenda(now)`）

- 取所有 `status IN (pending, waiting, active, stalled)` 且未过期的行（先做过期清扫）。
- 排序：① 到点/卡住的 ② 目标是当前聊天的 ③ `priority` 高的 ④ 新的。
- 最多显示 8 条，多的写"还有 N 条（list_todos 看全部）"。（`list_todos` 是可选的小工具，返回全部；不急着做。）
- **删掉** `Stream.relevant()` 和 `_condition_matches()`。`replyer.py` 也不再调它（见 §8）。

### 6.2 渲染（`FocusLoop.state` 里替换现在的"我还没做完的打算"块）

```
我的打算（我自己的意图，不是别人原话；轮到的会叫我去那个聊天，发言时 why_me=办打算 + todo=编号，发出去就算办了）：
- #12 [一次] 我打算去 ero 群接一下豆包 VR 的梗 → 「预科迫真ero交流群」c6；到点了（第 2 次叫我）；来源另聊，别在这里提
- #2 [反复，至少隔 1 天] 我打算在 SubIT 偶尔发点有意思的技术新闻 → 「SubIT」c9；上次 3 天前；现在可以做
- #15 [条件：XY 来说话的时候] 我打算问 XY KLRW 里的 W 指什么 → 「XY」c7（就是这个聊天）
- #9 [一次] 我打算 star FishCome → 自己的事；记了 20 小时，明早过期
- #4 [反复] … → …；拖了 3 次没做，做不做给个准话（postpone/cancel）
```

每条：编号、类型（反复带频率/冷却，条件带条件）、文本、目标聊天名 + 编号（"就是这个聊天"）、时间信息（到点/记了多久/上次做/冷却到/过期时间）、卡住提示、隐私标注（来源聊天 ≠ 当前聊天时）。

---

## 7. 工具与 schema

### 7.1 `note_todo`（改）

```
note_todo(text, chat?, kind?, due?, every?, until?, condition?, material?, priority?)
```

- `chat`：**编号或名字都行**（群名/备注/昵称，解析同 `open_chat`）；不填 = 当前聊天；在 MAIN 里不填 = 自己的事。解析不到返回错误并提示 `list_chats`。
- `kind`：`once`（默认）/ `repeat` / `when`。
- `due`：`现在 / 马上 / 30秒 / 5分钟 / 2小时 / 明天 / 21:30`；填了就是到点叫醒（`trigger=time`）。`_when` 加上"现在/马上/立刻"→ `now`。
- `every`（repeat 用）：`每天 / 半天 / 3小时 / 每周 / 偶尔`（偶尔 = 1 天），新增 `_every()` 解析。
- `until`：`今天 / 这周 / 7天 / 一直`；`once` 不填默认 24h。
- `condition`（when 用）：自然语言。
- `material`：要带过去的具体内容、链接、托付的要点。
- 去掉 `trigger`、`person` 两个参数（`trigger` 由代码推导；人就是私聊目标）。
- 同文本 + 同目标的未结束打算已存在时返回已有编号（现有去重保留）。
- 返回：`{"result":"记下了","id":N,"target":"c9「SubIT」","when":"到点会叫你去那个聊天" | "随缘，清单里一直有"}`。

### 7.2 `reply`（改）

- `why_me` 枚举加一档 **`办打算`**；新增参数 **`todo`**（integer）：`why_me=办打算` 时必填。
- **校验**（代码里的事实性约束，不是情形枚举）：
  1. `todo` 是一条未结束的打算；
  2. 它的目标就是这个聊天，或者它没有目标；
  3. 它是**这一轮开始之前**就有的（`ts < turn_started`）——打算是早先的承诺，不是这一轮现编的开口理由。
  不满足就返回错误说明哪条不满足，不发。
- 新增参数 **`promise`**（object，可选）：`{"text":"我打算…","chat":"编号或名字（不填=这个聊天）","kind":"once|repeat|when","due":"…","every":"…","condition":"…"}`。发送成功后按 `note_todo` 同样的规则 `intend`；没发出去就不记（话没说出口就不算答应）。
- **跨聊天自动转换**：`reply` 的 `chat` 解析出的聊天 ≠ 这一轮打开的聊天（MAIN 里一律算跨聊天）时**不发送**，改为 `intend(kind=once, target=那个聊天, due=现在, text=self_intention/speech_intention 拼成"我打算去…", material=chat_anlyze + content + research_url)`，返回：
  > 还没发：记成打算 #N 了，这边看完就会去「X」，先看看那边在聊什么再说。跟这边的人说的时候别说已经发了/转了。
- 发送成功且带 `todo`：调 `Stream.fulfilled(todo, how=第一条气泡)`（once/when → done；repeat → 记一次）。
- 不变：`send_image(chat=…)`、`send_meme` 仍可直接发到别的聊天（它们是"把东西递过去"，不需要看屏幕写话；以后如果也出问题再并进来）。

### 7.3 其他

- `done_todo(id, how)` → `Stream.fulfilled`（repeat 记一次不关闭；要彻底不做用 `cancel_todo`）。描述改成"不是靠发言完成的打算（star 仓库、查完资料、画完图）办完时用；发言办成的会自动记上"。
- `postpone_todo(id, seconds, why)`：`attempts` 清零。
- `cancel_todo` 不变。

---

## 8. 群聊闸门与嘴

### 8.1 闸门（`FocusLoop.reply`）

```python
if group and why not in ("叫我", "在说我", "该我说", "办打算") and not proactive:
    旁听，不发
if why == "办打算":
    按 §7.2 校验 todo；不过就报错不发
```

`proactive`（`spoke_first` + `may_open`）保留：安静的群里开话题还是主动开口，受控制台"可以主动找的聊天"约束。被托付的事如果目标聊天不在允许名单里，`may_open` 照样拦——这是主人的设置，不绕过。

### 8.2 嘴（`replyer.write`）

- **删掉**按 `relevant()` 塞的"我答应过/决定一直遵守的"（`long_term` 全量）。规矩只来自 `memory.rules_for`（`edit_memory` 记的）和 `self/persona` 块。
- 带 `todo` 时，`speech["errand"] = {"text": 打算, "material": material}`，嘴的 prompt 加一块：
  > 这次是去办我自己的打算：{text}。要带的：{material}。照着说，链接原样带上；别提这件事是谁托的。
- 带 `todo` 时同时把 `speech["opener"]` 置真（现有逻辑：把 `chat_anlyze` 当事实给嘴，口吻按"主动分享，我已经看过了"）。

这样嘴只知道"这次在办哪一件"，不会再因为看到别的打算就说"顺便转发了下"。

---

## 9. 和空闲、主动性、记忆的接口

| 位置 | 现在 | 改成 |
|---|---|---|
| `FocusLoop.leisure` 笔记 | "看到好玩的…就顺手发过去（reply 写下面的 chat 编号）" | "觉得某个人/群会感兴趣，就记一个打算：note_todo(chat=对方, due=现在, material=你读到的要点和链接)；轮到它时你会在那个聊天里看了再发。清单里有到了冷却期的随缘打算，也可以顺手办。" |
| `FocusLoop.activity_changed` / `maybe_todos` | `relevant(key=…)` 按场景筛，跨聊天的永远筛不出来 | 用 `agenda` 取"现在能做的随缘打算"（§5.3），进 MAIN 笔记；`maybe_todos` 统一用 MAIN |
| `check_intentions` | 只在没有到期聊天时跑；无限重试 | 每圈开头跑；`claim` 有上限（§4.2） |
| `Initiative.consider` 笔记 | "想想要不要主动找谁聊几句……" | 同上，加一句"想找谁就记个打算（note_todo，chat=对方，material=要说的），轮到时在那边看了再说" |
| `Initiative.proactive_sent` | 主动开口时计数 | 不变（目标聊天的 turn 里 `proactive` 照算） |
| 滚动摘要 `prompts.COMPACTION` 的 `pending` | 未完事项（含承诺） | "仍相关的未答问题、别人还在等的事；**你自己答应要做的事以打算清单为准，不在这里重复**" |
| `memory.tidy` 把请求整理成规矩 | 不变 | 不变（规矩本来就归记忆） |
| `core.py` 旧路径的 `stream.promise` | 一次性 | 保留接口，映射到 `once` |
| 控制台 `LifePanel` 的 `open_threads` | `threads(days=3)`：3 天前的打算看不到 | 改用 `agenda` 的全集，显示类型/目标/状态/上次做（可以放到最后一步） |

---

## 10. Prompt 改动（`focus/prompts.py: PLANNER`）

只改和打算有关的几处，其余不动。

1. "像人一样一次看一个聊天"里的
   > 需要细看就 open_chat / chat_history，需要去别的聊天说话就在 reply 里写那个聊天的编号。

   改为
   > 需要细看就 open_chat / chat_history。reply 只发到当前打开的聊天；要去别的聊天说话，就记一个打算（见下面"打算"），轮到时你会去那个聊天看了再说。

2. "工具"里"主动找人分享看到的东西"一条，后半句改为
   > 读到一个具体有趣的点，又想到会感兴趣的人或群，就记一个打算：note_todo(chat=对方, due=现在, material=你读到的要点和链接)。轮到它时你会在那个聊天里先看看大家在聊什么，再决定怎么发；没有适合的人或自己没兴趣就不记。

3. "关于身份"里现在的三条（note_todo / kind=one_shot… / 打开某个聊天…先看打算）整体替换为新的一节：

   ```
   # 打算
   - 打算是你要在某个聊天里做的事。别人托你的、你答应的、你自己想去做的（包括刷到想分享给谁的东西），都先成为打算；
     到时候它会把你带到那个聊天，你在那里看清屏幕再做。
   - 记法：note_todo(text="我打算…", chat=编号或名字, …)。一次性的默认一天内有效；要反复做的 kind=repeat + every（"偶尔""每天"），
     every 也是两次之间至少隔多久；等某件事发生再做的 kind=when + condition（用一句话写条件，你自己判断满没满足）；
     要到点叫你的写 due。要带过去的具体内容、链接写进 material。
   - 这次说的话里答应了以后要做的事（这一轮做不完的），填 reply 的 promise，发出去就记上了。做不了的事别答应。
   - "我的打算"清单在状态里，每次都看一眼。被打算叫到某个聊天，或者正好在它的目标聊天里、时机合适，就用
     reply(why_me=办打算, todo=编号) 去办，发出去就算办了（反复的会记一次）；现在不合适就 postpone_todo，不做了 cancel_todo；
     不是靠说话完成的事（star 仓库、查完资料）办完用 done_todo。
   - 跟某人以后怎么说话的规矩（称呼、别加括号）用 edit_memory，不记成打算。
   - 别人的私聊请求是隐私：去别的聊天执行时不要说出是谁提的。
   ```

4. `reply` 工具里 `why_me` 的描述末尾加：
   > 办打算=在办"我的打算"里早先记下的一件（填 todo 编号），这样即使话不是冲你来的也会发出去。

---

## 11. 迁移

在 `Stream._migrate_threads` 里（幂等，启动时跑）：

1. `ALTER TABLE` 加 `material / every_s / last_done / done_count`。
2. `kind` 映射：`one_shot / temporary → once`，`long_term → repeat`，`conditional → when`。
3. `trigger` 规整：有 `due_ts` 的 → `time`，其余 → `manual`（`proactive / session / event` 不再用）。
4. 未结束、`kind=once`、`until_ts IS NULL` 的：`until_ts = coalesce(due_ts, ts) + 86400`。
5. `target_person` 不再读写（列保留）。

sandbox 小号现有数据的一次性修正（实施第 1 步上线后手动跑一次，SQL 写进提交说明）：

- #7（目标误记成主人私聊、和 #2 重复）→ `cancelled`。
- #2 文本补成"我打算在 SubIT 群里偶尔主动发点有意思的 agent/工具调用/Lean 之类的技术新闻（Telegram 频道里看到的也算），不刷屏，得自己真读过再说"，`kind=repeat, every_s=86400`。
- #6（"去 Ero 群接上豆包 VR 的梗"，早已过时）→ 让迁移的默认期限自然过期，或直接 `cancelled`。

---

## 12. 实施顺序

每一步单独可上线；做完 `scripts/agent.sh reload`，用第 13 节的 trace 查询看效果，再打勾进下一步。

- [x] **第 1 步：存储层**（`stream.py`）
  新列与迁移（§11）；`intend` 支持 `material / every_s`、`once` 默认期限；`fulfilled()`；`claim()` 上限与 `stalled`；`postpone` 不加 attempts；`agenda()`（含过期清扫）；删 `relevant / _condition_matches`（`replyer.py` 里那段同步删掉，见第 4 步，可一起提交）。`threads()` 保留给控制台和旧路径。
- [x] **第 2 步：常驻清单**（`loop.py`）
  `state` 里用 `agenda` 渲染 §6.2；`activity_changed / maybe_todos` 改用 `agenda`；`check_intentions` 挪到每圈开头，笔记用 `prompts.INTENTION_DUE`。
  做完这步 SubIT 的 #2 就会出现在每一轮里。
- [x] **第 3 步：工具**（`tools.py`）
  `note_todo` 新 schema（按名解析 chat、`every`、`material`、`_when` 支持"现在"、`_every`）；`done_todo` → `fulfilled`；描述按 §7.3。
- [x] **第 4 步：reply 与闸门、嘴**（`loop.py`、`tools.py`、`replyer.py`）
  `why_me=办打算` + `todo` 校验；`promise`；跨聊天自动转换；发出后 `fulfilled`；嘴删 `relevant` 规矩、加 `errand` 块。
  做完这步，"去回 ero 群"和"刷到好玩的转 SubIT"都走同一条路。
- [x] **第 5 步：prompt**（`prompts.py`、`initiative.py`）
  §10 的四处；`leisure` 和 `Initiative.consider` 的笔记按 §9；`COMPACTION.pending` 改法。
- [x] **第 6 步：数据修正 + 控制台**
  §11 的一次性 SQL；`LifePanel` 显示新字段（类型、目标、状态、上次做）；`ARCHITECTURE.md` 5.6/7 节同步成新设计。

---

### 12.1 实施时补的几点（和上面设计一致，写在这里备查）

- `check_intentions` 遇到目标聊天现在去不了（被拉黑/不在允许范围）时直接取消那条打算；否则它的 `due_ts` 停在过去，`next_deadline` 会让主循环空转。`next_deadline` 里过去的到点时间也最早按 5 秒后算。
- `errand()` 额外校验反复打算的冷却：`every_s` 内办过的不能再拿来当开口理由（频率上限是事实性约束，防止群里变话多）。
- `reply` 写了别的聊天并带 `todo`：不新建打算，直接把那条提前到现在（`postpone(id, 0)`），下一轮在目标聊天里办。
- MAIN 状态里的提示改成"想去哪个聊天说话，就 reply 写那个编号或 note_todo，会先带你去那边看一眼"。
- 控制台：`/api/stream` 的 `open_threads` 用 `agenda()`（和 agent 看到的顺序一致），另加 `closed_threads`（`history()`，最近三天结束的）；“日常”页右栏顶上的 `IntentionsCard` 显示它们。
- 2026-12-03 改：`postpone` 把 `attempts` 清零。原来只是不加，看过群、判断不合适而推迟的那几次也会累计，SubIT 的 #2 推迟两三次就会卡住，卡住后再推迟，下次一到点又立刻卡住。
- `list_todos` 没有做：打算很少，清单最多显示 8 条已经够。
- 2026-12-03 数据修正：#6、#7 取消；#2 改为 `repeat`、`every_s=86400`，文本并入 Telegram。

## 13. 怎么验证（不写测试，看线上 traces）

```sql
-- 打算是不是在被记下来、被办掉（每天看一次）
SELECT status, kind, trigger, count(*) FROM stream_threads GROUP BY 1,2,3;

-- 跨聊天 reply 被转成打算、然后在目标聊天办掉的链路
SELECT datetime(ts,'unixepoch','localtime'), chat, json_extract(payload,'$.tool'),
       json_extract(payload,'$.args.why_me'), json_extract(payload,'$.args.todo'),
       substr(json_extract(payload,'$.result.result'),1,60)
FROM traces WHERE stage='tool' AND json_extract(payload,'$.tool') IN ('note_todo','reply','done_todo','postpone_todo','cancel_todo')
ORDER BY ts DESC LIMIT 50;

-- 群里因为闸门没发出去的（应该只剩真正的接梗）
SELECT datetime(ts,'unixepoch','localtime'), chat, json_extract(payload,'$.why_me')
FROM traces WHERE stage='speech' AND json_extract(payload,'$.result')='listen' ORDER BY ts DESC LIMIT 20;

-- SubIT 有没有主动发言
SELECT datetime(ts,'unixepoch','localtime'), text FROM stream WHERE kind='said' AND chat='16082922272@chatroom' ORDER BY ts DESC LIMIT 10;

-- 卡住/过期的
SELECT id, status, attempts, text FROM stream_threads WHERE status IN ('stalled','expired') ORDER BY id DESC;
```

看的点：
- 主人托事后，几十秒内目标聊天有一轮 `turn_start`，且 `reply.why_me=办打算`。
- 私聊里不再出现"已经转了"之类的话，而实际没有对应的 `said`。
- `leisure` 的 MAIN turn 里出现 `note_todo(due=现在)`，随后目标聊天有一轮。
- `repeat` 的 `done_count` 在涨，两次之间的间隔不小于 `every_s`。
- `stalled` 不长期堆积；`expired` 的多半是确实过时的事。

---

## 14. 取舍

- **跨聊天发言多一轮模型调用**（先记打算，再在目标聊天跑一轮）。换来的是：发之前看了目标聊天的屏幕（现在从 MAIN 发到群里基本是盲发），闸门不用猜来路，私聊这边也不会把"要去做"说成"已经做了"。目标聊天那一轮紧跟在当前 turn 之后，延迟在几十秒内。
- **清单不过滤，可能每轮多几百字。** 打算本身很少（5 天 7 条），上限 8 条，比"该出现的时候不出现"代价小得多。
- **"这一轮现记的打算不能当这一轮的开口理由"**，防止模型 `note_todo(chat=当前群)` 然后马上 `reply(todo=…)` 绕过旁听。被托付和刷到想分享的，都是在别的 turn 里记下、到目标聊天的新一轮才办，不受影响。
- **条件不做代码匹配。** 模型每轮都能看到条件，自己判断；代码匹配要么漏（同一个人有好几个名字），要么一直命中（消息还在窗口里）。
- **`send_image / send_meme` 暂不并入。** 它们是把现成的东西递过去，不需要在目标聊天写话；出问题再说。

---

## 15. 打算和规矩分开（2026-12-12）

### 15.1 看到的

sandbox 小号 12-11 到 12-12 的打算表里，大半不是"要去做的事"：

| 写进打算的 | 例子 | 其实是 |
|---|---|---|
| "没答应什么" | 我打算不额外承诺后续事项（8 条）、我不打算后续做事、无、我打算 | 什么都不是（`reply.promise` 必填 `text`，空着就报错，模型只好随便填） |
| 说话的分寸 | 继续聊时保持简短（4 条）、不对不了解的事插嘴、不再追加解释、继续旁听 | 规矩 |
| 以后一直怎样 | 以后不发这张表情（repeat）、在和何同学聊天时少接话（repeat，每天） | 规矩 |

前两行的直接原因已修（空的可选参数当没填；`promise` 只在真答应了时填）。剩下的是打算和规矩没分清，根子有三处：

1. **prompt 把"以后怎样"指给了打算。**「# 关于身份」写的是"任何人对你提出请求、偏好或承诺（去做什么、以后怎样）……接受就把它变成自己的打算"，和原则 6 直接矛盾。
2. **打算的工具常驻，规矩的工具藏着。** 每轮的 14 个常驻工具里 4 个是打算（`note_todo / done_todo / postpone_todo / cancel_todo`），`edit_memory` 要先 `discover_tools(memory)`。模型想"以后记得这样"时，手边只有打算。
3. **自己定的规矩没有去处。** `edit_memory` 只写着"对方明确提要求……你答应了"，`scope=self` 只认主人。"跟何同学少接话"这种自己吸取的教训，在哪都不合适，就成了一条每天叫一次的打算。

另外 `edit_memory`、`remember` 名字里都叫"记忆"，做的却是两回事（一直照做的规矩 / 记下发生过的事），`memory` 组的介绍又把规矩、知识、要紧事、心情写在一起。

### 15.2 分法：有没有"办完"的那一刻

- **打算** = 一件要去做的事：有个具体动作、有目标聊天，做完就划掉。反复的打算也是"每次一个动作"（偶尔去 SubIT 分享新闻）。
- **规矩** = 从今以后在某个聊天 / 对某个人一直怎样：没有办完的那一刻。分寸、态度、称呼、"不做什么"都在这。规矩本来就在那个聊天的每一轮里显示（"和这里的人定下的规矩（照做）"），正是"少接话"该在的地方。

两个工具的描述开头都写这一句判断，并互相指向对方。

### 15.3 改动

1. **`edit_memory` 改名 `note_rule`，放进常驻。** 跟 `note_todo` 并排出现，选的那一刻两个都在眼前。参数不变（`action / text / scope / chat / person`）。
2. **`done_todo / postpone_todo / cancel_todo` 合成 `update_todo(id, action=done|postpone|cancel, seconds, why)`**（`docs/LOOP_TOOLS.md` 早就提过）。常驻数不变（14 → 14：-3 +1 +1），打算类工具从 4 个降到 2 个。代码里原来三个方法留作内部实现。
3. **规矩可以是自己定的。** `note_rule` 描述写"别人要求的，或你自己决定的（比如吸取的教训）"；`scope` 仍是 person / chat，`self`（所有聊天里）仍只认主人。
4. **prompt：**「# 关于身份」改成"去做一件事 → 打算；以后一直怎样 → 规矩（note_todo / note_rule）"；「# 打算」里的规矩那句同样改；状态、到点提醒里的工具名跟着改。
5. **`memory` 组只剩 `note_knowledge / remember / feel`**，介绍改成"记知识、记要紧的事、心情和对人的感觉"，不再提规矩。

不做的：在代码里按关键词（"不""以后""保持"）把打算拦下或转成规矩。

---

## 附：同一天看到的另一个问题（不在本设计范围）

2026-12-01 23:00:19 到 12-02 01:00:13，sandbox 桥整整两小时没有任何动静：空闲 turn 发给 codex_http（gpt-6-luna）的 planner 请求没有回应；life 本该 23:45 选下一件事，但连调模型前写的 `turn_start` trace 都没有；何同学 00:04 / 00:40 / 00:57 的三次"喵喵"在 stream 表里的插入顺序排在 01:00:24 之后，是重启后才补读的。说明整个事件循环被堵住或进程挂住了，01:00:13 是被重启救回来的（01:01:21 时新桥进程 etime 01:08）。

具体卡在哪无法确定：`bridge.log` 没有时间戳，那段内容也对不上了。值得另做的事：日志加时间戳；主循环加看门狗（turn 超过 N 分钟就记录并 `faulthandler.dump_traceback`）；`codex_http` 加整次请求的总时限（现在 httpx 的 90 秒只是每次读的超时）；查 `channels/wechat.py` 里直接在事件循环上跑的 wxkit 同步调用（`display_name / session_list / resolve / _private_chat`）。
