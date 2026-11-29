# Twin 实现进度

运行命令、配置、论文对应的决策机制和插件接口见 [README](README.md)。

## 2026-11-28 傍晚：不硬编码，交给模型；浏览器借 Firefox 登录、按 browser-use 的方式一步步操作（Claude）

- **主循环回复路径不再有硬编码的删除和匹配**：去掉了去括号、AI 腔黑名单检查和重写、占位符过滤、防复读、`verbatim()` 数字/代码判断、`bubbles()` 的套话表/引号/句号/条数截断、猫娘出戏话正则。写回复的输出只按“一行一条消息”切（代码块整块一条）。怎么说话全在提示词里：`focus/humanize.py` 的 `CHAT_RULES`（只提醒），括号动作“演的时候才用”，规划器备好的原文（`content`）交给写回复的模型自己决定要不要原样放。之前去括号把“O(n log n)”删成“O”，就是这类硬编码的问题。
- **判断都变成主 agent 的工具**：`cat_mode`（开/关猫娘，focus 模式下 hub 不再按关键词识别）、`feel`（心情和对某人的好感变化，取代“可爱/滚”词表）、`remember`（说过的关于自己的事、要紧的事，自己给 importance；取代“晚点发你/我刚…”正则和按关键词打的重要度）。提到以前的事不再按“上次/还记得”自动翻记忆，用 `recall`；“对方要图”不再按关键词提示，用画图工具；防刷屏不截断，状态里给出“最近 5 分钟你发了几条、别人发了几条”。
- **离谱网页**：不再用正则判断，工具说明里让模型自己判断，像 AI 编的、标题党就吐槽，有意思就 note_knowledge。
- **搜索**：`tools/search.py` 只合并各家结果（去掉完全相同的网址），不打分、不过滤、不自动打开；模型看标题摘要自己决定 web_lookup / browse 哪个。
- **浏览器**：容器模式下全进程共用一个长期的浏览器上下文（不再每次重连），`[exploration] firefox_cookies = true` 时把主人 Firefox（自动选最近在用的 profile）的 cookie 加进去，cookie 文件变了一分钟内跟上；语言改成 zh-CN。
- **browse 工具**（照 browser-use）：同一轮里页面保持打开；每步返回网址、上下还有几屏、可点/可填元素编号 `[i]`、当前位置附近正文；动作 open / click / type（可回车）/ select / scroll / back / extract（整页全文交给模型按目标摘）。点开新标签会跟过去。每次 browse 给主循环多一轮（最多 +12）。规划仍在主循环里，不是第二个大脑。

## 2026-11-28 下午：修某个私聊里“不说话只发图”、被打断改写、记忆块、按意思回想（Claude）

- **那个私聊的根因**：`replyer.py` 里网页原文变量 `source` 被知识列表循环里的同名字符串覆盖，只要知识检索命中带来源的条目，嘴就报 `TypeError`。改名为 `page`/`origin`。连带修了：内部报错按工具计数（同一工具连崩两次就停，不再按参数不同重试满 8 轮）；`send_meme` 30 分钟内不重复发同一张、最近连着只发图就拒绝再发图；嘴写出 `[图片]` 这类占位符会被丢掉；嘴写空了就用规划器自己写的那句（`content`）；不在猫娘模式时去掉括号动作描写，给嘴看的对话里我的旧话也去掉。
- **被打断改写**（`[mind] rewrite_on_interrupt`，参考 HUMA）：写回复时对方又发了消息，不再扔掉草稿，而是把新消息交给嘴一起接住、改写一次后直接发；第一条气泡要发时被打断也一样。之后再有新消息就照发。
- **记忆块**（Letta 的 sleep-time agent，放进单循环）：`focus_blocks` 表存“对某个人 / 某个群的规矩”和“我自己的说话规矩”。空闲 `consolidate_idle_minutes`（默认 4 分钟）后整理最近有新消息的聊天，把对方明确提出、长期有效的要求写成规矩（角色扮演里的设定不记，自己的规矩只听主人的）。规划器可以用 `edit_memory` 当场记/删；嘴和人物块都会带上。主人可在 `GET/POST /api/memory_blocks` 查看和改，主人改过的条目整理时不会删。
- **面板切模型**：`llm.focus_backend` / `focus_effort` / `writer_backend` 保存后由 `FocusLoop.reload_models()` 换掉计量包装里的后端，不用重启；控制台「现在各处用的模型」卡片有一键切换。
- **按意思回想**（`[mind] embeddings`、`embed_model`）：本地 fastembed + `BAAI/bge-small-zh-v1.5`（ONNX，模型缓存在 `data/models`），向量存 `focus_vectors`。记忆检索、主动想起、个人知识都取字面重合和语义相近两者中更强的那个。模型在后台线程加载；没加载好或关掉时和原来一样只用字面匹配。onnxruntime 默认每个物理核一个线程，并且空闲时一直空转（14 核机器上桥空闲也占 500% CPU）；`embed.py` 关掉空转并限 4 线程，空闲约 2%。
- **发之前看一眼**（`rewrite_on_interrupt`）：写回复期间聊天里来了新消息（不管谁发的），不再直接拦下、把错误甩回主循环。writer 会同时看到新消息和原本要发的草稿，由它自己判断：照发、顺着改，或者不发（比如别人已经答了）。每条回复只看这一次，看完就发，后面再来的消息不会再拦。多气泡回复发出第一个以后，剩下的不再做新鲜度检查（之前群里一热闹，第二个气泡经常被截断）。微信那边提示有新消息、但本地还没读到时，先等 1.5 秒再看。
- **表情包库**（`focus/emoji.py` 的 `Shelf`，表 `meme_shelf`）：只从聊天里进货，不从网上搜（网上搜来的图可能很奇怪）。来源有三种：所有聊天里别人发过的表情（每分钟按 rowid 增量收进来，记录见过几次、在哪些群出现过）；`save_meme` 收藏的表情或群里的图，带自己写的用法备注，私聊照片不收；`draw_meme` 自己画的图。找图按意思找（本地向量 kind=`meme`），向量没加载时退回字面匹配。状态里列出最贴当前话题的 8 张及编号；`send_meme(id|query)`、reply 的 `attach_emoji`（编号或描述）都从这个库里取，同一张 6 小时内不会被自动挑中。提示词鼓励多发表情，但群里仍然只在和自己有关时才出手。
- **消息排队**：主循环想事情（多轮工具调用）的中途，这个聊天来的新消息不再插进来，也不会再附一句"有新消息，请重新思考"，而是留在 `pending` 里排队。状态里只显示"又来了 N 条，还没点开看"。要发言时，按上一条的方式看一眼；这一轮做完后，队列里剩下的消息按顺序作为下一轮的输入。
- **之前 review 的问题**：`consecutive_waits` 现在真的会累加；睡着时有内部念头不再空转卡死；重启后把 30 分钟内没人看过的消息放回主循环队列，`twin.sh stop` 也会等主循环这轮说完；私聊片段不进折叠摘要；猫娘模式在主循环里也按 `cat_mode_idle_hours` 结束；`send_image` 不转别人私聊里的图；`MeteredLLM` 底层不支持看图时退回纯文字；身份规则按实际模型说 GPT / DeepSeek。

## 2026-11-26 晚，注意力循环和人格记忆

- 桌面通知模式已接入 Hub。私聊接管提示先于作息等待；无人决定时，按会话合批，在多个到期会话之间选一个先处理。选择超时会使用本地优先级。未处理的等待队列存 SQLite。真实通知无法提供微信内部的已读或本人从手机发出的回复。
- 通知标题唯一匹配时使用该会话记忆。重名、新标题的每条通知各自隔离，只在用户明确要求时生成草稿。通知来源的草稿可以复制到微信，实时外发由原有的原生通道提供。
- 用本地 56 个会话的 513 条本人文字重新生成并应用 persona，气泡中位 6 字，57% 的发言分多条。旧机器人的文字不进入风格统计和关系反思。近期窗口之外的同会话原话可以按话题召回，带消息 ID 与日期。对方发来的新消息也会触发关系摘要更新。
- 使用实际桌面横幅“人呢”在独立数据库回放，验证接管提示、DeepSeek 决策、预览和决策记录。另取 8 段本人有回复的私聊和 2 段之后六小时内无可见回复的私聊，用该时刻之前的数据重建 persona 后回放。分别得到 8 条有草稿的回合、2 条保持安静的回合。后者只表示现有记录里的间隔。
- 本机运行的是通知预览桥接和 Open WebUI。启动方式、来源选择与覆盖范围见 README 中“从微信桌面通知收件”。

当前版本已接通每会话事件循环、可替换模型和通道、Telegram 用户会话、控制台、动作选择、按本人历史检索、浏览器和 Python 工具、兴趣心跳。微信侧现在有两条路：已有 JSONL 导入，以及本机微信 4.1.13.29 的后台原生控制（会话库轮询 + 原生消息模型读取 + 客户端自己的发送按钮）。聊天前端已换成开源项目 Open WebUI，Twin 通过 OpenAI 兼容桥接入；每一轮的完整决策链（场景、prompt、原始输出、候选、表达、发送）写进 `traces`，Open WebUI 的 Thought 面板和旧观察台都能展开。`twin wechat-style` 会采样本人消息、生成 persona 并写回 `config.toml`。默认模型是 OpenCode 同款 DeepSeek V4.1 Flash（`reasoning_effort=none`，单次约 0.5s）。

**最新交接和计划**：完整需求、已完成、运行状态、全量 fork Open WebUI 方案见 [docs/HANDOFF-2026-11-26.md](docs/HANDOFF-2026-11-26.md)；群聊动态相关性、接管状态机和分阶段计划见 [docs/PLAN-twin-ui.md](docs/PLAN-twin-ui.md)。本轮已实现群聊 relevance、TakeoverGate 核心、`/open` 免密码入口，`pytest` 39 passed；Open WebUI 源码已浅克隆在 `~/Documents/ddd/open-webui`，尚未改源码/构建。

## 2026-11-28 早上：主循环走 ChatGPT 订阅、空闲自己上网、兴趣自己长（Claude）

- **`llm/codex_http.py`**：读取 `~/.codex/auth.json`（Codex CLI 的登录），直接 HTTP 调 `chatgpt.com/backend-api/codex/responses`，做法参考 opencode-openai-codex-auth 和 ChatMock。请求固定带 `store=false`、`stream=true`，并用 `prompt_cache_key` 做缓存。Chat Completions 格式的消息和工具会被转成 Responses 格式（system → instructions，tool → function_call_output）。令牌快过期或调用返回 401 时，先重读 auth.json（CLI 可能已经刷新过），再自己刷新（表单 POST 到 auth.openai.com），写回时加文件锁、原子替换，不会把 CLI 的登录挤掉。这个接口不是公开 API，随时可能变，所以始终保留后备。
- **配置**：`[llm] focus_backend = "codex_http"`、`focus_model`。主循环（思考 + 写手）走 `FallbackLLM([codex_http, deepseek])`。设置页里可以改，改完要重启。sandbox-agent 现在用 `gpt-6-luna`：完整一轮约 5 秒（DeepSeek 约 2.5 秒），思考时间会从发消息前的模拟回复延迟里扣掉。账号可用模型从 `GET /backend-api/codex/models` 查；`gpt-5.4-mini` 不支持 ChatGPT 账号。原来每天约 0.65 美元的 DeepSeek 用量会降到只剩后备调用。
- **说话换回 DeepSeek**：主人觉得 GPT 写出来的话太蠢。`[llm] writer_backend = "deepseek"` 让写手（`loop.writer`，用量记为 kind=writer）用 deepseek-flash，后备是 GPT。思考（planner、折叠、反思）、话题（日常、主动找人、空闲阅读）、画图仍走 GPT 订阅。
- **画图也走 HTTP**：`codex_http.generate_image()` 用 Responses 自带的 `image_generation` 工具，约 20 秒出一张 PNG（原来起 `codex exec` 进程最多要等 145 秒）。画自己时把参考图作为 input_image 一起发。失败再退回命令行（`_generate_cli`）。
- **表情包库合并**：`send_meme` 先从自己画过的图（`focus_memes`，draw_meme 画完自动入库）里找；找不到就去收藏的表情里找，也就是别人发过、带视觉描述、存在本地的表情（`emoji.pick`）。同一张收藏的表情 6 小时内不重复发。状态里同时列出画过的和最近收藏的几张。
- **`[llm] backend = "codex_http"`**（sandbox-agent）：其余调用（日常选活动、主动找人、反思等）也不再每次起 codex 进程，后备是 DeepSeek。
- **wait 死循环**：Codex 的模型会顺手把 `seconds` 填成 5，导致每 5 秒空转一次。现在连续 3 次定时等待就结束本轮；没打开聊天时最少等 60 秒。
- **空闲阅读**：日常选到上网、做科研、刷手机时调用 `focus.leisure()`，变成主循环里的一个念头，自己决定看新闻、查聊天里好奇的事、翻群，或者干脆不看。每天最多 12 次，间隔至少 25 分钟。主循环里成功的 web_search / web_lookup 会存进 `findings`，并在思路流里记一笔“自己上网看了…”，之后主动分享时能用上。
- **兴趣和自我认识自己长**：写完日记后的 `_update_self` 改成一次输出 JSON（`self_now`、`interests`、`traits`）。兴趣（`focus_memory kind=interest`）每次最多换掉一半；配置里的 interests 只当种子，`agent.topics()` 和 tail 都把学到的兴趣排在前面。traits 是“我发现自己…”这类认识，最多留 12 条，显示在上下文里。配置里的 persona 仍然是不变的核心。这几类记录不参与“想起来的事”的检索。

## 2026-11-28 清晨：主动说话、不回复、日常联动、好感基线（Claude）

- **主人好感满格**：`Memory(bonds=...)`，每个人有关系基线（`owner_ids` = 1.0）。好感偏离基线后会慢慢回到基线；基线 ≥ 0.9 的人好感不会低于基线。原来的做法是衰减回 0，主人曾掉到 -0.37。
- **主动说话**：`initiative._candidates` 在 agent 自己的号上（设了 `self_identity`）把 by_agent 消息也算作自己聊过的，主人排第一。原来只认主人亲手发的消息，小号上候选人永远是空的。在 focus 模式下，“想一想要不要找人”至少隔 40 分钟，不占每天的额度；只有主循环真的先开口（`spoke_first`：对方 30 分钟内没说话）才记一次 `proactive_sent`。
- **不回复**：之前同一轮里因为“对方又说话了”可以连丢 8 次草稿。现在每轮每个聊天最多丢一次，第二次照发（trace `stale_sent_anyway`）。发出第一条后，后面拆开的几条也发完。微信通道的新鲜度检查改用“我实际看到的最新一条”（`seen_target`），不再用被回复的那条消息。
- **日常 ↔ 主循环**：聊天时调用 `life.engaged()`，状态显示“被消息叫起来，正在和谁聊”。连续聊 10 分钟以上，安静 6 分钟后 `life.quiet()` 会 poke，提前重新选活动（选的时候带上 `just_chatted`）。换活动时调用 `focus.activity_changed()`，按结构化条件检索未完成的意图。在忙别的事时，看消息会晚一点（`LOOK_DELAY`：10–60 秒）。
- **过度自信**：reply 增加 `certainty` 参数（sure / think_so / unsure / no_idea），写手用真人口气表达，不写成免责声明。本轮用过 web_search / web_lookup 的话，sure 自动降成 think_so。
- **写手太单调**：非回答类行为（拒绝、调侃、反应……）原来看不到聊天内容，所以只能写出“不接”这种话。现在写手能看到最近 6 条，外加“你刚说过的（别复读）”。
- Open WebUI 的 `### Task:` 后台任务（标题、标签、后续建议）直接返回 `{}`，不进主循环。
- persona（sandbox-agent）：跟中国政治沾边的任何东西都像普通人一样不懂、有点怕，用自己当下的话反应；不拒绝、不表态。提示词里不写示例台词，也不列话题清单。
- 测试 230 passed；4 个已有失败与本次无关：`test_cat_mode_ignores_group...`，群聊猫娘规则早先已改；`test_send_image` 3 个，画图冷却默认值改成 0 之后测试没跟着改。

## 2026-11-28 凌晨：主循环重做——一个人、一份上下文（Claude）

需求汇总在 [docs/REQUIREMENTS-2026-11-28.md](docs/REQUIREMENTS-2026-11-28.md)，方案在 [docs/PLAN-context-rework.md](docs/PLAN-context-rework.md)。

**新主循环** `src/twin/focus/`，由 `[agent] loop = "focus"` 开启（小号已开；删掉这一行就回到旧流程）。按一个人收到消息时的过程来做：
1. 注意到：MaiBot 的按聊天防抖（安静开批、活跃开批、同人续发、换人、裸图、@ 上限），不调用模型。
2. 选聊天：一次只开一个聊天，私聊和 @ 我的优先，其余的作为通知横幅。
3. 看和想：用一份分模块的上下文，调用一次 planner（deepseek-flash 原生工具调用），用了工具才会有第二轮。
4. 说：replyer 只看目标聊天的对话，加上 planner 的局面分析、篇幅要求和本人原话示例，调用一次。
5. 发之前瞄一眼：这期间对方说了新话，草稿就不发，新消息并入后重新想（不打断正在进行的调用）。
6. 放下手机：这一轮的思考和工具结果压成一条经历和若干事实。

**上下文只有一份，按模块各自管理**（`focus/context.py`）：
- 设定：系统提示，固定不变，只出现一次。
- 人物：当前聊天的人的印象和小档案，换聊天时换掉。
- 想起来的事：长期记忆里自动浮现的条目。
- 知道的事实：按相关度取，有预算上限。
- 之前发生了什么：经历加五栏摘要，五栏折叠沿用 MaiBot 的 compaction。
- 屏幕：当前聊天的原文，以消息库为准。
- 这一轮在想、在做的：思考和工具调用过程。
- 此刻：时间、在干嘛、心情、待办、横幅。

旧流程每轮调用 4 次模型（决策、表达、自审、口吻），每次都带一遍 persona；现在每轮 1 次思考加 1 次说话。

**记忆**（`focus/memory.py`）：
- 长期记忆流：经历、事实、日记，带重要度。
- 不自觉的回忆：按相关度、新近度、重要度打分；被想起过的条目遗忘得更慢。
- 主动回忆：`recall` 工具。
- 人物小档案：后台更新，有节流。
- 心情：有半衰期。
- 空闲时写日记。

**工具**：
- reply（附带局面分析、篇幅、可选原样内容、表情包）、wait
- chat_history、open_chat、list_chats、search_messages
- web_search：涉及事实先简单查一下。
- web_lookup：浏览器读原文。
- python、pip_install、python_reset：venv 沙盒，只装 wheel，只有装包这一步联网。
- draw_meme：限额照旧。
- note_todo、done_todo、tell_owner

主动找人、life、owner 点“叫醒”或“参与讨论”都作为内部事件进入同一个循环。

**观测**：
- 接管台新增“主循环”页：左边是实时事件，右边是当前上下文的各个模块、人物小档案和长期记忆。
- 接口：`/api/focus/state`、`/api/brain/timeline`。
- 决策链能展开 planner 的完整输入输出和 replyer 的输出。

**其他这一轮**：
- 看图：主模型是 codex 时也会生成图片描述，codex 失败时用 DeepSeek。
- 表情走 CDN 下载。
- 文字回执不再沾上目标消息的图。
- 不再用 systemd，改成 `scripts/agent.sh`。
- MaiBot 源码在 `~/Documents/ddd/MaiBot`（`twin` 分支）作参考，不再单独运行。

## 2026-11-27 21:xx：接管台显示图片、图片晚到会补读、表情缓存密钥追踪（Claude）

- **更早的聊天记录**：库里只有 bridge 见过的消息（每次启动对每个聊天镜像一次微信已加载的最多 200 条），所以接管台往上翻到头就停了（信息茅房只有 50 条）。现在：接管台消息列表顶部“从微信同步更早的消息”（`POST /api/sync_history`，`WeChat.sync_loaded`）把微信当前已加载的全部消息（上限 5000）里库里没有的旧消息补进来，游标之后的仍交给实时轮询；“显示更早”/滚到顶自动多取已存的（`/api/chat` 上限 500→5000）。用法：先在微信里把这个聊天往上翻，再点同步。完整历史仍要 `message_0.db` 的密钥（目前只有 session/contact 两把）。
- `scripts/twin.sh` 自己把 `~/.local/bin` 加进 PATH（以前从非登录 shell 调用会“open-webui 没装”而跳过控制台）。
- **接管台直接显示图片**：桥接新增 `GET /api/media/{md5}[_t|_v].jpg`（只读 `data/media`，文件名白名单）；前端 `ChatPanel` 有 `media` 时显示图（点开放大），模型看图得到的描述作为小字说明；文件不在则退回文字。
- **图片晚到不再丢**：朱思睿 21:05 的第二张图（id 657）入库时没图没字。原因是那一刻没取到图片密钥（kvcomm 的 key 文件每小时换名），而且原图 21:07 才下完。现在没取到/只有缩略图时，后台在 10s/30s/90s/5min/15min 再读，读到就看图、更新库里那条（`Store.update_media`）、引用索引；取不到密钥的冷却 60s→5s。657 已手动补上。`pytest` 146 passed。
- **表情缓存（`cache/*/Emoticon`）新发现**：是整文件 AES，长度 = 原文件补齐到 16（`408ee0…` 原 76628 → 76640）；1823 个文件里 606 个第一个密文块相同，说明是一把全局密钥、确定性加密（多半是 PNG 固定的 16 字节头）。用“第 2 块解密后异或第 1 块应是 IHDR”这个不依赖 IV 的校验，重扫全部内存：原始窗口、按 32 位字倒序、以及把解密轮密钥倒推回原密钥，AES-128/256，ECB/CBC 都没命中——密钥只在解密时临时算出。下一步是 gdb 陷阱（`openat` 含 `Emoticon` → `read` 的缓冲区 → 硬件读断点），抓解密函数和它的密钥参数；陷阱脚本 `scripts/re/emoticon_trap.{py,gdb}`（内存扫描器 `emoticon_keyscan.c`）已验证可挂可脱，但要在 bridge 不发消息时跑（两边都要 ptrace），而且要微信去读一张这次启动后还没显示过的表情。

## 2026-11-27 夜：后台发图片、引用按 svrid 对回原消息、表情不再默认下载（Claude）

**发图片（已在 桐 上实发两次成功）**：
- 输入框类层级（元对象信息，只调 `metaObject()` 读出）：`QTextEdit → mmui::XTextEdit → VoiceInputField → ChatInputField`；聊天视图 `mmui::ChatInputView` 有 `OnSend / Send(SendActionType) / InsertMessage / SetReferMessage` 等槽；输入框还有 `SendEmoticon(kernel::EmoticonDataInfoPtr)`。原来的 `0x9FB9F80` 是 `QTextEdit::qt_static_metacall`（类内序号：16 setPlainText、28 insertHtml；属性 8 html、9 plainText）。
- `insertHtml('<img src=file://…>')` 会插进 Qt 原生图片，按钮也会亮，但点发送后微信直接丢掉、什么都不发（它不认这种对象）。
- 能用的办法和真人粘贴/拖文件一样：在进程里造 `QMimeData`（构造 `0xA4F5630`，vtable `0xAAE8650`，靠 RTTI `9QMimeData` 和写 vtable 的代码找到），`setData("text/uri-list", "file:///…")`（`0xA4F63E0`，开头比较 Latin-1 `"text/uri-list"`），用虚函数 `hasFormat` 验证，再调输入框重写的 `insertFromMimeData`（vtable 第 61 项 `0x4971CF0`，交给 +0x288 的处理对象），最后 `deleteLater` 释放。微信在下一轮事件循环里生成它自己的图片对象（plainText 是一个 U+FFFC，HTML 里没有 `<img>`），发送按钮亮起，再点它自己的发送按钮。回读到 type 3 的本人消息才算成功。
- 图片先复制到 `xwechat_files/twin-outbox/<md5>.<ext>`（微信沙箱里同路径可见）。实测：首张测试图解密回来 360×200 与原图一致；正式路径 `WeChat.send_image` 0.8 秒发出并确认。
- 接入：`WeChatNative.send_image`、`WeChat.send_image`、`Hub.deliver_image`（预览模式只记一条 kind=image 的预览，批准后才发；图片预览不能改成文字）、`Hub.image_as_owner` + `POST /api/send_image {channel, chat, path}`（主人自己发，算本人消息）。agent 还没有发图片的工具：素材从哪来待定。

**引用**：
- 行的 `+0x1B0` 是服务器消息 ID，refermsg 的 `<svrid>` 指向它。通道把见过的非文本消息（语音转写、图片/表情/视频描述、聊天记录）按 svrid 记住，引用时把 `[语音]` 这类占位换成原内容；找不到就保留引用自带的内容。uuid 关联保留作重启后的后备。
- 在 40 个会话已加载的消息里统计引用：引用文字 21、引用 appmsg 6（取标题/嵌套引用的回复）、引用图片 7（都带 uuid）；引用本人的话 `reply_to_me` 正确。桐 的“这个图”→ 图片描述，“这个消息”→ 被引用的“这个图”。

**表情不再默认从服务器下载**（用户要求尽量从本地/界面取）：
- 本地缓存 `cache/*/Emoticon/xx/<md5>`（以及 `business/emoticon/Persist|Thumb`）是整文件加密（长度是 16 的倍数，没有 V2 头）。试过：图片密钥 ECB/CBC、XML 里的 aeskey、md5/wxid 派生的几种、内存里 14064 个十六进制/字母数字串、529 万个高熵 16 字节窗口（ECB 和 CBC iv=key），都解不出图片头。
- 原始文件字节不在内存里（按 XML 的 len + md5 扫过 0.8 GB）；内存里的 wxgf 缓冲区是聊天大图，不是表情。表情显示时已被 Skia 解成像素，按像素认不出是哪个。
- 结论：现在只能 CDN。`[wechat] sticker_download` 默认 false：只用 `data/media` 里已有的，否则显示 `[表情]`（有官方配字就显示配字）。还没试的路：逆向缓存的解密函数（从读 Emoticon 目录的代码找）、或从窗口截图里裁出表情。

## 2026-11-27 晚：微信图片、表情包、语音、聊天记录（Claude）

原生层（同一层：读消息模型的行，只读内存）：
- 以前只收 vtable 为 TEXT_ROW 的行，图片/表情/语音/视频/大部分 appmsg 被跳过。实际是各类型各自一个 vtable，但共用基类布局（`+0x194` local_id、`+0x1C0` 毫秒时间、`+0x130/+0x160` 发送者）。现在按结构收：`+0x128` 的类型（低 16 位）在已知集合里、时间戳合理、发送者字符串可读。日期分隔行（vtable `0xA75F920`）自然被排除。
- 各类型字段（4.1.13.29 实测）：图片 `+0x2A8` 文件 md5；视频 `+0x2C0` md5；语音 `+0x228` 是微信自带的转文字；表情 `*(row+0x358)+0x130` 是完整 `<emoji>` XML；appmsg（聊天记录 19、文件 6、链接 4/5、拍一拍 62、视频号 51、转账 2000…）的 XML 在 `+0x1D8`；媒体行 `+0x1F0` msgsource 里的 uuid 与引用（refermsg）里的 uuid 一致，用来把“引用图片”和那张图的描述对上（引用里的 md5 是 CDN 的，和本地文件不一样）。
- 图片 `.dat` 是 V2 容器：15 字节头（magic、aes_len、xor_len），前 1KB AES-128-ECB（PKCS#7），中间明文，尾部单字节 XOR。密钥不用扫内存：`kvcomm/key_<code>_*` 文件名里的 code，`xor = code & 0xFF`，`aes = md5(f"{code}{wxid}")[:16]`，先拿真实缩略图验证再用。
- 表情本地缓存（`cache/*/Emoticon/`）是另一种加密，没逆；改用 XML 里的 `cdnurl`（客户端自己用的地址，无鉴权，返回原文件，按 md5 校验）。
- 代码：`channels/wechat_media.py`（解密、下载、动图拼帧、视频取帧）、`vision.py`（DeepSeek 看图，`reasoning_effort=none`，按 md5 缓存）、`events.Message.render()`（`[图片：…]`、`[语音] …`），`Message` 新增 `media`（本地 jpg 路径）。
- 会话行比消息模型早到时：已知类型重试 6 轮再推进游标（以前非文本直接推进，现在会漏掉媒体）。

测试（用 桐 发来的图片、表情、聊天记录、两条引用）：
- 通道层：原图 960×1280 解出（不是缩略图）；表情是一只头顶加载圈的懵圈小猫，描述对上；聊天记录逐条展开；“这个图”的引用带上了图片描述。真实 `_poll` 只放行 桐、游标退到 170：5 条按顺序进 inbox，0.1s（描述已缓存）。语音（另一个会话）直接是转写文字。
- agent 离线回放（store 副本 + 假通道，不发消息）：图片 → “哦感恩节歇了 / 25号中午之后就关门了吧”；表情 → “笑死 卡门口了？”；聊天记录 → “草 白跑一趟”；引用“这个图” → “看到了 感恩节那几天的”。
- 别人的图片/视频不拿来做测试（不往外部模型发）；视频取帧只在本地验证过，mp4 未下载时用缩略图。
- 位置、名片没有现成样本，按 XML 格式写了解析，未实测。`pytest` 140 passed（新增 `tests/test_wechat_media.py`）。

## 2026-11-27 早：一个个体 + 微信即工具（Claude）

**架构改了**：agent 不再是“每个聊天一条决策流水线”，而是一个人在用微信（参考 ReAct 工具循环、MemGPT/Letta 的单体 agent、Generative Agents 的持续自我）。
- 新消息、作息变化、主人的指令都是事件；Mind 是事件队列和注意力，`agent.focus` 锁保证一次只想一个聊天。
- 每个事件在 `src/twin/core.py` 里用 DeepSeek 原生 function calling 跑一个短的工具循环（最多 8 步）。工具：`read_chat`（打开任意能看的聊天/往前翻）、`list_chats`、`search_messages`（跨聊天）、`web_search`（DeepSeek 内置搜索）、`recall`、`send_message`（当前或别的聊天，过自审）、`finish`。
- 输入：触发聊天最近 20 条（标明哪些是“我”说的）、风格卡、示例、关系记忆、两地时间、此刻在干嘛、自己最近在各处说过的话。
- 不支持工具调用时（DeepSeek 挂了、退到 CLI 后端）自动回到原来的 decide/express 流程。配置：`[agent] core_loop = true`。
- 每一步（思考、调用、工具结果、自审）都进决策链。

**这一轮修的**：
- 自审看不到工具结果，把正确的“黎曼猜想有 Lean 验证的候选证明”改成了“没听说”。现在工具结果都进自审上下文。
- 思考模式不支持强制工具调用：模型只输出文字时当作要发的话，空输出提醒一次。一轮里重复的话不再发。
- 群里有人紧接着我/agent 刚说的话回“？”之类：算在问我，会解释（mentions 模式只对 agent 自己的话生效）。
- 人味：明确“是朋友不是客服/百科”，深夜技术题、菜谱不立刻给标准答案；接得上前文、不重复主人刚说过的点；朋友调侃“是不是 agent 在回”时自然玩梗；“大肥鱼/鱼”= DeepSeek。
- 参与群聊：按“参与讨论”立即发言；群里“主人”的话就是自己的，不接着自己往下圆。
- 微信在前台只暂停约 20 秒；准备好的回复等你切走再发。重启时恢复排队中的消息。
- 模型：DeepSeek 为主，`codex_cli:gpt-5.6-luna`（ChatGPT 订阅额度，当前用量已满）、`claude_cli` 依次备用；思考 `low`。
- 两个 agent（这边和 Codex）同时在改代码，各自的测试都保留；出现过两个桥接进程同时跑，看门狗现在会杀掉多余的。

- **刷屏和越界（08:xx 发现）**：agent 夜里给迟雯轩发了 87 条，08:03–08:06 三分钟 26 条连珠炮式叮嘱，对方说“你说话没情商”。另外按对方要求玩了猫娘（另一个 agent 加了 cat_mode：对方要求时允许“喵”，这个是否保留由用户决定），并以主人名义回了“喜欢啊”。修：每轮气泡按主人和这个人的习惯、最多 4 条，单个聊天 5 分钟最多 6 条；提示里禁止唠叨/长辈式叮嘱；看门狗 5 分钟超过 8 条就报警。
- **tell_owner 告警**：生病受伤/危险/想不开、借钱转账、认真的感情问题、要拍板的承诺、对方生气时，agent 调 tell_owner，接管台顶部红色横幅 + 桌面通知；此时回复简短中性、不替主人表态。昨晚迟雯轩的两件事已补发成告警。

- **盲测（`scripts/turing_eval.py`）**：拿主人真回过的私聊时刻，用之前的记录让 core loop 生成回复，裁判模型盲选哪个是真人。第一轮 12/19（63%）被当成真人；加“别复述对方/知识点、懂了就短反应”后 15/18（83%）。剩下的破绽是复读主人原话、约电话时冒出“代回/转达”的正式说法，已改。注意裁判偏爱通顺的回复，常把主人本人碎片化、跳话题的原话当成 AI，所以这个分数说明“像人”，不完全等于“像主人”。

- **“像主人”盲测（`turing_eval.py --owner`，裁判拿到本人 15 条原话当参照）**：9/20（45%），两次一样，接近分不出。被识破的理由集中在：漏了对某些人一贯用的“您”、加“诶”“笑死（”这类本人少用的语气词、解释太完整、不会“以及/然后”接着补、同意时不连说“好好好”。已加：风格卡按聊天统计称呼（`address`：您/你），提示里写明本人干脆、少语气词、爱接着补。样本小，单次改动的效果在噪声里，先不继续按这个分数调。

- **口吻改写（voice pass，`[agent] voice_pass`）**：发送前用本人约 30 条原话（优先发给这个人的）做 few-shot，只改说法不改意思，去掉本人少用的语气词。
  **更正**：第一次插入时字符串匹配撞到了另一个 agent 的 `CAT_REVIEW = """`，把 `CAT_VOICE`/`CAT_REVIEW` 改名了，导致猫娘模式测试失败、voice pass 本身也因名字不对静默没跑（之前说“和本轮无关”是错的，那次排查也被同一个问题干扰）。已改回，112 个测试全过；坏掉的那段时间线上没有猫娘对话，没有报错。
  修好后的配对盲测（像不像本人）：不开 16/40（40%），开 18/39（46%），方向对但仍在噪声内，保留开启。

- **按对话设置发送方式**：每个对话可以单独选“agent 接管 · 自动发”/“每条都要我审批”/“跟随全局”（控制台对话顶部的下拉框，列表里有“agent 接管”标记；API `POST /api/send_mode {channel, chat, mode: auto|preview|default}`）。全局审批开着时，只有设成自动的对话会真发；全局自动时，设成审批的对话仍等你批。存在 `send_mode` 表里，重启不丢。

- **喵是主人自己的说话习惯**（用户：“你看我日常说话就喜欢带上喵”；今天下午本人打的“好喵”“懂得喵”“不要喵！”“喵喵 我和您卖萌嘛”）。之前把所有带喵的外发都当成旧机器人，本人的话也被标成 agent、不进风格样本、发送时被拦。
  现在 `foreign_ai_markers = []`；旧机器人只按时间隔离（`legacy_bot_markers = ["喵"]` + `legacy_bot_until` = 11-27 06:00 之前）。今天本人的 4 条已改回本人。提示词：句尾偶尔带喵（应和、撒娇的短句），别条条都喵。
- **自审也看思路流**：思路流把别的私聊带进每一轮，自审现在会收到其中别的聊天的部分（标成私密背景），能拦住把 A 的私事说给 B。
- **只有本人能办的事**（发票/链接/文件、付钱、见面）不再记成自己的待办，改 tell_owner。

- **一个人、一条思路（stream）**：`src/twin/stream.py`。所有聊天共用一条持久的工作记忆（听到/说了/在做/想了），加“答应了还没办”的待办（`note_todo`/`done_todo`），老的部分滚动压成摘要（MemGPT/Letta 的做法：最近窗口 + 递归摘要）。每轮都带 `mind`；一轮进行中别的聊天来消息会作为“手机通知”插进来。控制台 日常 → 思路流 能看到原文。日常安排（life）和主动找人/参与群聊（initiative）也带着同一条思路：聊得正热不会突然去睡，主动发的话和别处说过的一致。
  离线重放 谭天扬 让我“问一下🐢”：会去 🐢 那里带上来龙去脉问，🐢 问“怎么了”会解释，🐢 回了再转告谭天扬并划掉待办（之前是改写把给 🐢 的话改成了回谭天扬的，且换聊天就失忆）。
- **跨聊天发送的自审**用目标聊天自己的记录，不再拿当前聊天当上下文。
- **猫娘模式**保留且不会自己停：联系人一说（“变成猫娘”“开启猫娘呢”，后面带别的话也算）就记到库里，直到对方说“别喵了/退出猫娘”才关（`cat_mode_minutes = 0`）。核心循环、发送过滤、口吻改写都认这个状态。
- **性格改成软萌**：用户反馈“很反驳型人格”。去掉“不卖萌”，默认顺着对方、接梗、卖萌（qwq/好耶/嘿嘿），不抬杠不顶回去。
- **限流按对方活跃度**：私聊 5 分钟上限 = 对方条数 + 4（最多 14），群里固定 6；有人直接问你时超限也回 1 句。

- **启动/停止只用 `scripts/twin.sh`**（用户：一键启停，不要 systemd）：`start | stop | restart | status | logs`，加 `bridge`/`webui` 只管一部分。日志 `data/logs/`，pid `data/run/`。之前另一个 agent 建的 systemd 服务（twin-bridge/twin-webui/twin-health）已停用删除，`install-user-services.sh` 改成直接报错。审批模式不受启停影响。
- **说“我看看”就得真看**：发出“我看看/我查查/等我翻翻”后想直接结束，会被挡一次，让它先 web_search/read_chat 再说结果（桐 那次“真通过了？我看看”然后就没下文）。
- **猫娘模式**：直到对方说停（新增“不要猫娘”等说法），或者聊天安静超过 3 小时（`cat_mode_idle_hours`）才结束——不会把半天前的请求突然翻出来。
- **单实例锁**：`twin api` 带微信通道启动时拿 `data/twin-api.lock` 的独占锁，拿不到就直接退出（“另一个 twin api 已经在控制微信”）。之前出现过两次两个桥接同时跑（另一个 agent 也在重启桥接），现在第二个根本起不来。
- **其他这一轮**：群里有人 @ 问“你是真人还是”被限流挡住没回 → 直接点名/回复/私聊提问在超限时仍回 1 句；群里每轮最多 2 条；被问是不是本人不许含糊。群消息带说话人档案（私聊记录、关系记忆），不会在群里说“不认识”熟人。

**实测（复制数据的沙盒，不发真消息）**：“你去看看ero群在聊啥” → `read_chat` 读群后转述；黎曼猜想 → 搜两次后给出“机器验证过、同行评审没过”；“大肥鱼是吧” → “草 被发现了（ / 底裤都没了”。

## 2026-11-27 凌晨：补齐剩下的缺口（Claude）

- **模型备用链**：`llm.fallback`（`FallbackLLM`），硬错误熔断 10 分钟。DeepSeek 402 时实测自动切到 claude_cli，回复“什么展啊”（9.5s）。用户充值后复测：DeepSeek 直接回复，3s，没有走备用。`config.toml` 已加 `fallback = ["claude_cli"]`。
- **群聊 reply_to_me 和发送者**：在真实群里只读核对了原生消息行布局：+0x130/+0x148 是 from/to，+0x160 是真实发送者，+0x368 是群昵称；引用回复是 TEXT_ROW，正文是 `account:\n<?xml…<appmsg type=57><refermsg>`。修了两个旧 bug：群成员全被记成群本身；引用回复以 XML 原文入库。现有库里核对过，没有被污染的行。
- **完整历史**：`twin wechat-keys --watch`（启动期捕获 `x'…'` 密钥，跟随进程重启，约 1 秒一轮）和 `twin import-wechat-db`（读 message_N.db 的 Msg_* 表，zstd 解压，按实时通道规则解析）。导入链路用 sqlcipher CLI 造的真实 SQLCipher 4 库做了端到端测试。**还差一步需要你来做**：运行 `uv run twin wechat-keys --watch 300`，然后退出并重新打开微信（可能需要手机确认登录）。拿到密钥后跑 `uv run twin import-wechat-db`。
- **气泡条数**：表达时按你和这个人的真实条数分布抽一个 `bubbles_hint`（和延迟抽样同理）。DeepSeek 上 40 个真实时刻：

  | 指标 | 无风格记忆 | 有风格 |
  |---|---|---|
  | 平均气泡数（你 2.12） | 1.13 | **1.83** |
  | 延迟误差 log2 | 1.76 | **1.50** |
  | 句末标点一致 | 1.0 | 1.0 |
  | 回复率（你 1.0） | 0.75 | 0.75 |
  | 字级 F1 | 0.058 | 0.029 |

  字级 F1 在同一配置下几次运行间在 0.03–0.08 之间跳，样本内你的很多回复带有 agent 不可能知道的新信息（比如突然聊到 AI 泡沫），这个指标不作结论。没回的时刻多是“嗯呢 / 稍等 / 好哦”之后你主动开新话题。
- 测试：`pytest` 65 passed。

## 2026-11-26 深夜：接管台 UI、设置、修改学习、留出评估（Claude）

- **Open WebUI fork 前端已完成并在用**：侧栏「Twin 接管台」（角标）、全局新消息提示（倒计时、桌面通知、标题闪烁）、会话列表和时间线、每轮决策链抽屉、预览审批（发送 / 改完发送 / 丢弃）、以本人身份回复、接管时长、交还、叫醒 agent、关系记忆和群相关性侧栏、状态页、原生设置页、预览模式一键切换、agent 报错横幅。关掉了上游的更新日志弹窗；首页本来就会在 `WEBUI_AUTH=False` 时自动登录，不需要再走 `/open`。源码直接在 `~/Documents/ddd/open-webui` 的 `twin` 分支上二次开发（不再维护补丁文件；遵守 Open WebUI 许可证，含品牌标识条款），`scripts/build-webui.sh` 构建，`start-webui.sh` / `agent.sh` 用 `FRONTEND_BUILD_DIR` 指向 fork 的构建，不改已安装的包。
- **端到端测试**：`scripts/ui_demo.py` 用假微信通道跑真实的 Hub、agent、gate 和桥接（端口 8767）。Playwright 实测：新消息弹窗 → 让 agent 回 → 预览改完发送 → 决策链；弹窗里接管 → 本人回复 → 交还；群消息相关性 → 叫醒；状态页；设置改阈值并保存。页面零报错，390px 宽无横向滚动。
- **桥接新增**：CORS（只给回环来源）、`/api/status`、`/api/turn`、`/api/wake`、`/api/dry_run`、`/api/settings`；`/config` 页面改为由 `settings.py` 的同一份 schema 生成。设置保存前先校验，模型改动会先构建新后端，失败则什么都不改。
- **从修改里学**：预览改过再发的，算本人消息，并把（草稿 → 实际发出）存进 `corrections` 表，下次表达时注入。WeChat 发送时只有 agent 发的才记进 `agent_ids`。
- **群聊**：新增「接着本人参与的那段对话」信号（本人最后说话、之后别人最多两条、3 小时内）+2 分。
- **留出评估** `twin style-eval`：按时间切断重放，没有未来数据泄露。用 claude_cli 在 12 个真实时刻上的结果（第二次是本轮改进后）：

  | 指标 | 无风格记忆 | 有风格（改进前） | 有风格（改进后） |
  |---|---|---|---|
  | 你回了时它也回 | 0.58 | 0.73 | **0.83** |
  | 平均气泡数（你 ≈2.3） | 1.14 | 1.25 | **1.8** |
  | 句末标点一致 | 0.86 | 1.0 | **1.0** |
  | 延迟误差（log2，越小越好） | 2.89 | 1.61 | **1.37** |

  改进来自三处：按你的习惯定气泡上限（以前 ack 硬限 1 条）、风格卡加入你对这个人的回复率（`reply_rate`）并在决策提示里使用、过滤“以下是回复：”这类模型前言行。字级重合（bigram F1）在短句上噪声很大，样本也少，不作结论。
- **模型余额**：DeepSeek 返回 402 Insufficient Balance。实时 agent 现在每轮都会失败（接管台会显示红色横幅）。充值，或在「设置 → 模型」换成 `claude_cli` / `codex_cli`。
- **`message_0.db` 密钥：结论是在当前版本读不到**。验证过程：
  - 用 notifier 缓存的 contact/session 密钥确认了 SQLCipher 4 页 HMAC 校验写法正确；
  - 写了内存扫描（8 字节对齐、高熵过滤、每个候选 2 轮 PBKDF2 校验），在一个持有已知密钥的测试进程里 0.1 秒找到；
  - 对微信进程扫了全部可读内存（约 1.6 GB，900 万候选），**连已知的 contact.db 密钥都找不到**，而且已知密钥的任意 8 字节片段都不在内存里。
  
  说明 4.1.13 对内存里的数据库密钥做了遮蔽。要继续只能逆向微信的密钥保护，这一步没有做。可行的替代：微信自带的聊天记录迁移/备份导出后用 `import-wechat`；或者让 Twin 长期运行，从现在起看到的每条消息都会积累进风格样本。
- 测试：`pytest` 55 passed。

## 2026-11-26 晚：review 与改动（Claude）

- **安全**：新增 `netguard.py`，桥接和旧观察台都只接受回环 Host，跨站的写请求一律 403。之前任意网页都能用表单 POST `/config` 把 `dry_run` 关掉、改回复名单，进而让 agent 用你的微信发消息。
- **按联系人的风格与关系记忆**：
  - `memory/style.py` 重写：每个会话单独统计风格卡，含专属短语和区分“正在聊/冷启动”的延迟；样本少时退回全局（`scope`）。跨会话示例只借短句，并标成 `other_chat`。
  - 新增 `impressions` 表：`Agent.reflect` 在每轮之后的后台刷新，也可以用 `twin remember` 手动跑。
  - EXPRESS prompt 的优先级改为：联系人风格 > persona；同时加了反讨好、反客服腔的约束，过滤词表按本人语料放行。
- **接管 gate 改到 Hub**：
  - 按会话挂起，同一会话的消息并入同一个待决；只在 UI 正在看时生效，不再卡住微信轮询。
  - 新增控制 API：inbox、chat、decide、takeover、resume、reply、preview send/discard、remember。`twin api` 已创建 gate 并接好。
  - 通道的 `send(..., by_agent=False)` 用来发本人消息，这些消息计入风格样本。
- **微信前台**：只短暂停 `focus_hold_minutes`（2 分钟）。原来每 1.5 秒把所有会话接管 15 分钟。
- **清理**：
  - 删掉没用到的事件类型；session 每轮只写一条 turns 记录，焦点查找不再抛 StopIteration；`__main__` 里重复的通道构造合并成一处。
  - `.gitignore` 加上 `config.toml.bak-*`。
  - `文件传输助手` 和沙盒会话不计入风格与记忆。
- **`message_0.db`**：实测微信 4.1.13 的内存里已经没有 `x'…'` 形式的 SQLCipher 密钥串，notifier 的扫描办法失效。要读完整历史，得改成“定位 32 字节主密钥 + PBKDF2-SHA512 校验页 HMAC”的方案，还没做。
- 测试：44 passed（新增 `tests/test_api_control.py` 和 hub gate 测试）。`twin api` 已用新代码重启，PID 见 `pgrep -af 'twin api'`。

仍待：Open WebUI 前端 fork（侧栏收件箱、接管弹窗、预览审批，调用上面的 API）；微信完整历史密钥；群聊 `reply_to_me`；留出对话评估。

## 2026-11-26 微信接入与观察台

- 原生控制从 `~/Documents/ddd/wechat-background` 接入到 `channels/wechat_native.py`、`channels/wechat_gdb.py` 和 `channels/wechat.py`。原型目录保留不动。
- 提速：只扫 318MB 的 GLib heap（原实现扫 1.3GB 可写内存），一次扫描同时定位会话列表、聊天视图、输入框和发送按钮，结果缓存到 `data/wechat-native.json`。切换会话时复用同一组 Qt 对象。接收只读消息模型尾部的新行。实测 `locate_widgets` 6.8s → 缓存后每次操作不到 0.1s；会话切换的 GDB 调用 0.17s；发送约 0.7s。
- 修正：原生行 `+0x130` 是发送者账号，用来区分本人和对方；agent 自己发出的消息按 local_id 标记 `by_agent`，不会误触发接管；本人消息会触发本会话接管；原生选择短暂带走焦点时立即还给原窗口；长回复按 140 字分条并全部入库；会话游标持久化到 `data/wechat-cursors.json`。
- 观察台：`twin web`（标准库 HTTP + SQLite/WAL），显示消息、预览、每轮动作/意愿/焦点/气氛/要点、接管和微信游标。`--channel wechat` 让同一进程跑微信；不指定时按 `enabled` 启动。沙盒走 `web` 通道，不落外部。页面也可只读观察另一个 `twin wechat` 进程的数据库。
- 仍待：真实联系人消息的接收校准（需要从手机或另一设备发一条）、群聊 `reply_to_me` 的原生字段、`message_0.db` 密钥仍缺（完整历史导入）、原生偏移只覆盖 4.1.13.29。微信接收目前只读客户端已加载的消息；更早历史要先在微信里加载，或继续用 JSONL 导入。
- 注意：同一个微信只能由一个进程控制；不要同时开两个带 `--channel wechat` 的观察台。

## 2026-11-26 Open WebUI、决策链与风格采样

- 聊天前端使用上游开源项目 Open WebUI（独立 Python 3.12 工具环境，数据在 `data/open-webui/`）。Twin 新增 `twin api --channel wechat`（默认 8766），提供 OpenAI 兼容的 `/v1/models`、`/v1/chat/completions`（含 SSE 流式）和 `/config`。Open WebUI 把 `twin` 当成模型，聊天里的 “Thought” 来自桥接返回的 `reasoning_content`。
- 桥接把请求里的历史消息种进 `api` 会话，最后一条用户消息交给同一个 Hub；等待 `turn_end` trace 后返回气泡。Open WebUI 请求不依赖 `dry_run`，微信侧仍按 `dry_run` 预览。`api` 会话使用更短的 debounce/节奏，回复约 1–2s。
- 决策链落到 `traces` 表：`turn_start`、`scene`、`rhythm`、`decide_request`、`decide_response`、`decide_parsed`、`express_request`、`express_response`、`express_bubbles`、`delivery`、`turn_end`；`turns` 增加 `turn_id`。旧 `twin web` 仍保留为轻量观察台。
- `/config` 是 Twin 自己的控制台：dry_run、接管时长、persona、微信回复名单、轮询/分条、模型、兴趣、节奏。保存前备份 `config.toml`；回复名单和 LLM 改动需要重启 `twin api`，其余热更新。
- 风格采样：`twin wechat-style --chats 20 --per-chat 120 --apply`。本次采到 20 个私聊、524 条消息、310 条本人消息；过滤联调消息、HTML/引用结构和官方账号后写入本地库。生成 `data/style-report.md`、`data/style-profile.json`、`data/style-persona.txt`，persona 写回 `config.toml`。画像：中位 7 字、单气泡为主、98% 不加句末标点、常用“啊/哦/吧/呢”、常用“笑死/没绷住/好好”、偶尔“了喵”、很少 emoji。Open WebUI 里的回复从“记的是周日”变成更自然的“周六啊 几点还没定”。
- `Style.learn` 现在按会话切分 burst；本人样本不足的 `api` 会话和新联系人回退到全局风格样本，避免不同聊天的延迟互相污染。示例检索也因此能用上真实私聊。
- 仍待：Open WebUI 侧的 Twin 配置只是外链 `/config`，还没做成 Open WebUI 内的面板；Open WebUI 首次登录仍需本地管理员认证；真实微信接收校准、群聊 `reply_to_me`、`message_0.db` 密钥、更多风格样本和留出对话评估仍待做。
- 注意：Open WebUI 是上游项目（Open WebUI License），不随本仓库分发；`scripts/start-webui.sh` 负责启动 Twin 桥和 Open WebUI。

后续优先用留出的私人对话比较三种结果：只给人格描述、加入联系人的原话示例、再加入动作和等待决策。按自然收尾、改口、倾诉、需要澄清几类场景分别看本人偏好。再考虑跨关系样本回退、回复率校准、带证据和修订记录的长期印象、承诺与撤回事件、夜间记忆整理。自主兴趣先用实际阅读到的资料和下一次想追的问题，后续再按反馈扩展。

---

以下是中断时的原始交接记录，保留其当时的状态与设计依据。

## 2026-11-26 original handoff

## Done
- Project skeleton (uv, Python 3.14): `pyproject.toml`, `.gitignore` (ignores .env, *.session, data/, config.toml)
- `src/twin/events.py`: Message / DebounceDue / TurnDone / Wake
- `src/twin/config.py`: config.toml + .env loader (`id=` / `hash=` map to TELEGRAM_API_ID / TELEGRAM_API_HASH)
- `src/twin/llm/`: pluggable backends. Text-only protocol: one line per bubble, `[skip]` means no reply.
  - `claude_cli`: `claude -p`, no tools, Claude subscription login. **Tested: works, about 2.7 s per reply.** The output can begin with a stray `</thinking_mode>` tag, so the postfilter must strip tags.
  - `codex_cli`: `codex exec -o`, ChatGPT subscription. Not tested yet.
  - `anthropic` (official SDK, refusal fallbacks on) and `openai_compat` (any /chat/completions). Not tested.
  - We deliberately drive the official CLIs instead of copying their OAuth tokens into our own client.
- `src/twin/channels/wechat_db.py`: read-only WeChat DB access (snapshot copy + sqlcipher CLI). Shares the key cache with wechat-universal-notify.
  - **Blocker:** the Python memory scan finds no key for message_0.db, although memory is readable (195/209 rw regions).
  - Cached keys cover only session.db and contact.db.
  - Next: check the key format of message_0.db (maybe a different `x'..'` layout or encoding), or build/run the notifier's `--refresh-key` from ~/aur/wechat-universal-notify/main.cpp (it is not installed now).

## Next (design agreed)
1. `memory/store.py`: SQLite messages / contacts / profiles tables. Record everything; replies only go to allow-listed chats.
2. `memory/profiles.py`: **per-contact style memory**, computed from the owner's own turns to each contact:
   - bubbles per turn, chars per bubble, punctuation and emoji rates
   - catchphrases (log-odds of this contact vs the owner's global usage)
   - latency quantiles (active vs cold), reply rate, typing speed
   - shrink toward the tier, then the global profile, when a contact has few samples
   - manual notes per contact live in `config.toml [contacts]`
3. `memory/exemplars.py`: (their burst → my turn) pairs, retrieved with char-bigram BM25. Weight 1.0 for the same contact, 0.6 for the same tier, 0.3 global.
4. `rhythm.py`:
   - debounce: quiet 2.5 s / active 4–6 s / cap 10 s
   - latency sampled from the contact's own distribution, with the LLM call running inside that wait
   - typing gaps from the owner's chars/s
   - skip probability for low-information incoming messages
5. `postfilter.py`:
   - strip tags and markdown
   - drop AI and flattery phrases unless the owner's own corpus uses them
   - drop the trailing 。 when the owner rarely uses it
6. `session.py` SessionActor (one asyncio queue per chat):
   - private chat: a new message interrupts the turn (cancel generation, or stop after the current bubble)
   - group chat: no interrupt; re-judge after the turn; reply only when mentioned or replied to
   - the human typing in a chat silences the agent there for `takeover_minutes`
7. `hub.py`: routing, storage-first, agent-sent message tracking, dry_run (default true).
8. Channels: `console` (local test); `telegram_user` (Telethon userbot, `twin telegram-login` interactive first, backfill history for style); `wechat` as a read-only poller that shows suggested replies, plus `twin import-wechat`.
9. Tests: debounce, interrupt, takeover, postfilter, using a fake LLM and channel.

Research reports: docs/ai-companion-research-2026-11.md. The style-clone research (RAG beats LoRA under ~2k samples; per-contact latency mirroring; DITTO-style DPO later) still needs to be appended there.
