# supervisor 规格

## Purpose

定义 Personal Agent v1 的 Supervisor / Bot / Thread / Worker 能力域：Bot 持久身份/会话/home 记忆、Thread 元数据 + RoomLog 复用与四真相源边界、每请求 read_only 9 工具 Router、Fast/Slow 路由（去重/自激抑制/排队）、Worker inbox 与结果摘要/trace/取消超时失败/预算，以及 CLI 与 Web API 入口。

## Requirements

### Requirement: Bot 级持久身份、会话与 home 记忆

系统 SHALL 为每个 Bot 持久化身份记录，至少包含稳定 `id`、`name`、`persona`、`system_prompt`、`created_at`、`updated_at`，落盘于 `<workspace>/.asterwynd/supervisor/bots/<bot_id>.json`，并在同一 workspace 的新进程/重启后保持可读。Bot 级会话 SHALL 使用 id `bot-<bot_id>` 与 `SessionSnapshot.kind="bot_chat"`，经既有 `SessionStore` 持久化到 `<workspace>/.asterwynd/supervisor/bots/<bot_id>/sessions/`，与普通项目会话（`.asterwynd/sessions`）和 Worker run 分离；`bot-` 前缀 SHALL 纳入内部会话前缀集合，普通 hub 列表 SHALL NOT 暴露 Bot 会话。Bot 首次/后续消息 SHALL 可恢复既有会话历史（命中快照时经 `resume_snapshot` 重建），且 `Message.source` 随快照持久化/恢复。

Bot home 记忆 SHALL 落在 `<workspace>/.asterwynd/supervisor/bots/<bot_id>/memory/`，复用 `PersistentMemory`（显式 `memory_dir`、scope `<project-scope>:bot:<bot_id>`、label 为 `bot`），不同 Bot 之间与项目记忆之间 SHALL 互相隔离。Bot 级 loop SHALL 通过既有 `ContextBuilder` 注入 `BotIdentitySource`（身份/persona/system prompt）、`MemoryIndexSource`（bot home memory 摘要）与有界 Thread 摘要源，并注册 `SaveMemory`/`RecallMemory`/`SearchMemory`/`ResolveMemoryConflict` 写入/读取同一 bot home memory；Bot 级工具面 SHALL NOT 注册 Bash/Edit/Write。经 Bot 级 loop 保存的记忆 SHALL 在新进程/重启后的 Bot 对话上下文中被注入。

系统 SHALL 提供最小可用入口：CLI `asterwynd supervisor create-bot|bots|bot-chat|send|threads|thread-show` 与 Web API `/api/supervisor/bots*`、`/api/supervisor/threads*`。`supervisor.enabled` 默认 `false` 作为回退开关；关闭时构造 `SupervisorService` SHALL 报错、Web API SHALL 返回 403 `supervisor_disabled`、CLI SHALL 输出明确禁用错误；`web/server.py` 与 `agent/main.py` SHALL 懒导入 `agent.supervisor` 模块。

#### Scenario: Bot 身份与 Thread 记录重启后保留

- **GIVEN** 一个 Web/CLI 进程在 workspace `W` 创建 Bot（name/persona/system prompt）并产生 Thread 记录
- **WHEN** 新进程以同一 workspace 重建 `SupervisorService`（或重启 Web 服务）
- **THEN** `list_bots()`/`get_bot(id)` SHALL 返回相同的 Bot id/name/persona/system prompt
- **AND** Thread 元数据与 `<W>/.asterwynd/supervisor/threads/<thread_id>.jsonl` 日志 SHALL 完整可读
- **AND** 相同 `(source, dedupe_key)` 重放 SHALL 仍判定为 duplicate

#### Scenario: Bot home 记忆保存后跨重启注入

- **GIVEN** Bot 级 loop 调用 `SaveMemory` 保存一条 `type=user` 记忆
- **WHEN** 新进程以同一 workspace 重建服务并再次调用 Bot 对话
- **THEN** 记忆条目 SHALL 存在于 `<W>/.asterwynd/supervisor/bots/<bot_id>/memory/`
- **AND** 新进程首次 LLM 请求的 system context SHALL 含 `## Bot Identity`（含 Bot 名称/persona/system prompt）与 `## Bot Memory` 摘要
- **AND** 另一 Bot 的 home 记忆 SHALL NOT 看到该条目

#### Scenario: Bot 级会话与项目会话分离

- **GIVEN** 一次 Bot 对话 run 正常结束
- **WHEN** 检查持久化会话
- **THEN** 快照 SHALL 位于 Bot 专属 sessions 目录，`kind` 为 `bot_chat`，session id 为 `bot-<bot_id>`
- **AND** 普通项目 `SessionStore`（`.asterwynd/sessions`）SHALL NOT 包含该 Bot 会话快照
- **AND** 普通 session 列表/hub 可见性 SHALL 按内部前缀隐藏 Bot 会话

### Requirement: Thread 元数据 + RoomLog 复用与真相源边界

系统 SHALL 复用既有 `RoomLog`/`RoomEntry` JSONL 语义承载 Thread 日志（不新建第四套日志）：Thread 日志条目 SHALL 使用 `RoomEntry` 形状 `{seq, speaker, kind, text, ts}`（`kind ∈ {user, post, system}`），seq 经单 allocator 文件锁单调分配且跨重开连续；Thread SHALL 支持 per-member 持久化注入游标 `seen[member]`（存于 Thread metadata 并经 `RoomLog.advance_seen` 推进）与 `RoomLog` 三层有界注入（首见 12 / 增量 24 / 往轮 8）及 `render_lines`。Thread 元数据 SHALL 是轻量模型（<200 行），至少包含 `id/bot_id/goal/gate/budget.used/dedupe_key/subscriber_mode` 与 `worker` 引用字段（subagent_id/run_id/run_ids/result_refs/trace_refs）、`seen`、`status`；`subscriber_mode` SHALL 限定 `digest|live`、`gate` SHALL 限定 `open|blocked|passed`。

Thread SHALL 只存归属与摘要/ref，SHALL NOT 复制完整 messages、金额账本条目或 workflow 节点事件；`budget.used` SHALL 仅作为展示缓存（带 `display_cache: true`，tokens/runs），金额真相源保持为 `CostLedger`。Worker 忙时新消息的 queued 语义 SHALL 为：消息仍写入 Thread 日志并进入 Worker inbox，提交结果返回 `queued=true`（与既有 room round queued 语义同构）。系统 SHALL 在 design/文档中明确四真相源边界：`SessionStore`（transcript 唯一权威）、`WorkflowStore.events.jsonl`（单图节点事件）、`ledger.jsonl`（金额唯一权威）、Thread（RoomLog 承载归属与决策/摘要/ref）。

#### Scenario: Thread 元数据持久化与有界注入

- **GIVEN** Thread 写入若干 `user`/`post`/`system` 条目并推进成员游标
- **WHEN** 以新 `ThreadManager` 重开同一 workspace
- **THEN** Thread metadata（goal/gate/subscriber_mode/dedupe_key/worker refs/seen）SHALL 完整读回
- **AND** 日志 seq SHALL 连续、条目形状保持 `RoomEntry` 且跨重开继续递增
- **AND** `build_injection` SHALL 按 RoomLog 上限截断并区分 earlier/current，同时不修改游标直至显式 `advance_seen`

#### Scenario: Thread 只存摘要与 ref

- **GIVEN** Worker 产出超长结果（>100 字）并终态完成
- **WHEN** Worker 结果回写 Thread
- **THEN** Thread 日志条目 SHALL 只包含 ≤100 字摘要与 trace 链接，SHALL NOT 包含完整结果全文
- **AND** 完整结果 SHALL 落 artifact store 并由 `result_ref`/线程 worker refs 指向
- **AND** Thread metadata JSON SHALL NOT 包含 `messages` 或金额条目副本

### Requirement: Supervisor Router 每请求 read_only 与恰好 9 工具白名单

Slow Path Router SHALL 在每次请求时新构造，SHALL NOT 写入 `router_state.json` 或其它持久 router 状态文件；状态 SHALL 可由 Thread log/元数据重建。Router loop SHALL 以 `read_only` mode 运行、SHALL NOT 注册 Bash/Edit/Write 或编码工具；其 `ToolRegistry` 暴露的工具 schema SHALL 恰好等于 9 个白名单：`ListThreads`、`ReadThread`、`DispatchWorker`、`SteerWorker`、`CancelRun`、`AskUser`、`UpdateThread`、`GetWorkflow`、`ReadArtifact`。配置 `supervisor.router_model` 非空时 Router SHALL 绑定该轻量模型（不修改基础 LLM 对象）；为空时复用基础模型。Router loop 的最大迭代数 SHALL 受 `supervisor.router_max_iterations` 限制。Router 发起的 Worker 派发 SHALL NOT 继承 Router 的只读 mode ceiling；Worker SHALL 按 manager 配置的默认模式运行项目任务。

#### Scenario: 工具白名单精确且无写工具

- **GIVEN** 以 Supervisor 配置构造 Router
- **WHEN** 检查 Router loop 的可见工具 schema
- **THEN** 工具名集合 SHALL 恰好为 9 个白名单名称
- **AND** SHALL NOT 包含 Bash/Edit/Write
- **AND** 每次 `route()` 构造的 AgentLoop 对象 SHALL 是新实例，且 workspace 下不存在 `router_state.json`

#### Scenario: router_model 轻量绑定

- **GIVEN** 基础 LLM 模型为 `base-model`，配置 `supervisor.router_model: router-mini`
- **WHEN** 构造 Supervisor 服务
- **THEN** Router 使用的 LLM `model` SHALL 为 `router-mini`
- **AND** 基础 LLM 的 `model` 字段 SHALL 保持 `base-model`

#### Scenario: Router 派发的 Worker 具备项目执行模式

- **GIVEN** Slow Path Router 以 read_only 运行并通过 `DispatchWorker` 派发任务
- **WHEN** Worker run 开始执行
- **THEN** Worker session 的 mode SHALL 为 manager 默认模式（默认 `build`），SHALL NOT 被 Router 的只读上限钳成 `read_only`
- **AND** Worker 工具 schema SHALL 包含 Edit/Write/Read 等项目工具

### Requirement: Fast Path 路由、去重、自激抑制与排队

系统 SHALL 在 Slow Path 之前执行程序化 Fast Path：请求携带 `thread_id`、文本规则 `/thread <id>` 或 `@thread:<id>`、或命中明确动作映射时 SHALL 直接路由到对应 Thread 的 Worker，SHALL NOT 调用 Router LLM；缺 thread_id 的自由文本/需判断请求才 SHALL 调用一次每请求 Router。Fast Path 命中 Thread 且 Worker 空闲时 SHALL 启动新的 Worker run；Worker 忙时 SHALL 写入有界 Worker inbox 并返回 `queued=true`（不重复 raise）。请求带 `(source, dedupe_key)` 时系统 SHALL 以规范化 `source:key` 在 Thread metadata 中去重（按 Bot 范围、跨重启保留），命中 SHALL 返回 `status=duplicate` 且不产生 Router/Worker LLM 调用。请求带 `actor_run_id` 且匹配该 Bot 已派发 Worker 的 run_id/run_ids 时 SHALL 作为自激事件抑制并返回 `status=suppressed`（`reason=actor_self_stimulus`），不调用 LLM。

Worker 并发/排队/深度 SHALL 复用 `SubAgentManager` 许可证（默认 max_active=5、max_queued_runs=20、max_depth=3）：并发满时新 run `queued`，待排队队列满时返回 `queue_full`；Worker inbox SHALL 有界（默认 20），满时返回 `queue_full` 并保留已有队列项。

#### Scenario: 同 Bot 第二条消息走 Fast Path 不增 Router 调用

- **GIVEN** Bot 的第一个自由文本请求经 Slow Path Router 建立 Thread 并完成 Worker run
- **WHEN** 同一 Bot 以该 `thread_id`（或 `/thread <id> ...` 规则）发送第二条消息
- **THEN** 路由结果 `route` SHALL 为 `fast` 且 `thread_id` 相同
- **AND** Router LLM 调用次数 SHALL 不增加
- **AND** Thread 记录第二条用户消息并产生第二次 Worker 结果摘要

#### Scenario: 去重与自激抑制持久生效

- **GIVEN** 一条请求带 `source=trigger` 与 `dedupe_key=ci-77`，已建立 Thread 并完成 Worker
- **WHEN** 重复提交相同 `(source, dedupe_key)`，以及提交带该 Worker `run_id` 作为 `actor_run_id` 的请求
- **THEN** 重复请求 SHALL 返回 `status=duplicate`、`deduplicated=true` 与原 thread_id，LLM 调用次数不变
- **AND** 自激请求 SHALL 返回 `status=suppressed`，LLM 调用次数不变
- **AND** 新进程重启后相同 `(source, dedupe_key)` SHALL 仍判定 duplicate

#### Scenario: 并发消息进入忙 Worker inbox

- **GIVEN** Thread 的 Worker run 正在执行（LLM 调用进行中）
- **WHEN** 同一 Bot 以该 `thread_id` 再发一条消息
- **THEN** 响应 SHALL 为 `status=inbox_queued`、`queued=true`，并给出 `inbox_position`
- **AND** 消息 SHALL 写入 Thread 日志且 Router 调用次数保持 0（Fast Path）
- **AND** 下一轮 iteration 顶部注入该消息为 `Message(role="user", source="inbox")`，运行完成后 inbox 清空

### Requirement: Worker inbox iteration 顶部注入与结果回写/trace

`SubAgentManager` SHALL 提供 opt-in `worker_inbox_enabled`（默认 `false` 保持既有非 Supervisor 行为）：开启后同一 Worker 已有 active run 时 `run_subagent` SHALL NOT raise，而是把任务写入有界 Worker inbox 并返回 `status=inbox_queued`（满时返回 `queue_full`）；inbox 消息来源 SHALL 为 `inbox`。新 run 的首条 Worker 任务消息 source SHALL 继承 Supervisor 请求的 source（`user`/`trigger`/`watchdog`）。运行中的子 agent `AgentLoop` SHALL 通过 `inbox_drainer` 只在每轮 iteration 顶部 drain inbox 并追加 `Message(role="user", source="inbox")`，SHALL NOT 在 `on_event` 回调注入，且 SHALL 保持 tool_call/tool_result 配对合法。`AgentLoop` SHALL 提供 `runtime_tool_defaults` 开关（默认 `true` 保持既有构造点，Router 传 `false` 以保持精确 9 工具白名单）。

`SubAgentManager` SHALL 提供终态 run listener（每个 run 至多通知一次）。Supervisor listener SHALL 在 Worker 终态（completed/failed/cancelled/budget_exceeded）时：把完整结果写入 artifact store 并记录 `result_ref`；把 trace 归一化（含 `run_started`/`user_message`/既有步骤/`completion` 终态）并原子落盘 `<workspace>/.asterwynd/traces/<run_id>.json`；向 Thread 追加 ≤100 字摘要 + trace 链接日志条目并更新 worker refs 与展示缓存。Worker 支持取消（`CancelRun`/`cancel_run`）、超时（`timeout_s` 映射 run `max_time_s`，超时记 `budget_exceeded`）与失败（记 `failed`），三者 SHALL 都在 Thread 留下对应状态摘要与 trace completion；Worker 与 Router SHALL 复用 S1 共享 `CostLedger`，日预算不足时派发 SHALL 返回明确 `budget_exceeded` 原因且不调用 provider。

#### Scenario: Worker 结果 ≤100 字摘要 + trace 链接 + result_ref 详情

- **GIVEN** Worker 调用工具后以超长文本完成
- **WHEN** Worker 终态 listener 回写 Thread
- **THEN** Thread 日志条目 SHALL 为 `[completed] <≤100 字摘要> | trace: .asterwynd/traces/<run_id>.json`
- **AND** 完整结果 SHALL 保存于 `artifact://agent/worker-<run_id>/result`（`result_ref`）
- **AND** trace 文件 SHALL 存在且 steps 依次含 `run_started`、`user_message`、工具调用/结果步骤与末尾 `completion(status="completed")`
- **AND** 共享 `CostLedger` SHALL 记录 Worker 与 Router 的调用（含 `ts`）

#### Scenario: 取消、超时与失败

- **GIVEN** 一个正在运行的 Worker
- **WHEN** 调用 `CancelRun`/`cancel_run`；或在另一个 run 中启用 `timeout_s` 使运行超时；或 provider 抛异常
- **THEN** Thread SHALL 分别记录 `[cancelled]`、`[budget_exceeded]`、`[failed]` 摘要
- **AND** 对应 trace 文件 SHALL 以匹配的 `completion.status` 收尾
- **AND** 无需 provider 失败泄漏未捕获异常到调用方

#### Scenario: 日预算拒绝不调用 provider

- **GIVEN** 共享 `CostLedger` 当日已用超限且 `cost_budget.daily_usd > 0`
- **WHEN** Supervisor 派发 Worker 或进入 Slow Path Router
- **THEN** 结果 SHALL 返回 `status=budget_exceeded` 且含 `daily_usd_budget_exceeded` 结构化原因
- **AND** Router/Worker provider 调用次数 SHALL 为 0
- **AND** Fast Path 派发时 Thread SHALL 记录 `[budget_exceeded]` system 条目

#### Scenario: inbox 注入不破坏 tool_call 配对

- **GIVEN** Worker 第一轮 LLM 返回 tool_call，执行工具后进入下一轮
- **WHEN** inbox 在下一轮 iteration 顶部被 drain
- **THEN** 下一轮 LLM 输入消息序列 SHALL 保持 assistant tool_call 与对应 tool result 相邻配对
- **AND** 注入的 user 消息 SHALL 位于迭代顶部注入位置且 `source="inbox"`

### Requirement: Supervisor 端到端 Demo 可测试化

系统 SHALL 提供可重复运行的确定性测试/命令演示以下闭环：向 Bot 投递一条自由文本任务（如「修 test_x」）→ Slow Path Router 建/复用 Thread 并 `DispatchWorker` → Worker 在项目中执行 → 完成后 Thread 追加 ≤100 字摘要 + trace 链接；并覆盖同 Bot 第二条消息、并发 inbox、去重/自激抑制、重启持久化。测试套件 SHALL 位于 `tests/supervisor/` 平行目录；`supervisor.enabled` 默认关闭时既有入口行为 SHALL 保持不变。

#### Scenario: 确定性端到端 Demo 测试

- **GIVEN** 配置 `supervisor.enabled=true`，注入确定性脚本 LLM
- **WHEN** 运行 `tests/supervisor/test_s2_e2e.py` 中的 Demo 测试
- **THEN** Bot 一条自由文本请求 SHALL 经 Router 创建 Thread 并派发 1 个 Worker
- **AND** Worker 完成后 Thread 日志 SHALL 有用户条目与 `[completed] <≤100 字摘要> | trace: ...` 条目
- **AND** trace 文件、result_ref 与 ledger 记录 SHALL 可验证
- **AND** 同一 Bot 第二条消息/并发 inbox/去重/重启持久化测试 SHALL 通过
