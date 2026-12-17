## ADDED Requirements

### Requirement: Web API 提供 Supervisor Bot/Thread 入口

Web 服务 SHALL 提供 Supervisor API（默认 `supervisor.enabled=false` 时返回 403 `{"error":"supervisor_disabled"}`）：`GET /api/supervisor/bots`、`POST /api/supervisor/bots`（创建持久 Bot）、`GET /api/supervisor/bots/{bot_id}`、`POST /api/supervisor/bots/{bot_id}/chat`（Bot 级持久会话一轮）、`POST /api/supervisor/bots/{bot_id}/messages`（提交消息/任务，支持 `thread_id`/`dedupe_key`/`source`/`actor_run_id`/`explicit_action`/`wait`/`timeout_s`）、`GET /api/supervisor/threads`、`GET /api/supervisor/threads/{thread_id}`。这些路由 SHALL 复用对应 workspace 的 `SupervisorService`（与 Web `SessionManager` 共享 `CostLedger`）；workspace 参数遵守既有 `resolve_workspace` 校验（非法返回 403 `workspace_not_allowed`），未知 Bot/Thread 返回 404，空消息返回 400。`web/server.py` SHALL NOT 在模块顶层导入 `agent.supervisor`（懒导入，禁用时零构造副作用）。

#### Scenario: 禁用时端点返回 403 且模块懒导入

- **GIVEN** 默认配置启动的 Web app
- **WHEN** 请求 `GET /api/supervisor/bots`
- **THEN** 响应 SHALL 为 403 且 `error="supervisor_disabled"`
- **AND** 仅 `import web.server` 后 `agent.supervisor.service` SHALL NOT 出现在 `sys.modules`

#### Scenario: Web 创建 Bot 并完成消息路由闭环

- **GIVEN** `supervisor.enabled=true` 的 Web app 与确定性脚本 LLM
- **WHEN** 依次 POST 创建 Bot、POST `/chat`、POST `/messages`（`wait=true`，带 `dedupe_key`）并 GET `/api/supervisor/threads/{id}`
- **THEN** Bot 创建/读取 SHALL 返回含 `session_id="bot-<id>"` 的持久身份
- **AND** `/chat` SHALL 走 Bot 级持久会话并返回 assistant 内容
- **AND** `/messages` SHALL 经 Slow Path Router 建立 Thread、派发 Worker 并返回 `thread_id` 与等待后的 completed 状态
- **AND** Thread 日志 SHALL 含用户条目与 ≤100 字摘要 + trace 链接，trace 文件存在
- **AND** 随后以 `thread_id` 提交第二条 `/messages` SHALL 走 Fast Path 且不增加 Router LLM 调用
