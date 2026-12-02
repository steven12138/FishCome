# 开发

[← 返回 README](../README.md) · [安装](INSTALL.md) · [使用指南](GUIDE.md) · [wxkit](WXKIT.md) · [开发](DEVELOPMENT.md) · [架构](ARCHITECTURE.md)

## 从源码运行

```sh
uv sync --locked
(cd console/web && npm install && npm run build)   # 控制台，第一次和改完前端时
scripts/agent.sh start                             # 小号 profile：桥 + 控制台 http://127.0.0.1:8768/
```

不用 systemd 服务：启动、停止、查看状态都用 `scripts/twin.sh`（小号用 `scripts/agent.sh`）。`twin api` 不带 `--port` 时默认 8766。

## 拟人决策如何工作

1. **接收与注意力**。通道先规范化事件，Hub 去重并记下原文。私聊把短时间的连发合为一轮。群聊只在收到提及或回复本人时排队，周围发言作为背景。
2. **理解当下**。Agent 读取人格备注、当前聊天的关系备注、近期原话、上轮动作和交流气氛。它从本人发出的历史消息统计分条、平均节奏与典型长度，用中文字符二元组 BM25 检索相关回复示例。很短的“嗯”“好”会连同前一句检索。agent 自己的输出、转发的文字都不计入本人的表达样本。
3. **决定是否值得说**。模型提出最多三个候选反应，每个带消息 ID、一个要点、动作和 1–5 的意愿评分。运行时验证目标和权限，选分数最高的候选。低于 3 整轮沉默，并列时优先沉默。阈值是此实现的初始参数。动作包括听着、等一句、简短接话、回答、澄清、接住情绪。本地控制台另可选择查资料或计算。
4. **把意图变成行动**。等待动作只允许一次定时复判。选择发言时才调用表达模型，联系人的历史延迟和分条速度控制发送节奏。紧张气氛最多两条，简短接话或澄清最多一条。气氛留在本会话，半小时后恢复中性。
5. **允许改口和接管**。私聊追加消息会取消旧生成、等待或未发出的后续气泡。若一次网络发送已开始，actor 等待回执，把已发送的文字纳入上下文，再合并新消息重判。群聊在当前轮结束后处理下一批。收到可归属本人的输入状态或本人发言时，仅暂停当前聊天；接管期限跨重启保留。Telegram 私聊中可靠的接管信号是本人的已发消息，输入状态取决于平台实际投递。
6. **区分观察和结果**。真实发送以通道返回的消息 ID 入库，回流事件按该 ID 去重。`dry_run` 生成的预览只写本地 `previews` 表，不会出现在对方可见的聊天历史里，控制台会把它和真实消息分开展示。模型返回无效动作或无效焦点时，运行时结束本轮。每轮的候选动作、意愿、气氛和要点会写进 `turns`，完整输入/原始输出/候选校验会写进 `traces`，可在控制台的「决策链」里逐轮回看。

策略与表达分开借鉴了 HUMA，候选反应与发言意愿借鉴了 Inner Thoughts；群聊的提及门槛、分数阈值和动作数量是本项目的选择。已实现的记忆限于原文、检索、轻量会话状态和有出处的探索笔记。[Inner Thoughts](https://arxiv.org/html/2501.00383v2) · [HUMA](https://arxiv.org/html/2511.17315v1) · [Generative Agents](https://arxiv.org/abs/2304.03442)

## 扩展入口

| 部件 | 入口 | 约定 |
|---|---|---|
| 消息通道 | `channels/base.py`、`channels/wechat.py`、`channels/telegram.py`、`channels/api.py`、`hub.py` | 实现 `run(inbox)`、`allows`、`send`。收发都用稳定的原生消息 ID |
| 每会话循环 | `session.py`、`rhythm.py` | debounce、可打断的生成、有界等待、单一发送序列 |
| 决策和表达 | `agent.py` | `observe → decide → express`；意愿、收件焦点和实际出站结果可分别检查 |
| 模型 | `llm/base.py`、`llm/__init__.py`、`llm/services.py` | 后端提供 `complete(system, prompt)`；`services.py` 把内置和自定义服务列成一张表，角色都写成 `服务:模型` |
| 工具与兴趣 | `tools/runner.py`、`tools/browser.py`、`tools/python.py`、`interests.py` | 宿主校验并执行有界工具调用，结果返回下一步。本机控制台和自己的探索可使用工具；Telegram 和微信聊天只能使用聊天动作 |
| 控制台 | `console/web`（React）、`openai_api.py` | 桥在 `/` 提供控制台、`/api/*` 是它用的接口；`/v1/chat/completions` 仍是 OpenAI 兼容入口，`/config` 是旧版设置页 |
| 风格画像 | `style_report.py`、`memory/style.py` | 采样本人消息、统计表达习惯、写 persona；新会话回退到全局样本 |
| 旧观察台 | `web.py`、`channels/web.py` | 轻量 HTTP + SQLite 只读视图；保留作调试和沙盒 |
| 持久化 | `memory/store.py`、`memory/style.py` | SQLite 原文、预览、接管期限、动作与意愿、决策链 traces、风格样本、微信游标、兴趣访问和发现 |


浏览器实现采用本地 Playwright 的 ARIA snapshot。Playwright MCP 也是基于无障碍结构的现成适配方式；Browser Use 提供了另一种由 agent 驱动浏览器的方案。[Playwright ARIA snapshots](https://playwright.dev/python/docs/aria-snapshots) · [Playwright MCP](https://github.com/microsoft/playwright-mcp) · [Browser Use](https://docs.browser-use.com/)

运行 `uv run --locked pytest -q` 可验证会话并发、打断、回执、接管、Telethon 原生事件、微信通道分条与方向识别、决策链 traces、风格画像、观察台读取、真实 Chromium 操作和隔离 Python。现阶段的测试衡量机制是否正确。个性还原度需要本人对匿名场景回复的偏好或真实留出样本来评估。

历史交接记录见 [HANDOFF-2026-11-26.md](HANDOFF-2026-11-26.md)；群聊动态相关性、接管状态机和分阶段 UI 计划见 [PLAN-twin-ui.md](PLAN-twin-ui.md)。

## 控制台开发

```sh
cd console/web && npm run dev     # 5173 端口，/api 代理到 TWIN_BRIDGE（默认 8768）
```

源码在 `console/web/src`：`App.tsx` 是外壳和标签页，`components/` 是各页，`lib/twin.ts` 是接口和共享状态。改完 `npm run build`，刷新页面就生效，不用重启桥。
