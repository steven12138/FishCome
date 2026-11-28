# 方案：以 MaiBot 为大脑重做上下文和对话流程（2026-11-28）

需求见 [REQUIREMENTS-2026-11-28.md](REQUIREMENTS-2026-11-28.md)。用户的要求是把成熟框架的代码 clone 下来，在上面改，再接到 Twin 上。

## 1. 选型：MaiBot（麦麦）1.4.8

- 源码：`~/Documents/ddd/MaiBot`，`twin` 分支。我们的改动都在这个分支上，上游更新可以 merge 进来。
- 选它的原因：在调研过的聊天 agent 里，它的群聊拟人做得最细（见调研文档 2.1），而且这些部分本身就是我们要的上下文和流程：
  - 防抖合批（`src/chat/debounce`）
  - Maisaka Planner 工具循环：`reply` / `wait` / `schedule` / 查记忆 / 子代理（`src/maisaka`）
  - 新消息打断 Planner
  - 群聊和私聊分成两个场景（`src/maisaka/scenes`）
  - 上下文压缩（`maisaka/context/compaction.py`）
  - 引用处理、图片延迟读取、聊天记录刷新（`maisaka/visual`）
  - 人物画像、表达学习、黑话学习、长期记忆（A_memorix）
  - 监控事件流（`maisaka/monitor`）
- 也是 Python，平台通过插件接入。仓库里自带一个微信适配器插件（`plugins/built_in/weixin_clawbot_adapter`，约 600 行），可以照着它写我们的适配器。
- **许可证是 GPL-3.0。** 自己用没有问题；如果以后把 Twin 和它一起分发，整体也得用 GPL。

## 2. 接法

```
微信沙盒 ──wxkit── Twin bridge (8768) ───────────── MaiBot Host (8001) ── Worker
                   │ 通道 / 收件 / 图片描述 / 库   │ twin_adapter 插件（收发）
                   │ 接管、审批、发送前复查        │ twin_tools 插件（工具）
                   │ /api/brain/*  事件推送和发送   │ Maisaka：合批 → Planner → Replyer
                   │ /api/tools/*  Python/浏览器/画图│ 记忆、画像、表达学习、压缩
                   │ /llm/v1  codex 模型代理        │ 监控事件 ──→ Twin 控制台的事件流
                   └ 接管台 / Open WebUI（UI 保留）
```

Twin 继续负责：
- 微信通道和看图
- 消息库、接管和审批
- 工具：Python 沙盒、浏览器、画图、查聊天记录
- UI

MaiBot 接手的是原来 `agent.py` / `session.py` / `group.py` / `memory/context.py` 做的事：
- 要不要回、什么时候回
- 上下文组织和压缩
- 回复生成
- 记忆

具体分工：

1. **`twin_adapter`（MaiBot 插件，adapter 类型，`plugins/twin_adapter`）**
   - 收：订阅 Twin bridge 的新消息事件流（SSE），转成 MaiBot 的入站格式。要带上群名、发送者、@、引用（引用的图片换成描述）、图片和表情（文件和描述）以及语音转写。
   - 发：MaiBot 要发的内容调 Twin 的 `/api/brain/send`，由 Twin 决定发出去还是只出草稿：
     - 审批模式和接管状态照旧。
     - 发送前复查：同一会话来了新消息，就把结果退回给 MaiBot，让它重新判断。
   - 画图：发图走 Twin 的 `send_image`。
2. **`twin_tools`（MaiBot 插件）**：把 Twin 现有的工具注册成 Maisaka 的工具，执行时调 Twin bridge：
   - `python`：沙盒，新增 `pip install` 和 `reset`
   - `browse` / `web_read`：浏览器容器
   - `draw_meme`：限额照旧
   - `chat_history`：按会话、时间、关键词翻聊天记录，包括被引用的那条
3. **模型**
   - MaiBot 按任务配置模型：planner、replyer、utils、vlm、embedding。
   - DeepSeek：MaiBot 默认用它，原生支持工具调用，速度快。planner、utils 用它。
   - GPT（ChatGPT 登录的 codex）：Twin bridge 增加 `/llm/v1/chat/completions` 代理，内部调 `codex exec`，图片用 `--image` 传，工具调用用 `--output-schema` 让它输出 JSON 再转换，失败就报错，由 MaiBot 换下一个模型。replyer 和看图默认用 GPT，口吻和现在保持一致。
   - 每个任务用哪个模型，可以在 MaiBot 的模型配置里随时改。
4. **人设和口吻**：Twin 的 persona（本人风格统计、口头禅、"关于我"）写进 MaiBot 的人格配置。本人历史例句由 `twin_tools` 作为提示词扩展注入。猫娘模式用 MaiBot 的提示词或插件钩子实现，每条回复路径都要生效。
5. **观测（主事件循环）**
   - MaiBot 的监控事件包括：收件、防抖、Planner 每一步、工具调用、回复、等待、打断。
   - Twin bridge 拉取这些事件存档，在接管台加一个"主循环"实时面板，Open WebUI 的思考面板也能逐步展开（截图 9 的样子）。
   - Twin 自己的事件（收件、看图、接管、审批、发送、复查）放进同一条时间线。
6. **切换开关**：Twin 配置 `[brain] engine = "maibot" | "twin"`。
   - 选 `twin` 就完全走旧链路，可以随时回退。
   - 选 `maibot` 时，Twin 不再自己判断和回复，只转发并执行发送。
   - 也可以只让指定的会话走 MaiBot（`[brain] chats = [...]`），先在 桐 和测试群里试。

## 3. 分阶段

| 阶段 | 内容 | 验收 |
|---|---|---|
| 0 | 修好 Twin 现有的看图（已完成，`8ee8218`），停用 systemd | 桐 发图、表情、引用图片，回复内容和图对得上 |
| 1 | MaiBot 本地跑起来，用独立工作区和端口，接 DeepSeek，先不接微信 | Host 和 Worker 能启动，WebUI 能登录，用内置聊天能对话 |
| 2 | Twin 增加 `/api/brain/*`（事件流、发送、复查）；写 `twin_adapter` | 用库副本加假通道回放截图 2/3/7 的群聊片段，MaiBot 能收到消息，回复回到 Twin，没有真的发出去 |
| 3 | 写 `twin_tools`（Python 装包和重置、浏览器、画图、翻聊天记录）；补 codex 代理 | 回放截图 7：写会报错的代码 → 真的跑 → 把报错贴出来；"你看看聊天记录" → 调翻记录工具 |
| 4 | 人设、例句、猫娘接入；监控事件进接管台 | 接管台能实时看到主循环；猫娘模式的测试通过 |
| 5 | 小号上线，`[brain] chats` 先只放 桐 和测试群，然后全量 | 用户在真实群里试用；问题一个个修 |

每个阶段结束都 commit，Twin 和 MaiBot 两个仓库各自提交。上线只用 `scripts/agent.sh`，MaiBot 作为其中一个组件。

## 4. 风险和未知

- MaiBot 依赖很多（faiss、pandas、playwright 1.58、A_memorix），装在它自己的 venv 里，不碰 Twin 的 venv 和系统。
- codex 代理每次调用要 3 秒以上，Planner 如果多轮都用 GPT 会很慢，所以 planner 默认用 DeepSeek。
- MaiBot 有自己的消息库和记忆。Twin 的历史消息怎么导进去（让它从第一天就认识群友），要等阶段 2 再看它的导入接口（`docs/chat-migration.md`）。
- 图片描述以 Twin 生成的为准，作为文本发给 MaiBot，免得同一张图调两次模型。MaiBot 自己的 vlm 留作原图直读。
