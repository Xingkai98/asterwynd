# Design: Supervisor S2 — Bot + Thread + Supervisor Router + 单 Worker

## Context

基线 `cbb65de7`（PR #351：S0 #340、S1 #352 已完成）。S2 开工前核对的代码事实：

- `Message`（`agent/message.py`）没有来源字段；`SessionSnapshot`/`SessionStore` 通过 `to_dict/from_dict` 持久化 `messages.json`，旧快照缺新字段必须可读。
- `AgentLoop._run`（`agent/loop.py`）只在每轮 iteration 顶部注入 background 完成任务观察；`on_event` 回调里穿插 user 消息会破坏 tool_call 配对，因此所有注入必须只落在 iteration 顶部。
- `SubAgentManager`（`agent/subagent/manager.py`）已有限流许可证 `max_active=5` / `max_queued_runs=20` / `max_depth=3`、队列与 `queue_full`、`BudgetTracker`、共享 `CostLedger`；但 `run_subagent` 在同一 session 已有 active run 时直接 `raise RuntimeError`，且无 Worker inbox、无终态 listener。
- `RoomLog`（`agent/team/roomlog.py`）已实现 seq、per-member `seen` 游标（存于 room 记录）与三层有界切片（首见 12 / 增量 24 / 往轮 8）；`TeamStore` 以 `RoomEntry` JSONL 追加日志；S1 的 `append_jsonl_with_seq` 提供单 allocator 文件锁。
- `PersistentMemory` 支持显式 `memory_dir=/scope=/label=`；`ContextBuilder` 是统一上下文注入管线；`SessionStore` 已有内部会话前缀隐藏机制。
- `AgentLoop.__init__` 会无条件注册 `TodoWrite`/子 agent 工具/Question 工具；Router 需要「恰好 9 个工具」必须提供跳过运行时默认工具的构造开关。

## Goals / Non-Goals

**Goals**

- 先落地不可逆点 #1 `Message.source`（默认 user，含 inbox/trigger/watchdog），持久化与 resume 语义正确，注入点唯一在 `AgentLoop._run` iteration 顶部。
- Thread 元数据（<200 行）+ 复用 `RoomLog`：seq、per-member 游标、有界注入、queued 语义；不新建第四套日志；Thread 只存归属与摘要/ref；明确四真相源边界。
- Bot 级持久身份（id/name/persona/system prompt/home 记忆）与持久会话（`SessionStore`，独立于项目/Worker run），可经 CLI 与 Web API 使用，重启后仍在。
- Supervisor Router（Slow Path）：每请求构造、不落 `router_state.json`、read_only、无 Bash/Edit/Write、恰好 9 工具白名单、`supervisor.router_model`；Fast Path 覆盖 thread 命中直投/明确映射/规则路由，带 `(source, dedupe_key)` 去重、`actor_run_id` 自激抑制、超限排队。
- Worker 复用 `SubAgentManager` + 忙时写 inbox、iteration 顶部 drain、沿用 5/20/3 许可证；结果以 ≤100 字摘要 + trace 链接回写 Thread/Bot，详情走 `result_ref`；支持取消/超时/失败；尊重 S1 预算/日闸/记账；每个 Worker/run 有可回放 trace。
- 可测试端到端 Demo；默认 `supervisor.enabled=false` 回退开关 + 懒导入；一条独立 OpenSpec change。

**Non-Goals**

- 不做 S3 Trigger bus/cron/fs/CI 源、S4 Watchdog、S5 写事件/审批/WorkflowSpec 编译、daemon/云端/BYOM/IM。
- 不做常驻 Router/Trigger（无事件源时不启用常驻）；不写 `router_state.json`。
- 不新建第四套日志；不把消息全文/金额/节点事件复制进 Thread；不做跨进程 Bot 会话锁或跨进程预扣（沿用 S1 单进程 reservation 边界）。
- 不改既有 `SubAgentManager` 默认忙时 `RuntimeError`（opt-in `worker_inbox_enabled`），不改 S0 队列/S1 预算契约与 benchmark。

## Decisions

### Decision 1: `Message.source` 字段与持久化/resume

`Message` 新增 `source: str = "user"`（常量 `MESSAGE_SOURCE_USER="user"`、`INBOX="inbox"`、`TRIGGER="trigger"`、`WATCHDOG="watchdog"`）。`to_dict()` 在 `source != "user"` 时写入 `"source"`，保持既有 user 消息序列化字节兼容；`from_dict()` 缺省/空白回退 `"user"`。`SessionStore` 的 `messages.json` 与 `AgentLoop` resume 分支均经 `Message.from_dict` 重建，因此 `inbox` 等来源跨持久化/恢复保留，注入消息不会与真人输入混淆。字段不进入 provider 请求体（provider 仍只读 role/content/tool_calls）。

### Decision 2: 注入点纪律只有 `AgentLoop._run` iteration 顶部

`AgentLoop` 新增 `inbox_drainer: Callable[[], list] | None`。在 `_run` 每轮 iteration 顶部（与 background 注入同址，`for iteration in iterations` 的开始处、构造 `contextualized` 与 `tool_schemas` 之前）调用 drainer，把条目追加为 `Message(role="user", content=..., source=...)`。此处上一轮 tool_calls 已全部配对完成，因此不破坏配对；明确禁止在 `on_event` 回调注入，也不改动 `messages` 之外的隐式通道。测试用「第一次 LLM 调用后才入队」验证注入只出现在下一轮顶部且 assistant tool_call -> tool 配对保持。

### Decision 3: Thread 元数据 + RoomLog 复用 + 四真相源边界

Thread 元数据 `agent/supervisor/models.Thread` 仅含：`id/bot_id/goal/gate/budget.used(display_cache)/dedupe_key(+dedupe_keys)/subscriber_mode/worker{subagent_id,run_id,run_ids,result_refs,trace_refs}/seen/status/created_at/updated_at`（模型 <200 行）。`ThreadManager` 复用 `RoomLog` 原类：`ThreadRoomStoreAdapter` 把 `Thread` 元数据暴露为 `get_room/save_room`（`seen` 游标写回 Thread metadata），把日志读写映射到 `<workspace>/.asterwynd/supervisor/threads/<thread_id>.jsonl`（`RoomEntry` JSONL 形状，经 `append_jsonl_with_seq` 文件锁分配 seq）。`RoomLog` 自带的首见 12 / 增量 24 / 往轮 8 有界切片与 `render_lines` 直接复用。Thread 日志条目 `text` 统一走 `bounded_thread_text`（固定常量 `THREAD_LOG_TEXT_LIMIT = 240` 字符，超出截断加 `…`；该常量与 `supervisor.summary_chars` 无关，后者只约束 Worker 终态结果摘要、默认 100），用户输入只以有界摘要写入 Thread 日志，完整任务正文保留在 Worker/AgentLoop transcript，避免「Thread 只存摘要/ref」口径漂移与无界粘贴。`queued` 语义：Worker 忙时新消息写入 Thread 日志 + Worker inbox，并返回 `queued=true`（与群聊 RoundResult 的 queued 语义同构）；不另造线程轮次状态机。

四真相源边界（写入文档与规格）：

| 源 | 权威范围 | 写时机 |
|---|---|---|
| `SessionStore`（snapshot+messages） | transcript 唯一权威（Bot 会话 / 项目会话 / 子 agent checkpoint） | run 末/terminal |
| `WorkflowStore.events.jsonl` | 单图状态机节点事件 | 节点事件 |
| `ledger.jsonl`（`CostLedger`） | 金额唯一权威 | 每次 LLM 调用后 |
| Thread（RoomLog 承载） | 只存归属与决策/摘要/ref（seq + ≤100 字摘要 + trace 链接 + result_ref/trace_ref） | 事件到达/决策/Worker 终态 |

Thread 不复制 messages、金额、节点事件；`budget.used` 仅展示缓存（tokens/runs，`display_cache: true`），金额仍以 ledger 为准。

### Decision 4: Bot 级持久身份、会话与 home 记忆

- 身份：`Bot(id,name,persona,system_prompt,created_at,updated_at)` 持久化到 `<workspace>/.asterwynd/supervisor/bots/<bot_id>.json`；id 形如 `b<12hex>`。
- 会话：Bot 级会话 id `bot-<bot_id>`，`SessionSnapshot.kind="bot_chat"`；`agent/session.py` 新增 `KIND_BOT_CHAT`/`BOT_SESSION_PREFIX="bot-"` 纳入内部前缀（hub 隐藏）。会话快照落 `<workspace>/.asterwynd/supervisor/bots/<bot_id>/sessions/`，通过既有 `SessionStore` 保存/恢复；`BotSession` 内存维护 messages/ resume_snapshot，新进程首次 `bot_chat` 以 `resume_snapshot` 恢复历史。Bot 会话独立于普通项目 run 会话（`.asterwynd/sessions`）与 Worker run（`SubAgentManager` 内存 session/run_id）。
- home 记忆：`<workspace>/.asterwynd/supervisor/bots/<bot_id>/memory/`，用 `PersistentMemory(memory_dir=..., scope="<project-scope>:bot:<bot_id>", label="bot")`（标题 `## Bot Memory`），Bot 间/项目内存隔离。注入复用 `ContextBuilder`：`BotIdentitySource`（P0 身份/persona/system prompt）+ `MemoryIndexSource`（bot home memory 摘要）+ `ThreadDigestSource`（有界 Thread 摘要/ref）。Bot 级 loop 只注册 `SaveMemory/RecallMemory/SearchMemory/ResolveMemoryConflict`（read_only 自定义 profile，auto-approve AGENT_STATE medium，deny Bash/Edit/Write），保证 Bot 记忆写入也持久在同一 home memory、重启后可检索并注入。
- 最小入口：CLI `asterwynd supervisor create-bot|bots|bot-chat|send|threads|thread-show`；Web API `/api/supervisor/bots*`/`/threads*`。
- 并发：`BotSession` 持有 per-Bot `asyncio.Lock`，同一进程内并发 `bot_chat` 串行执行（防止共享 `messages`/`resume_snapshot` 交错或覆盖快照）；跨进程并发写同一 Bot 快照仍为单写者假设（last-write-wins，文档化非目标）。

### Decision 5: Supervisor Router（Slow Path）每请求构造、read_only、恰好 9 工具

- `SupervisorRouter(service, request)` 每次 Slow Path `route()` 新建 `RouterContext`、`ToolRegistry` 与 `AgentLoop`；不写任何 `router_state.json`，Thread log 是重建依据。
- `AgentLoop` 新增 `runtime_tool_defaults: bool = True`；Router 传 False，避免 `TodoWrite`/子 agent 工具/Question 工具自动注册；再加自定义 `PermissionProfile`（READ_ONLY_CAPABILITIES，auto/approval MEDIUM，deny Bash/Edit/Write）与 ModePolicy(READ_ONLY)。
- 9 工具固定为 `ROUTER_TOOL_NAMES` 元组：`ListThreads/ReadThread/DispatchWorker/SteerWorker/CancelRun/AskUser/UpdateThread/GetWorkflow/ReadArtifact`；`build_router_tools` 断言顺序与名字精确匹配，`GetWorkflow` 复用既有实现但权限改为 AGENT_STATE，`ReadArtifact` 复用 `ArtifactResolver` 分页读。
- 归属鉴权：所有带目标的 Router 工具按 per-request `RouterContext.bot_id` 鉴权——`ListThreads` 拒绝非当前 `bot_id`（`forbidden_bot`）；`ReadThread`/`UpdateThread`/`DispatchWorker` 通过 `service.get_owned_thread` 拒绝跨 Bot Thread（`thread_not_owned`，不读日志、不改元数据、不派发）；`SteerWorker`/`CancelRun` 使用 `resolve_owned_worker_target`：传入的 `thread_id` 与 `subagent_id` **分别独立**按当前 Bot 校验，且必须解析到同一 Thread（自有 thread + 他 Bot subagent -> `thread_not_owned`；同 Bot 但跨 Thread -> `thread_subagent_mismatch`），杜绝「自有 thread_id + 他 Bot subagent_id」绕过；`ReadArtifact` 对 agent ref 允许当前 Bot 的 Bot session scope（`bot-<id>`）或自有 Worker run scope（`run_id`，即 Worker tool-spill refs），其余拒绝（`artifact_not_owned`）；`GetWorkflow` 与 workflow artifact 归属按调度器节点 subagent 所属 Thread 推断，**归属无法判定（调度器未注册/重启后/无 owner 证据）时 fail-closed** 返回 `workflow_ownership_unavailable`（artifact 上为 `forbidden=true, error=artifact_not_owned, reason=workflow_ownership_unavailable`），其他 Bot 归属返回 `workflow_not_owned`；`AskUser` 无状态。
- 模型：`supervisor.router_model` 非空时 `clone_llm_for_model` 浅拷贝基础 LLM 改 `model`（失败回落并 warning）；空则复用基础 LLM。`router_max_iterations` 默认 8。
- Worker 派发时 `SupervisorService._dispatch_to_thread` 在 `create_subagent`/`run_subagent` 周围临时 `set_mode_ceiling(None)` 并 reset，避免 Router loop 的 READ_ONLY mode ceiling 被 Worker 任务上下文继承；之后 Worker 按 manager 配置的默认 mode（默认 build）运行。

### Decision 6: Fast Path 程序化路由与 Slow Path 判定

`send_message(bot_id, text, source, thread_id, dedupe_key, actor_run_id, explicit_action)` 顺序：

1. 规则解析：显式 `thread_id`、文本前缀 `/thread <id> ...`、`@thread:<id> ...` 解析为 thread 命中（消息文本剥离命令前缀）。2. `(source, dedupe_key)`：规范化为 `source:key`，按 bot 查 Thread metadata `dedupe_key/dedupe_keys`；命中返回 `status=duplicate`（不调 Router/Worker，重启后仍命中）。3. `actor_run_id`：若匹配该 bot 任一 Thread 的 worker run_id/run_ids 或本进程已知 run，返回 `status=suppressed, reason=actor_self_stimulus`，不调 LLM。4. `thread_id` 命中：Fast Path 直接 append Thread 日志并派发/写入 Worker inbox；`explicit_action` 仅允许 `dispatch`/`steer`/`cancel`，未知动作返回 `error=unknown_action` 不派发，显式动作缺 `thread_id` 返回 `missing_thread_id`；`cancel`/`steer` 同样写有界日志并附加 dedupe 键；`/thread <id>` 与 `@thread:<id>` 仅剥离命令前缀，无正文返回 `error=empty_message` 不派发命令前缀。5. 其余（缺 thread_id 的自由文本/需判断）才构造 `SupervisorRouter` 调 Slow Path；Router 通过 `DispatchWorker` 等工具建/复用 Thread 与派单。Fast Path 请求零 Router LLM 调用（测试断言 Router call_count 不增）。超限排队复用 `SubAgentManager` max_active=5 / max_queued_runs=20 / max_depth=3；Worker 忙再写有界 inbox（默认 20），满返回 `queue_full`。

### Decision 7: Worker inbox（opt-in）+ iteration 顶部 drain

`SubAgentManager.__init__` 新增 `worker_inbox_enabled: bool = False`（默认 false 保持既有 `RuntimeError` 与旧测试）与 `worker_inbox_max_size`（默认 max_queued_runs=20）。开启后 `run_subagent` 遇 active run：不 raise，`enqueue_worker_inbox` 追加 `WorkerInboxItem(item_id, content, source="inbox", thread_id, actor_run_id, dedupe_key)`，返回 `status="inbox_queued", queued=True, active_run_id, inbox_item_id, inbox_position`；inbox 满返回 `status="queue_full"`（reason 指明 worker inbox is full）不抛。新 run 的首条 Worker 任务 `Message.source` 继承 Supervisor 请求 source（`user`/`trigger`/`watchdog`），忙时 inbox 队列消息的 source 恒为 `inbox`。`AgentLoop._build_subagent_loop` 传入 `inbox_drainer=lambda: drain_worker_inbox_for_run(run_id)`；`_run` iteration 顶部 drain 后追加 `Message(role="user", content=item.content, source="inbox")` 并在有 trace 时记录 `inbox_injection` 步骤。**终态兜底**：run 的 `_execute_run` finally 在唤醒 waiter 前调用 `_promote_inbox_after_run`，若 inbox 仍有等待项（典型：active run 在最终 LLM 调用期间收到 busy 消息，而回复是 `end_turn` 没有下一轮 iteration）则 drain inbox 并以合并后的 inbox 内容（换行连接、保序）创建一个同 session 后续 run，首条消息 `source="inbox"`、沿用原 run 的 depth/parent 身份与 max_tokens/max_time_s，经 `reserve_dispatch_budget` 准入；预算/准入拒绝或队列满时形成明确终态 run 并通知 listener（Thread 记录失败状态），不静默丢消息。`wait_for_thread` 循环等待当前 active/latest run 直到无 active 且无被提升的后续 run，避免提前返回。`SteerWorker` 直接调用 `enqueue_worker_inbox` 并在 Thread 记 `[steer]` system 摘要。inbox 队列消息的 `Message.source` 恒为 `inbox`（不因上游请求 source 为用户而变回 user）。

### Decision 8: Worker 结果回写（≤100 字 + trace 链接）、result_ref、trace 与终态处理

- `SubAgentManager.add_run_listener` 注册同步终态 listener，在 `_complete_run/_mark_failed/_mark_cancelled/_mark_budget_exceeded` 幂等通知（`_terminal_notified`）。Supervisor listener 按 `(subagent_id, run_id)` 或持久 worker refs 找 Thread。
- 完整结果写 `AgentArtifactStore.for_workspace(workspace, "worker-<run_id>").save_result("result", full_text)`，返回 `artifact://agent/worker-<run_id>/result` 作为 `result_ref`；trace 归一化为 `run_started → user_message → 既有步骤（含 tool_call/tool_result）→ completion`，原子写 `<workspace>/.asterwynd/traces/<run_id>.json`（沿用 S0 路径约定）。
- Thread 仅追加 `speaker=worker:<subagent_id>, kind=post` 的日志 `[status] <≤100 字摘要> | trace: <repo相对trace路径>`；metadata 更新 `worker.run_ids/result_refs/trace_refs`、`budget.used{tokens,runs}`、`status=idle`。父/Thread 不含全文；详情经 `ReadArtifact`/`result_ref`。摘要由 `bounded_worker_summary` 压缩空白并截断到 `supervisor.summary_chars`（默认 100，含省略号也 ≤100）。
- 取消/超时/失败：`CancelRun`/`cancel_run` 调 `cancel_subagent_run`；`DispatchWorker(timeout_s)` → `run_subagent(max_time_s=...)` 由既有 time budget monitor 取消并标 `budget_exceeded`；provider 异常 → `failed`；三者都触发 listener 写 Thread 摘要与 trace completion 状态。新 Worker 若在准入/预算拒绝（含 DailyBudgetExceeded/queue_full/异常）前未创建任何 run，`_dispatch_to_thread` 调用 `_discard_empty_subagent` 回滚空 session 与 spawn 计数并清空 Thread worker refs，避免孤儿 session。
- S1 协作：Router loop 与 Worker 共享 `service.cost_ledger`，`SubAgentManager` 既有 `_check_admission`/预扣与 `AgentLoop` `_call_llm` 前 preflight 生效；日预算不足时派发返回 `status=budget_exceeded` + 结构化 `reason`（`reason="daily_usd_budget_exceeded"`），Thread 记 `[budget_exceeded]` system 条目且 Worker/Router provider 均不被调用。

### Decision 9: 回退开关、懒导入与 API/CLI

- 配置 `supervisor.enabled` 默认 `false`；`SupervisorService.__init__` 在 disabled 时抛 `SupervisorDisabledError`；Web 路由在 disabled 时返回 403 `{"error":"supervisor_disabled"}`；CLI 明确报错退出。`web/server.py` 与 `agent/main.py` 只在处理函数内部懒导入 `agent.supervisor.*`（子进程测试断言 `import web.server` 后 `agent.supervisor.service` 不在 `sys.modules`）。
- Web 路由按 workspace 缓存 `SupervisorService`（共享 `SessionManager.cost_ledger`）：`GET/POST /api/supervisor/bots`、`GET /api/supervisor/bots/{id}`、`POST .../chat`、`POST .../messages`（支持 `wait`/`timeout_s`/`thread_id`/`dedupe_key`/`source`/`actor_run_id`/`explicit_action`）、`GET /api/supervisor/threads`、`GET /api/supervisor/threads/{id}`。
- CLI `asterwynd supervisor`：`create-bot`/`bots`/`bot-chat`/`send`/`threads`/`thread-show`；`send --wait` 默认等待 Worker 完成并返回 Thread 回读。

## Risks / Trade-offs

- **`worker_inbox_enabled` 默认 False**：为不破坏既有 `test_same_subagent_rejects_concurrent_runs` 与 #339 回退语义，忙时 inbox 行为为 opt-in；Supervisor 构造时开启。非 Supervisor 路径仍保持旧 `RuntimeError`。已在规格写明。
- **单进程 Bot 会话/预扣**：Bot `SessionStore`、Worker manager 与 `CostLedger` reservation 均为单进程内存态（跨进程仅已落盘 ledger 成本经文件锁汇总）；同进程并发 `bot_chat` 已由 `BotSession` per-Bot `asyncio.Lock` 串行化，但多进程同时操作同一 Bot 会话仍可能后写覆盖（last-write-wins）。与 S1 跨进程 reservation 非目标一致；本 change 不引入跨进程锁。
- **Worker 派发临时清 mode ceiling**：Router read_only 上下文内必须允许 Worker 按项目 build 模式工作；风险是如果未来 Router 运行在更窄权限父上下文（如只读网关），这里会扩大到 manager parent_mode。当前 SupervisorService 固定 manager parent_mode = config.agent.default_mode（默认 build），与项目既有 CLI/Web 默认一致；若后续需要更严格权限应显式传 mode。
- **Thread 日志并发 append**：`append_jsonl_with_seq` 用独占文件锁+尾读 seq 防重复；但 Thread metadata JSON 的读-改-写（worker refs/budget/seen）仍为单进程内顺序写（listener 同步），多进程并发更新存在 last-write-wins 窗口——本阶段单进程 Supervisor 足够，后续如需多进程应加元数据文件锁。
- **Router 自由文本质量**：Slow Path 依赖 LLM 选择 DispatchWorker；Demo 测试用脚本 LLM 确定性验证；真实模型若只回复不调工具，结果会停在 `router_completed`（无 Thread/Worker），后续可在 prompt/工具描述层面继续调优（不在本 change 测试范围）。
- **工作流归属 fail-closed 的代价**：进程重启后内存调度器注册表丢失，即使本 Bot 访问自己先前生成的 workflow artifact 也会被拒绝（`workflow_ownership_unavailable`），直到 workflow 被重新注册/重建归属证据；这是为避免跨 Bot 泄漏而选择的显式安全侧降级，属本阶段非目标（未做持久化 workflow→bot 归属索引）。
- **Trace 归一化只覆盖 Worker 路径**：通用子 agent run.trace 仍保持既有形态；只有 Supervisor listener 落盘的 Worker trace 补齐 `user_message`/`completion` 并原子写文件，避免改变既有 subagent/budget 测试期望。

## Testing Strategy

- 新增 `tests/supervisor/`：
  - `test_s2_message_and_inbox.py`：`Message.source` 默认/roundtrip/SessionStore 与 resume 往返；iteration 顶部注入与 tool_call 配对；Worker busy `end_turn` 终态 inbox 提升后续 run；queue_full；默认禁 inbox 保持 raise。
  - `test_s2_thread_roomlog.py`：Thread 元数据持久化；RoomLog 日志 schema/seq/游标/三层有界注入；≤100 摘要与 refs-only metadata；dedupe 持久；非法元数据拒绝。
  - `test_s2_router.py`：9 工具精确白名单/无 Bash/Edit/Write；每请求新 loop、无 router_state.json；router_model clone；工具行为（List/Read/Update/AskUser/ReadArtifact/GetWorkflow）；跨 Bot 归属鉴权拒绝（List/Read/Update/Dispatch/Steer/Cancel/Artifact/Workflow）；自有 thread + 他 Bot subagent / 跨 thread 绑定混合越权拒绝；workflow 归属未注册/重启 fail-closed；自有 Worker spill ref 与 Bot session ref 可读。
  - `test_s2_bot.py`：disabled 回退；Bot 身份重启保留；Bot 级 SessionStore 独立于项目会话并 resume；home 记忆经 SaveMemory 保存、重启后经 ContextBuilder 注入 `## Bot Memory`；Bot 间记忆隔离；Bot context 注入有界 Thread 摘要；并发 `bot_chat` 串行化与快照完整。
  - `test_s2_config.py`：supervisor 默认值与解析/非法值拒绝。
  - `test_s2_cli.py`：CLI create-bot/bots/threads 与 disabled 错误。
  - `test_s2_routing_nit.py`：Thread 日志 240 字固定有界摘要（Worker 仍收全文）、`summary_chars` 仅约束 Worker 结果摘要、未知/缺目标 explicit_action 拒绝、cancel 写日志+dedupe、`/thread <id>`/`@thread:<id>` 无正文拒绝。
  - `test_s2_e2e.py`：完整 Demo（Slow Path Router → Thread → Worker 读文件+summary → ≤100 摘要+trace+result_ref+ledger）；Fast Path 第二/第三条不调 Router；并发忙时 inbox drain；dedupe/actor 抑制/重启持久化；取消/超时/失败；S1 日预算拒绝；SteerWorker；许可证 5/20/3。
- 新增 `tests/web_tests/test_supervisor_s2_web.py`：默认 403 disabled；Bot CRUD/chat/messages 路由/wait/Thread 查询/Fast Path 不增 Router 调用；子进程断言 Web 懒导入。
- 回归：`tests/agent/test_message.py`、`test_session.py`、`test_loop.py`、`tests/agent/subagent`、`tests/agent/team`、`tests/agent/test_config.py`、相关 web tests + 全量 `uv run pytest -q`；`openspec validate --all --strict`；瘦 checker 与 witnessloop check（独立审阅 pending 时如实记录红因）。

## Impact Analysis

见 `proposal.md` 的 `## Impact Analysis`（同一份影响面表）。
