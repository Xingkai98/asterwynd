# supervisor 规格

## Purpose

定义 Personal Agent v1 的 Supervisor / Bot / Thread / Worker 能力域：Bot 持久身份/会话/home 记忆、Thread 元数据 + RoomLog 复用与四真相源边界、每请求 read_only 9 工具 Router、Fast/Slow 路由（去重/自激抑制/排队）、Worker inbox 与结果摘要/trace/取消超时失败/预算，以及 CLI 与 Web API 入口。

## Requirements

### Requirement: Bot 级持久身份、会话与 home 记忆

系统 SHALL 为每个 Bot 持久化身份记录，至少包含稳定 `id`、`name`、`persona`、`system_prompt`、`created_at`、`updated_at`，落盘于 `<workspace>/.asterwynd/supervisor/bots/<bot_id>.json`，并在同一 workspace 的新进程/重启后保持可读。Bot 级会话 SHALL 使用 id `bot-<bot_id>` 与 `SessionSnapshot.kind="bot_chat"`，经既有 `SessionStore` 持久化到 `<workspace>/.asterwynd/supervisor/bots/<bot_id>/sessions/`，与普通项目会话（`.asterwynd/sessions`）和 Worker run 分离；`bot-` 前缀 SHALL 纳入内部会话前缀集合，普通 hub 列表 SHALL NOT 暴露 Bot 会话。Bot 首次/后续消息 SHALL 可恢复既有会话历史（命中快照时经 `resume_snapshot` 重建），且 `Message.source` 随快照持久化/恢复。

Bot home 记忆 SHALL 落在 `<workspace>/.asterwynd/supervisor/bots/<bot_id>/memory/`，复用 `PersistentMemory`（显式 `memory_dir`、scope `<project-scope>:bot:<bot_id>`、label 为 `bot`），不同 Bot 之间与项目记忆之间 SHALL 互相隔离。Bot 级 loop SHALL 通过既有 `ContextBuilder` 注入 `BotIdentitySource`（身份/persona/system prompt）、`MemoryIndexSource`（bot home memory 摘要）与有界 Thread 摘要源，并注册 `SaveMemory`/`RecallMemory`/`SearchMemory`/`ResolveMemoryConflict` 写入/读取同一 bot home memory；Bot 级工具面 SHALL NOT 注册 Bash/Edit/Write。经 Bot 级 loop 保存的记忆 SHALL 在新进程/重启后的 Bot 对话上下文中被注入。

同一进程内对同一 Bot 的并发 `bot_chat` SHALL 串行化（per-Bot `asyncio.Lock`），保证并发调用不交错共享 `messages`/`resume_snapshot` 且 `SessionStore` 快照不丢消息、保持调用顺序；跨进程并发写同一 Bot 快照属明确非目标（last-write-wins，风险须写入 design/文档）。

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

#### Scenario: 并发 Bot chat 串行化且快照完整

- **GIVEN** 同一 Bot 的两个并发 `bot_chat` 调用（第一个 run 尚在执行）
- **WHEN** 等待两个调用完成
- **THEN** 第二个调用 SHALL 等待第一个 run 结束后才发起 LLM 调用（不交错共享消息）
- **AND** 持久化 `SessionStore` 快照 SHALL 依次包含两条 user 消息与两条 assistant 回复

#### Scenario: Bot 级会话与项目会话分离

- **GIVEN** 一次 Bot 对话 run 正常结束
- **WHEN** 检查持久化会话
- **THEN** 快照 SHALL 位于 Bot 专属 sessions 目录，`kind` 为 `bot_chat`，session id 为 `bot-<bot_id>`
- **AND** 普通项目 `SessionStore`（`.asterwynd/sessions`）SHALL NOT 包含该 Bot 会话快照
- **AND** 普通 session 列表/hub 可见性 SHALL 按内部前缀隐藏 Bot 会话

### Requirement: Thread 元数据 + RoomLog 复用与真相源边界

系统 SHALL 复用既有 `RoomLog`/`RoomEntry` JSONL 语义承载 Thread 日志（不新建第四套日志）：Thread 日志条目 SHALL 使用 `RoomEntry` 形状 `{seq, speaker, kind, text, ts}`（`kind ∈ {user, post, system}`），seq 经单 allocator 文件锁单调分配且跨重开连续；Thread SHALL 支持 per-member 持久化注入游标 `seen[member]`（存于 Thread metadata 并经 `RoomLog.advance_seen` 推进）与 `RoomLog` 三层有界注入（首见 12 / 增量 24 / 往轮 8）及 `render_lines`。Thread 元数据 SHALL 是轻量模型（<200 行），至少包含 `id/bot_id/goal/gate/budget.used/dedupe_key/subscriber_mode` 与 `worker` 引用字段（subagent_id/run_id/run_ids/result_refs/trace_refs）、`seen`、`status`；`subscriber_mode` SHALL 限定 `digest|live`、`gate` SHALL 限定 `open|blocked|passed`。

Thread SHALL 只存归属与摘要/ref，SHALL NOT 复制完整 messages、金额账本条目或 workflow 节点事件；Thread 日志条目 `text` SHALL 有界（固定常量 `THREAD_LOG_TEXT_LIMIT = 240` 字符，超出截断并带省略标记；该上限不随 `supervisor.summary_chars` 配置变化，后者仅控制 Worker 终态结果摘要、默认 100 且 `<=100`），用户输入在 Thread 日志中只保留有界摘要，完整任务正文保留在 Worker/AgentLoop transcript，SHALL NOT 无界原样写入 Thread 日志；`budget.used` SHALL 仅作为展示缓存（带 `display_cache: true`，tokens/runs），金额真相源保持为 `CostLedger`。Worker 忙时新消息的 queued 语义 SHALL 为：消息仍写入 Thread 日志并进入 Worker inbox，提交结果返回 `queued=true`（与既有 room round queued 语义同构）。系统 SHALL 在 design/文档中明确四真相源边界：`SessionStore`（transcript 唯一权威）、`WorkflowStore.events.jsonl`（单图节点事件）、`ledger.jsonl`（金额唯一权威）、Thread（RoomLog 承载归属与决策/摘要/ref）。

#### Scenario: Thread 元数据持久化与有界注入

- **GIVEN** Thread 写入若干 `user`/`post`/`system` 条目并推进成员游标
- **WHEN** 以新 `ThreadManager` 重开同一 workspace
- **THEN** Thread metadata（goal/gate/subscriber_mode/dedupe_key/worker refs/seen）SHALL 完整读回
- **AND** 日志 seq SHALL 连续、条目形状保持 `RoomEntry` 且跨重开继续递增
- **AND** `build_injection` SHALL 按 RoomLog 上限截断并区分 earlier/current，同时不修改游标直至显式 `advance_seen`

#### Scenario: 长用户输入在 Thread 日志有界

- **GIVEN** 一条超过 1000 字符的用户消息进入 Fast Path Thread
- **WHEN** 该消息被写入 Thread 日志
- **THEN** Thread 日志条目 `text` SHALL 不超过 `THREAD_LOG_TEXT_LIMIT`（240 字符）并带截断标记
- **AND** 完整原文 SHALL NOT 出现在 Thread 日志中
- **AND** 派发给 Worker 的 task 消息 SHALL 仍保留完整原文

#### Scenario: Thread 只存摘要与 ref

- **GIVEN** Worker 产出超长结果（>100 字）并终态完成
- **WHEN** Worker 结果回写 Thread
- **THEN** Thread 日志条目 SHALL 只包含 ≤100 字摘要与 trace 链接，SHALL NOT 包含完整结果全文
- **AND** 完整结果 SHALL 落 artifact store 并由 `result_ref`/线程 worker refs 指向
- **AND** Thread metadata JSON SHALL NOT 包含 `messages` 或金额条目副本

### Requirement: Supervisor Router 每请求 read_only 与恰好 9 工具白名单

Slow Path Router SHALL 在每次请求时新构造，SHALL NOT 写入 `router_state.json` 或其它持久 router 状态文件；状态 SHALL 可由 Thread log/元数据重建。Router loop SHALL 以 `read_only` mode 运行、SHALL NOT 注册 Bash/Edit/Write 或编码工具；其 `ToolRegistry` 暴露的工具 schema SHALL 恰好等于 9 个白名单：`ListThreads`、`ReadThread`、`DispatchWorker`、`SteerWorker`、`CancelRun`、`AskUser`、`UpdateThread`、`GetWorkflow`、`ReadArtifact`。配置 `supervisor.router_model` 非空时 Router SHALL 绑定该轻量模型（不修改基础 LLM 对象）；为空时复用基础模型。Router loop 的最大迭代数 SHALL 受 `supervisor.router_max_iterations` 限制。Router 发起的 Worker 派发 SHALL NOT 继承 Router 的只读 mode ceiling；Worker SHALL 按 manager 配置的默认模式运行项目任务。Router 的 9 工具 SHALL 按每请求 `RouterContext.bot_id` 强制 Bot/Thread 归属鉴权：`ListThreads` 指定其他 `bot_id`、`ReadThread`/`UpdateThread`/`DispatchWorker`/`SteerWorker`/`CancelRun` 访问非当前 Bot 的 Thread/Worker、`ReadArtifact` 访问非当前 Bot 的 worker/bot artifact、`GetWorkflow` 访问已有其他 Bot 归属的 workflow SHALL 返回明确错误（`forbidden_bot`/`thread_not_owned`/`artifact_not_owned`/`workflow_not_owned`）且 SHALL NOT 读取、修改或取消目标资源；`AskUser` 无 Bot 归属状态。`SteerWorker`/`CancelRun` 传入的 `thread_id` 与 `subagent_id` SHALL **分别独立**按当前 Bot 校验，且两者必须绑定到同一 Thread：自有 `thread_id` + 他 Bot `subagent_id` SHALL 返回 `thread_not_owned`，同 Bot 但 thread 与 subagent 不属于同一 Thread SHALL 返回 `thread_subagent_mismatch`，SHALL NOT 注入 inbox 或取消运行。工作流归属无法判定（调度器未注册，例如进程重启后；或节点无任何可归属 subagent/owner 证据）时 `GetWorkflow` 与 `ReadArtifact` 的 workflow ref SHALL **fail-closed** 返回明确错误（`workflow_ownership_unavailable` / 对 artifact 为 `artifact_not_owned` 且 `forbidden=true, reason=workflow_ownership_unavailable`），SHALL NOT 放行任何 Bot；`ReadArtifact` SHALL 允许当前 Bot 自有 Bot session（`agent/bot-<bot_id>/...`）与自有 Worker run（scope 为 run_id，即 Worker tool-result spill refs）的 agent artifact，以及有归属证据且属当前 Bot 的 workflow artifact，其他 agent artifact SHALL 拒绝。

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

#### Scenario: 跨 Bot Router 工具越权被明确拒绝

- **GIVEN** Bot A 的 Router 上下文与 Bot B 拥有的 Thread、活跃 Worker run、artifact 与 workflow
- **WHEN** Bot A 的 Router 调用 `ListThreads(bot_id=B)`、`ReadThread`/`UpdateThread`/`DispatchWorker`/`SteerWorker`/`CancelRun` 指向 Bot B 的 Thread、`ReadArtifact` 指向 Bot B 的 artifact、`GetWorkflow` 指向 Bot B 的 workflow
- **THEN** 每个调用 SHALL 返回明确错误（`forbidden_bot`/`thread_not_owned`/`artifact_not_owned`/`workflow_not_owned`）
- **AND** Bot B 的 Thread 日志、goal/gate 元数据、Worker inbox 与运行状态 SHALL 保持不变（活跃 run 不被取消、inbox 不增加）
- **AND** Bot B 自己的 Router 上下文 SHALL 仍可读取自己的 Thread 与 artifact

#### Scenario: thread_id 与 subagent_id 混合越权/绑定不一致被拒绝

- **GIVEN** Bot A 自有 Thread A（绑定 Worker A）与 Bot B 的 Thread B（绑定活跃 Worker B），以及 Bot A 的另一 Thread A2（绑定 Worker A2）
- **WHEN** Bot A 以自有 `thread_id=A` 同时传 `subagent_id=Worker B` 调用 `SteerWorker`/`CancelRun`，以及以 `thread_id=A` + `subagent_id=Worker A2` 调用
- **THEN** 前者 SHALL 返回 `error=thread_not_owned`，不向 Worker B inbox 写入消息、不取消 Worker B 运行
- **AND** 后者 SHALL 返回 `error=thread_subagent_mismatch`，不影响 Worker A2
- **AND** Bot A 只传自有 `subagent_id` 的合法调用 SHALL 仍可解析到对应自有 Thread

#### Scenario: 工作流归属未知时 fail-closed 与自有 spill ref 允许

- **GIVEN** 一个已落盘的 workflow artifact 与当前服务实例中未注册调度器的 workflow，或该调度器节点无 owner 证据
- **WHEN** 任意 Bot 的 Router 经 `ReadArtifact`/`GetWorkflow` 访问该 workflow
- **THEN** 读取 SHALL 被拒绝（`artifact_not_owned` + `forbidden=true` + `reason=workflow_ownership_unavailable` / `workflow_ownership_unavailable`），content 为空
- **AND** 新进程重启后（调度器注册表丢失）同一读取 SHALL 同样 fail-closed
- **AND** 当前 Bot 自有 Worker run 的 tool-result spill ref（`artifact://agent/<run_id>/<key>`）与自有 Bot session ref（`artifact://agent/bot-<bot_id>/<key>`）SHALL 可读，其他 Bot 读取同一 ref SHALL 被拒绝

#### Scenario: Router 派发的 Worker 具备项目执行模式

- **GIVEN** Slow Path Router 以 read_only 运行并通过 `DispatchWorker` 派发任务
- **WHEN** Worker run 开始执行
- **THEN** Worker session 的 mode SHALL 为 manager 默认模式（默认 `build`），SHALL NOT 被 Router 的只读上限钳成 `read_only`
- **AND** Worker 工具 schema SHALL 包含 Edit/Write/Read 等项目工具

### Requirement: Fast Path 路由、去重、自激抑制与排队

系统 SHALL 在 Slow Path 之前执行程序化 Fast Path：请求携带 `thread_id`、文本规则 `/thread <id>` 或 `@thread:<id>`、或命中明确动作映射时 SHALL 直接路由到对应 Thread 的 Worker，SHALL NOT 调用 Router LLM；缺 thread_id 的自由文本/需判断请求才 SHALL 调用一次每请求 Router。Fast Path 命中 Thread 且 Worker 空闲时 SHALL 启动新的 Worker run；Worker 忙时 SHALL 写入有界 Worker inbox 并返回 `queued=true`（不重复 raise）。请求带 `(source, dedupe_key)` 时系统 SHALL 以规范化 `source:key` 在 Thread metadata 中去重（按 Bot 范围、跨重启保留），命中 SHALL 返回 `status=duplicate` 且不产生 Router/Worker LLM 调用。请求带 `actor_run_id` 且匹配该 Bot 已派发 Worker 的 run_id/run_ids 时 SHALL 作为自激事件抑制并返回 `status=suppressed`（`reason=actor_self_stimulus`），不调用 LLM。

Worker 并发/排队/深度 SHALL 复用 `SubAgentManager` 许可证（默认 max_active=5、max_queued_runs=20、max_depth=3）：并发满时新 run `queued`，待排队队列满时返回 `queue_full`；Worker inbox SHALL 有界（默认 20），满时返回 `queue_full` 并保留已有队列项。

显式 Fast Path 动作 `explicit_action` SHALL 限定为 `dispatch`/`steer`/`cancel`：未知动作 SHALL 返回 `status=error, error=unknown_action` 且 SHALL NOT 派发 Worker 或写 LLM 调用；显式动作缺少 `thread_id` SHALL 返回 `error=missing_thread_id`；`cancel`/`steer` SHALL 与其他 Fast Path 动作一样写入有界 Thread 日志并附加 `(source, dedupe_key)` 去重键（重复取消请求 SHALL 命中 duplicate）。`/thread <id>` 与 `@thread:<id>` 规则 SHALL 仅剥离命令前缀并把剩余正文作为任务；无正文时 SHALL 返回 `status=error, error=empty_message`，SHALL NOT 把命令前缀当任务派发或写入 Thread。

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

#### Scenario: 显式动作与规则边界

- **GIVEN** 一个 Bot 与已有 Thread
- **WHEN** 提交 `explicit_action=unknown`、缺少 `thread_id` 的显式动作、仅 `/thread <id>`/`@thread:<id>` 无正文的请求，以及带 `dedupe_key` 的 `explicit_action=cancel`
- **THEN** 未知动作与缺失 `thread_id` SHALL 返回对应 `unknown_action`/`missing_thread_id` 错误且不调用 Worker LLM
- **AND** 无正文规则 SHALL 返回 `empty_message` 且不写入 Thread/不派发命令前缀
- **AND** cancel SHALL 写入有界用户日志、附加 dedupe_key 并取消运行；重复同一 cancel `(source, dedupe_key)` SHALL 返回 duplicate

#### Scenario: 并发消息进入忙 Worker inbox

- **GIVEN** Thread 的 Worker run 正在执行（LLM 调用进行中）
- **WHEN** 同一 Bot 以该 `thread_id` 再发一条消息
- **THEN** 响应 SHALL 为 `status=inbox_queued`、`queued=true`，并给出 `inbox_position`
- **AND** 消息 SHALL 写入 Thread 日志且 Router 调用次数保持 0（Fast Path）
- **AND** 下一轮 iteration 顶部注入该消息为 `Message(role="user", source="inbox")`，运行完成后 inbox 清空

### Requirement: Worker inbox iteration 顶部注入与结果回写/trace

`SubAgentManager` SHALL 提供 opt-in `worker_inbox_enabled`（默认 `false` 保持既有非 Supervisor 行为）：开启后同一 Worker 已有 active run 时 `run_subagent` SHALL NOT raise，而是把任务写入有界 Worker inbox 并返回 `status=inbox_queued`（满时返回 `queue_full`）；inbox 消息来源 SHALL 为 `inbox`。新 run 的首条 Worker 任务消息 source SHALL 继承 Supervisor 请求的 source（`user`/`trigger`/`watchdog`）。运行中的子 agent `AgentLoop` SHALL 通过 `inbox_drainer` 只在每轮 iteration 顶部 drain inbox 并追加 `Message(role="user", source="inbox")`，SHALL NOT 在 `on_event` 回调注入，且 SHALL 保持 tool_call/tool_result 配对合法。`AgentLoop` SHALL 提供 `runtime_tool_defaults` 开关（默认 `true` 保持既有构造点，Router 传 `false` 以保持精确 9 工具白名单）。

`SubAgentManager` 在 run 终态（completed/end_turn、failed、cancelled、budget_exceeded）收尾时，若该 Worker inbox 仍有等待项 SHALL 确定性 drain inbox 并以 `Message(source="inbox")` 为同一 session 创建一个后续 run（保持原 depth/parent 身份与预算准入）；若后续 run 准入/日预算预留失败 SHALL 形成明确终态 run 并通知 listener，SHALL NOT 静默丢弃已入队消息。Supervisor `wait_for_thread` SHALL 等待终态提升出的后续 run 完成，保证不存在「返回 `inbox_queued`/`queued=true` 后 Thread 已 completed 而 inbox 仍有积压且无人处理」的状态。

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

#### Scenario: end_turn 终态不丢失忙时入队消息

- **GIVEN** Worker 首 run 正在执行且首轮 LLM 返回 `end_turn`（无下一轮 iteration）
- **WHEN** 执行期间同一 Worker inbox 已入队一条 follow-up 消息
- **THEN** 首 run 终态后系统 SHALL 自动以 inbox 内容创建后续 run（`Message(source="inbox")`）并执行完成
- **AND** Thread SHALL 依次记录两个 run 的 ≤100 字摘要 + trace 链接，`worker.run_ids`/`trace_refs` 与 `budget.used.runs` SHALL 包含两个 run
- **AND** run 完成后 `inbox_size` SHALL 为 0 且 Worker LLM 调用次数增加（消息不再滞留）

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

### Requirement: 只读 Trigger 框架与源边界

系统 SHALL 提供只读 Trigger 框架（`agent/triggers/`）：统一的 `TriggerEvent` 事件模型、只读源注册与轮询（`TriggerSource`）、事件过滤/路由规划（`TriggerFilter`）、有界事件队列（`TriggerBus`）与事件证据记录。Trigger 源 SHALL 为只读：基类 `read_only=True`，源只允许 `poll(now)` 产生事件，SHALL NOT 接收 `SupervisorService`、执行工具写操作或调用审批；注册非只读源或未实现保留源 SHALL 被拒绝。事件携带 `read_only=True`，其 `explicit_action` SHALL 只允许为空或 `dispatch`；出现 `approve`/`write` 等禁用动作 SHALL 在进入 `SupervisorService` 前拒绝（`readonly_source_action_forbidden`）并记录证据，SHALL NOT 更新 Thread gate 或触发审批。系统 SHALL 预留 `benchmark`/`ci`/`im` 源接口（`ReservedTriggerSource`）但不实现、不启用；配置显式启用保留源 SHALL fail-closed 报配置错误，直接实例化/poll SHALL 抛未实现错误。Trigger 源状态与事件证据 SHALL 落 `<workspace>/.asterwynd/supervisor/triggers/`（`state/<source_id>.json` 与单 allocator `evidence.jsonl`），SHALL NOT 新建 transcript/账本/节点日志等第四套真相源；Thread 日志继续以既有 `RoomLog` 承载事件摘要。

#### Scenario: 非只读源与保留源被拒绝

- **GIVEN** 一个声明 `read_only=False` 的自定义源与保留的 `ci`/`benchmark`/`im` 源
- **WHEN** 尝试注册到 TriggerBus 或配置启用保留源
- **THEN** 非只读源注册 SHALL 抛只读边界错误
- **AND** 保留源配置 `enabled: true` SHALL 抛 `ConfigError`，直接 `poll` SHALL 抛未实现错误
- **AND** 已注册源集合只包含 `cron`/`fs` 只读实现

#### Scenario: 只读源禁用动作被拒绝且有证据

- **GIVEN** 一个 TriggerEvent 携带 `explicit_action="approve"` 或 `"write"`
- **WHEN** 经 TriggerRuntime 派发该事件
- **THEN** 派发 SHALL 返回 `readonly_source_action_forbidden`
- **AND** SHALL NOT 调用 Supervisor Router/Worker 或修改 Thread gate
- **AND** 事件证据 SHALL 记录 rejected 状态与原因

### Requirement: cron 与 fs 只读触发源

系统 SHALL 实现两个只读 Trigger 源：

1. `cron` 源 SHALL 支持 5 字段 cron 表达式（`minute hour day-of-month month day-of-week`，UTC；支持 `*`、`*/n`、范围、步长与列表；dow 0/7 为周日）或正整数 `every_seconds` 二选一；按注入时钟 `now` 计算 UTC 时间桶；同一时间桶 SHALL 只产生一次事件，未 ack 的已产生事件在下一轮 poll/重启后 SHALL 重试而非静默丢弃（`ack` 后提交、`release` 后同桶重试）；相对上次 poll 错过的匹配分钟/区间桶 SHALL 补发（catch-up，单次有界 512 桶），事件含 source_id、触发时间桶与证据。派发失败（error/router_error/queue_full/budget_exceeded）或总线未入队时 SHALL 保持该桶 pending 不提交，保证下一轮可重试。
2. `fs` 源 SHALL 监控配置的 workspace 相对路径（拒绝绝对路径、`..`、`~` 与越界路径），首轮建立文件指纹基线不派发事件；后续 poll 通过快照 diff 产生 `created`/`modified`/`deleted` 事件（按路径排序），默认忽略 `.git`/`.asterwynd`/`__pycache__`/`.venv`/`node_modules`/`*.pyc` 及配置的 ignore_patterns。事件 SHALL 记录来源/路径/操作/指纹证据；去重键 SHALL 包含持久化单调递增的变更序号（`seq<N>`），保证删除→重建→再删除及内容回退旧值仍产生不同事件（不被 S2 Thread 持久去重永久吞掉）。扫描文件/目录发生 OSError 时 SHALL 保留上次指纹并跳过该轮比较，SHALL NOT 误报 deleted/created；恢复后仅在内容确实变化时报告 modified。

fs 源 SHALL 实施 self-write 抑制：Agent 通过 Write/Edit 工具成功写出的文件变更 SHALL NOT 再次触发自身。Write/Edit 成功写盘后 SHALL 记录持久化 self-write 指纹（路径 + sha256/size/mtime_ns + tool + actor_run_id）；观察者 SHALL 由 SupervisorService 构造时挂载到 Worker 共享 WorkspacePolicy（独立于 TriggerRuntime 生命周期，Web/CLI supervisor send 与 Worker 写路径均覆盖），TriggerRuntime SHALL 复用该共享 registry。fs poll 遇到与 self-write 指纹匹配的新增/修改 SHALL 不产生待派发事件、更新基线并写入 `self_write_suppressed` 证据（含路径/操作/指纹/actor_run_id，证据顶层 `actor_run_id` 亦 SHALL 为该 actor）；匹配应跨进程重启有效，且匹配消费后同一路径后续外部变更 SHALL 仍能产生事件。self-write 观察与证据写失败 SHALL 不影响 Write/Edit 正常返回。

#### Scenario: cron 按时间桶产生事件且重复 poll 不重复

- **GIVEN** cron 源配置 `every_seconds: 60`（或匹配当前 UTC 分钟的 5 字段表达式）
- **WHEN** 在同一时间桶内多次 poll，随后进入下一时间桶再 poll
- **THEN** 同一时间桶 SHALL 最多产生一次事件
- **AND** 下一时间桶 SHALL 产生新事件
- **AND** 新进程重开同一 workspace 后同一时间桶 SHALL 仍不重复产生事件

#### Scenario: fs 快照 diff 产生变化事件

- **GIVEN** fs 源监控相对路径 `docs` 且首轮 poll 已建立基线
- **WHEN** 外部新增、修改、删除 `docs` 下文件后再次 poll
- **THEN** SHALL 分别产生 `created`/`modified`/`deleted` 事件
- **AND** 事件证据 SHALL 包含 source_id、path、op 与文件指纹
- **AND** 被忽略路径（如 `.git`/`.asterwynd`/`__pycache__`）SHALL NOT 产生事件

#### Scenario: Agent 自身写入被 self-write 抑制且留下证据

- **GIVEN** 一个由 Supervisor Worker 通过 Write 或 Edit 工具写入的被监控文件
- **WHEN** fs 源随后 poll 到该文件变更
- **THEN** fs 源 SHALL 抑制该变更，不产生待派发事件、不触发新的 Router/Worker 调用
- **AND** 事件证据 SHALL 记录 `self_write_suppressed`（含 path、op、指纹与 actor_run_id）
- **AND** 同一路径后续外部写入不同内容 SHALL 正常产生事件

#### Scenario: cron 错过分钟补发且派发失败可重试

- **GIVEN** 一个 `*/5 * * * *` cron 源在 12:04 poll 后，下一次 poll 发生在 12:06
- **WHEN** 12:06 poll
- **THEN** 系统 SHALL 补发 12:05 时间桶事件并标记 `caught_up=true`
- **AND** 若该事件派发返回 `error`/`router_error`/`queue_full`/`budget_exceeded`，该桶 SHALL 保持 pending，下一次同分钟 poll SHALL 重新返回并重试
- **AND** 派发成功/重复/抑制后 ack 提交，同一分钟再次 poll SHALL NOT 重复产生事件

#### Scenario: fs 去重序号与扫描错误不误报

- **GIVEN** fs 源监控文件并建立基线
- **WHEN** 文件经历删除→重建→再删除，或内容 v1→v2→v1 回退；并发生一次文件/目录扫描 OSError
- **THEN** 每次独立变更 SHALL 产生不同 dedupe key（含持久化单调 `seq`），不得被 Thread 持久去重吞掉
- **AND** 扫描 OSError 轮次 SHALL NOT 产生 deleted/created 事件，恢复后仍按真实变化报告一次 modified

#### Scenario: Web/supervisor send Worker 写入被后续 fs poll 抑制

- **GIVEN** 未构造 TriggerRuntime 的 SupervisorService（含 Web/CLI supervisor send）触发 Worker 通过 Write/Edit 写入被监控文件
- **WHEN** 另一进程/后续 fs 源 poll 该 workspace
- **THEN** Worker 写入指纹 SHALL 已由 SupervisorService 挂载的观察者持久化并携带 actor_run_id
- **AND** fs poll SHALL 产生 `self_write_suppressed` 证据且不派发新 Worker/Thread 事件

### Requirement: Trigger 事件流转、Fast/Slow 路由与去重抑制

Trigger 事件 SHALL 统一经 `SupervisorService.send_message(..., source="trigger")` 送达 Bot/Thread/Worker：Worker 初始任务消息 `Message.source` SHALL 为 `trigger`（不得回落 `user`），Thread 日志以 `speaker=trigger` 记录有界摘要。路由规则 SHALL 为：

- 事件显式 `thread_id` 或命中配置规则映射（按 `source`/`source_id`/`event_type`/`path_prefix` 映射到 `thread_id`/`bot_id`）SHALL 走 Fast Path 程序化直通，不调用 Supervisor Router LLM；同 Thread 后续事件 SHALL 继续走 Fast Path，Router/决策调用数不增加。
- 缺失 `thread_id` 的自由文本、无规则映射或规则映射冲突 SHALL 走 Slow Path，每题请求构造 read_only 每请求 Router；缺失 bot 或空事件文本 SHALL 拒绝并记录证据。
- `(source, dedupe_key)` 去重 SHALL 复用 S2 Thread metadata 持久去重，触发层将源类型与 source_id 纳入 dedupe 命名空间；重复事件 SHALL 返回 `status=duplicate` 且不调用 Router/Worker。
- 事件携带 `actor_run_id` 且匹配该 Bot 已派发 Worker run 时 SHALL 被抑制（`status=suppressed`, `reason=actor_self_stimulus`），不调用 LLM。
- 超限排队 SHALL 复用 S2 Worker inbox / `SubAgentManager` 许可证（max_active=5 / max_queued_runs=20 / max_depth=3 / inbox 上限）：Worker 忙时事件写 inbox 返回 `queued=true`/`inbox_queued`，满时返回 `queue_full` 并保留已有队列项；TriggerBus pending 队列超过 `max_pending_events` SHALL 显式记录 `queue_full` 证据并保留已有 pending 项。

运行中 Worker 收到后续触发事件时，注入 SHALL 只发生在 `AgentLoop._run` 下一轮 iteration 顶部（沿用 S2 `inbox_drainer`），内容为 `Message(source="inbox")`；SHALL NOT 在 `on_event` 回调注入，且不破坏 assistant tool_call 与 tool result 配对。

#### Scenario: 同 Thread 第二条触发事件不走 Router

- **GIVEN** 一个 Bot 与同一 Thread 的规则映射（或首事件建立 Thread 后第二事件指定同一 thread_id）
- **WHEN** 同一 Thread 连续派发两条触发事件
- **THEN** 两条事件 SHALL 均走 Fast Path 直投 Worker 处理
- **AND** Router LLM 调用/决策次数 SHALL 不因第二条事件增加
- **AND** Thread 记录两条 `speaker=trigger` 摘要与对应的 Worker 结果摘要

#### Scenario: 运行中注入指令在下一轮可见

- **GIVEN** 一个 Worker 正在运行（第一个 LLM 响应含 tool_call），另一个触发事件以同一 thread_id 到达
- **WHEN** Worker 结束当前迭代并开始下一轮 iteration
- **THEN** 事件 SHALL 进入 Worker inbox 并在下一轮顶部 drain 为 `Message(role="user", source="inbox")`
- **AND** 下一轮 LLM 输入 SHALL 包含该注入指令内容
- **AND** 上一轮 assistant tool_call 与 tool result 保持相邻合法配对
- **AND** 事件与 inbox 条目 SHALL 不漏不重（Thread/摘要各一次）

#### Scenario: dedupe、actor 自激抑制与超限 queue_full

- **GIVEN** 已由触发事件建立并完成的 Thread 与 Worker run，以及正在运行的 Worker
- **WHEN** 重复提交相同 `(source, source_id, dedupe_key)` 的事件、提交 `actor_run_id` 为该 Worker run 的事件、并继续向忙 Worker 提交超过 inbox 上限的事件
- **THEN** 重复事件 SHALL 返回 `duplicate`，自激事件 SHALL 返回 `suppressed/actor_self_stimulus`，两者均不调用 Router/Worker
- **AND** 忙 Worker 前若干事件 SHALL 排队为 `inbox_queued`，超过上限的事件 SHALL 返回 `queue_full` 且不丢弃既有队列项
- **AND** 所有结果与拒绝 SHALL 写入事件证据

#### Scenario: cron 与 fs 事件驱动 Bot 并走通 trace 与 Thread 摘要

- **GIVEN** 已启用 triggers、配置好的 cron 源与 fs 源、以及脚本化 Router/Worker LLM
- **WHEN** cron 到点产生事件并执行 `run-once`；随后外部修改被监控文件产生 fs 事件并执行 `run-once`
- **THEN** 两者 SHALL 驱动对应 Bot/Thread 的 Worker 运行并完成
- **AND** Thread 摘要 SHALL 包含触发事件与 Worker 结果（≤100 字摘要 + trace 链接）
- **AND** Worker trace 文件 SHALL 落盘且可回读
- **AND** 事件证据 SHALL 记录来源（cron/fs）、路由与终态

### Requirement: 非 daemon Trigger 入口与默认关闭回退

系统 SHALL 提供非 daemon 的可测试/可手动运行入口：`TriggerRuntime.run_once(now=..., source=..., wait=..., timeout=...)`（服务内嵌/测试）与 CLI `asterwynd supervisor triggers list|run-once`。系统 SHALL NOT 启动常驻 daemon 或后台轮询循环；文档 SHALL 说明如何通过手动或外部调度反复调用 `run-once`。`triggers.enabled` SHALL 默认 `false` 作为回退开关：关闭时 `TriggerRuntime` 构造 SHALL 抛禁用错误（`TriggersDisabledError`）、CLI `run-once` SHALL 输出 `triggers is disabled` 并非零退出；开启时仍要求 `supervisor.enabled=true`。`triggers.enabled=false` 时 Trigger 源、`TriggerRuntime` 与事件轮询 SHALL NOT 被构造或运行（不构造源、不轮询、不派发事件）；SupervisorService 仍可在 Worker 写路径挂载轻量 self-write 指纹观察者（只记录 Worker Write/Edit 落盘指纹、不轮询不派发，用于其他启用的 fs 源/进程抑制自身写入）。

#### Scenario: 默认关闭回退

- **GIVEN** 未配置 `triggers` 段或 `triggers.enabled: false`
- **WHEN** 构造 `TriggerRuntime` 或运行 `asterwynd supervisor triggers run-once`
- **THEN** 系统 SHALL 报告 triggers 禁用错误，不轮询源、不派发事件
- **AND** S0/S1/S2 既有功能与测试 SHALL 不受影响

#### Scenario: run-once 驱动单次轮询与事件统计

- **GIVEN** `triggers.enabled: true` 且配置了一个到点的 cron 源
- **WHEN** 调用 `TriggerRuntime.run_once(now=<due time>, wait=True)`
- **THEN** 系统 SHALL 只执行一次源 poll → filter → dispatch，不进入睡眠/循环
- **AND** 返回 SHALL 包含事件结果（source/route/status/thread_id 等）与计数（含 fast/slow/duplicate/suppressed/queue_full 等）
- **AND** 相同时间桶再次 `run-once` SHALL 不再产生新事件

### Requirement: Thread 路由展示标记

Thread 元数据 SHALL 包含展示用 `route` 字段（取值 `fast` / `router` / 空串，缺省空串），用于前端 Bots Tab 展示该 Thread 最近一次 Worker 派发走的 Fast Path 还是 Slow Path Router：

- Slow Path Router 经 `DispatchWorker` 派发（`dispatch_worker_tool`）SHALL 在派发前将 Thread `route` 置为 `router` 并随 Thread metadata 持久化；
- Fast Path 命中已有 Thread 的派发（`_fast_action` 的 dispatch 分支，含 `thread_id` / `/thread <id>` / `@thread:<id>` / 规则路由）SHALL 将 Thread `route` 置为 `fast` 并持久化；
- `GET /api/supervisor/threads` 列表项与 `GET /api/supervisor/threads/{thread_id}` 的 `thread` 对象 SHALL 暴露 `route`；
- 旧 Thread 记录缺少 `route` 字段时 `from_dict` SHALL 读回空串；
- `route` SHALL 仅作展示，SHALL NOT 参与 Fast/Slow 决策、`(source, dedupe_key)` 去重、`actor_run_id` 抑制、预算或 Worker 调度语义。

#### Scenario: Slow Path 与 Fast Path 派发更新 route

- **GIVEN** `supervisor.enabled=true` 的确定性脚本 LLM 与一个 Bot
- **WHEN** 先以自由文本经 Slow Path Router 派发创建 Thread，再以同一 `thread_id` 提交第二条消息走 Fast Path
- **THEN** 第一次派发后该 Thread `route` SHALL 为 `router`
- **AND** 第二次派发后同一 Thread `route` SHALL 为 `fast`
- **AND** 两条消息的 `route` 身份字符串（`fast` / `router`）与既有 Fast/Slow 路由结果一致

#### Scenario: 旧 Thread 缺省兼容

- **GIVEN** 磁盘上的旧 Thread JSON 不包含 `route` 字段
- **WHEN** `Thread.from_dict` 或 `SupervisorStore.get_thread` 读取该记录
- **THEN** `route` SHALL 为空串，其余 metadata 与 RoomLog 行为不变
