# ADR-0010: Web UI Bots Tab 采用紧凑逐行 transcript、`/messages` 证据流与拆分式只读证据接口

- **Status**: accepted
- **Date**: 2026-12-17
- **Deciders**: 主人（紧凑版 v2 布局与单 PR 范围确认）、实现作者（orca session `32131f7f-e156-45b8-a419-1f28a2af6c6c`）、独立设计审阅者

## Context

Supervisor v1 后端（PR #351，merge `2ac915d0`）已提供 `/api/supervisor/*`、Bot/Thread/RoomLog、只读 Supervisor Router、Worker inbox、只读 Triggers、Leader/Trace 等能力，但 Web UI 只有 Sessions / Chat / Group / Workflow / Debug 视图，没有 Bots 入口。主人 2026-12-17 要求前端单起 PR，并确认「紧凑版 v2」（逐行对话，不用气泡 + 大卡片）。

设计需要回答几个有 ≥2 个备选的问题：

1. Chat transcript 交互密度（气泡卡片 vs 紧凑逐行事件流）。
2. 对话流数据来源（Bot 级持久会话 `POST /bots/{id}/chat` vs Thread/Worker 管线 `POST /bots/{id}/messages`）。
3. 右栏证据数据供给方式（单聚合 `/overview` vs 按 Tab 拆分的只读接口）。
4. Thread 路由徽标（Fast/Slow）的数据来源（前端启发式推断 vs 后端持久化展示字段）。

约束：不改变 Supervisor S0–S3 路由/预算/Trigger 核心语义；不引入新前端依赖/构建链；不新增 SSE/WebSocket 协议；`web/server.py` 必须保持 `agent.supervisor`/`agent.triggers` 懒导入与禁用 403 语义。

## Decision

1. **紧凑逐行 transcript**：Chat 使用逐行行（用户一行、系统事件行、Bot/Thread 回复一行 + 内联徽标/链接 + 可展开细节），不使用气泡与大卡片；视觉在 `#bots-view` 局部作用域采用主人确认的紧凑版配色。
2. **对话流走 `/messages` + RoomLog 聚合**：Bots Tab composer 调用 `POST /api/supervisor/bots/{bot_id}/messages`（`wait:false`），对话流由 active Bot 的 Threads + Thread RoomLog entries 聚合 + 活动派生字段轮询；`/bots/{id}/chat` 后端保持可用，但不进入 v1 紧凑 feed（其 SessionStore transcript 不含 Thread/Worker 证据，直聊模式列为 Non-Goal）。
3. **拆分式只读证据接口**：不新增单一 `/overview` 聚合接口，改为按右栏 Tabs 提供/复用接口——扩展 `GET /bots/{id}`（memory + supervisor 概览）、新增 `GET /api/supervisor/cost`、`GET /api/supervisor/triggers/status`、`POST /api/supervisor/triggers/run-once`、`GET /api/supervisor/traces`、`GET /api/supervisor/traces/{run_id}`；同时在 Bot/Thread payload 增加只读派生活动字段（Bot `status/thread_count/...`、Thread `activity`）供左栏/轮询使用。
4. **Thread `route` 展示字段**：在 `Thread` metadata 增加 `route`（`fast`/`router`/空串），Fast/Slow 派发时更新并经 threads 列表/详情暴露；不在前端做启发式推断，也不改 RoomLog schema。
5. **响应分类与队列反馈**：前端归一化 `dispatched` 嵌套字段后完整分类 Slow/Fast 响应（错误优先于顶层 `routed`）；`message_queued` 显示「已排队 · 位置 N」，`queue_full` 保留输入；任意 POST 响应后刷新并按活动字段轮询。

## Alternatives Considered

| 备选方案 | 描述 | 拒绝原因 |
|----------|------|---------|
| 气泡 + Thread 大卡片（mock v1） | 每条消息气泡 + 大 Thread 卡片展示 goal/摘要/徽标 | 主人明确否决（浪费空间）；紧凑逐行更贴合已确认模拟图与本仓 harness transcript 风格 |
| Chat 走 `/bots/{id}/chat` | 直接用 Bot 级持久会话对话，Thread 只读查看 | `/chat` 的 SessionStore 历史无 Thread/Worker/摘要/trace 证据，无法支撑已确认的 thread_id/Fast-Slow/摘要/链接行；且 Bot 会话只读记忆、不派发 Worker |
| 单一 `/api/supervisor/overview` 聚合 | 一次请求返回 memory/cost/triggers/traces 全部数据 | payload 大、刷新粒度粗（Run once 需重取全部）、Tabs 与数据边界不清；拆接口可按需刷新、更易测试且与模拟图 Tabs 一一对应 |
| 前端启发式推断 Fast/Slow | 由 thread 是否已有 run/是否带 dedupe 推断徽标 | 会误标（Router 可用已有 thread；trigger 规则 Fast Path 新建/复用 thread）；新增一个展示字段更准确、代价极小 |
| 复用 Web session timeline API | 用 `/api/sessions/{id}/timeline` 取 trace 证据 | 该接口是 Web session 内存态工具时间线，不含 Worker 落盘 trace 详情（`.asterwynd/traces/<run_id>.json`） |
| 轮询改用 SSE/WebSocket 新协议 | 新建事件流推送线程/活动更新 | 超出前端单 PR 范围，需改后端协议与连接生命周期；1200ms 活动轮询 + pollInFlight/epoch 已足够且可测 |
| 在 Bots 页启用 header mode Apply | 复用现有 mode 下拉控制 Worker 模式 | 现有 mode 仅对当前 Chat WS 会话生效，Worker 使用 supervisor/manager 配置模式；需改后端核心语义，超出范围。因此 Bots 激活时禁用并提示 |

## Consequences

- 正面影响：Bots Tab 完整覆盖「看 + 聊 + 建 Bot + 只读证据」；不新增依赖/构建链；前后端边界清晰、可测试（后端 API + node 纯函数 + Playwright）；Supervisor 核心语义零改动。
- 负面影响：Chat 完成检测依赖 1200ms 轮询（非实时流）；首屏 feed 为 N+1 Thread 详情请求（并发 6、截断提示）；Thread 级 route 仅反映最近派发值；`/bots/{id}/chat` 暂未在 UI 暴露。
- 需要的相关变更：`agent/supervisor/models.py`（Thread.route）、`service.py`（route 更新 + thread_activity）、`web/server.py`（派生字段 + 只读证据接口）、`web/static/{index.html,chat.js,bots.js,bots_model.js,bots.css}`、测试与规格/文档同步。

## Revisit Conditions

- [ ] 当 Bot 数量或单 Bot Thread 数显著增长、首屏 N+1 或轮询开销成为瓶颈时，新增聚合接口或 SSE 推送。
- [ ] 当主人需要独立 Bot 直聊（home memory 对话）时，评估增加 `/bots/{id}/chat` 直聊模式与历史读取接口。
- [ ] 当后端为 Worker 引入 per-request mode 覆盖时，重新评估 Bots 页是否需要启用 header mode Apply。
- [ ] 当 Thread 需要逐条消息级 route 徽标时，评估扩展 RoomEntry schema 或在 Thread log 记录 route 元数据。
