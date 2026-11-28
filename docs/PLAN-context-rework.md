# 方案 v2：把 MaiBot 的 Focus 主循环移植进 Twin（2026-11-28）

需求见 [REQUIREMENTS-2026-11-28.md](REQUIREMENTS-2026-11-28.md)。

## 为什么改方案

v1 让 MaiBot 作为独立进程当大脑，Twin 通过 adapter 插件接上去（代码保留在 `git log` 里：`9d34504`…`0e28274`）。离线回放是能跑的，但用户指出两个问题：

1. 插件配置混在里面，很别扭。
2. 每个聊天各跑一个 Planner，这和 Twin "一个人、一条主循环"的思路不一样。

用户最后选择：**把 MaiBot 的代码移植进 Twin 的循环，不再单独跑 MaiBot 进程，UI 继续用 Twin 自己的**（3001 接管台 + Open WebUI）。

## 依据：MaiBot 的 Focus 模式本来就是"一个人"

Focus 模式下，一个共享组里只有一个持续思考的主体（`src/maisaka/focus/group_runtime.py`，prompt 在 `prompts/zh-CN/main/planner/focus/planner_focus.prompt`）：

- 所有聊天的新消息进入同一份上下文。
- 每次工具调用都要写明 `session_id`，也就是要处理哪个聊天。
- 发言统一走 `reply`：Planner 只给出局面分析和事实，由 Replyer 看着目标聊天的历史来写。
- 新消息并入下一次请求，不打断正在进行的生成。
- `wait` 不带秒数表示结束本轮；带秒数表示过一会儿再看。
- 旧内容压缩成五栏摘要（topics / background / progress / pending / agreements），每条都标明来自哪个聊天。

Twin 的 Mind（注意力和作息）、思路流、life、initiative 本来就是"一个人"的设计，移植过来不冲突。

## 新主循环（`src/twin/focus/`）

| 模块 | 来源 | 做什么 |
|---|---|---|
| `debounce.py` | `chat/debounce/controller.py` 原样移植 | 按聊天分批：安静时开批、活跃时开批、同一个人续发、换人说话、裸图、@ 后的时长上限 |
| `context.py` | `maisaka/context/*`、`focus/context.py` | 共享上下文的条目；每行格式为 `HH:MM:SS[msg_id:…][说话人@聊天]内容`，带引用；落库到 SQLite，重启后恢复 |
| `compaction.py` | `context_compaction_focus.prompt` | 超过预算时压缩成五栏摘要，原文仍在消息库里，可以用工具翻 |
| `planner.py` | `planner_focus.prompt` + `planner_default_*` | 人格、行为风格、聊天名单和注意事项、思路流、此刻在干嘛、兴趣、待办；工具循环最多 8 步；`reply` / `wait` 加上 Twin 的工具 |
| `replyer.py` | `reply_group/private.prompt` + `maisaka_expression_selector` | 用目标聊天的对话、Planner 的分析、篇幅风格、本人原话示例写回复；分条后过发送前复查；猫娘模式走专用口吻 |
| `loop.py` | `focus/group_runtime.run/_run_turn` | 唯一的事件循环：收件 → 防抖 → 合入上下文 → 跑 Planner → 执行工具 → 等待或结束；life、initiative、主人的"参与讨论"作为内部事件进入同一个循环 |
| `emoji.py` | `src/emoji_system`（简化） | 收到的表情包按描述入库；`reply.attach_emoji` 按情绪或内容挑一张，用 `send_image` 发出去（先按图片发） |

Twin 的工具在 Planner 里直接可见，不需要先 `tool_search`：

- `chat_history` / `read_chat` / `search_messages` / `list_chats`：翻聊天记录
- `web_lookup`：浏览器
- `python` / `pip_install` / `python_reset`：Python 沙盒
- `draw_meme`：画图
- `note_todo` / `done_todo`：待办
- `tell_owner`：叫主人本人
- `recall`：回想

## 可观测性

主循环的每一步都写进同一条时间线（`Brain.record`，`/api/brain/timeline`），由 Twin 自己的 UI 展示：

- 收件、防抖
- Planner 请求和原始输出
- 工具调用和结果
- Replyer 输出
- 发送前复查、接管、审批
- 等待和打断

接管台新增"主循环"面板（实时滚动）。Open WebUI 的思考面板逐步展开（截图 9 的样子）。

## 模型

- 全部用 `deepseek-flash`（原生 function calling，前缀缓存命中率高）。
- codex 只作为可选：看图描述、画图。
- 在 MaiBot 分支上已经写好的 `codex_client.py` 保留作参考。

## 切换和回退

- `[agent] loop = "focus"` 开启新循环。
- 不设置时走原来的 `core_loop` / decide-express。
- 先在离线回放里过截图 2、3、5、7 这几个场景，再在小号上开。

## 许可证

移植的代码来自 MaiBot（GPL-3.0）。Twin 自己用没有问题；对外分发时整体要按 GPL。
