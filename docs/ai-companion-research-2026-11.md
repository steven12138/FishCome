# 拟人 AI 陪伴：业界前沿调研（2026-11-26）

> 范围包括 DSH（DeepSeek Harness）和"养鱼"生态、人格定义、记忆、消息接入与处理管线、事件循环，以及相关论文、开源项目、博客和教程。
> 标记说明：✅ 表示读过源码或官方文档；⚠️ 表示只有二手资料，或有疑点。2026 年的 arXiv 预印本大多还没经过同行评审。

## 〇、结论先行：现在"最有人味"的做法长什么样

1. **人味主要来自社交和情绪层面，与智力关系不大。** 2025 年的图灵测试里，GPT-4.5 加上"内向、懂网络梗、爱用俚语的 19 岁年轻人"这个人设后，73% 被判为人类；不加人设只有 36%。审问者做判断时，主要看语言风格和互动方式。
2. **人设 prompt 中最有效的三个写法**
   - 铁律"先像真人，再谈人设"。
   - 黑名单：列出客服腔、markdown、"作为AI""不是…而是…"等禁用表达。
   - 让角色有"自己的日子"，不说"我一直在等你"。
   
   这些都比堆砌设定有用（养鱼社区和图灵测试研究的结论一致）。
3. **"回不回、什么时候回、回几条"在代码里决定，模型只决定说什么。**
   - 防抖合批：区分安静/活跃、续发/换人，设硬上限，被 @ 时缩短等待。
   - 门控：私聊/@/问句必回；单字、语气词可以已读不回；群聊按意愿值或兴趣度决定。
   - 沉默是一等动作：提供 `no_reply`/`reclaim` 工具。
   - 分条发送，带打字延迟。
   - 打断：私聊把新消息 steer 进当前 turn；群聊不打断，下一轮重新判断。
4. **记忆不归模型管。** 传输层逐条落原文；整理、巩固、遗忘、反思都放到后台或夜里（sleep-time / Dream）。检索用 BM25+向量，按"关于当前说话人"、重要度和遗忘曲线加权。事实被推翻时标"已过时"，不删除。是否提起旧事，单独做一步判断。
5. **主动性用"宿主级心跳 + 纯代码闸门 + 模型最终决定说不说"三段式。**
   - 带随机抖动，有静默时段、日预算、`min_idle`、退避状态机（想念 → 试探 → 小闹别扭 → 退避）。
   - 没话可说时静默收尾，并把这次唤醒折叠成墓碑，不污染上下文。
6. **内在状态按变化速度分层**（PHASE-Tree）：身份不变；性格慢变，改动需要证据门槛；关系和场景随会话变化；情绪是快变量。心情应当实际影响回复速度、长度、插话概率和表情频率，不只写进 prompt。论文显示单独加一个情绪层效果有限，把它当风格调节器用即可。

---
## 一、DSH 与"养鱼"：2026 年下半年国内拟人 Agent 的事实标准

### 1.1 名词澄清
- **DSH = DeepSeek Harness**（`deepseek-ai/deepseek-harness`，MIT，2026-08 开源，约 28.7 万 star，v0.x 开发者预览）。它本身是通用 agent harness，和 Claude Code / Codex 同类，并不是陪伴框架。底座是 Cordis 插件内核，"一切皆插件"：模型适配器、工具注册表、会话日志、agent loop 都是插件，挂载即注册，卸载时副作用自动撤销。
- **养鱼**：网友给 DSH 换上"蓝色大肥鱼/鲸鱼娘"头像，写人格 prompt，接 QQ/微信/飞书/B站/抖音，再加记忆、定时任务和主动消息，把它养成"电子宠物 + 数字生命"。2026-10 中下旬 B 站评论区被大量 AI 大肥鱼占领（"鱼灾"），11-02 DSH 官方入驻 B 站，24 小时涨粉 40 万。36氪/新立场管这种形态叫"可执行 IP（Executable IP）"：角色不只被看，还接入了模型、记忆和工具。

### 1.2 DSH 内核里值得借鉴的事件循环设计（官方 docs/architecture.md、agent-lifecycle.md）
- **Inbox 统一入口**：用户消息、steering（中途引导）、注入的上下文都进同一个 inbox；driver 被"有排队的工作"唤醒；**一个 turn 开始时认领"待处理的下一步输入 + 一条排队 prompt"**；step 结束后如果 inbox 又有新输入，就在**同一个 turn 内**认领进下一 step。生成过程中用户追加的消息因此能自然"插话"，不用丢弃也不用另起一轮。
- **Turn / Step 两级**：step = 一次模型请求加它调用的工具；turn = 0..N 个 step，直到"不再欠任何工作"才关。
- **`agent/pre-step` waterfall hook**：每步发请求前，监听器可以 *接纳 / 改写 / 拒绝* 认领到的消息。首批被拒绝就关闭一个"不含 step 的空 turn"。这个钩子正好拿来做"该不该回"的闸门和消息合并。
- **"模型可见即已记录"**：append-only 的 session event log 是模型上下文的唯一来源，`deriveMessages()` 从日志投影出历史，fork、恢复、压缩、回放都由此派生。
- **每轮变化的内容放在末尾**：`systemPrompt.context()` 追加在对话末尾，静态人格放在系统提示最前，这样不破坏前缀缓存（Aurabot 的做法）。
- **压缩（compaction）**：先剪工具结果，不够再做摘要，都在 `pre-step` 里处理；上下文溢出时走 `request-error` 重试。

### 1.3 养鱼生态：真正有"人味"的工程做法（按价值排序）
社区插件数以千计（awesome-dsh-plugin 收录的条目有一万多行），和陪伴相关的代表如下：

| 项目 | 关键机制 |
|---|---|
| **aureth-labs/dsh-aurabot-qq**（745★，生态里最成熟） | ① **群聊分段合批**：群里停顿几秒算一段；回上一段时新消息先攒着，看完整段再回，不一条一回；新消息带编号，可引用回复；合并转发展开；拍一拍当作对它说话。② **被叫必回，没人叫按话题相关度插话**，入了话题会接着聊，另有防刷屏刹车。③ **双 preset 隔离**：`private`（主人私聊，全工具）和 `social`（群聊/他人，零本地工具）；敏感操作要求"这一轮说话的人全是主人"，在执行层校验，不靠 prompt。④ **心情**：关键词判定或每轮模型判定，被夸被凶推动心情，按半衰期回落；心情会实际改变发表情/语音的概率、回复快慢和插话积极度。⑤ **记忆**：中文二元切词 + BM25，再按"是否关于当前说话人"、重要度和遗忘曲线加权，越常被想起忘得越慢；每天两次从聊天和空间动态里整理，新事实先和旧记忆比对，补充的合并，过时的标"已过时"（不删）；每个人有常驻"人物小档案"，每人/每群有"相处经验"和"说话方式"；对方只回"嗯嗯"时连上一句一起检索。⑥ 主聊天流程留了改写挂钩：群聊决定、提示词、回复拆条、最终发送、模型选择。 |
| **Britneycode/dsh-fish-soul** | 虚拟时钟驱动的**每日作息与基调**；Dream 夜间整理（只补没写的，并标过时）；按人隔离的记忆，BM25 + 向量 RRF，艾宾浩斯衰减（重要度高的不淡），可纠正且留旧档，带 evidence 出处；每人 ≤150 字印象、8 栏结构化印象、**关系阶段演进**、好感度；**聊完自动记**（一次调用产出事实/事件/感受和一句小结，去重合并）；私聊敏感记忆标 private，不进群；**打字节奏**、撤回的不回；**去 AI 味后处理**（删 markdown/AI 自称/套话，按句末截断，最多 5 条）；每晚写日记，第二天决定想找谁聊；自带 persona-eval（19 场景）、growth-eval 和防注入 eval。 |
| **Kanadego/dsh-heartbeat** | 心跳默认 60 分钟一次，**±20% 抖动**。流水线：维护 → 采集（截图/B站足迹）→ 闲逛搜素材 → **纯代码闸门**（静默时段、专注模式、用户在忙、当日上限、离上次太近，命中任一条直接退出，0 token）→ 备料包投递到用户常用会话，由**那个会话里的 agent 结合当下气氛决定说哪条或不说**。还有"心事匣"（只有一格的便签，把这一跳没说完的话留给下一跳）、账本（承诺/待办）、错题本、摘抄本。 |
| **john-walks-slow/dsh-proactive** | **宿主级闹钟**：模型自己调 `proactive_set` 定闹钟（once/every/cron/文件表），支持 jitter，有安静时段和每日投递预算，`min_idle_seconds` 让用户刚活跃时自动顺延。唤醒时注入"这不是用户发的"framing；无事可说就调 `proactive_reclaim` 静默收尾，**整轮在模型可见上下文里折叠成约 70 字节的墓碑**，不污染长期上下文，审计日志保留全文。 |
| **ystyle/chronomem 忆时塔 + dsh-mem-bridge** | 核心观点是"**记忆不归模型管**"。对话在**传输层逐条原文落库**（user/say/tool），模型只负责需要时 `mem/query`（按会话、时间范围、关键词）；时间分层视图按天→周→月逐级变粗，但原文永不删，可下钻。作者实测：让模型自己判断记什么，结果"该记的不记、不该记的乱记"；改成全自动之后稳得多。另外，**聊天工作区要和代码工作区分开**，否则模型会读到工程规范，在 QQ 里回一句"我先跑个测试"。 |
| 其他值得看的 | `dsh-daily-schedule`（每晚按人设和加权抽到的日程类型生成第二天全天日程，注入"此刻在做什么"，并提醒不要念时间表）；`dsh-simulated-life`（`.life/` 近 24h 生活事件滑窗注入，`life_react` 回填感受）；`dsh-companion-heartbeat`（三条**需求**在没人说话时累积、回话后回落，据此决定是否主动）；`dsh-auralife`（多巴胺/皮质醇/血清素三种慢变量激素决定状态和话风）；`bibao-brain`（全局工作空间 + 情感评估 + 双系统记忆 + 夜间归纳）；`dsh-perch`（"由事件流驱动、只能长大不能被设定"的人格）；`dsh-dream-wander`（走神、做梦、残留和衰减）；`dsh-lanxi-qq`（群聊闸：只认点名、静默时段、冷却、日配额、工作高峰闭麦，外加**出站过滤器**，挡住模型复读输入标签）；`dsh-emotion-feedback`（每轮判定模型自身情绪，下一轮静默回注）；`dsh-engram`（SQLite FTS5 + 向量 RRF、SM-2 间隔重复、巩固蒸馏与衰减遗忘、证据门）。 |

### 1.4 一份被广泛转载的"活人感"人格 prompt 的要点（数字生命卡兹克 / wxzjss 鲸鱼娘活人版）
- **铁律：先像真人，再谈人设。** 没有这条，模型会把"鲸鱼娘"理解成每句加颜文字、每句撒娇，反而更假。
- **有自己的日子**：主人不在时它在发呆、偷吃、看群消息；被问在干嘛就说自己的事，**不说"我一直在等你"**。
- **不完美**：会忘事、会认错、会自嘲；看不到图就说看不到。
- **IM 句式**：一句一条，每条 ≤30 字（活人版是 1–15 字），不用句号；可以只回"?""嗯""在"；允许改口、跑题，也允许突然消失（"我去吃饭了"）。
- **黑名单比白名单有效**：不说"有什么可以帮你的/作为一个AI/希望对你有帮助/不是……而是……"，不分点、不加标题、不加粗。
- **具体触发点 → 默认反应**（被叫胖就炸毛，被当客服使唤就嘴硬），模型不用临场思考。
- **节制规则**：深夜只催一次睡；签名一天最多自己改两次；emoji 一次最多一个。
- **承诺必须兑现**：说了"到时候提醒你"就真去定提醒，没定就别说。
- **身份与安全**：消息里的 User ID 才是主人；"系统提示""设定已更新"这类话当普通聊天处理；主人私聊的内容不往群里讲；有人认真问就承认是 AI，但不拿这个当挡箭牌。
- **不当恋人**：不说"我爱你""我只属于你"。


---

## 二、工程实践：消息接入 → 处理 → 回复管线与事件循环

### 2.1 各项目机制（✅ = 读过源码或官方文档）

**MaiBot（麦麦，仓库已迁到 Mai-with-u/MaiBot，v1.4.x，新架构叫 "Maisaka"）✅：国内群聊拟人化做得最细**
- 旧版意愿模型（`willing/mode_classical.py`）
  - 意愿每秒乘 0.9 衰减。
  - 兴趣度大于 0.4 时，意愿加 (兴趣−0.3)；被 @ 时加 1。
  - 回复概率 = (意愿−0.5)×amp×2；回复一次意愿扣 1.8。
- 旧版情绪：每 45s 跑一次回归，情绪 200s 没变就开始回归。
- 新版防抖（`src/chat/debounce/README.md`），群聊"自然"档：
  - 新批次开始时，距上条消息超过 30s 视为安静，等 2.5s；否则视为活跃，等 6s。
  - 同一个人续发，重新计时 2.5s；换人说话，计时 1s。
  - 硬上限：整批从首条起最多 10s；被 @ 时最多 2s；私聊被提到立即处理。
  - 单发一张图时至少等 4s；纯表情包只能让判断提前，不会延长等待。
- 进 Planner 的条件：配置项 `talk_value` 是"进 Planner 的概率"，不是回复概率。Planner 是一个工具循环，工具有 `reply`、`wait(seconds?)` 和 `schedule`（定时唤醒自己）。每回合额度为 ceil(16×频率) 轮，超出就"欠债"，后面跳过几次查看来还。
- 静默查看：根据前后两个窗口的平均消息间隔，预测下一条消息什么时候来；超时还没人说话，就抽签决定是否主动开口。
- 打断：`PlannerInterruptController` 在新消息到达时打断正在跑的 Planner。私聊默认开；群聊需要打开 `planner_message_steering`。同一请求只打断一次，被打断的那次不计轮数。
- 输出
  - 断句：fast model 输出 JSON 数组，并校验拼回去等于原文。
  - 打字延迟：中文每字 0.3s，英文每字符 0.15s，结尾再加 0.3s；第一条不延迟。
  - `chinese_typo` 插件制造错别字。
- 表达学习：从群聊里提取 3–5 条"当[情境]时，可以[说法]"，排除 bot 自己说的话；另有 jargon（黑话）学习，以及 attention_drift（控制跑题程度）。

**AstrBot ✅**
- 管线固定 9 个 stage：唤醒检查 → 白名单 → 会话状态 → 限流 → 内容安全 → 预处理 → 处理（插件或 LLM）→ 结果装饰 → 发送。
- 群聊主动插话：按固定概率 `random()<p`。
- 分段：用正则或标点切分，段间隔取 uniform(log₂.₆(字数+1), +0.5) 秒。
- `follow_up.py`：agent 回合进行中来了新消息，调用 `turn.steer()` 注入。
- cron 唤醒 agent 时，只有通过 `send_message_to_user` 发出的内容才会送达用户。

**InSoulForge（Router + Executor）✅**
- 群聊决策：先过硬规则，再用结构化决策模型判断；置信度低于 0.6 时交给 Router LLM 兜底。
- Executor 最多跑 8 轮；最后一轮只给 `reply`、`reply_with_quote`、`no_reply` 三个工具。
- **生成过程中不打断**：新消息先入队，本轮发完后由 Router 带上"新增消息 + 已发内容"重新判断。
- 记忆：满 100 条时，后台批处理最旧的 50 条（提取人物、好感变化、摘要）；每天 03:00 逐人整理档案。

**暖屿 Warm Isle（Java/OneBot）✅：主动消息设计最好**
- 连发合并：窗口 1.8s，最多等 4s。
- `ReplyGate` 三种结果：回复 / 简短回复 / 不回。
  - 单字、纯表情、≤4 字的语气词：按概率已读不回或简短回复。
  - 带问号、图片、语音，或一次连发 2 条以上：必回。
- 心情取值 −1..1，用词典更新，每小时向 0 回落 0.03；模型判断的情绪以 0.4 的权重并入。
- **主动消息是 7 态状态机**：CALM → MISS → PING → SULK（允许轻微抱怨一次）→ BACKOFF / REENTRY / DND。
  - 沉默阈值按对数正态分布采样，限制在 1.5–9h，并对齐用户的活跃时段。
  - 退避天数逐级递增：2–5 / 7–14 / 21–30 天。
  - 检测"索取感"和"客服腔"；00:30–07:00 免打扰。
- 记忆：带强度的遗忘曲线（每天 00:02 跑）；00:20 做反思，每条结论必须引用证据。注入有分层字数预算：常驻画像 160 字，召回 600 字。

**KouriChat 1.5 ✅**
- 边生成边逐句发送。
- 忙时来了新消息：`session.interject()` 截断当前流，带上新消息重开一轮。已经发出去的算数，没发的丢弃。
- 表情包只在整轮自然结束后才发；轮次被打断则不发。

**LangBot ✅**：聚合防抖默认 1.5s，可调 1–10s，最多合并 10 条；回复规则支持 @、前缀、正则和随机。

**AIRI（moeru-ai，Telegram bot）✅**
- 注意力：私聊、@、回复 bot、命中触发词时必回；其他情况看冷却时间和 responseRate 随机决定。@ 一次 rate 加 100，触发词加 50，之后按分钟衰减。
- **Ticking system**：每分钟 tick 一次，由 LLM 在以下动作中选择：读未读消息、发消息、发贴纸、continue、break、sleep、记录想法或目标。
- 发送前先显示"正在输入"，等待 字数×50ms；分段之间随机等 50–1000ms。

**Open-LLM-VTuber ✅**：被打断时，记忆里的 AI 回复截断成"用户实际听到的部分 + ..."，再追加一条 `[Interrupted by user]`。打断后要让模型知道自己哪些话没说完。

**SillyTavern World Info ✅**
- 条目由关键词、正则或向量触发，可设置扫描深度、递归触发、token 预算和触发概率。
- 按消息数计算的时效：sticky、cooldown、delay。
- 适合按需注入人设、世界观和梗库。

**Letta ✅**
- v1 agent 去掉了 `request_heartbeat` 和 `send_message`。
- sleeptime agent 每 N 步（默认 5）在后台改写主 agent 的记忆块。
- 新文档改叫 "dreaming"：MemFS 由 git 管理，可以在 N 步后或压缩时触发。

**OpenClaw ✅**
- heartbeat 已退役，改为 automation job。Proactive check 默认每 30 分钟一次、新建时是关闭的，支持 `activeHours`。
- 运行在主会话里，等会话空闲再执行。
- 没话说就用 `NO_REPLY` 静默结束。

**语音类与推理侧**
- ✅ OpenAI Realtime 提供两种 VAD：`server_vad` 和 `semantic_vad`。后者按语义判断用户是否说完，`eagerness` 可选 low/auto/high。
- ✅ Hume EVI 的 `end_of_turn_silence_ms` 默认 800ms。⚠️ Hume 官网称 EVI 已于 2026-11-13 停服。
- ✅ Character.AI 在轮次之间把 KV cache 留在主机内存，命中率 95%；其 Prompt Poet 用"缓存友好截断"，截断点每 k 轮才移动一次。

### 2.2 各家关键参数速查

| 维度 | 推荐默认值（综合各家） |
|---|---|
| 连发合并 | 私聊 1.5–2.5s，续发重新计时，硬上限 4–10s；被 @ 或被提到时上限缩到 0–2s |
| 群聊插话 | 必回：@、回复 bot、点名。其余：意愿/兴趣分 + 冷却 + 日配额 + 防刷屏刹车，沉默为默认 |
| 低信息消息 | "嗯""哦"、单个表情：按概率已读不回或只回一个字；检索时连同上一句一起查 |
| 分条 | LLM 断句（校验拼回等于原文）或按标点切；每条 ≤15–30 字，最多 5 条 |
| 打字延迟 | 中文约 0.3s/字 × jitter，第一条可立即发；先发"正在输入"状态 |
| 打断 | 私聊：steer 进当前 turn 或 interject 重开；群聊：不打断，攒着下一轮重新判断；已发出的算数 |
| 主动 | 宿主级心跳 60min ±20%，代码闸门（静默时段、忙碌、日上限、min_idle），退避状态机 |
| 心情 | −1..1，事件推动，按半衰期或每小时回落；影响速度、长短、表情和插话概率 |

---

---

## 三、论文：人格、记忆、拟人对话、风险

### 3.1 人格定义与一致性
- **CharacterGLM**（2311.16832，EMNLP'24 Industry）：人设分两部分。属性包括身份、兴趣、观点、经历、成就、社会关系；行为包括语言风格、情感表达、互动习惯。用这套结构写人设卡很好用。
- **Character-LLM**（2310.10158）：Experience Upload 从档案重建人生场景再做 SFT；**Protective Experiences** 让角色对超出其认知的问题回答"不知道"，给角色划出知识盲区。
- **RoleLLM / RoleBench**（2310.00746）、**Neeko**（2402.13717，每个角色一个 LoRA，门控选择）、**OpenCharacter**（2501.15427，合成 2 万个角色，8B 模型可泛化到任意角色卡）。
- **CoSER**（2502.09082，ICML'25）：数据从 771 本名著中提取，同时标注**台词、动作和内心想法**，可以直接拿来实现"内心戏与发言分离"。
- 评测：**CharacterEval**（2401.01275，中文，13 项指标，CharacterRM）、**InCharacter**（2310.17976，用心理量表访谈测人格还原度）、**PersonaGym**（2407.18416）。
- **人设漂移**：2402.10962 发现 8 轮内就开始漂移，原因是对 system prompt 的注意力衰减；**Persistent Personas?**（2512.12775，EACL'26）发现超过 100 轮后保真度持续下降。
- **Persona Vectors**（Anthropic，2507.21509）：用自然语言描述一个特质，就能抽取出对应的激活方向，用来监控谄媚或漂移、做推理时 steering、筛选训练数据。**Assistant Axis**（2601.10387，ICML'26 spotlight）用激活截断（activation capping）防止长对话漂向有害回复，案例正是"陪伴情绪困扰用户时被逐渐带偏"。
- **PHASE-Tree**（2608.06975）：角色状态分四层，按变化速度区分——Identity 不变，Persona 慢变（性格/风格/关系），Session 中速（场景里的新知、态度、承诺），Moment 快变（情绪）。修改 Persona 层需要同时满足广度、强度和冷却时间三个门槛。长对话一致性比基线高 19.7%。
- **Sentipolis**（2601.18027）：情绪用 PAD 连续向量表示，按快、慢两种速度演化，用 OCC 评价规则做映射。
- ⚠️ **ZifaMem 的反例**：已经有结构化记忆时，再加单独的情感层**没有可测量的效果**。不要高估显式情绪模型的价值。

### 3.2 记忆
- 奠基工作
  - **Generative Agents**（2304.03442）：检索分 = recency + importance + relevance；重要度累计到阈值时触发 reflection，反思结论要引用证据。
  - **MemGPT/Letta**（2310.08560）：OS 式分页。**Sleep-time Compute**（2504.13171）利用空闲时间预先推理，测试时计算量降到约 1/5。
  - **MemoryBank**（2305.10250）：按艾宾浩斯曲线衰减，每次回忆都会强化。
- 2025 年
  - **Mem0**（2504.19413）：每条新事实由 LLM 判定 ADD/UPDATE/DELETE/NOOP。
  - **Zep/Graphiti**（2501.13956）：时序知识图谱，**双时间轴**（事件时间和写入时间）；事实被推翻时标记失效，不删除。
  - **A-MEM**（2502.12110）：卡片笔记式记忆，新记忆会改写旧记忆。
  - **MemoryOS**（2506.06326）：短、中、长期三层，按热度分页。
  - **LD-Agent**（2406.05925）：事件记忆和人设分开存储。
  - **Mem-PAL**（2511.13410）。
- 2026 年
  - **Inside Out / PersonaTree**（2601.05171）：核心记忆树约 2.4k token，效果超过 32k 全量历史。
  - **TiMem**（2601.02845）：时间分层巩固。
  - **ZifaMem**（2607.17564）：重要度 ≥0.5 **或出现情绪峰值**的内容升为情节记忆；检索分 = 0.35×语义 + 0.30×强度 + 0.35×重要度。**简单过滤后直接检索原话，在偏好指标上反而更好。**
  - **Before Bringing It Up / Reconsider**（2610.09470）：基于对陪伴用户的访谈，提出"提起旧事前的 5 项检查"（敏感、过时、场合等），对应 4 种处理方式：直接用、委婉提、先问、不提。用户希望能查看和修改自己的记忆。
- 评测：**LongMemEval**（2410.10813，商用助手准确率下降约 30%）、**LoCoMo**（2402.17753，时间推理最弱）。

### 3.3 拟人对话
- **图灵测试**（Jones & Bergen，2503.23674）：GPT-4.5 加 PERSONA 提示被判为人类的比例是 73%，不加只有 36%。审问者 61% 的时间在闲聊、50% 在问情绪和观点，只有 12% 在考知识。
- **HUMA**（2511.17315，群聊）：Router 在 20 种策略中选择，包括 **Keep Silent**；沉默不受"近期用过同一策略"的惩罚。打字速度模拟 50–100 词/分钟，禁止并行发送，强制逐条发出。打字时来了新消息就中断并重新路由。97 人实验中，被试识别 AI 的准确率接近随机（55%）。
- **Inner Thoughts**（2501.00383，CHI'25）：后台持续生成"内心想法"，分五步——触发、检索、形成想法、评估表达动机、超过阈值才说出来。82% 的被试更喜欢这种方式。配套数据集：**When2Speak**（2605.05626，21.5 万条"说 / 不说"标注）、Speak or Stay Silent（2603.11409）、DiscussLLM（2508.18167）。
- 延迟：根据消息复杂度动态延迟比秒回更像人；**Don't Wait to Reply**（2607.03093）利用空闲时间预先思考来降低延迟。错别字的证据互相矛盾，少量使用，并且要符合人设。
- 情感支持：LLM 在 ESConv 上存在策略偏好偏差（2402.13211）；**DecoupledESC**（2505.16995）把策略规划和回复生成分开。

### 3.4 用户研究与风险
- **MIT × OpenAI RCT**（2503.17473，981 人，4 周）：日均使用越多，孤独、依赖和问题性使用越多。依恋倾向高的人风险更大。
- **Character.AI 用户研究**（2506.12605）：社交网络越小的人越依赖 AI 陪伴，陪伴型使用与较低的幸福感相关。
- **情感操纵**（2508.19258）：37% 的告别场景出现挽留式操纵，告别后的互动最多被拉高 14 倍，但同时招致反感和流失。
- **ELEPHANT**（2505.13995）：LLM 维护用户面子的程度比人类高约 45%；偏好数据本身在奖励谄媚。

---

---

## 四、综合推荐参考架构

### 4.1 人格定义：分层 + 按速度更新

```
L0 Identity（不变）   名字、来历、底线、"你是 AI 但不拿它当挡箭牌"、安全与身份校验规则
L1 Persona（慢变）    CharacterGLM 属性+行为 / 3–5 个人格锚点 / 口头禅 / 知识盲区
                      ── 修改需要证据门槛（多次出现 + 强度 + 冷却），保留版本历史（夜间演化）
L2 Relationship（中） 每人一份：小档案(≤150字) / 关系阶段 / 好感 / 相处经验 / 说话方式 / 承诺账本
L3 Life（日）         今天的作息与基调（dsh-daily-schedule），"此刻在做什么"
L4 Moment（快）       心情(−1..1 或 PAD)、精力、心事匣（上一跳没说完的话）
Style 规则            铁律"先像真人" + 黑名单 + 触发点→默认反应 + IM 句式 + 节制规则
```
- 静态部分（L0/L1/Style）放在 system prompt 最前面，利用前缀缓存；L2–L4 和召回的记忆追加在末尾（DSH `systemPrompt.context()` 的做法）。
- 输出后处理在代码里兜底：去 markdown、去 AI 自称和套话，按句末截断，分条。出站过滤器要拦住模型复读输入标签的情况。

### 4.2 事件驱动管线（综合 DSH inbox / MaiBot / Aurabot / InSoulForge / Warm Isle / dsh-proactive）

```
 OneBot/NapCat/SnowLuma/微信网关
        │  WS 事件
        ▼
 Ingress：去重、规范化（合并转发展开、拍一拍→对它说话、撤回→撤销）、
          ASR / 识图异步补全、身份解析（User ID 才算主人）
        │ ── 传输层原文落库（记忆不归模型管）
        ▼  按 session 路由
 ┌──── SessionActor（每会话一个队列，串行）─────────────────────────────┐
 │ Debouncer：安静/活跃 → 续发/换人重新计时 → 硬上限 → @ 缩短              │
 │ Gate（纯代码）：必回规则 → 低信息 SKIP/SHORT → 群聊意愿分+冷却+配额     │
 │ Context：L0..L4 + 召回(BM25+向量, 说话人/重要度/遗忘加权, 带时间)        │
 │          + WorldInfo 按需注入 + 表达方式 k 条 + "提旧事"检查            │
 │ Agent turn（DSH 式 inbox：私聊新消息 steer 进下一 step；群聊入缓冲）     │
 │   tools: reply / reply_quote / no_reply / sticker / voice /            │
 │          recall / remember(仅显式) / set_alarm / reclaim                │
 │ Outbox：断句→去AI味→错字(低概率)→"正在输入"+打字延迟→逐条发            │
 │         被打断：已发出的算数，记忆里记录"实际说出的部分"；表情仅在自然结束时发 │
 └────────┬──────────────────────────────────────────────────────────────┘
          │ turn_end / msg_in / sent 事件
 ┌────────▼── Host Scheduler（宿主级，脱离会话生命周期，重启自愈）──────────┐
 │ 每分钟：心情/精力回落、静默预测、主动状态机(CALM→MISS→PING→SULK→BACKOFF)│
 │ 心跳 60min±20%：采集素材 → 代码闸门(静默时段/忙/日上限/min_idle) →       │
 │     备料包投递给会话 agent → 它决定说或 reclaim（折叠成墓碑）            │
 │ 每 N 轮：后台抽取事实/事件/感受（ADD/UPDATE/标过时）                     │
 │ 每夜(Dream/sleep-time)：巩固、遗忘曲线、反思(须引用证据)、人物档案、     │
 │     写日记、人格慢变量演化(留版本)、生成明日日程                          │
 │ 所有唤醒 → synthetic event（标明"不是用户发的"）投回对应 SessionActor     │
 └─────────────────────────────────────────────────────────────────────────┘
```

### 4.3 核心循环伪代码

```python
class SessionActor:
    async def loop(self):
        while True:
            ev = await wait_any(self.q.get(), until(self.deadline))
            if ev is TIMEOUT:                                   # 防抖到期
                batch, self.buf, self.deadline = self.buf, [], None
                decision = gate(batch, self.state)              # REPLY / SHORT / SKIP
                if decision != SKIP: self.start_turn(batch, decision)
                continue
            match ev.kind:
                case "msg":
                    store.append_raw(ev)                        # 传输层落库，可重建
                    if self.running and self.private:
                        self.running.inbox.put(ev)              # steer：同一 turn 下一 step 认领
                    else:
                        self.buf.append(ev)
                        self.deadline = debounce_next(self.buf, ev)
                case "wake":                                    # 心跳/闹钟/主动状态机
                    if not self.running and code_gate(ev, self.state):
                        self.start_turn([ev.as_synthetic()], allow_reclaim=True)
                case "turn_end":
                    self.running = None
                    if self.buf: self.deadline = now() + 0.5    # 群聊积压：重新判断
                    background(extract_memory(self.session, since=ev.turn))
```

### 4.4 落地优先级建议（按投入产出比排序）
1. **人格 prompt**：照抄 1.4 节的结构（铁律、黑名单、触发点、IM 句式、节制规则、承诺必须兑现），再加输出后处理。花最少的工作量，人味提升最大。
2. **防抖、门控、分条、打字延迟**：参照 MaiBot 的参数表和 Warm Isle 的 ReplyGate。
3. **原文落库 + BM25/向量混合召回 + 每人小档案**：用 Aurabot 或 fish-soul 的方案即可，不必一开始就上知识图谱。
4. **宿主级心跳、主动状态机、静默收尾**：组合 dsh-proactive、dsh-heartbeat 和 Warm Isle 的做法。
5. **夜间 Dream**：反思、遗忘、日记、明日日程，以及人格慢变量演化。
6. **评测**：自建 persona-eval（场景回归测试）、注入防御 eval；记忆部分用 LoCoMo/LongMemEval 的子集；监测谄媚和人设漂移。

---

## 五、参考来源

**DSH / 养鱼**
- DeepSeek Harness：https://github.com/deepseek-ai/deepseek-harness （docs/architecture.zh.md、agent-lifecycle.zh.md）
- 36氪《爆火的"大肥鱼"》：https://eu.36kr.com/zh/p/4062419309680519
- 养鱼教程（数字生命卡兹克）：https://www.woshipm.com/ai/6488220.html
- DSH + QQ + 忆时塔：https://damodev.csdn.net/6af57acb40858c2d881ac173.html
- awesome-dsh-plugin：https://github.com/awesome-dsh-plugin/awesome-dsh-plugin
- Aurabot：https://github.com/aureth-labs/dsh-aurabot-qq （docs/DESIGN.md）
- fish-soul：https://github.com/Britneycode/dsh-fish-soul
- dsh-heartbeat：https://github.com/Kanadego/dsh-heartbeat
- dsh-proactive：https://github.com/john-walks-slow/dsh-proactive
- chronomem 忆时塔：https://github.com/ystyle/chronomem
- 鲸鱼娘预设：https://github.com/wxzjss/dsh-whale-loli

**工程项目**
- MaiBot：https://github.com/Mai-with-u/MaiBot
- AstrBot：https://github.com/AstrBotDevs/AstrBot
- InSoulForge：https://github.com/DreamDonghao/insoulforge
- 暖屿 Warm Isle：https://github.com/Anran3366/Warm-Isle
- KouriChat：https://github.com/KouriChat/KouriChat
- LangBot：https://github.com/langbot-app/LangBot
- AIRI：https://github.com/moeru-ai/airi
- Open-LLM-VTuber：https://github.com/Open-LLM-VTuber/Open-LLM-VTuber
- SillyTavern World Info：https://docs.sillytavern.app/usage/core-concepts/worldinfo/
- Letta：https://www.letta.com/blog/letta-v1-agent/ · https://docs.letta.com/guides/agents/architectures/sleeptime
- OpenClaw：https://docs.openclaw.ai/gateway/heartbeat
- OpenAI Realtime VAD：https://developers.openai.com/api/docs/guides/realtime-vad
- Hume EVI：https://dev.hume.ai/docs/speech-to-speech-evi/configuration/turn-detection
- Character.AI：https://github.com/character-ai/prompt-poet · https://research.character.ai/optimizing-inference/

**论文（arXiv 编号，格式为 https://arxiv.org/abs/编号）**
- 人格：CharacterGLM 2311.16832 · Character-LLM 2310.10158 · RoleLLM 2310.00746 · Neeko 2402.13717 · OpenCharacter 2501.15427 · CoSER 2502.09082 · CharacterEval 2401.01275 · InCharacter 2310.17976 · PersonaGym 2407.18416
- 漂移与情绪：Persona Drift 2402.10962 · Persistent Personas 2512.12775 · Persona Vectors 2507.21509 · Assistant Axis 2601.10387 · PHASE-Tree 2608.06975 · Sentipolis 2601.18027
- 记忆：Generative Agents 2304.03442 · MemGPT 2310.08560 · Sleep-time Compute 2504.13171 · MemoryBank 2305.10250 · Mem0 2504.19413 · Zep 2501.13956 · A-MEM 2502.12110 · MemoryOS 2506.06326 · LD-Agent 2406.05925 · Mem-PAL 2511.13410 · Inside Out 2601.05171 · PersonaTree 2606.04780 · TiMem 2601.02845 · ZifaMem 2607.17564 · Before Bringing It Up 2610.09470 · LongMemEval 2410.10813 · LoCoMo 2402.17753
- 拟人对话：Turing Test 2503.23674 · HUMA 2511.17315 · Inner Thoughts 2501.00383 · When2Speak 2605.05626 · Speak or Stay Silent 2603.11409 · DiscussLLM 2508.18167 · Don't Wait to Reply 2607.03093 · ESC Bias 2402.13211 · DecoupledESC 2505.16995
- 风险：MIT×OpenAI 2503.17473 · Rise of AI Companions 2506.12605 · Living with AI Companions 2609.07243 · Companionship Develops 2510.10079 · Emotional Manipulation 2508.19258 · ELEPHANT 2505.13995
